"""The gate box driver, against a stand-in that answers as Axis documents.

Nothing here touches a network or a device: the unit is `FakeIoUnit` on
127.0.0.1, which checks the Digest response it is sent and refuses anything
the VAPIX `port.cgi` document does not describe. What is asserted:

  * a vend is ONE pulse that ends with the relay inactive, never a hold, and
    nothing here can close a barrier;
  * the password is checked by the unit and is in no URL, log line or error;
  * a box that cannot be reached, times out or answers nonsense reads every
    input CLEAR -- nothing arms, nothing opens -- and says so by name, on the
    log and on the health route;
  * an input mapping that does not match the declared loops is refused before
    anything starts;
  * a pulse that did not reach the unit is never recorded as a vend.
"""

from __future__ import annotations

import logging
import os
import time
import tomllib
from pathlib import Path

import pytest

from axis_standins import (
    BASIC_CHALLENGE,
    DIGEST_CHALLENGE,
    PASSWORD,
    USER,
    FakeIoUnit,
    free_port,
)
from lane_controller import (
    CameraConfig,
    DecisionCache,
    GateConfig,
    LaneConfig,
    LaneController,
    Outcome,
    Rule,
    VehicleIdentity,
    cli,
)
from lane_controller.axis_io import (
    WORDS_SHOWN,
    AxisGateBox,
    GateBoxClosingLoops,
    GateBoxLoop,
    GateBoxNotReached,
    GateBoxRefusedUs,
    GateBoxSaidNo,
    GateBoxUnreachable,
    GateBoxVend,
    pulse_action,
)
from lane_controller.config import GateBoxConfig, LoopConfig
from lane_controller.contract import HealthState, MalfunctionCode, VendAuthority, VendRefusal
from lane_controller.device_http import DeviceConfigRefused, read_credentials_file
from lane_controller.interfaces import ClosingSequence, VendNotSent
from lane_controller.service import LaneService
from lane_controller.simulated import CannedCameraFeed, StubVehicleIdentifier
from serving import serving

EXAMPLE = Path(__file__).parent.parent / "config" / "lane.example.toml"


def a_box(url: str, *, password: str = PASSWORD, inputs=None, relay_port: int = 8,
          pulse_ms: int = 50, closing_loops: int = 0, read_timeout_s: float = 1.0,
          answer_margin_s: float = 1.0, clock=time.monotonic) -> AxisGateBox:
    return AxisGateBox(
        url=url,
        username=USER,
        password=password,
        inputs=inputs if inputs is not None else {"arming_a": 1},
        relay_port=relay_port,
        pulse_ms=pulse_ms,
        closing_loops=closing_loops,
        poll_interval_s=0.02,
        read_timeout_s=read_timeout_s,
        answer_margin_s=answer_margin_s,
        lane_id="lane-test",
        clock=clock,
    )


def dead_url() -> str:
    return f"http://127.0.0.1:{free_port()}"


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


# --- the pulse ------------------------------------------------------------------


def test_a_vend_is_one_documented_pulse_that_leaves_the_relay_inactive():
    unit = FakeIoUnit(relay_port=8)
    with serving(unit.server()) as url:
        box = a_box(url, pulse_ms=300)
        GateBoxVend(box).vend("allow")
    assert unit.actions == ["8:/300\\"], "one action, in the document's grammar"
    assert [active for _at, active in unit.relay_changes] == [True, False]
    assert unit.relay_active is False, "a vend that leaves the relay on is a HOLD"
    (on, _), (off, _) = unit.relay_changes
    assert off - on >= 0.29, "the contact is held for vend_pulse_ms, then released"
    # On the wire the action is percent-encoded, as the document says.
    pulse_paths = [p for p in unit.paths() if "action=" in p]
    assert pulse_paths and all("action=8%3A%2F300%5C" in p for p in pulse_paths)


@pytest.mark.parametrize(("port", "ms"), [(1, 1), (8, 500), (128, 10_000)])
def test_the_only_action_the_driver_can_build_ends_inactive(port, ms):
    action = pulse_action(port, ms)
    assert action == f"{port}:/{ms}\\"
    assert action.endswith("\\"), "every action ends with the relay inactive"


def test_nothing_on_the_gate_box_can_close_or_hold_a_barrier():
    box = a_box(dead_url())
    vend = GateBoxVend(box)
    for name in ("close", "close_gate", "lower", "hold"):
        assert not hasattr(vend, name)
    public = [n for n in dir(AxisGateBox) if not n.startswith("_")]
    assert not [n for n in public if any(w in n for w in ("close", "lower", "hold"))]


def test_a_pulse_the_unit_answers_with_a_body_is_a_refusal_and_latches():
    unit = FakeIoUnit(relay_port=8)
    unit.pulse_body = b"Error: something\r\n"
    with serving(unit.server()) as url:
        box = a_box(url)
        with pytest.raises(GateBoxRefusedUs):
            box.pulse()
        assert box.fault() == "pulse_refused"
        assert box.poll_once() is True
        assert box.fault() == "pulse_refused", "a read proves nothing about the relay"
        unit.pulse_body = b""
        box.pulse()
        assert box.fault() is None


def test_the_pulse_wait_covers_the_pulse_itself():
    """The unit answers a pulse when the pulse has ENDED, so the wait for that
    answer is `vend_pulse_ms` plus the margin. A wait of the margin alone
    times out on every pulse longer than it."""
    unit = FakeIoUnit(relay_port=8)
    with serving(unit.server()) as url:
        box = a_box(url, pulse_ms=600, answer_margin_s=0.2)
        GateBoxVend(box).vend("allow")
    assert unit.actions == ["8:/600\\"]
    assert [active for _at, active in unit.relay_changes] == [True, False]
    assert box.fault() is None


def test_an_unexpected_answer_shows_the_boxs_own_first_line():
    unit = FakeIoUnit(relay_port=8)
    unit.pulse_body = b"Error: " + b"w" * 200 + b"\r\nsecond line\r\n"
    with serving(unit.server()) as url:
        with pytest.raises(GateBoxRefusedUs) as refused:
            a_box(url).pulse()
    said = str(refused.value).split('it said: "', 1)[1].rstrip('")')
    assert said == ("Error: " + "w" * 200)[:WORDS_SHOWN]
    assert "second line" not in str(refused.value)


