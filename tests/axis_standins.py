"""Stand-ins for the two Axis devices a lane talks to: no network, no hardware.

Each is an HTTP server on 127.0.0.1 that answers as Axis's VAPIX documents
say and refuses anything else, and that CHECKS THE CREDENTIAL: it challenges
Digest and computes RFC 7616's response from the realm, nonce and qop it sent
and the password it was given, so a client that sent a wrong one, or none, or
sent it some other way, is refused here exactly as a unit would refuse it.

  * `FakeIoUnit`  -- the gate box: `/axis-cgi/io/port.cgi`, `checkactive=` and
    `action=`. It keeps the relay's state over time, so a pulse that does not
    end inactive (a hold) is visible as a relay left active.
  * `FakeCamera`  -- a camera: `/axis-cgi/jpg/image.cgi`, a JPEG.

Every request is recorded with its path and its headers, so a test can say
what was on the wire -- and that the password was never in a path.
"""

from __future__ import annotations

import hashlib
import re
import socket
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

USER = "lane-device"
PASSWORD = "s3cret-Only-In-A-File"
DIGEST_CHALLENGE = 'Digest realm="AXIS_ACCC8E000000", qop="auth", nonce="0a1b2c3d4e5f6789"'
BASIC_CHALLENGE = 'Basic realm="AXIS_ACCC8E000000"'

#: A small JPEG-shaped body: the three bytes a JPEG begins with, then filler.
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 600 + b"\xff\xd9"


def _md5(text: str) -> str:
    return hashlib.md5(text.encode("utf-8")).hexdigest()  # noqa: S324 -- RFC 7616's MD5


def _fields(header: str) -> dict[str, str]:
    parts = header.split(None, 1)
    return {
        key.strip().lower(): value.strip().strip('"')
        for key, _, value in (
            one.partition("=") for one in (parts[1] if len(parts) > 1 else "").split(",")
        )
        if value
    }


