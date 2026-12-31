"""A car that left with nothing paid: `left_unpaid`.

Crossed with nothing pending: a car crossed an EXIT lane's loops with nothing
pending -- no case, no pay, no vend. Before, a log line only, and no picture at
all. Left waiting: a car left while its exit case still waited to be settled --
before, `fallback_needs_human` with `needs: "left"` only.

With `[lane] left_unpaid_events` on, each is ONE `left_unpaid` record on its own
route (`POST /api/v1/lane/left-unpaid`, docs/CONTRACT.md "Left unpaid"): the
cause, the case where there was one, the plate only when read at the lane's
confidence, the car's look as measured, and the pictures listed with their `side`.
Off (the default), the lane behaves as before. Nothing about opening changes on
either path. `scripts/left_unpaid_fail_control.py` breaks each guarantee here.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from fake_platform import FakePlatform
from lane_controller import VehicleIdentity
from lane_controller.config import LaneConfig
from lane_controller.durable import OutboxStore
from lane_controller.events import SESSION_KINDS, EventQueue
from lane_controller.platform_client import PlatformRejected
from lane_controller.sync import (
    CAUSE_CROSSED_NOTHING_PENDING,
    CAUSE_LEFT_WAITING,
    ENTRY_UNADMITTED,
    LEFT_UNPAID,
    LEFT_UNPAID_TRIES,
    PlatformTransport,
)
from test_config import edited
from test_exit_case import EXIT_LEFT_SECONDS, PAYMENT, an_exit
from test_unadmitted import BANNED, UNREAD, F, build, kinds

#: The car's look as the identity service measures it (made up).
LOOKED = VehicleIdentity(plate="TST-0000", confidence=0.97, presence=True,
                         descriptor="d:made-up", color_code="gray")
#: A car that was there, plate below the confidence.
UNSURE = VehicleIdentity(plate="TST-000", confidence=0.40, presence=True, descriptor="d:made-up")
#: The camera says no car crossed.
NOBODY = VehicleIdentity(plate=None, confidence=0.0, presence=False)

DETAIL_KEYS = {
    "cause", "exit_id", "plate", "plate_region", "plate_unreadable", "pictures",
    "descriptor", "color_code", "size", "make", "model", "color",
}


def on(controller):
    controller.config = replace(controller.config, left_unpaid_events=True)
    return controller


def left(controller) -> list:
    sent = getattr(controller.events._transport, "events", [])
    return [e for e in [*sent, *list(controller.events._queue)] if e.kind == LEFT_UNPAID]


class Delivered:
    """What left the box: the records and the pictures."""

    def __init__(self) -> None:
        self.events: list = []
        self.pictures: list = []

    def send(self, events) -> bool:
        self.events.extend(events)
        return True

    def send_pictures(self, pictures) -> bool:
        self.pictures.extend(pictures)
        return True


def crossed(identity):
    """An exit lane where a car crosses the loops with nothing pending."""
    controller, vend, loops = build(direction="exit", identities=[BANNED, identity],
                                    crossings=[(F, 3.0)], transport=Delivered())
    on(controller)
    controller.run_once()  # the BANNED car at the arming loop: refused, nothing pending
    controller.run_once()  # the idle read: the crossing
    return controller, vend


# --- crossed with nothing pending ----------------------------------------------------


def test_a_car_crossing_an_exit_with_nothing_pending_is_left_unpaid_with_its_pictures():
    controller, vend = crossed(LOOKED)
    [event] = left(controller)
    d = event.detail
    assert d["cause"] == CAUSE_CROSSED_NOTHING_PENDING and d["exit_id"] is None
    assert d["plate"] == "TST-0000" and d["plate_unreadable"] is False
    assert d["descriptor"] == "d:made-up" and d["color_code"] == "gray"
    assert d["pictures"], "the closing-loop pictures are taken and listed"
    queued = {p.picture_ref: p for p in controller.events._transport.pictures}
    for listed in d["pictures"]:
        assert set(listed) == {"picture_ref", "taken_at", "side"}
        assert listed["side"] is None, "one camera, naming no side: not known"
        assert queued[listed["picture_ref"]].event_id == event.event_id
    assert set(d) <= DETAIL_KEYS
    assert ENTRY_UNADMITTED not in kinds(controller), "an exit crossing is never an entry"
    assert vend.vend_count == 0, "nothing opens"


def test_a_plate_below_the_confidence_is_never_sent_and_says_so():
    controller, _ = crossed(UNSURE)
    [event] = left(controller)
    assert event.detail["plate"] is None and event.detail["plate_unreadable"] is True
    assert "TST-000" not in repr(event.detail)


def test_a_crossing_the_camera_says_no_car_made_records_nothing():
    controller, _ = crossed(NOBODY)
    assert left(controller) == []


def test_it_goes_on_its_own_route_and_never_onto_the_read_window():
    assert LEFT_UNPAID in SESSION_KINDS
    controller, _ = crossed(LOOKED)
    window = [event.kind for _, event in controller.events.since(0)]
    assert LEFT_UNPAID not in window, "the plate never reaches the read window"


def test_off_by_default_an_exit_crossing_is_a_log_line_as_before(caplog):
    controller, _, _ = build(direction="exit", identities=[BANNED, LOOKED], crossings=[(F, 3.0)])
    assert controller.config.left_unpaid_events is False
    controller.run_once()
    controller.run_once()
    assert left(controller) == []
    assert ENTRY_UNADMITTED not in kinds(controller)


# --- left while its case waited -----------------------------------------------------


def waiting_then_gone(*, switched_on=True):
    # No stay in the lane's copy: the case is the platform's to price, so no
    # rate engine is needed here (none is installed in a scratch test run).
    controller, vend, exits, clock, _ = an_exit(answer=PAYMENT, stays=[])
    if switched_on:
        on(controller)
    controller.run_once()
    controller.loop.clear()
    clock.tick()
    controller.observe_exit_case()
    clock.tick(EXIT_LEFT_SECONDS)
    controller.observe_exit_case()
    return controller, vend, exits


def test_a_car_that_leaves_its_waiting_case_is_left_unpaid_naming_the_case_and_its_pictures():
    controller, vend, exits = waiting_then_gone()
    controller.events.flush()
    [body] = exits.left_unpaid.values()
    assert body["cause"] == CAUSE_LEFT_WAITING and body["exit_id"] == "exit-1"
    assert body["plate"] == "TRNS-7"
    case_pictures = {ref for ref, p in exits.pictures.items()}
    assert body["pictures"] and {p["picture_ref"] for p in body["pictures"]} <= case_pictures
    assert all(p["side"] is None for p in body["pictures"])
    # The person's record stays, as before.
    held = [e for e in exits.events.values() if e["kind"] == "fallback_needs_human"]
    assert held and held[-1]["detail"]["needs"] == "left"
    assert vend.vend_count == 0


def test_off_a_car_that_leaves_its_case_is_only_left_to_a_person_as_before():
    controller, _, exits = waiting_then_gone(switched_on=False)
    controller.events.flush()
    assert exits.left_unpaid == {}


def test_delivered_once_however_often_it_is_flushed():
    controller, _, exits = waiting_then_gone()
    controller.events.flush()
    controller.events.flush()
    assert len(exits.left_unpaid) == 1


def test_a_new_car_arming_while_a_case_waits_is_not_a_car_that_left_unpaid():
    """The case is dropped for the new car, and left to a person, as before.
    The car it was for may still be at the barrier: no `left_unpaid`."""
    from lane_controller.simulated import SimulatedLoopInput

    controller, _, exits, _, _ = an_exit(answer=PAYMENT, stays=[])
    on(controller)
    controller.run_once()
    controller.loop = SimulatedLoopInput(arrivals=1)
    controller.run_once()
    controller.events.flush()
    held = [e for e in exits.events.values() if e["kind"] == "fallback_needs_human"]
    assert any(e["detail"]["needs"] == "left" for e in held), "the drop itself still says so"
    assert exits.left_unpaid == {}


def test_a_settled_case_whose_car_backed_off_during_the_call_is_not_left_unpaid():
    """Settled on its first answer as the car backed off the loop: nothing
    opens and a person is told, as before. Nothing is owed: no `left_unpaid`."""
    from test_exit_case import PAID

    controller, vend, exits, _, _ = an_exit(answer=PAID, stays=[])
    on(controller)
    opened = exits.open_exit

    def backs_off(**kwargs):
        controller.loop.clear()
        return opened(**kwargs)

    exits.open_exit = backs_off
    controller.run_once()
    controller.events.flush()
    assert vend.vend_count == 0
    assert exits.left_unpaid == {}


def test_a_later_poll_that_settles_as_the_car_backs_off_is_not_left_unpaid():
    """The twin of the first-answer case: the case waited, then a later poll
    answered it settled while the car backed off the loop. Nothing opens and a
    person is told, as before; nothing is owed, so no `left_unpaid`, however
    long the loop then reads clear."""
    from test_exit_case import PAID

    controller, vend, exits, clock, _ = an_exit(answer=PAYMENT, stays=[])
    on(controller)
    controller.run_once()
    asked = exits.get_exit

    def settles_as_it_backs_off(exit_id):
        exits.exit_answer = dict(PAID)
        controller.loop.clear()
        return asked(exit_id)

    exits.get_exit = settles_as_it_backs_off
    clock.tick()
    controller.observe_exit_case()
    assert controller._exit_case is None, "dropped as the car backed off"
    clock.tick(EXIT_LEFT_SECONDS)
    controller.observe_exit_case()
    controller.events.flush()
    assert vend.vend_count == 0
    held = [e for e in exits.events.values() if e["kind"] == "fallback_needs_human"]
    assert held and held[-1]["detail"]["needs"] == "left"
    assert exits.left_unpaid == {}


def test_a_plate_region_read_empty_is_sent_as_null():
    controller, _, _, _, _ = an_exit(stays=[])
    detail = controller._left_unpaid_detail(
        VehicleIdentity(plate="TST-0000", plate_region="", confidence=0.99),
        CAUSE_LEFT_WAITING, [],
    )
    assert detail["plate"] == "TST-0000" and detail["plate_region"] is None


# --- a refusal never loses it (it pairs with the platform's left-unpaid route) -


class Refusing(FakePlatform):
    """A platform that refuses the first `refusals` left-unpaid posts with a 400,
    as one did a `left_waiting` whose case it had not answered (`exit_id` null)."""

    def __init__(self, refusals: int) -> None:
        super().__init__()
        self.refusals = refusals
        self.posts = 0

    def post_left_unpaid(self, body: dict) -> dict:
        self.posts += 1
        if self.posts <= self.refusals:
            raise PlatformRejected(400, "exit_id is required", code="exit_id_required")
        return super().post_left_unpaid(body)


def waiting_left(queue: EventQueue) -> None:
    queue.record(LEFT_UNPAID, "exit-1", cause=CAUSE_LEFT_WAITING, exit_id=None,
                 plate=None, plate_unreadable=True, pictures=[])
    queue.record("lane_note", "exit-1", note="the item behind it")


def test_a_refused_left_unpaid_stays_queued_and_the_items_behind_it_go_on():
    platform = Refusing(refusals=2)
    queue = EventQueue(PlatformTransport(platform))
    waiting_left(queue)
    queue.flush()
    assert platform.left_unpaid == {} and queue.pending_sessions == 1, "kept, not dropped"
    assert [e["kind"] for e in platform.events.values()] == ["lane_note"], "the item behind it went"
    queue.flush()
    assert queue.pending_sessions == 1
    queue.flush()
    assert len(platform.left_unpaid) == 1 and queue.pending_sessions == 0
    [body] = platform.left_unpaid.values()
    assert body["cause"] == CAUSE_LEFT_WAITING and body["exit_id"] is None


def test_refused_too_often_it_waits_in_the_outbox_file_for_the_next_start(tmp_path):
    path = tmp_path / "lane.outbox.sqlite"
    platform = Refusing(refusals=LEFT_UNPAID_TRIES)
    transport = PlatformTransport(platform)
    before = EventQueue(transport, store=OutboxStore(path))
    waiting_left(before)
    assert before.wait_written(5)
    for _ in range(LEFT_UNPAID_TRIES + 2):
        before.flush()
    assert platform.posts == LEFT_UNPAID_TRIES, "capped: no more tries this run"
    assert before.pending_sessions == 0 and transport.left_unpaid_held == 1
    assert before.wait_written(5)
    after = EventQueue(PlatformTransport(platform), store=OutboxStore(path))
    assert after.pending_sessions == 1, "still in the outbox file"
    after.flush()
    assert len(platform.left_unpaid) == 1 and after.pending_sessions == 0


# --- the setting ---------------------------------------------------------------------


@pytest.mark.parametrize("text, ok", [
    ('left_unpaid_events = "true"', False), ("left_unpaid_events = 1", False),
    ("left_unpaid_events = true", True), ("left_unpaid_events = false", True),
])
def test_the_setting_is_a_true_boolean(tmp_path, text, ok):
    path = edited(tmp_path, r"^left_unpaid_events\b", text)
    if ok:
        assert LaneConfig.from_file(path).left_unpaid_events is text.endswith("true")
    else:
        with pytest.raises(ValueError, match="left_unpaid_events"):
            LaneConfig.from_file(path)


def test_the_default_is_off_in_the_code_and_in_the_example():
    assert LaneConfig.__dataclass_fields__["left_unpaid_events"].default is False
    from test_config import EXAMPLE

    assert LaneConfig.from_file(EXAMPLE).left_unpaid_events is False
    assert UNREAD.plate is None


class NoRoute(FakePlatform):
    """A platform with no left-unpaid route: every post is a 404."""

    def __init__(self) -> None:
        super().__init__()
        self.posts = 0

    def post_left_unpaid(self, body: dict) -> dict:
        self.posts += 1
        raise PlatformRejected(404, "not found")


def test_with_the_switch_off_a_404_ends_it_after_one_try(tmp_path):
    """A record left in the outbox from when the switch was on, and a platform
    with no such route: one try, then it is gone -- not five tries on every
    start for ever. The control: with the switch on, a 404 keeps it."""
    path = tmp_path / "lane.outbox.sqlite"
    platform = NoRoute()
    transport = PlatformTransport(platform, left_unpaid_events=False)
    queue = EventQueue(transport, store=OutboxStore(path))
    waiting_left(queue)
    assert queue.wait_written(5)
    for _ in range(3):
        queue.flush()
    assert platform.posts == 1 and transport.left_unpaid_dropped == 1
    assert queue.pending_sessions == 0
    assert queue.wait_written(5)
    after = EventQueue(PlatformTransport(platform, left_unpaid_events=False),
                       store=OutboxStore(path))
    assert after.pending_sessions == 0, "not in the outbox file either"
    after.flush()
    assert platform.posts == 1
    # The control: switched on, a 404 is kept, as every refusal is.
    kept = EventQueue(PlatformTransport(NoRoute()))
    waiting_left(kept)
    kept.flush()
    assert kept.pending_sessions == 1


def test_a_kept_refusal_is_logged_as_kept_not_dropped(caplog):
    queue = EventQueue(PlatformTransport(Refusing(refusals=1)))
    waiting_left(queue)
    with caplog.at_level("ERROR", logger="lane_controller.sync"):
        queue.flush()
    said = [r.getMessage() for r in caplog.records if "platform refused an item" in r.getMessage()]
    assert said and all("keeping it" in m for m in said)