# --- a failed pulse: certainly not sent, or not confirmed --------------------------


def test_a_pulse_that_never_reached_the_box_is_known_not_sent():
    with pytest.raises(GateBoxNotReached) as failed:
        GateBoxVend(a_box(dead_url())).vend("allow")
    assert isinstance(failed.value, VendNotSent)


@pytest.mark.parametrize("status", [401, 403, 404])
def test_a_pulse_the_box_refused_over_http_is_known_not_sent(status, caplog):
    caplog.set_level(logging.ERROR)
    unit = FakeIoUnit(relay_port=8)
    unit.pulse_status = status
    with serving(unit.server()) as url:
        box = a_box(url)
        with pytest.raises(GateBoxSaidNo) as refused:
            GateBoxVend(box).vend("allow")
    assert isinstance(refused.value, VendNotSent)
    assert refused.value.status == status
    assert box.fault() == "pulse_refused"
    assert "The barrier was not asked to open" in caplog.text
    assert unit.relay_changes == []


@pytest.mark.parametrize("status", [500, 502, 503])
def test_a_pulse_the_box_answered_with_a_server_error_may_have_opened(status, caplog):
    """A 5xx can come after the box acted: this one pulsed the relay and then
    failed. Not known not sent -- the barrier may have opened, and the lane
    says so."""
    caplog.set_level(logging.ERROR)
    unit = FakeIoUnit(relay_port=8)
    unit.pulse_status = status
    unit.pulse_acts_first = True
    with serving(unit.server()) as url:
        box = a_box(url)
        with pytest.raises(GateBoxRefusedUs) as failed:
            GateBoxVend(box).vend("allow")
    assert not isinstance(failed.value, VendNotSent)
    assert failed.value.status == status
    assert unit.relay_changes, "the stand-in pulsed before it failed"
    assert "MAY HAVE OPENED" in caplog.text
    assert "The barrier was not asked to open" not in caplog.text


def test_a_wrong_password_on_a_pulse_is_known_not_sent():
    unit = FakeIoUnit()
    with serving(unit.server()) as url:
        with pytest.raises(GateBoxSaidNo):
            a_box(url, password="not-the-password").pulse()
    assert unit.actions == []


def test_a_pulse_answered_with_a_body_may_have_happened(caplog):
    """A 200 with words in it: the unit took the request, and what it did with
    it is not what the document says. Nobody is told the barrier stayed shut."""
    caplog.set_level(logging.ERROR)
    unit = FakeIoUnit(relay_port=8)
    unit.pulse_body = b"OK\r\n"
    with serving(unit.server()) as url:
        with pytest.raises(GateBoxRefusedUs) as refused:
            GateBoxVend(a_box(url)).vend("allow")
    assert not isinstance(refused.value, VendNotSent)
    assert "MAY HAVE OPENED" in caplog.text
    assert "was not asked to open" not in caplog.text


def test_a_pulse_answered_too_late_may_have_happened(caplog):
    caplog.set_level(logging.ERROR)
    unit = FakeIoUnit(relay_port=8)
    unit.answer_after = 0.6
    with serving(unit.server()) as url:
        box = a_box(url, answer_margin_s=0.2)
        with pytest.raises(GateBoxUnreachable) as late:
            GateBoxVend(box).vend("allow")
    assert late.value.cause == "timeout"
    assert not isinstance(late.value, VendNotSent)
    assert "MAY HAVE OPENED" in caplog.text


def test_a_box_that_trickles_its_answer_is_held_to_the_pulse_deadline():
    """A socket timeout bounds one network step, and a box that sends its
    answer a byte at a time never trips one. The pulse is held to its own
    deadline from start to end: the lane is answered UNCONFIRMED (the box did
    pulse), and while that request still runs no second pulse is sent."""
    unit = FakeIoUnit(relay_port=8)
    unit.pulse_header_trickle = 0.02
    with serving(unit.server()) as url:
        box = a_box(url, answer_margin_s=0.2)
        try:
            started = time.monotonic()
            with pytest.raises(GateBoxUnreachable) as late:
                box.pulse()
            took = time.monotonic() - started
            assert not isinstance(late.value, VendNotSent), "the box did pulse"
            with pytest.raises(GateBoxNotReached) as busy:
                box.pulse()
            assert isinstance(busy.value, VendNotSent)
            assert "still waiting" in str(busy.value)
        finally:
            unit.stop_trickle.set()
    assert took < box.pulse_timeout_s + 0.5, took
    assert unit.actions == ["8:/50\\"], "one pulse, never two"


@pytest.mark.parametrize(
    "offered, named",
    [
        ('Digest realm="AXIS_ACCC8E000000", qop="auth", nonce="0a1b2c3d4e5f6789", '
         'algorithm=SHA-512-256', "Digest type this driver cannot answer (SHA-512-256)"),
        ('Negotiate realm="AXIS_ACCC8E000000"', "sign-in by 'Negotiate'"),
    ],
    ids=["sha-512-256", "negotiate"],
)
def test_a_challenge_the_driver_cannot_answer_is_named_and_not_sent(offered, named):
    """A box offering only a Digest type this driver cannot answer is
    refused by name, as the checklist's table shows, and the pulse is known
    not sent."""
    unit = FakeIoUnit(challenge=offered)
    with serving(unit.server()) as url:
        with pytest.raises(GateBoxSaidNo) as refused:
            a_box(url).pulse()
    assert named in str(refused.value)
    assert "ValueError" not in str(refused.value)
    assert unit.actions == []


def test_the_checklist_names_a_digest_type_the_lane_cannot_answer():
    rows = [line for line in the_checklist().splitlines() if line.startswith('| "')]
    assert any("Digest type this driver cannot answer" in row for row in rows)


def test_a_relay_port_the_unit_does_not_drive_is_a_refusal_not_a_vend():
    """The box's own `Error: ...` answer is a request it refused before acting:
    the relay did not move, and the pulse is known not sent."""
    unit = FakeIoUnit(relay_port=8)
    with serving(unit.server()) as url:
        with pytest.raises(GateBoxSaidNo) as refused:
            a_box(url, relay_port=7).pulse()
    assert isinstance(refused.value, VendNotSent)
    assert 'it said: "Error: action refused"' in str(refused.value)
    assert unit.relay_changes == []