def free_port() -> int:
    """A port nothing listens on: bound, then let go. A device there is down."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class _Device:
    """What both stand-ins share: the record, the credential check, the modes."""

    def __init__(self, challenge: str = DIGEST_CHALLENGE) -> None:
        self.challenge = challenge
        #: (method, path, headers) for every request, in order.
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        #: Every Authorization header this device checked: (scheme, verified).
        self.checked: list[tuple[str, bool]] = []
        self.refuse_always = False
        #: Seconds to wait before answering an authenticated request.
        self.answer_after = 0.0
        #: Seconds to wait before answering a challenge.
        self.challenge_after = 0.0
        #: Answer a credentialed request "your nonce is stale" (RFC 7616) with
        #: a new nonce: never (None), on the next one only ("once"), or on
        #: every one ("always").
        self.stale: str | None = None
        self.nonces = 0
        self.lock = threading.Lock()

    def take_stale(self) -> bool:
        """Whether this credentialed request is answered "stale"; rotates the
        nonce when it is."""
        with self.lock:
            if self.stale is None:
                return False
            if self.stale == "once":
                self.stale = None
            self.nonces += 1
            self.challenge = re.sub(
                r'nonce="[^"]*"', f'nonce="{self.nonces:016x}"', self.challenge
            )
            return True

    def verify(self, header: str, method: str, uri: str) -> bool:
        scheme = header.split()[0] if header.split() else ""
        if scheme.lower() == "basic" and self.challenge.lower().startswith("basic"):
            import base64

            given = header.split(None, 1)[1] if len(header.split(None, 1)) > 1 else ""
            ok = base64.b64decode(given).decode() == f"{USER}:{PASSWORD}"
            self.checked.append((scheme, ok))
            return ok
        if scheme.lower() != "digest":
            self.checked.append((scheme, False))
            return False
        given = _fields(header)
        sent = _fields(self.challenge)
        ha1 = _md5(f"{USER}:{sent.get('realm', '')}:{PASSWORD}")
        ha2 = _md5(f"{method}:{given.get('uri', uri)}")
        expected = _md5(
            f"{ha1}:{sent['nonce']}:{given.get('nc')}:{given.get('cnonce')}:"
            f"{given.get('qop')}:{ha2}"
        )
        ok = (
            given.get("username") == USER
            and given.get("realm") == sent.get("realm")
            and given.get("nonce") == sent.get("nonce")
            and given.get("response") == expected
        )
        self.checked.append((scheme, ok))
        return ok

    def paths(self) -> list[str]:
        return [path for _method, path, _headers in self.requests]

    def wire_text(self) -> str:
        """Everything a request carried that is not an Authorization header."""
        return "\n".join(
            path + " " + " ".join(f"{k}:{v}" for k, v in headers.items() if k != "authorization")
            for _method, path, headers in self.requests
        )


def _handler(device: _Device, answer):
    class Handler(BaseHTTPRequestHandler):
        server_version = "stand-in"
        sys_version = ""

        def log_message(self, fmt, *args):
            pass

        def _send(self, status: int, body: bytes = b"", ctype: str = "text/plain", extra=()):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            for key, value in extra:
                self.send_header(key, value)
            self.end_headers()
            if body:
                self.wfile.write(body)

        def do_GET(self):  # noqa: N802 -- http.server's spelling
            headers = {k.lower(): v for k, v in self.headers.items()}
            with device.lock:
                device.requests.append(("GET", self.path, headers))
            auth = headers.get("authorization")
            if auth and device.take_stale():
                return self._send(
                    401, extra=[("WWW-Authenticate", device.challenge + ", stale=true")]
                )
            if not auth or device.refuse_always or not device.verify(auth, "GET", self.path):
                if device.challenge_after:
                    time.sleep(device.challenge_after)
                return self._send(401, extra=[("WWW-Authenticate", device.challenge)])
            if device.answer_after:
                time.sleep(device.answer_after)
            answer(self, self.path)

        def do_POST(self):  # noqa: N802
            with device.lock:
                device.requests.append(("POST", self.path, dict(self.headers.items())))
            self._send(405)

    return Handler


class FakeIoUnit(_Device):
    """An Axis network I/O relay module, as the VAPIX `port.cgi` document says."""

    PATH = "/axis-cgi/io/port.cgi"

    def __init__(self, ports: int = 16, relay_port: int = 8, **kwargs) -> None:
        super().__init__(**kwargs)
        self.ports = ports
        self.relay_port = relay_port
        #: Input states, port -> active. Set by a test: a car on a loop, a
        #: button pressed.
        self.inputs: dict[int, bool] = {}
        #: Every action this unit took, verbatim (decoded), in order.
        self.actions: list[str] = []
        #: The relay's state changes: (monotonic time, active).
        self.relay_changes: list[tuple[float, bool]] = []
        self.relay_active = False
        #: Answer only ONE port per read (the first asked), as a unit that
        #: does not take several in one request might.
        self.one_port_per_read = False
        #: What to answer a pulse instead of the documented empty body.
        self.pulse_body = b""
        self.pulse_status = 200
        #: Run the action BEFORE answering `pulse_status`, as a unit that
        #: pulses and then fails might: the relay moved, the answer is an error.
        self.pulse_acts_first = False
        #: Answer a read with this body instead of the documented one.
        self.read_body: bytes | None = None
        #: Pulse, then send the answer's status line and headers ONE BYTE at a
        #: time, sleeping this long between bytes, until `stop_trickle` is set.
        self.pulse_header_trickle: float | None = None
        self.stop_trickle = threading.Event()

    def set(self, port: int, active: bool) -> None:
        with self.lock:
            self.inputs[port] = active

    def _relay(self, active: bool) -> None:
        with self.lock:
            self.relay_active = active
            self.relay_changes.append((time.monotonic(), active))

    def run_action(self, action: str) -> bool:
        """The document's grammar, `[<port>]:<a>[<wait><a>...]`, and nothing else."""
        match = re.fullmatch(r"(\d+):(.*)", action)
        if not match or int(match.group(1)) != self.relay_port:
            return False
        steps = re.findall(r"(\d*)([/\\])", match.group(2))
        if "".join(w + a for w, a in steps) != match.group(2) or not steps or steps[0][0]:
            return False
        for wait, state in steps:
            if wait:
                time.sleep(int(wait) / 1000)
            self._relay(state == "/")
        return True

    def answer(self, handler, path: str) -> None:
        parts = urllib.parse.urlsplit(path)
        if parts.path != self.PATH:
            return handler._send(404)
        query = urllib.parse.parse_qs(parts.query, keep_blank_values=True)
        if "checkactive" in query:
            if self.read_body is not None:
                return handler._send(200, self.read_body)
            asked = [int(p) for p in query["checkactive"][0].split(",") if p.isdigit()]
            if not asked or any(not 1 <= p <= self.ports for p in asked):
                return handler._send(200, b"Error: unknown port\r\n")
            if self.one_port_per_read:
                asked = asked[:1]
            with self.lock:
                body = "".join(
                    f"port{p}={'active' if self.inputs.get(p) else 'inactive'}\r\n" for p in asked
                )
            return handler._send(200, body.encode())
        if "action" in query:
            action = query["action"][0]
            with self.lock:
                self.actions.append(action)
            if self.pulse_status != 200:
                if self.pulse_acts_first:
                    self.run_action(action)
                return handler._send(self.pulse_status)
            if not self.run_action(action):
                return handler._send(200, b"Error: action refused\r\n")
            if self.pulse_header_trickle:
                head = (
                    "HTTP/1.0 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 0\r\n"
                    f"X-Filler: {'x' * 200}\r\n\r\n"
                ).encode()
                try:
                    for byte in head:
                        if self.stop_trickle.is_set():
                            return None
                        handler.wfile.write(bytes([byte]))
                        handler.wfile.flush()
                        time.sleep(self.pulse_header_trickle)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                return None
            return handler._send(200, self.pulse_body)
        return handler._send(400)

    def server(self) -> ThreadingHTTPServer:
        return ThreadingHTTPServer(("127.0.0.1", 0), _handler(self, self.answer))


