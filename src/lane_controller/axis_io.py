"""The gate box driver: one network I/O relay module, read and pulsed over VAPIX.

The lane's control panel has no computer. Its inputs (the loop detectors'
outputs, the barrier's own closing-loop output, the key switch) and the one
relay wired to the barrier's "open" input are on a network I/O relay module,
and the garage computer reaches it over the lane's network. This module is
the driver for one such unit of the Axis A9210 class, through Axis's documented
`port.cgi`. It gives the lane the three hardware seams it has always had
(`interfaces.LoopInput`, `ClosingLoops`, `VendOutput`), so nothing above them
changes.

## What Axis documents, and what this driver sends

From "Input and outputs" (developer.axis.com, VAPIX, `port.cgi`, read
2026-12-29), the request is a GET of `/axis-cgi/io/port.cgi`:

  * reading: `checkactive=<port>[,<port>...]`; the worked example answers
    `200 OK`, `text/plain`, body `port3=inactive`. Whether a port reads
    `active` follows the unit's own setting for that input (its normal state).
    The document shows no example for several ports in one request, so the
    driver asks for every declared input in one request and, if the answer does
    not name each port exactly once, asks port by port (the worked form) and
    says so in its log;
  * pulsing: `action=<port>:/<ms>\\`, active, wait, inactive -- with `:`, `/`
    and `\\` percent-encoded; success is `200 OK` with an empty body;
  * ports are numbered from ONE, as labelled on the unit;
  * the stated access level is Viewer.

**A PULSE, NEVER A HOLD, NEVER A CLOSE.** The only action this driver can
build is `pulse_action(port, ms)`, which always ends inactive. There is no
`close()` here or anywhere in this package: the barrier closes itself on its
own closing loop, which stays wired to the barrier. This driver reads that
loop's second output and drives nothing on it.

**DIGEST ONLY.** The unit's credential opens a barrier, so it is not sent
under Basic, which carries it in the clear. A unit that challenges Basic is
refused by name, and its configuration has to change.

## What a failure does

Every failure is NAMED and none of them opens anything:

  * an input read that fails, times out or answers something this driver
    cannot use leaves the inputs UNKNOWN, and an unknown input reads CLEAR --
    no arming, no arrival, no open. The box's state goes on the health surface
    (`vend_relay_fault`, `active`), which the malfunction monitor carries to a
    person;
  * a pulse that fails raises `GateBoxUnreachable` or `GateBoxRefusedUs`, so
    the lane never records a vend that did not happen, and the same health
    code reads `active`.

**NOT MEASURED, AND SAID SO.** No unit has been driven by this code. The
stand-in in `tests/test_gate_box.py` answers as the document says and refuses
anything else. Which port number the A9210's relay answers on, how fast it
answers a read, and whether it holds the connection for the length of a pulse
are for the first bench test (`docs/home-test-one-lane.md`).
"""

from __future__ import annotations

import collections
import logging
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping

from .device_http import Answered, DigestOnce, build_opener, timed_out, unanswerable_challenge
from .interfaces import ClosingLoops, ClosingSequence, LoopInput, VendNotSent

log = logging.getLogger(__name__)

#: The one kind this version drives. Named rather than defaulted: a site with a
#: unit this does not speak to finds that out at installation, not at a car.
AXIS_VAPIX = "axis_vapix"
GATE_BOX_KINDS: tuple[str, ...] = (AXIS_VAPIX,)

#: The CGI Axis documents. A constant, because a path a caller could choose is
#: a client that can reach any CGI on the unit.
PORT_CGI = "/axis-cgi/io/port.cgi"

#: The highest port number accepted. One A9210 with expansion modules on its
#: multi-drop bus reaches up to 128 I/O (Axis's product page), so a declared
#: port above that is a typo, not a unit.
MAX_IO_PORT = 128

#: What `[gate] vend_pulse_ms` may be with a gate box. One millisecond is the
#: shortest contact anything could mean; past ten seconds the request that
#: pulses is held open for longer than a barrier's open command should take.
#: The barrier's own specification decides the value inside these.
PULSE_MS_BOUNDS = (1, 10_000)

#: A response larger than this is not the documented answer to either request.
MAX_RESPONSE_BYTES = 4096

#: `portN=active` / `portN=inactive`, as the document's worked example answers:
#: each on a line of its own, and nothing else on that line.
_PORT_STATE = re.compile(r"^port(\d+)=(active|inactive)[ \t]*\r?$", re.MULTILINE)