# --- the credential -----------------------------------------------------------


def test_the_unit_checks_the_password_and_it_is_never_outside_the_header():
    unit = FakeIoUnit()
    unit.set(1, True)
    with serving(unit.server()) as url:
        box = a_box(url)
        assert box.poll_once() is True
        box.pulse()
    assert unit.checked and all(scheme == "Digest" and ok for scheme, ok in unit.checked)
    assert PASSWORD not in unit.wire_text()
    assert not any(USER in path or PASSWORD in path for path in unit.paths())


def test_a_wrong_password_reads_clear_and_pulses_nothing():
    unit = FakeIoUnit()
    unit.set(1, True)
    with serving(unit.server()) as url:
        box = a_box(url, password="not-the-password")
        assert box.poll_once() is False
        assert box.fault() == "refused"
        assert box.occupied(1) is False
        with pytest.raises(GateBoxRefusedUs):
            box.pulse()
    assert unit.actions == [] and unit.relay_changes == []


def test_a_refused_credential_is_tried_once_per_read_and_the_box_recovers():
    """One failed login per read, not six; and once the unit takes the
    credential again, the driver authenticates again without a restart."""
    unit = FakeIoUnit()
    with serving(unit.server()) as url:
        box = a_box(url)
        unit.refuse_always = True
        for reads in (1, 2, 3):
            assert box.poll_once() is False
            assert len(unit.requests) == 2 * reads, "a challenge, then ONE answer to it"
        unit.refuse_always = False
        assert box.poll_once() is True
        assert box.fault() is None
        box.pulse()
    assert unit.actions == ["8:/50\\"]


def test_a_stale_nonce_is_answered_once_with_the_new_one():
    unit = FakeIoUnit()
    unit.set(1, True)
    with serving(unit.server()) as url:
        box = a_box(url)
        unit.stale = "once"
        assert box.poll_once() is True
    assert len(unit.requests) == 3, "a challenge, the stale answer, then the new nonce"
    assert unit.checked == [("Digest", True)]


def test_a_unit_that_always_says_stale_is_answered_once_then_refused():
    """Stale on every answer is a refusal after the one retry, not six."""
    unit = FakeIoUnit()
    with serving(unit.server()) as url:
        box = a_box(url)
        unit.stale = "always"
        assert box.poll_once() is False
        assert len(unit.requests) == 3
        with pytest.raises(GateBoxSaidNo):
            box.pulse()
        assert len(unit.requests) == 6
    assert unit.actions == []


@pytest.mark.parametrize(
    "challenge",
    [
        DIGEST_CHALLENGE + ", stale=FALSE",
        'Digest realm="AXIS stale=true", qop="auth", nonce="0a1b2c3d4e5f6789"',
    ],
    ids=["stale-false", "stale-true-inside-the-realm"],
)
def test_a_refusal_that_is_not_stale_is_a_refusal(challenge):
    """RFC 7616 lets a refusal say `stale=FALSE` outright, and "stale=true"
    inside the realm is not the challenge's own `stale`. Either way the unit
    refused the credential, which is then not sent again."""
    unit = FakeIoUnit(challenge=challenge)
    unit.refuse_always = True
    with serving(unit.server()) as url:
        assert a_box(url).poll_once() is False
    assert len(unit.requests) == 2, "a challenge, then ONE answer to it"


@pytest.mark.parametrize(
    "unusable",
    [
        'Negotiate realm="AXIS_ACCC8E000000"',
        DIGEST_CHALLENGE + ', algorithm="NO-SUCH-HASH"',
    ],
    ids=["unknown-scheme", "unknown-algorithm"],
)
@pytest.mark.parametrize("rounds", [6, 7])
def test_a_challenge_the_driver_cannot_use_does_not_stop_the_next_digest(unusable, rounds):
    """A challenge this driver cannot use is refused -- and leaves nothing
    behind. SIX rounds is where a handler that resets only after a refusal is
    left at its limit; SEVEN is past the standard count's own refusal, where a
    handler that never resets is. Either way the next good challenge pulses."""
    unit = FakeIoUnit(challenge=unusable)
    unit.set(1, True)
    with serving(unit.server()) as url:
        box = a_box(url)
        for _ in range(rounds):
            assert box.poll_once() is False
        unit.challenge = DIGEST_CHALLENGE
        assert box.poll_once() is True
    assert unit.checked == [("Digest", True)]


def test_a_basic_challenge_is_refused_by_name_and_no_credential_is_sent():
    unit = FakeIoUnit(challenge=BASIC_CHALLENGE)
    with serving(unit.server()) as url:
        box = a_box(url)
        with pytest.raises(GateBoxRefusedUs, match="Digest only"):
            box.pulse()
    assert unit.requests, "the unit was asked"
    assert not any("authorization" in headers for _m, _p, headers in unit.requests)


def test_no_failure_puts_the_password_in_a_log_line_or_an_error(caplog):
    caplog.set_level(logging.DEBUG)
    errors: list[str] = []
    for url, password in ((dead_url(), PASSWORD), (None, "wrong-" + PASSWORD)):
        unit = FakeIoUnit()
        with serving(unit.server()) as live:
            box = a_box(url or live, password=password)
            box.poll_once()
            try:
                box.pulse()
            except (GateBoxUnreachable, GateBoxRefusedUs) as exc:
                errors.append(str(exc))
                errors.append(repr(exc))
            errors.append(repr(box))
    assert len(errors) == 6
    assert PASSWORD not in caplog.text
    assert not [e for e in errors if PASSWORD in e]


# --- a box that does not answer ---------------------------------------------


def test_an_unreachable_box_reads_every_input_clear_and_says_so(caplog):
    caplog.set_level(logging.WARNING)
    box = a_box(dead_url())
    assert box.poll_once() is False
    assert box.fault() == "network"
    assert box.occupied(1) is False
    assert box.wait_for_rise(1, 0) is False
    with pytest.raises(GateBoxUnreachable):
        GateBoxVend(box).vend("allow")
    assert "GATE BOX NOT ANSWERING" in caplog.text
    assert "VEND RELAY FAULT" in caplog.text