class FakeCamera(_Device):
    """An Axis camera's snapshot route, `/axis-cgi/jpg/image.cgi`."""

    PATH = "/axis-cgi/jpg/image.cgi"

    def __init__(self, body: bytes = JPEG, **kwargs) -> None:
        super().__init__(**kwargs)
        self.body = body
        self.status = 200
        #: Send the body this many bytes at a time, sleeping between.
        self.drip: tuple[int, float] | None = None
        #: Answer with a redirect to this URL.
        self.redirect_to: str | None = None
        #: Send the status line and headers ONE BYTE at a time, sleeping this
        #: long between bytes, until `stop_trickle` is set.
        self.header_trickle: float | None = None
        self.stop_trickle = threading.Event()

    def answer(self, handler, path: str) -> None:
        if urllib.parse.urlsplit(path).path != self.PATH:
            return handler._send(404)
        if self.redirect_to:
            return handler._send(302, extra=[("Location", self.redirect_to)])
        if self.status != 200:
            return handler._send(self.status)
        if self.header_trickle:
            head = (
                "HTTP/1.0 200 OK\r\nContent-Type: image/jpeg\r\n"
                f"Content-Length: {len(self.body)}\r\nX-Filler: {'x' * 200}\r\n\r\n"
            ).encode()
            try:
                for byte in head:
                    if self.stop_trickle.is_set():
                        return None
                    handler.wfile.write(bytes([byte]))
                    handler.wfile.flush()
                    time.sleep(self.header_trickle)
                handler.wfile.write(self.body)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return None
        if self.drip:
            size, pause = self.drip
            handler.send_response(200)
            handler.send_header("Content-Type", "image/jpeg")
            handler.send_header("Content-Length", str(len(self.body)))
            handler.end_headers()
            try:
                for start in range(0, len(self.body), size):
                    handler.wfile.write(self.body[start : start + size])
                    handler.wfile.flush()
                    time.sleep(pause)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return None
        return handler._send(200, self.body, ctype="image/jpeg")

    def server(self) -> ThreadingHTTPServer:
        return ThreadingHTTPServer(("127.0.0.1", 0), _handler(self, self.answer))
