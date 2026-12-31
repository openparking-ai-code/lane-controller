"""The lane service's own bounds: for how long, how many at once.

Two properties, each with its control beside it:

  * the request line, the headers and the body must arrive within
    `REQUEST_READ_SECONDS` of the connection being taken, in total, so a
    socket opened and left silent, or fed one byte at a time, is closed;
  * at most `MAX_CONNECTIONS` are served at once, and one past that is closed
    at once, unread.
"""

from __future__ import annotations

import http.client
import socket
import time
from urllib.parse import urlparse

from lane_controller import service as service_module
from lane_controller.service import LaneService, make_server
from serving import serving
from test_vend import a_lane_awaiting_a_completion


def _request(base, method, path):
    parts = urlparse(base)
    connection = http.client.HTTPConnection(parts.hostname, parts.port, timeout=5)
    try:
        connection.request(method, path)
        response = connection.getresponse()
        response.read()
        return response.status
    finally:
        connection.close()


# ---------------------------------------------------------------------------
# How long a connection may take to send its request.
# ---------------------------------------------------------------------------


def _closed_within(sock, seconds: float) -> bool:
    """Whether the server closes `sock` within `seconds` (EOF or reset)."""
    sock.settimeout(seconds)
    try:
        return sock.recv(1024) == b""
    except (ConnectionResetError, BrokenPipeError):
        return True
    except TimeoutError:
        return False


def test_a_connection_that_sends_nothing_is_closed(monkeypatch):
    monkeypatch.setattr(service_module, "REQUEST_READ_SECONDS", 0.5, raising=False)
    service = LaneService(a_lane_awaiting_a_completion())
    with serving(make_server(service, port=0)) as base:
        parts = urlparse(base)
        silent = socket.create_connection((parts.hostname, parts.port), timeout=5)
        try:
            started = time.monotonic()
            assert _closed_within(silent, 5.0), "a silent connection was held open"
            assert time.monotonic() - started < 3.0
        finally:
            silent.close()
        # THE CONTROL: an ordinary request is answered.
        assert _request(base, "GET", "/v1/lane") == 200


def test_a_request_trickled_a_byte_at_a_time_is_closed_at_the_deadline(monkeypatch):
    """A per-read wait alone is never tripped by a sender that sends a byte
    before it runs out; the deadline is on the whole request."""
    monkeypatch.setattr(service_module, "REQUEST_READ_SECONDS", 1.0, raising=False)
    service = LaneService(a_lane_awaiting_a_completion())
    with serving(make_server(service, port=0)) as base:
        parts = urlparse(base)
        slow = socket.create_connection((parts.hostname, parts.port), timeout=5)
        try:
            slow.sendall(f"GET /v1/lane HTTP/1.1\r\nHost: 127.0.0.1:{parts.port}\r\n".encode())
            started = time.monotonic()
            closed = False
            while time.monotonic() - started < 6.0:
                try:
                    slow.sendall(b"X")
                except (BrokenPipeError, ConnectionResetError):
                    closed = True
                    break
                if _closed_within(slow, 0.2):
                    closed = True
                    break
            assert closed, "a request that never finished arriving was held open"
            assert time.monotonic() - started < 4.0
        finally:
            slow.close()
        assert _request(base, "GET", "/v1/lane") == 200


# ---------------------------------------------------------------------------
# How many at once.
# ---------------------------------------------------------------------------


def test_a_connection_past_the_cap_is_closed_at_once_and_a_freed_slot_serves(monkeypatch):
    monkeypatch.setattr(service_module, "MAX_CONNECTIONS", 4, raising=False)
    monkeypatch.setattr(service_module, "REQUEST_READ_SECONDS", 30.0, raising=False)
    service = LaneService(a_lane_awaiting_a_completion())
    with serving(make_server(service, port=0)) as base:
        parts = urlparse(base)
        address = (parts.hostname, parts.port)
        held = [socket.create_connection(address, timeout=5) for _ in range(4)]
        try:
            # Each of the four is taken and held by a handler, waiting.
            time.sleep(0.5)
            for sock in held:
                assert not _closed_within(sock, 0.1), "a connection inside the cap was closed"
            extra = socket.create_connection(address, timeout=5)
            try:
                assert _closed_within(extra, 3.0), "a connection past the cap was served"
            finally:
                extra.close()
            # THE CONTROL: one of the four ends, and the next request is served.
            held.pop().close()
            deadline = time.monotonic() + 5.0
            status = None
            while time.monotonic() < deadline:
                try:
                    status = _request(base, "GET", "/v1/lane")
                    break
                except (http.client.RemoteDisconnected, ConnectionResetError):
                    time.sleep(0.1)
            assert status == 200
        finally:
            for sock in held:
                sock.close()