def test_a_box_that_stops_answering_reads_clear_with_a_car_still_on_the_loop():
    unit = FakeIoUnit()
    unit.set(1, True)
    server = unit.server()
    with serving(server) as url:
        box = a_box(url)
        assert box.poll_once() is True
        assert box.occupied(1) is True
    # The unit is gone; the car is still there as far as the last read knew.
    assert box.poll_once() is False
    assert box.occupied(1) is False, "a reading that cannot be had is CLEAR"
    assert GateBoxLoop(box, 1, "arming_a").is_occupied() is False


def test_a_box_that_answers_too_slowly_reads_clear():
    unit = FakeIoUnit()
    unit.set(1, True)
    unit.answer_after = 0.6
    with serving(unit.server()) as url:
        box = a_box(url, read_timeout_s=0.2)
        assert box.poll_once() is False
        assert box.fault() == "timeout"
        assert box.occupied(1) is False


def test_a_reading_that_is_too_old_is_not_a_reading_of_now():
    clock = FakeClock()
    box = a_box(dead_url(), clock=clock)
    box.apply({1: True}, clock.now)
    assert box.occupied(1) is True
    clock.now += 30
    assert box.occupied(1) is False
    assert box.fault() == "no_recent_read"


def test_an_answer_that_is_not_the_documented_reading_reads_clear():
    unit = FakeIoUnit()
    unit.set(1, True)
    unit.read_body = b"<html>login</html>"
    with serving(unit.server()) as url:
        box = a_box(url)
        assert box.poll_once() is False
        assert box.fault() == "refused"
        assert box.occupied(1) is False


@pytest.mark.parametrize(
    "body",
    [b"report1=active\r\n", b"port1=active; port1 forced\r\n", b"<b>port1=active</b>\r\n"],
    ids=["inside-a-word", "more-on-the-line", "inside-markup"],
)
def test_a_reading_is_a_whole_line_or_nothing(body):
    """`portN=active` counts only as a line of its own. Found inside other words
    it is not the documented reading, and a car is never read from it."""
    unit = FakeIoUnit()
    unit.set(1, True)
    unit.read_body = body
    with serving(unit.server()) as url:
        box = a_box(url)
        assert box.poll_once() is False
        assert box.fault() == "refused"
        assert box.occupied(1) is False


def test_a_unit_that_answers_one_port_per_read_is_read_port_by_port(caplog):
    caplog.set_level(logging.WARNING)
    unit = FakeIoUnit()
    unit.one_port_per_read = True
    unit.set(2, True)
    with serving(unit.server()) as url:
        box = a_box(url, inputs={"arming_a": 1, "key_switch": 2})
        assert box.read_inputs() == {1: False, 2: True}
        assert box.read_inputs() == {1: False, 2: True}
    assert "port by port" in caplog.text


# --- arrivals -------------------------------------------------------------------


def test_one_arrival_per_vehicle_and_a_blip_is_not_a_second_one():
    unit = FakeIoUnit()
    with serving(unit.server()) as url:
        box = a_box(url)
        loop = GateBoxLoop(box, 1, "arming_a")
        box.poll_once()
        assert loop.wait_for_vehicle(0) is False
        unit.set(1, True)
        box.poll_once()
        assert loop.wait_for_vehicle(0) is True
        assert loop.wait_for_vehicle(0) is False, "one arrival per vehicle"
        unit.refuse_always = True
        assert box.poll_once() is False
        unit.refuse_always = False
        assert box.poll_once() is True
        assert loop.wait_for_vehicle(0) is False, "the same car across a failed read"


def test_a_car_already_gone_when_the_lane_looks_is_not_an_arrival():
    clock = FakeClock()
    box = a_box(dead_url(), clock=clock)
    for active in (False, True, False):
        box.apply({1: active}, clock.now)
    assert box.wait_for_rise(1, 0) is False


def test_a_car_on_the_loop_when_the_lane_starts_is_not_an_arrival():
    clock = FakeClock()
    box = a_box(dead_url(), clock=clock)
    box.apply({1: True}, clock.now)
    assert box.wait_for_rise(1, 0) is False
    assert box.occupied(1) is True


# --- the loops after the barrier ------------------------------------------------

PAIR = {"arming_a": 1, "confirm_a": 3, "confirm_b": 4}


def crossing(readings, *, window=None, step=0.1):
    """The readings applied in order, then the crossing they make: read
    without waiting, or measured against `window` (a crossing is held by then,
    so nothing waits on this test's clock, which does not move by itself)."""
    clock = FakeClock()
    box = a_box(dead_url(), inputs=PAIR, closing_loops=2, clock=clock)
    for a, b in [(False, False), *readings]:
        clock.now += step
        box.apply({1: False, 3: a, 4: b}, clock.now)
    loops = GateBoxClosingLoops(box)
    return loops.poll_sequence() if window is None else loops.wait_for_sequence(window)


@pytest.mark.parametrize(
    ("readings", "expected"),
    [
        ([(1, 0), (1, 1), (0, 1), (0, 0)], ClosingSequence.FORWARD),
        ([(0, 1), (1, 1), (1, 0), (0, 0)], ClosingSequence.REVERSE),
        ([(1, 0), (1, 1), (1, 0), (0, 0)], ClosingSequence.REVERSE),  # in and backed out
        ([(1, 0), (0, 0)], ClosingSequence.NONE),  # one loop only
        ([(1, 1), (0, 1), (0, 0)], ClosingSequence.NONE),  # order not seen on the way in
        ([(1, 0), (1, 1), (0, 0)], ClosingSequence.NONE),  # order not seen on the way out
    ],
)
def test_two_confirmation_loops_give_a_direction_only_when_the_order_was_seen(
    readings, expected
):
    assert crossing([(bool(a), bool(b)) for a, b in readings]) is expected


def test_a_crossing_slower_than_the_window_is_not_a_confirmation():
    readings = [(True, False), (True, True), (False, True), (False, False)]
    assert crossing(readings, step=4.0, window=10.0) is ClosingSequence.NONE
    assert crossing(readings, step=4.0, window=20.0) is ClosingSequence.FORWARD


