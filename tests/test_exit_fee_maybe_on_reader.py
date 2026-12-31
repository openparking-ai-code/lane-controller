"""A fee handed to the reader by a `/pay` whose answer was lost is cancelled too.

The platform can hand a case's fee to the lane's reader and the answer still
never reach the lane -- a timeout, a 5xx. Before every `/pay` the case is
marked "its fee may be on the reader", and the mark is kept on disk first, so:

  * a person's let-out at the lane queues the cancel;
  * the car leaving the loop queues the cancel;
  * a restart asks it too;
  * a person who lets the car out while a `/pay` is on the network gets the
    cancel when that `/pay` ends, however it ends -- an answer cut off, or one
    that is not JSON, included;
  * and a case let out once settled leaves no mark behind.

The platform answers `no_payment` when nothing needed cancelling, and the lane
already reads that as a confirmed cancel.
"""

from __future__ import annotations

import contextlib
import http.client
import threading

import pytest

from lane_controller import EventQueue, LaneController
from lane_controller import exit_case as exit_case_module
from lane_controller.durable import CACHE_DIR_MODE, OutboxStore
from lane_controller.exit_case import EXIT_LEFT_SECONDS, EXIT_POLL_SECONDS, EXIT_RESEND_SECONDS
from lane_controller.platform_client import PlatformClient, PlatformUnreachable
from lane_controller.service import LaneService
from lane_controller.simulated import (
    CannedCameraFeed,
    RecordingVendOutput,
    SimulatedLoopInput,
    StubVehicleIdentifier,
)
from lane_controller.sync import PlatformTransport
from test_exit_case import PAID, PAYMENT, an_exit, cancels, pays, person_opens


def a_pay_whose_answer_is_lost(exits, seen_on_disk=None, path=None):
    """`/pay` hands the fee to the reader -- the platform records it -- and
    then the answer never comes back. `seen_on_disk`: what the outbox file
    held at the moment the request went."""

    def pay(exit_id):
        if seen_on_disk is not None:
            seen_on_disk.append(OutboxStore(path).held_cancels())
        exits.exit_requests.append(("pay", exit_id))
        exits.handed.append(exit_id)
        raise PlatformUnreachable("timed out")

    exits.handed = []
    exits.exit_pay = pay


def test_a_lost_pay_answer_then_a_persons_let_out_cancels_the_fee():
    controller, vend, exits, clock, _ = an_exit(answer=PAYMENT)
    service = LaneService(controller)
    a_pay_whose_answer_is_lost(exits)
    controller.run_once()
    assert exits.handed == ["exit-1"], "the premise: the fee went to the reader"
    assert controller._exit_case.sent_at is None, "the premise: the lane never heard so"
    status, answer = person_opens(service, controller)
    assert status == 202 and vend.vend_count == 1, answer
    assert cancels(exits) == [("pay_cancel", "exit-1")], "the fee was left on the reader"
    assert "exit-1" not in controller._cancels, "a confirmed cancel is still pending"


def test_a_lost_pay_answer_then_the_car_leaving_cancels_the_fee():
    controller, vend, exits, clock, _ = an_exit(answer=PAYMENT)
    a_pay_whose_answer_is_lost(exits)
    controller.run_once()
    assert exits.handed == ["exit-1"]
    controller.loop.clear()
    clock.tick()
    controller.observe_exit_case()
    clock.tick(EXIT_LEFT_SECONDS)
    controller.observe_exit_case()
    assert controller._exit_case is None, "the premise: the car left and its case was let go"
    assert cancels(exits) == [("pay_cancel", "exit-1")], "the fee was left on the reader"
    assert vend.vend_count == 0


def test_the_next_cars_fee_waits_for_that_cancel():
    """The cancel holds the next car's fee like any other: queued, then
    confirmed, then the next fee goes."""
    controller, vend, exits, clock, _ = an_exit(answer=PAYMENT)
    controller.set_drain(lambda: None)
    a_pay_whose_answer_is_lost(exits)
    controller.run_once()
    controller.loop.clear()
    clock.tick()
    controller.observe_exit_case()
    clock.tick(EXIT_LEFT_SECONDS)
    controller.observe_exit_case()
    assert "exit-1" in controller._cancels, "the lost answer's cancel was never queued"
    assert controller.retry_cancels() == 1
    assert "exit-1" not in controller._cancels


def test_no_payment_to_cancel_is_a_confirmed_cancel():
    """The `/pay` never reached the reader after all: the platform answers
    no_payment, and the cancel is done."""
    controller, vend, exits, clock, _ = an_exit(answer=PAYMENT)
    a_pay_whose_answer_is_lost(exits)
    exits.exit_pay_cancel_refusal = "no_payment"
    controller.run_once()
    controller.loop.clear()
    clock.tick()
    controller.observe_exit_case()
    clock.tick(EXIT_LEFT_SECONDS)
    controller.observe_exit_case()
    assert cancels(exits) == [("pay_cancel", "exit-1")]
    assert "exit-1" not in controller._cancels