#: The input names a lane declares under `[gate_box.inputs]`, each the role of
#: one wire. The geometry in `[loops]` says which are required.
ARMING_A = "arming_a"
ARMING_B = "arming_b"
CONFIRM_A = "confirm_a"
CONFIRM_B = "confirm_b"
DEACTIVATE = "deactivate"
#: The barrier's OWN closing loop, read through its detector's second output.
BARRIER_CLOSING_LOOP = "barrier_closing_loop"
#: The key selector: `active` = Open Parking runs this gate; `inactive` = the
#: current system does. Read and logged; what the lane does differently on
#: "current system" is not built here -- the switch's own wiring is what takes
#: our relay off the barrier.
KEY_SWITCH = "key_switch"
INPUT_NAMES: tuple[str, ...] = (
    ARMING_A,
    ARMING_B,
    CONFIRM_A,
    CONFIRM_B,
    DEACTIVATE,
    BARRIER_CLOSING_LOOP,
    KEY_SWITCH,
)

#: How long the reader waits before asking again after a read that failed,
#: instead of `poll_interval_s`. A unit that refused the credential or is not
#: there is not asked twenty times a second: that is a unit's own lockout
#: waiting to happen, and nothing it could answer is used until it answers.
FAILED_READ_BACKOFF_S = 1.0

#: How many completed crossings are held for the lane to read. Far above any
#: real backlog: the lane reads them on every idle turn. Past it, the oldest is
#: dropped and the drop is logged.
MAX_HELD_CROSSINGS = 64


class GateBoxUnreachable(Exception):
    """Nothing came back from the unit in time. Nothing moved because of this
    request, as far as this lane can tell, and a person is needed."""

    def __init__(self, message: str, cause: str) -> None:
        super().__init__(message)
        self.cause = cause