def test_the_idle_poll_never_waits():
    box = a_box(dead_url(), inputs=PAIR, closing_loops=2)
    started = time.monotonic()
    assert GateBoxClosingLoops(box).poll_sequence() is ClosingSequence.NONE
    assert time.monotonic() - started < 0.5


def test_one_closing_loop_is_the_barriers_own_loop_and_each_occupancy_counts():
    clock = FakeClock()
    box = a_box(dead_url(), inputs={"arming_a": 1, "barrier_closing_loop": 6},
                closing_loops=1, clock=clock)
    for active in (False, True, False, True):
        clock.now += 0.1
        box.apply({1: False, 6: active}, clock.now)
    loops = GateBoxClosingLoops(box)
    assert loops.poll_sequence() is ClosingSequence.OCCUPIED
    assert loops.poll_sequence() is ClosingSequence.OCCUPIED
    assert loops.poll_sequence() is ClosingSequence.NONE


# --- the configuration ------------------------------------------------------------


def credentials(tmp_path: Path, text: str = f"{USER}:{PASSWORD}\n", mode: int = 0o600) -> str:
    path = tmp_path / "gate-box.auth"
    path.write_text(text)
    os.chmod(path, mode)
    return str(path)


def example_with_gate_box(tmp_path: Path, url: str = "http://192.0.2.20") -> dict:
    """The example config with its gate box written in, matching its own loops."""
    raw = tomllib.loads(EXAMPLE.read_text())
    raw["gate_box"] = {
        "url": url,
        "credentials_file": credentials(tmp_path),
        "relay_port": 8,
        "inputs": {
            "arming_a": 1,
            "arming_b": 2,
            "confirm_a": 3,
            "confirm_b": 4,
            "deactivate": 5,
            "barrier_closing_loop": 6,
            "key_switch": 7,
        },
    }
    raw["lane"].pop("cache_path", None)
    return raw


def test_the_example_with_a_full_gate_box_loads(tmp_path):
    config = LaneConfig.from_dict(example_with_gate_box(tmp_path))
    assert config.gate_box.relay_port == 8
    assert config.gate_box.input_map()["key_switch"] == 7


def _drop(name):
    def edit(raw):
        del raw["gate_box"]["inputs"][name]
    return edit


def _set_input(name, port):
    def edit(raw):
        raw["gate_box"]["inputs"][name] = port
    return edit


def _set_loops(**values):
    def edit(raw):
        raw["loops"].update(values)
    return edit


def _set_box(key, value):
    def edit(raw):
        raw["gate_box"][key] = value
    return edit


def _set_pulse(value):
    def edit(raw):
        if value is None:
            raw["gate"].pop("vend_pulse_ms", None)
        else:
            raw["gate"]["vend_pulse_ms"] = value
    return edit


@pytest.mark.parametrize(
    ("edit", "words"),
    [
        (_drop("arming_a"), "arming_a"),
        (_drop("arming_b"), "arming_b"),
        (_drop("confirm_b"), "confirm_b"),
        (_drop("deactivate"), "deactivate"),
        (_set_loops(arming_loops=1, arming_spacing_m=0.0), "arming_b"),
        (_set_loops(deactivate_loops=0, deactivate_spacing_m=0.0, longest_vehicle_tail_m=0.0),
         "deactivate"),
        (_set_input("key_switch", 3), "port 3"),
        (_set_input("key_switch", 8), "relay_port"),
        (_set_input("key_switch", 0), "from 1"),
        (_set_input("key_switch", 129), "from 1"),
        (_set_input("exit_button", 9), "not an input"),
        (_set_box("relay_port", 0), "relay_port"),
        (_set_box("kind", "modbus_tcp"), "modbus_tcp"),
        (_set_box("poll_interval_s", 1.0), "poll_interval_s"),
        (_set_box("pulse_hold", True), "pulse_hold"),
        (_set_pulse(None), "vend_pulse_ms"),
        (_set_pulse(0), "vend_pulse_ms"),
        (_set_pulse(20_000), "vend_pulse_ms"),
        (_set_pulse("500"), "vend_pulse_ms"),
    ],
)
def test_a_gate_box_that_does_not_match_the_lane_is_refused_by_name(tmp_path, edit, words):
    raw = example_with_gate_box(tmp_path)
    edit(raw)
    with pytest.raises(DeviceConfigRefused, match=words):
        LaneConfig.from_dict(raw)


def test_one_closing_loop_needs_the_barriers_own_loop_on_an_input(tmp_path):
    raw = example_with_gate_box(tmp_path)
    raw["loops"].update(closing_loops=1, closing_spacing_m=0.0)
    for name in ("confirm_a", "confirm_b", "barrier_closing_loop"):
        del raw["gate_box"]["inputs"][name]
    with pytest.raises(DeviceConfigRefused, match="barrier_closing_loop"):
        LaneConfig.from_dict(raw)
    raw["gate_box"]["inputs"]["barrier_closing_loop"] = 6
    assert LaneConfig.from_dict(raw).gate_box.input_map()["barrier_closing_loop"] == 6


def test_the_home_test_geometry_one_button_and_lights_loads(tmp_path):
    """The bench: one push button for the arming loop, lights on the relay."""
    raw = example_with_gate_box(tmp_path)
    raw["loops"] = {"arming_loops": 1, "arming_spacing_m": 0.0, "closing_loops": 0,
                    "closing_spacing_m": 0.0, "deactivate_loops": 0,
                    "deactivate_spacing_m": 0.0, "confirmation_window_seconds": 10.0,
                    "longest_vehicle_tail_m": 0.0}
    raw["gate_box"]["inputs"] = {"arming_a": 1}
    config = LaneConfig.from_dict(raw)
    assert config.gate_box.input_map() == {"arming_a": 1}


CHECKLIST = Path(__file__).parent.parent / "docs" / "home-test-one-lane.md"


def the_checklist() -> str:
    return CHECKLIST.read_text()


def the_checklists_settings() -> dict:
    text = the_checklist()
    blocks = text.split("```toml\n")
    assert len(blocks) == 2, "the checklist has one settings block, and this reads it"
    return tomllib.loads(blocks[1].split("```", 1)[0])