def _store(tmp_path):
    directory = tmp_path / "lane"
    directory.mkdir(mode=CACHE_DIR_MODE)
    directory.chmod(CACHE_DIR_MODE)
    return directory / "decision-cache.outbox.sqlite"


def _with_store(controller, exits, clock, path):
    events = EventQueue(PlatformTransport(exits), store=OutboxStore(path))
    controller.events = events
    controller._cancels = exit_case_module.PendingCancels(clock, events)
    return events


def test_the_mark_is_on_disk_before_the_pay_goes_and_a_restart_asks_the_cancel(tmp_path):
    path = _store(tmp_path)
    controller, vend, exits, clock, _ = an_exit(answer=PAYMENT)
    _with_store(controller, exits, clock, path)
    seen: list = []
    a_pay_whose_answer_is_lost(exits, seen, path)
    controller.run_once()
    assert seen == [["exit-1"]], "the /pay went before the mark was on disk"
    assert cancels(exits) == [], "a live case's fee was cancelled under it"

    # THE PROCESS STOPS HERE, the car still on the loop: the case is gone
    # with it. A new process on the same file asks the cancel.
    again = EventQueue(PlatformTransport(exits), store=OutboxStore(path))
    restarted = LaneController(
        controller.config, loop=SimulatedLoopInput(arrivals=0), camera=CannedCameraFeed(),
        vend=RecordingVendOutput(), identifier=StubVehicleIdentifier([]), cache=controller.cache,
        events=again, clock=clock, exits=exits)
    restarted.set_drain(lambda: None)
    assert "exit-1" in restarted._cancels, "the restart forgot the fee may be on the reader"
    assert restarted.retry_cancels() == 1
    assert cancels(exits) == [("pay_cancel", "exit-1")]
    assert again.wait_written(5)
    assert OutboxStore(path).held_cancels() == []


def test_a_case_let_out_once_settled_leaves_no_mark_and_asks_no_cancel(tmp_path):
    """The control: the mark is for a let-go. A case paid and let out has
    nothing to cancel, and nothing is left on disk for a restart to ask."""
    path = _store(tmp_path)
    controller, vend, exits, clock, _ = an_exit(answer=PAYMENT)
    events = _with_store(controller, exits, clock, path)
    controller.run_once()
    assert len(pays(exits)) == 1 and controller._exit_case.sent_at is not None
    exits.exit_answer = dict(PAID)
    clock.tick(EXIT_POLL_SECONDS + 1)
    controller.observe_exit_case()
    assert vend.vend_count == 1
    assert cancels(exits) == []
    assert events.wait_written(5)
    assert OutboxStore(path).held_cancels() == [], "a paid case's mark was left for a restart"


def test_a_refused_pay_is_marked_too_and_its_cancel_is_confirmed_by_no_payment():
    """A `/pay` the platform refused outright handed nothing over; its let-go
    still asks once, and `no_payment` closes it."""
    controller, vend, exits, clock, _ = an_exit(answer=PAYMENT)
    exits.exit_pay_refusal = "no_reader_bound"
    exits.exit_pay_cancel_refusal = "no_payment"
    controller.run_once()
    assert controller._exit_case.pay_asked
    controller.loop.clear()
    clock.tick()
    controller.observe_exit_case()
    clock.tick(EXIT_LEFT_SECONDS)
    controller.observe_exit_case()
    assert cancels(exits) == [("pay_cancel", "exit-1")]
    assert "exit-1" not in controller._cancels


def test_a_person_who_takes_the_case_while_its_pay_is_out_gets_the_cancel_after_it():
    """The cancel is never asked ahead of the `/pay` it is for: a person who
    takes the case while a `/pay` is on the network leaves the cancel to the
    end of that step, and it is asked then."""
    import threading

    controller, vend, exits, clock, _ = an_exit(answer=PAYMENT)
    service = LaneService(controller)
    a_pay_whose_answer_is_lost(exits)
    controller.run_once()
    assert controller._exit_case.pay_asked
    seen_during_the_pay: list = []

    def person_opens_while_the_pay_is_out(exit_id):
        worker = threading.Thread(target=lambda: person_opens(service, controller))
        worker.start()
        worker.join(10)
        seen_during_the_pay.append(list(cancels(exits)))
        exits.exit_requests.append(("pay", exit_id))
        raise PlatformUnreachable("timed out")

    exits.exit_pay = person_opens_while_the_pay_is_out
    clock.tick(EXIT_POLL_SECONDS + 1)
    controller.observe_exit_case()
    assert vend.vend_count == 1
    assert seen_during_the_pay == [[]], "the cancel was asked while its /pay was still out"
    assert cancels(exits) == [("pay_cancel", "exit-1")], "the cancel was never asked"


# ---------------------------------------------------------------------------
# However that `/pay` ends: an answer cut off, or one that is not JSON, is not
# an error the client maps, and it ends the lane's turn. The cancel the
# person's vend left to the end of the step is queued all the same.
# ---------------------------------------------------------------------------