class GateBoxRefusedUs(Exception):
    """The unit ANSWERED, and the answer was no, or something this driver
    cannot use: a credential it does not accept, a Basic challenge, a port it
    does not have, a body where the document says empty."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class GateBoxNotReached(GateBoxUnreachable, VendNotSent):
    """No connection reached the unit, so a pulse certainly did not happen."""


class GateBoxSaidNo(GateBoxRefusedUs, VendNotSent):
    """The unit answered a 4xx refusal, its own `Error: ...` refusal, or a
    challenge no credential could answer, so a pulse certainly did not
    happen."""


def refused_before_acting(status: int) -> bool:
    """Whether an HTTP error status says the unit did NOT do what was asked: a
    4xx, and nothing else. A 5xx can come after the unit acted, so a pulse
    answered with one may have opened the barrier."""
    return 400 <= status < 500


#: How the box's own refusal of an action begins (`Error: ...`). An answer
#: that begins this way is a request it refused before acting on it, so the
#: relay did not move; any other words are an answer nobody can read as that.
REFUSAL_PREFIX = b"Error"

#: How much of an unexpected answer is shown, so a person can compare it with
#: the unit's own page. The first line only, printable characters only.
WORDS_SHOWN = 80


def _words(body: bytes) -> str:
    """` (it said: "...")` for the first line of `body`, or nothing."""
    lines = body.decode("utf-8", errors="replace").strip().splitlines()
    text = "".join(ch if ch.isprintable() else "?" for ch in (lines[0] if lines else ""))
    return f' (it said: "{text[:WORDS_SHOWN]}")' if text else ""


def _not_sent(exc: BaseException) -> bool:
    """Whether a request that failed this way certainly never reached the unit's
    CGI. urllib wraps a failed connect or send in `URLError`; a failure after
    the request went out (a late or cut-off answer) is a bare error, and then
    nothing here can say whether the unit acted on it."""
    return isinstance(exc, urllib.error.URLError) and not isinstance(
        exc, urllib.error.HTTPError
    )


def pulse_action(port: int, milliseconds: int) -> str:
    """The `action` value for ONE pulse, in Axis's grammar: active, wait N
    milliseconds, inactive. The only action this driver can build."""
    return f"{port}:/{milliseconds}\\"


class AxisGateBox:
    """One Axis network I/O relay module: its relay and the lane's inputs.

    Reads every declared input on a background thread, every
    `poll_interval_s`, and keeps the last reading. The seams below read that
    reading; the vend seam pulses the relay directly.
    """

    def __init__(
        self,
        *,
        url: str,
        username: str,
        password: str,
        inputs: Mapping[str, int],
        relay_port: int,
        pulse_ms: int,
        closing_loops: int,
        poll_interval_s: float,
        read_timeout_s: float,
        answer_margin_s: float,
        lane_id: str = "",
        clock=time.monotonic,
    ) -> None:
        self.url = url.rstrip("/")
        self.inputs = dict(inputs)
        self.relay_port = relay_port
        self.pulse_ms = pulse_ms
        self.closing_loops = closing_loops
        self.poll_interval_s = poll_interval_s
        self.read_timeout_s = read_timeout_s
        #: DERIVED, as the intercom's relay derives it: a unit that holds the
        #: connection for the length of the contact is answering, not silent.
        self.pulse_timeout_s = pulse_ms / 1000 + answer_margin_s
        self.lane_id = lane_id
        self._clock = clock
        manager = urllib.request.HTTPPasswordMgrWithDefaultRealm()
        manager.add_password(None, self.url, username, password)
        # TWO CHANNELS, reads and pulses, each with its own Digest state and
        # one request at a time: the reader thread and the lane thread never
        # share a nonce count, so a pulse is never refused as a replay of a read.
        self._reads = _Channel(manager)
        self._pulses = _Channel(manager)
        self._ports = sorted(set(self.inputs.values()))
        self._per_port = False
        self._cond = threading.Condition()
        #: Last KNOWN state of each port, kept through a failed read so a car
        #: that stayed on a loop across a blip is not a second arrival.
        self._known: dict[int, bool] = {}
        self._last_ok_at: float | None = None
        self._read_fault: str | None = None
        #: A pulse the unit REFUSED latches until a pulse succeeds: a unit that
        #: answers reads proves nothing about the relay a refusal named.
        self._pulse_refused: str | None = None
        #: One pulse request at a time, and a request still running past its
        #: deadline: while it runs, no second pulse is sent.
        self._pulse_gate = threading.Lock()
        self._pulse_busy: threading.Thread | None = None
        #: Clear-to-occupied changes seen per port, and how many of them the
        #: arming seam has already reported.
        self._rises: dict[int, int] = collections.Counter()
        self._taken: dict[int, int] = collections.Counter()
        self._crossings: collections.deque = collections.deque()
        self._pair: dict | None = None
        self._closing_rises_held = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # --- the wire -------------------------------------------------------

    def _get(self, channel: _Channel, query: str, timeout: float) -> bytes:
        """One GET of port.cgi, mapped to the two named failures. The URL
        carries no credential; the exception text never does either."""
        with channel.lock:
            return self._get_locked(channel, query, timeout)

    def _get_locked(self, channel: _Channel, query: str, timeout: float) -> bytes:
        request = urllib.request.Request(f"{self.url}{PORT_CGI}?{query}", method="GET")
        channel.answered.seen = False
        try:
            with channel.opener.open(request, timeout=timeout) as response:
                body = response.read(MAX_RESPONSE_BYTES + 1)
                status = response.status
        except urllib.error.HTTPError as exc:
            if refused_before_acting(exc.code):
                # A 4xx REFUSAL: whatever was asked, the unit did not do it.
                raise GateBoxSaidNo(_http_reason(exc), exc.code) from None
            # ANY OTHER STATUS -- a 5xx above all -- can come after the unit
            # acted: a server error is no word that the relay did not move.
            raise GateBoxRefusedUs(_http_reason(exc), exc.code) from None
        except Exception as exc:  # noqa: BLE001 -- nothing leaves unnamed
            if timed_out(exc):
                unreachable = GateBoxNotReached if _not_sent(exc) else GateBoxUnreachable
                raise unreachable(
                    f"the gate box did not answer within {timeout:g}s", "timeout"
                ) from None
            if channel.answered.seen:
                # A challenge urllib could not answer (`ValueError`, or a
                # `URLError` from its auth handler) sent no credential, so the
                # unit did nothing; an answer cut off half way may have done.
                refused = (
                    GateBoxSaidNo
                    if _not_sent(exc) or isinstance(exc, ValueError)
                    else GateBoxRefusedUs
                )
                if isinstance(exc, ValueError):
                    raise GateBoxSaidNo(f"the gate box {unanswerable_challenge(exc)}") from None
                raise refused(
                    f"the gate box answered something this driver cannot use "
                    f"({type(exc).__name__})"
                ) from None
            unreachable = GateBoxNotReached if _not_sent(exc) else GateBoxUnreachable
            raise unreachable(
                f"the gate box could not be reached ({type(exc).__name__})", "network"
            ) from None
        if status != 200:
            raise GateBoxRefusedUs(f"the gate box answered HTTP {status}{_words(body)}", status)
        if len(body) > MAX_RESPONSE_BYTES:
            raise GateBoxRefusedUs("the gate box answered more than the document's answer")
        return body

    def _read_states(self, ports: list[int]) -> dict[int, bool]:
        query = "checkactive=" + urllib.parse.quote(",".join(str(p) for p in ports), safe="")
        body = self._get(self._reads, query, self.read_timeout_s)
        text = body.decode("ascii", errors="replace")
        found: dict[int, bool] = {}
        for number, state in _PORT_STATE.findall(text):
            port = int(number)
            if port in found:
                raise _Unparseable(f"the gate box named port {port} twice")
            found[port] = state == "active"
        if set(found) != set(ports):
            raise _Unparseable(
                f"the gate box answered for ports {sorted(found)} when asked for "
                f"{ports}{_words(body)}"
            )
        return found

    def read_inputs(self) -> dict[int, bool]:
        """Every declared input, now: port -> active. Raises a named failure."""
        if not self._per_port:
            try:
                return self._read_states(self._ports)
            except _Unparseable:
                if len(self._ports) == 1:
                    raise
            # One request for several ports is not shown by the document; the
            # one-port form is. Asked port by port from here on, and said once.
            states: dict[int, bool] = {}
            for port in self._ports:
                states.update(self._read_states([port]))
            self._per_port = True
            log.warning(
                "lane %s: the gate box does not answer several ports in one read; reading "
                "port by port (%d requests per read)",
                self.lane_id,
                len(self._ports),
            )
            return states
        states = {}
        for port in self._ports:
            states.update(self._read_states([port]))
        return states

    def _pulse_request(self, query: str) -> bytes:
        """The pulse's request, held to `pulse_timeout_s` from start to end.

        A socket timeout bounds one network step. A box that answers each step
        just inside it, or sends its answer a byte at a time, would hold the
        lane -- and the person waiting on an open -- for as long as it liked.
        So the request runs on a worker the lane waits for `pulse_timeout_s` at
        most. A worker still running then may yet pulse, so that failure is
        UNCONFIRMED; and while it runs, no second pulse is sent.
        """
        with self._pulse_gate:
            busy = self._pulse_busy
            if busy is not None and busy.is_alive():
                raise GateBoxNotReached(
                    "an earlier pulse is still waiting for the gate box's answer, so this one "
                    "was not sent",
                    "timeout",
                )
            self._pulse_busy = None
            outcome: list = []

            def work() -> None:
                try:
                    outcome.append((True, self._get(self._pulses, query, self.pulse_timeout_s)))
                except BaseException as exc:  # noqa: BLE001 -- handed to the waiting lane
                    outcome.append((False, exc))

            worker = threading.Thread(target=work, name=f"pulse-{self.lane_id}", daemon=True)
            worker.start()
            worker.join(self.pulse_timeout_s)
            if worker.is_alive():
                self._pulse_busy = worker
                raise GateBoxUnreachable(
                    f"the gate box did not answer the pulse within {self.pulse_timeout_s:g}s",
                    "timeout",
                )
            done, value = outcome[0]
            if not done:
                raise value
            return value

    def pulse(self) -> None:
        """ONE pulse of `pulse_ms` on the relay, or a named failure. The lane
        records `vended` only after this returns."""
        action = pulse_action(self.relay_port, self.pulse_ms)
        query = "action=" + urllib.parse.quote(action, safe="")
        try:
            body = self._pulse_request(query)
            if body.strip():
                if body.lstrip().startswith(REFUSAL_PREFIX):
                    # The box's own refusal, said before it acted: a relay
                    # port it does not drive, an action it would not take.
                    raise GateBoxSaidNo(f"the gate box refused the pulse{_words(body)}")
                raise GateBoxRefusedUs(
                    "the gate box answered a body where Axis documents an empty one for a "
                    f"pulse{_words(body)}"
                )
        except (GateBoxRefusedUs, GateBoxUnreachable) as exc:
            with self._cond:
                if isinstance(exc, GateBoxRefusedUs):
                    self._pulse_refused = str(exc)
                else:
                    self._read_fault = exc.cause
            if isinstance(exc, VendNotSent):
                what = (
                    "the gate box refused the pulse"
                    if isinstance(exc, GateBoxRefusedUs)
                    else "the pulse did not reach the gate box"
                )
                log.error(
                    "lane %s: VEND RELAY FAULT -- %s: %s. The barrier was not asked to open; "
                    "a person is needed",
                    self.lane_id,
                    what,
                    exc,
                )
            else:
                # SENT, AND NOT CONFIRMED: a late answer, a server error, or one
                # that is not the document's. The unit may have pulsed, so
                # nobody is told it did not.
                log.error(
                    "lane %s: VEND RELAY FAULT -- the gate box did not confirm the pulse: %s. "
                    "The barrier MAY HAVE OPENED: check it",
                    self.lane_id,
                    exc,
                )
            raise
        with self._cond:
            self._pulse_refused = None

    # --- the reading ------------------------------------------------------

    def poll_once(self) -> bool:
        """One read of every input, applied. True when the unit answered."""
        try:
            states = self.read_inputs()
        except (GateBoxUnreachable, GateBoxRefusedUs) as exc:
            cause = exc.cause if isinstance(exc, GateBoxUnreachable) else "refused"
            with self._cond:
                first = self._read_fault is None
                self._read_fault = cause
            if first:
                log.error(
                    "lane %s: GATE BOX NOT ANSWERING -- %s. Its inputs read clear until it "
                    "answers: nothing arms and nothing opens; a person is needed",
                    self.lane_id,
                    exc,
                )
            return False
        self.apply(states, self._clock())
        return True

    def apply(self, states: Mapping[int, bool], at: float) -> None:
        """Take one complete reading taken at `at`: edges, crossings, watch
        lines. The poller's path after a read the unit answered."""
        watch: list[tuple[str, bool, bool | None]] = []
        with self._cond:
            recovered = self._read_fault is not None
            self._read_fault = None
            self._last_ok_at = at
            for port, active in states.items():
                before = self._known.get(port)
                if before is False and active:
                    self._rises[port] += 1
                self._known[port] = active
                for name in (KEY_SWITCH, BARRIER_CLOSING_LOOP):
                    if self.inputs.get(name) == port and before is not active:
                        watch.append((name, active, before))
            self._track_crossing(at)
            self._cond.notify_all()
        if recovered:
            log.warning("lane %s: the gate box is answering again", self.lane_id)
        for name, active, before in watch:
            if name == KEY_SWITCH:
                log.warning(
                    "lane %s: key switch -- %s",
                    self.lane_id,
                    "Open Parking runs this gate"
                    if active
                    else "the current system runs this gate",
                )
            elif before is not None and self.closing_loops != 1:
                log.info(
                    "lane %s: the barrier's closing loop reads %s",
                    self.lane_id,
                    "occupied" if active else "clear",
                )

    def _track_crossing(self, at: float) -> None:
        """The loops after the gate, from the reading just applied. Under the lock."""
        if self.closing_loops == 1:
            rises = self._rises[self.inputs[BARRIER_CLOSING_LOOP]]
            if rises > self._closing_rises_held:
                self._closing_rises_held = rises
                self._hold((ClosingSequence.OCCUPIED, at, at))
            return
        if self.closing_loops != 2:
            return
        a = self._known.get(self.inputs[CONFIRM_A], False)
        b = self._known.get(self.inputs[CONFIRM_B], False)
        pair = self._pair
        if pair is None:
            if a or b:
                # BOTH AT ONCE in the first reading that saw either: which came
                # first is not known, so no direction will be claimed.
                first = None if (a and b) else ("a" if a else "b")
                self._pair = {"first": first, "at": at, "a": a, "b": b, "seen_a": a,
                              "seen_b": b, "last_off": None}
            return
        if pair["a"] and not a and pair["b"] and not b:
            pair["last_off"] = None  # both left in one reading: order not known
        elif pair["a"] and not a:
            pair["last_off"] = "a"
        elif pair["b"] and not b:
            pair["last_off"] = "b"
        pair["a"], pair["b"] = a, b
        pair["seen_a"] |= a
        pair["seen_b"] |= b
        if a or b:
            return
        self._pair = None
        if not (pair["seen_a"] and pair["seen_b"]):
            return  # one loop only: something touched the pair and went back
        if pair["first"] == "a" and pair["last_off"] == "b":
            self._hold((ClosingSequence.FORWARD, pair["at"], at))
        elif pair["first"] is not None and pair["last_off"] == "a":
            self._hold((ClosingSequence.REVERSE, pair["at"], at))
        # Anything else -- in and back out on the far side, or an order the
        # readings could not see -- is no crossing: never a guess.

    def _hold(self, crossing) -> None:
        if len(self._crossings) >= MAX_HELD_CROSSINGS:
            self._crossings.popleft()
            log.warning("lane %s: a crossing nobody read was dropped", self.lane_id)
        self._crossings.append(crossing)

    # --- views the seams read ---------------------------------------------

    def _fresh(self) -> bool:
        """Whether the last reading is a reading of NOW. A poller that has not
        answered for longer than a read may take plus two intervals is not."""
        if self._read_fault is not None or self._last_ok_at is None:
            return False
        limit = self.read_timeout_s * (len(self._ports) if self._per_port else 1)
        return self._clock() - self._last_ok_at <= limit + 2 * self.poll_interval_s

    def occupied(self, port: int) -> bool:
        """The port reads active NOW. Unknown -- a failed or stale read -- is
        CLEAR, which arms nothing and opens nothing."""
        with self._cond:
            return self._fresh() and self._known.get(port, False)

    def fault(self) -> str | None:
        """Why the box is not working, or None when nothing has been seen wrong."""
        with self._cond:
            if self._pulse_refused is not None:
                return "pulse_refused"
            if self._read_fault is not None:
                return self._read_fault
            if self._last_ok_at is not None and not self._fresh():
                return "no_recent_read"
            return None

    def watch_state(self, name: str) -> bool | None:
        """A watch-only input's last known state, None when not declared or unread."""
        port = self.inputs.get(name)
        with self._cond:
            return None if port is None else self._known.get(port)

    def wait_for_rise(self, port: int, timeout: float | None) -> bool:
        """Block until the port goes from clear to occupied, a change not
        reported before, and is still occupied. False at the timeout."""
        deadline = None if timeout is None else self._clock() + timeout
        with self._cond:
            while True:
                if self._rises[port] > self._taken[port]:
                    self._taken[port] = self._rises[port]
                    if self._fresh() and self._known.get(port, False):
                        return True
                remaining = None if deadline is None else deadline - self._clock()
                if remaining is not None and remaining <= 0:
                    return False
                self._cond.wait(remaining)

    def take_crossing(self, window: float | None) -> ClosingSequence:
        """The oldest crossing nobody has read, waiting up to `window` for one
        (None: do not wait). A crossing that took longer than the window is
        consumed and answered NONE: it is not a confirmation."""
        deadline = None if window is None else self._clock() + window
        with self._cond:
            while True:
                if self._crossings:
                    sequence, started, completed = self._crossings.popleft()
                    if window is not None and completed - started > window:
                        return ClosingSequence.NONE
                    return sequence
                if deadline is None:
                    return ClosingSequence.NONE
                remaining = deadline - self._clock()
                if remaining <= 0:
                    return ClosingSequence.NONE
                self._cond.wait(remaining)

    # --- the poller -------------------------------------------------------

    def start(self) -> None:
        """Begin reading on a daemon thread. Called once `serve` is running."""
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="gate-box-reader", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(
                timeout=self.read_timeout_s * max(1, len(self._ports)) + self.poll_interval_s + 1
            )
            self._thread = None

    def _run(self) -> None:
        while not self._stop.is_set():
            answered = False
            try:
                answered = self.poll_once()
            except Exception:  # noqa: BLE001 -- the reader may not die quietly
                log.exception("lane %s: the gate box reader raised; it reads again", self.lane_id)
                with self._cond:
                    self._read_fault = "reader_error"
            self._stop.wait(
                self.poll_interval_s
                if answered
                else max(self.poll_interval_s, FAILED_READ_BACKOFF_S)
            )