def test_the_checklist_says_to_restart_the_lane_after_a_refused_pulse():
    """A refused pulse keeps `vend_relay_fault` active until the lane starts
    again, so the step that fixes the role says to restart it, and so does
    every line of the table that names a refused or unconfirmed pulse."""
    text = the_checklist()
    role = next(line for line in text.splitlines() if line.startswith("2. Make a user"))
    assert "then restart the lane (step 6)" in role
    rows = [line for line in text.splitlines() if line.startswith('| "') and "pulse" in line]
    assert len(rows) >= 3 and all("restart the lane (step 6)" in row for row in rows)


def test_the_checklist_sets_the_relay_to_rest_open():
    """A relay set to rest closed works the other way round: every pulse
    becomes the time the barrier is NOT held open."""
    relay = next(
        line for line in the_checklist().splitlines() if line.startswith("5. The relay:")
    )
    assert "normal (idle) state to **open circuit**" in relay


def test_the_settings_the_home_test_checklist_gives_start_a_lane():
    """The lines the owner copies are the lines this loads, as written."""
    config = LaneConfig.from_dict(the_checklists_settings())
    assert config.gate_box.input_map() == {"arming_a": 1}
    assert config.camera.snapshot_url.endswith("/axis-cgi/jpg/image.cgi")
    assert config.gate.vend_pulse_ms == 500
    assert config.server_url in (None, "")


def test_the_checklists_optional_parts_start_a_lane_too():
    raw = the_checklists_settings()
    raw["gate_box"]["inputs"].update(barrier_closing_loop=2, key_switch=3)
    raw["loops"]["closing_loops"] = 1
    config = LaneConfig.from_dict(raw)
    assert config.loops.closing_loops == 1
    assert config.gate_box.input_map()["key_switch"] == 3


@pytest.mark.parametrize(
    "url",
    [
        f"http://{USER}:{PASSWORD}@192.0.2.20",
        f"http://{USER}@192.0.2.20",
        f"http://192.0.2.20/?pwd={PASSWORD}",
        f"http://192.0.2.20/?user={USER}&password={PASSWORD}",
    ],
)
def test_a_gate_box_address_with_a_credential_in_it_is_refused_without_repeating_it(
    tmp_path, url
):
    raw = example_with_gate_box(tmp_path, url=url)
    with pytest.raises(DeviceConfigRefused) as refused:
        LaneConfig.from_dict(raw)
    assert PASSWORD not in str(refused.value)


@pytest.mark.parametrize(
    "url",
    ["http://192.0.2.20/axis-cgi/io", "http://192.0.2.20/?mode=1", "http://192.0.2.20/#io"],
    ids=["a-path", "a-query", "a-fragment"],
)
def test_a_gate_box_address_with_more_than_the_address_is_refused(tmp_path, url):
    raw = example_with_gate_box(tmp_path, url=url)
    with pytest.raises(DeviceConfigRefused) as refused:
        LaneConfig.from_dict(raw)
    assert "address only" in str(refused.value)
    assert url not in str(refused.value)


@pytest.mark.parametrize("url", ["http://192.0.2.20/", "http://192.0.2.20:8080"])
def test_a_gate_box_address_alone_is_accepted(tmp_path, url):
    assert LaneConfig.from_dict(example_with_gate_box(tmp_path, url=url)).gate_box is not None


@pytest.mark.parametrize(
    "text, password",
    [
        (f"{USER}:{PASSWORD}\r\n", PASSWORD),
        (f"{USER}:  {PASSWORD}  \n", f"  {PASSWORD}  "),
        (f"{USER}:{PASSWORD}", PASSWORD),
    ],
    ids=["windows-line-ending", "spaces-kept", "no-line-ending"],
)
def test_a_credential_line_is_read_as_written(tmp_path, text, password):
    """Only the line ending comes off. A password that begins or ends with a
    space keeps it: trimmed quietly, it would be a different password, and
    the device would refuse it with nothing saying why."""
    assert read_credentials_file(credentials(tmp_path, text), "[gate_box]") == (USER, password)


@pytest.mark.parametrize("key", ["password", "user", "username", "Password"])
def test_a_credential_written_as_a_value_is_refused(tmp_path, key):
    raw = example_with_gate_box(tmp_path)
    raw["gate_box"][key] = PASSWORD
    with pytest.raises(DeviceConfigRefused, match="credentials_file") as refused:
        LaneConfig.from_dict(raw)
    assert PASSWORD not in str(refused.value)


# --- the credential file ----------------------------------------------------------


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o604, 0o660])
def test_a_credential_file_anyone_else_can_read_is_refused(tmp_path, mode):
    path = credentials(tmp_path, mode=mode)
    with pytest.raises(DeviceConfigRefused, match="chmod 600") as refused:
        read_credentials_file(path, "[gate_box] credentials_file")
    assert PASSWORD not in str(refused.value)


@pytest.mark.parametrize("mode", [0o600, 0o400])
def test_a_credential_file_only_its_owner_can_read_is_read(tmp_path, mode):
    path = credentials(tmp_path, text=f"{USER}:{PASSWORD}:with-colon\n", mode=mode)
    assert read_credentials_file(path, "x") == (USER, f"{PASSWORD}:with-colon")


@pytest.mark.parametrize("text", ["", "\n", PASSWORD, f":{PASSWORD}", f"{USER}:"])
def test_a_credential_file_that_is_not_user_colon_password_is_refused_unrepeated(
    tmp_path, text
):
    path = credentials(tmp_path, text=text)
    with pytest.raises(DeviceConfigRefused) as refused:
        read_credentials_file(path, "[gate_box] credentials_file")
    assert PASSWORD not in str(refused.value)


def test_a_missing_credential_file_is_refused(tmp_path):
    with pytest.raises(DeviceConfigRefused, match="could not read"):
        read_credentials_file(str(tmp_path / "nope.auth"), "x")


# --- wired into the lane ------------------------------------------------------------