class _Answer:
    """What the platform's HTTP answer to `/pay` reads as."""

    def __init__(self, read) -> None:
        self.read = read

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _cut_off():
    raise http.client.IncompleteRead(b"")


#: Two ways a `/pay` that reached the platform can end with no answer the lane
#: can read, as the real client meets them.
UNREADABLE_PAY_ANSWERS = {
    "cut_off": _cut_off,
    "not_json": lambda: b"<html>busy</html>",
}


def _a_pay_whose_answer_cannot_be_read(exits, read, during=None):
    """`/pay` reaches the platform (recorded as sent), `during` runs while it
    is on the network, and then the real `PlatformClient` reads `read`."""
    client = PlatformClient(
        "http://platform.example.test", "tok",
        opener=lambda request, timeout: _Answer(read),
    )

    def pay(exit_id):
        exits.exit_requests.append(("pay", exit_id))
        if during is not None:
            during()
        return client.exit_pay(exit_id)

    exits.exit_pay = pay


def _a_lane_turn(controller):
    """One idle turn of the lane, guarded as `LaneRunner.lane_turn` guards
    it: whatever the turn raises is logged there and the loop goes round."""
    with contextlib.suppress(Exception):
        controller.observe_exit_case()


def _a_person_opens_while_the_pay_is_out(service, controller, exits, seen):
    def during():
        worker = threading.Thread(target=lambda: person_opens(service, controller))
        worker.start()
        worker.join(10)
        seen.append(list(cancels(exits)))

    return during


def _nothing_more_goes_for_it(controller, exits, clock, vend, pays_before):
    """Later turns: no fee goes to the reader again for the taken case, its
    cancel is not asked again, and the barrier moved once."""
    for _ in range(3):
        clock.tick(EXIT_RESEND_SECONDS + 1)
        _a_lane_turn(controller)
    assert controller._exit_case is None
    assert len(pays(exits)) == pays_before, "a fee went to the reader for a case a person took"
    assert cancels(exits) == [("pay_cancel", "exit-1")]
    assert vend.vend_count == 1


@pytest.mark.parametrize("how", sorted(UNREADABLE_PAY_ANSWERS))
def test_a_resent_pay_whose_answer_cannot_be_read_still_gets_its_cancel(how):
    """The fee is on the reader (its first `/pay` was answered); it is sent
    again, and while that `/pay` is on the network a person lets the car
    out. The `/pay`'s answer is cut off, or is not JSON: the cancel is still
    queued and asked when that `/pay` ends, never before it."""
    controller, vend, exits, clock, _ = an_exit(answer=PAYMENT)
    service = LaneService(controller)
    controller.run_once()
    assert len(pays(exits)) == 1 and controller._exit_case.sent_at is not None, "the premise"
    seen: list = []
    _a_pay_whose_answer_cannot_be_read(
        exits, UNREADABLE_PAY_ANSWERS[how],
        _a_person_opens_while_the_pay_is_out(service, controller, exits, seen),
    )
    clock.tick(max(EXIT_RESEND_SECONDS, EXIT_POLL_SECONDS) + 1)
    _a_lane_turn(controller)
    assert len(pays(exits)) == 2, "the premise: the fee was sent again"
    assert vend.vend_count == 1, "the premise: the person let the car out"
    assert seen == [[]], "the cancel was asked while its /pay was still out"
    assert cancels(exits) == [("pay_cancel", "exit-1")], (
        "a fee that may be on the reader was never cancelled")
    assert "exit-1" not in controller._cancels, "a confirmed cancel is still pending"
    _nothing_more_goes_for_it(controller, exits, clock, vend, pays_before=2)


@pytest.mark.parametrize("how", sorted(UNREADABLE_PAY_ANSWERS))
def test_a_first_pay_whose_answer_cannot_be_read_still_gets_its_cancel(how):
    """The case's first `/pay`, while a person lets the car out, and its
    answer cannot be read: the lane never heard the fee went to the reader,
    and the cancel is asked all the same."""
    controller, vend, exits, clock, _ = an_exit(answer=PAYMENT)
    service = LaneService(controller)
    exits.online = False
    controller.run_once()
    assert controller._exit_case is not None and pays(exits) == [], "the premise"
    exits.online = True
    seen: list = []
    _a_pay_whose_answer_cannot_be_read(
        exits, UNREADABLE_PAY_ANSWERS[how],
        _a_person_opens_while_the_pay_is_out(service, controller, exits, seen),
    )
    clock.tick()
    _a_lane_turn(controller)
    assert len(pays(exits)) == 1, "the premise: the fee was sent"
    assert vend.vend_count == 1, "the premise: the person let the car out"
    assert seen == [[]], "the cancel was asked while its /pay was still out"
    assert cancels(exits) == [("pay_cancel", "exit-1")], (
        "a fee that may be on the reader was never cancelled")
    assert "exit-1" not in controller._cancels, "a confirmed cancel is still pending"
    _nothing_more_goes_for_it(controller, exits, clock, vend, pays_before=1)