class _Channel:
    """One opener with its own Digest handler and its own record of whether
    the unit answered, used by one request at a time."""

    def __init__(self, manager) -> None:
        self.answered = Answered()
        self.opener = build_opener(DigestOnce(manager), self.answered)
        self.lock = threading.Lock()


class _Unparseable(GateBoxRefusedUs):
    """The unit answered 200 with a body that is not the documented reading."""


def _error_body(exc: urllib.error.HTTPError) -> bytes:
    """What came with an HTTP refusal, as much as an answer may be, or nothing."""
    try:
        return exc.read(MAX_RESPONSE_BYTES) or b""
    except Exception:  # noqa: BLE001 -- the words are a courtesy, never a failure
        return b""


def _http_reason(exc: urllib.error.HTTPError) -> str:
    """What to say about an HTTP answer this driver will not act on. A 401 that
    reached here survived the credential, so the challenge is what helps."""
    challenge = None
    try:
        challenge = exc.headers.get("WWW-Authenticate")
    except AttributeError:
        pass
    if exc.code != 401 or not challenge:
        return f"the gate box answered HTTP {exc.code}{_words(_error_body(exc))}"
    scheme = challenge.split(None, 1)[0] if challenge.split() else ""
    if scheme.lower() != "digest":
        return (
            f"the gate box challenged {scheme!r} and this driver answers Digest only: a "
            "credential that opens a barrier is not sent under a scheme that carries it in the "
            "clear. Set the unit to Digest"
        )
    return "the gate box answered HTTP 401 to the credential: it does not accept it"