def a_lane_config(tmp_path: Path, url: str, **box) -> LaneConfig:
    return LaneConfig(
        lane_id="lane-bench",
        site_id="site-bench",
        camera=CameraConfig(camera_id="cam-1", rtsp_url="", frames_per_read=1),
        gate=GateConfig(vend_pulse_ms=50),
        loops=LoopConfig(),
        gate_box=GateBoxConfig(
            url=url,
            credentials_file=credentials(tmp_path),
            relay_port=8,
            inputs=tuple(box.pop("inputs", {"arming_a": 1}).items()),
            **box,
        ),
    )


def test_serve_says_the_gate_box_is_real_and_answering(tmp_path):
    unit = FakeIoUnit()
    unit.set(7, True)
    with serving(unit.server()) as url:
        wired = cli.wire_lane(
            a_lane_config(tmp_path, url, inputs={"arming_a": 1, "key_switch": 7}),
            platform=None,
        )
    assert wired.gate_box is not None
    assert wired.seams["loops"].startswith(f"REAL gate box {url}")
    assert "answering" in wired.seams["loops"]
    assert "50 ms pulse" in wired.seams["barrier"] and "never a hold" in wired.seams["barrier"]
    assert wired.seams["key"] == "key switch: Open Parking runs this gate"
    assert isinstance(wired.controller.vend, GateBoxVend)


def test_serve_says_a_gate_box_that_does_not_answer_and_what_that_means(tmp_path):
    wired = cli.wire_lane(a_lane_config(tmp_path, dead_url()), platform=None)
    assert "NOT ANSWERING" in wired.seams["loops"]
    assert "nothing opens" in wired.seams["loops"]


def test_serve_refuses_a_gate_box_credential_file_others_can_read(tmp_path):
    config = a_lane_config(tmp_path, dead_url())
    os.chmod(config.gate_box.credentials_file, 0o644)
    with pytest.raises(DeviceConfigRefused):
        cli.wire_lane(config, platform=None)


def test_the_health_route_reads_the_gate_box_active_or_unknown_never_ok(tmp_path):
    unit = FakeIoUnit()
    with serving(unit.server()) as url:
        wired = cli.wire_lane(a_lane_config(tmp_path, url), platform=None)
        service = LaneService(wired.controller)
        assert wired.gate_box.poll_once() is True
        assert service.derived_states()[MalfunctionCode.VEND_RELAY_FAULT] is HealthState.UNKNOWN
    wired.gate_box.poll_once()  # the unit is gone
    states = LaneService(wired.controller).derived_states()
    assert states[MalfunctionCode.VEND_RELAY_FAULT] is HealthState.ACTIVE


def test_a_simulated_relay_never_reads_ok():
    from lane_controller.simulated import RecordingVendOutput

    assert LaneService._device_fault(RecordingVendOutput()) is HealthState.UNKNOWN


# --- the lane, end to end, with the box in place of the hardware -------------------


def a_controller(box: AxisGateBox, identities) -> LaneController:
    cache = DecisionCache()
    cache.load([Rule(plate="SIM-0001", allow=True, rate_plan="monthly")])
    config = LaneConfig(
        lane_id="lane-bench",
        site_id="site-bench",
        camera=CameraConfig(camera_id="cam-1", rtsp_url="", frames_per_read=1),
        gate=GateConfig(vend_pulse_ms=box.pulse_ms),
        confidence_threshold=0.85,
    )
    return LaneController(
        config,
        loop=GateBoxLoop(box, box.inputs["arming_a"], "arming_a"),
        camera=CannedCameraFeed(),
        vend=GateBoxVend(box),
        identifier=StubVehicleIdentifier(identities),
        cache=cache,
    )


def kinds(controller) -> list[str]:
    return [event.kind for event in list(controller.events._queue)]


def test_the_button_arms_the_lane_and_a_known_car_gets_one_pulse():
    """The home test in miniature: press the button, the lights flash once."""
    unit = FakeIoUnit()
    with serving(unit.server()) as url:
        box = a_box(url)
        box.start()
        try:
            controller = a_controller(box, [VehicleIdentity(plate="SIM-0001", confidence=0.97)])
            time.sleep(0.1)  # the reader has seen the button up
            unit.set(1, True)
            decision = controller.run_once(timeout=3.0)
        finally:
            box.stop()
    assert decision is not None and decision.outcome is Outcome.ALLOW
    assert unit.actions == ["8:/50\\"]
    assert unit.relay_active is False
    assert "vended" in kinds(controller)


def test_a_pulse_that_did_not_reach_the_box_is_never_recorded_as_a_vend():
    clock = FakeClock()
    box = a_box(dead_url(), clock=clock)
    controller = a_controller(box, [VehicleIdentity(plate="SIM-0001", confidence=0.97)])
    box.apply({1: False}, clock.now)
    box.apply({1: True}, clock.now)  # the car is there, read fresh
    with pytest.raises(GateBoxUnreachable):
        controller.run_once(timeout=0)
    assert "decision" in kinds(controller)
    assert "vended" not in kinds(controller)
    assert box.fault() == "network"


def test_an_unsure_read_pulses_nothing_on_the_box():
    unit = FakeIoUnit()
    with serving(unit.server()) as url:
        box = a_box(url)
        box.poll_once()
        controller = a_controller(box, [VehicleIdentity(plate="SIM-0001", confidence=0.40)])
        unit.set(1, True)
        box.poll_once()
        decision = controller.run_once(timeout=0)
    assert decision.outcome is Outcome.FALLBACK
    assert unit.actions == []


# --- a failed pulse, through the route a person's open takes --------------------


def a_lane_holding_a_fallback(unit, url, **box_kwargs):
    """A real driver on a stand-in box: the button pressed, the car not read,
    the case held for a person to open."""
    box = a_box(url, **box_kwargs)
    box.poll_once()
    controller = a_controller(box, [VehicleIdentity(plate="SIM-0001", confidence=0.40)])
    unit.set(1, True)
    box.poll_once()
    decision = controller.run_once(timeout=0)
    assert decision.outcome is Outcome.FALLBACK
    return box, controller


def a_persons_open(service, controller, key):
    from lane_controller.vend import parse

    return service.assisted.complete(parse({
        "authorised_by": VendAuthority.HUMAN_OPEN_NOW.value,
        "identity": {"kind": "ticket", "ticket_ref": "TKT-4RS9WQ2M"},
        "decision_at": controller.last_decision_at,
    }, key))


@pytest.mark.parametrize(
    "fault, given_back, relay_moved",
    [
        ("box-refuses-the-user", True, False),
        ("box-answers-403", True, False),
        ("relay-port-wrong", True, False),
        ("box-answers-a-body", False, True),
        ("box-pulses-then-answers-500", False, True),
    ],
)
def test_a_refused_pulse_is_answered_and_the_box_is_never_pulsed_twice(
    fault, given_back, relay_moved
):
    """Each way a box can refuse a person's open, through the real driver:
    refused before it acted, the decision is given back and the call answered
    as the malfunction; refused after it may have acted, the decision stays
    used and the call says so. Either way the next try moves nothing."""
    unit = FakeIoUnit(relay_port=8)
    with serving(unit.server()) as url:
        box, controller = a_lane_holding_a_fallback(
            unit, url, relay_port=9 if fault == "relay-port-wrong" else 8
        )
        if fault == "box-refuses-the-user":
            unit.refuse_always = True
        elif fault == "box-answers-403":
            unit.pulse_status = 403
        elif fault == "box-answers-a-body":
            unit.pulse_body = b"OK\r\n"
        elif fault == "box-pulses-then-answers-500":
            unit.pulse_status = 500
            unit.pulse_acts_first = True
        service = LaneService(controller)
        status, failed = a_persons_open(service, controller, "KEY-001")
        moved = list(unit.relay_changes)
        again_status, again = a_persons_open(service, controller, "KEY-002")
    if given_back:
        assert status == 409, failed
        assert failed["code"] == VendRefusal.MALFUNCTION_ACTIVE.value
        assert failed["malfunction"] == MalfunctionCode.VEND_RELAY_FAULT.value
        assert controller.last_decision_completed_at is None, "the decision is given back"
    else:
        assert status == 502, failed
        assert "may have opened" in failed["error"]
        assert controller.last_decision_completed_at is not None, "the decision stays used"
    assert again_status == 409, again
    assert bool(moved) is relay_moved
    assert unit.relay_changes == moved, "the second try moved nothing"


def test_a_pulse_that_timed_out_is_never_sent_again():
    """A pulse the box did not answer in time may have opened. The person's
    next try is refused -- the decision stays used, and the box's reading is
    unknown until it answers again -- and the box sees ONE pulse: one decision
    is never a second car."""
    unit = FakeIoUnit(relay_port=8)
    with serving(unit.server()) as url:
        box, controller = a_lane_holding_a_fallback(unit, url, answer_margin_s=0.2)
        unit.answer_after = 0.6
        service = LaneService(controller)
        status, failed = a_persons_open(service, controller, "KEY-001")
        assert status == 502, failed
        again_status, again = a_persons_open(service, controller, "KEY-002")
        assert again_status == 409, again
        assert controller.last_decision_completed_at is not None, "the decision stays used"
        time.sleep(0.9)  # the late answer has landed
    assert unit.actions == ["8:/50\\"]


# --- an automatic open whose pulse failed ---------------------------------------


def a_lane_that_allowed(unit, url, **box_kwargs):
    """A real driver on a stand-in box: the button pressed and a known car
    read, so the lane decides `allow` and pulses at once."""
    box = a_box(url, **box_kwargs)
    box.poll_once()
    controller = a_controller(box, [VehicleIdentity(plate="SIM-0001", confidence=0.97)])
    unit.set(1, True)
    box.poll_once()
    return box, controller


def test_an_automatic_open_the_box_refused_is_held_and_opens_nothing():
    """The box refused before acting, so nothing opened and the decision is
    held for the vend route -- which, while the box keeps refusing, answers
    the malfunction, and moves nothing."""
    unit = FakeIoUnit(relay_port=8)
    with serving(unit.server()) as url:
        box, controller = a_lane_that_allowed(unit, url)
        unit.pulse_status = 403
        with pytest.raises(GateBoxSaidNo):
            controller.run_once(timeout=0)
        assert controller.last_decision.outcome is Outcome.ALLOW
        assert controller.allow_held(), "the allow is held for a person's open"
        status, refused = a_persons_open(LaneService(controller), controller, "KEY-001")
    assert status == 409 and refused["code"] == VendRefusal.MALFUNCTION_ACTIVE.value
    assert "vended" not in kinds(controller)
    assert unit.relay_changes == []


def test_an_automatic_open_the_box_answered_with_a_server_error_stays_used():
    """The box pulsed and then answered 500: the barrier may have opened, so
    the decision is not held, a person's open is refused, and the lane's next
    turns send nothing more -- the box sees ONE pulse."""
    unit = FakeIoUnit(relay_port=8)
    with serving(unit.server()) as url:
        box, controller = a_lane_that_allowed(unit, url)
        unit.pulse_status = 500
        unit.pulse_acts_first = True
        with pytest.raises(GateBoxRefusedUs) as failed:
            controller.run_once(timeout=0)
        assert not isinstance(failed.value, VendNotSent)
        assert not controller.allow_held()
        status, refused = a_persons_open(LaneService(controller), controller, "KEY-001")
        for _ in range(3):
            box.poll_once()
            controller.run_once(timeout=0)
    # Refused -- as the active fault, which is checked first -- and nothing moved.
    assert status == 409, refused
    assert unit.actions == ["8:/50\\"]


def test_an_automatic_open_the_box_did_not_confirm_stays_used():
    """Sent and not answered in time: the barrier may have opened, so the
    decision is not held, a person's open is refused, and the box sees ONE
    pulse."""
    unit = FakeIoUnit(relay_port=8)
    with serving(unit.server()) as url:
        box, controller = a_lane_that_allowed(unit, url, answer_margin_s=0.2)
        unit.answer_after = 0.6
        with pytest.raises(GateBoxUnreachable):
            controller.run_once(timeout=0)
        assert not controller.allow_held()
        status, refused = a_persons_open(LaneService(controller), controller, "KEY-001")
        time.sleep(0.9)  # the late answer has landed
    assert status == 409, refused
    assert unit.actions == ["8:/50\\"]