# --- the seams ----------------------------------------------------------------


class GateBoxLoop(LoopInput):
    """One loop input on the gate box, as the lane's `LoopInput`.

    `wait_for_vehicle` reports ONE arrival per vehicle: a clear-to-occupied
    change it has not reported before, with the loop still occupied when it is
    reported. A car that sat on the loop across a failed read is not a second
    arrival; a car that arrived and left before the lane looked is not one.
    """

    def __init__(self, box: AxisGateBox, port: int, name: str) -> None:
        self.box = box
        self.port = port
        self.name = name

    def wait_for_vehicle(self, timeout: float | None = None) -> bool:
        return self.box.wait_for_rise(self.port, timeout)

    def is_occupied(self) -> bool:
        return self.box.occupied(self.port)


class GateBoxClosingLoops(ClosingLoops):
    """The loops after the barrier, read and never driven.

    TWO LOOPS (`confirm_a`, `confirm_b`): a crossing is complete when both
    have read occupied and both read clear again. FORWARD when A was occupied
    first and B cleared last; REVERSE when A cleared last (the car left the
    pair toward the barrier); anything else, and any order the readings could
    not see, is no crossing.

    ONE LOOP (`barrier_closing_loop`, the barrier's own loop through its
    detector's second output): each clear-to-occupied change is OCCUPIED.

    The duration a window is measured against runs from the first reading
    that saw the pair occupied to the reading that saw it clear.
    """

    def __init__(self, box: AxisGateBox) -> None:
        self.box = box

    def wait_for_sequence(self, window_seconds: float) -> ClosingSequence:
        return self.box.take_crossing(window_seconds)

    def poll_sequence(self) -> ClosingSequence:
        return self.box.take_crossing(None)


class GateBoxVend:
    """The vend relay on the gate box, as the lane's `VendOutput`.

    One pulse of `[gate] vend_pulse_ms` per vend, never a hold, and no close.
    A pulse the unit did not take raises, so the lane never records a vend
    that did not happen.
    """

    def __init__(self, box: AxisGateBox) -> None:
        self.box = box

    def vend(self, reason: str) -> None:
        self.box.pulse()

    def fault(self) -> str | None:
        """The box's own account, for `vend_relay_fault` on the health route."""
        return self.box.fault()


__all__ = [
    "ARMING_A",
    "ARMING_B",
    "AXIS_VAPIX",
    "BARRIER_CLOSING_LOOP",
    "CONFIRM_A",
    "CONFIRM_B",
    "DEACTIVATE",
    "GATE_BOX_KINDS",
    "INPUT_NAMES",
    "KEY_SWITCH",
    "MAX_IO_PORT",
    "PORT_CGI",
    "PULSE_MS_BOUNDS",
    "AxisGateBox",
    "GateBoxClosingLoops",
    "GateBoxLoop",
    "GateBoxNotReached",
    "GateBoxRefusedUs",
    "GateBoxSaidNo",
    "GateBoxUnreachable",
    "GateBoxVend",
    "pulse_action",
]
