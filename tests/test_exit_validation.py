"""A validation at the exit case: the phone the driver types while the case
waits for payment.

The number is claimed for a validation on the case's stay, once per number
typed, before any card is taken (`exit_case.claim_typed_phone`). Held, and the
case's fee not carrying it yet, the case is asked again as the same stay --
the way a covered QR asks it -- and the platform prices the new case with the
validation: the lowered fee goes to the reader, and a fee of zero opens the
gate. Not found, refused or out of reach: the fee as priced, and the case goes
on. The same number is the text receipt's once paid. It is held on the case
in memory only: never on an event, the outbox, a log line or a file.
"""

from __future__ import annotations

import io
import json
import logging
import threading
import urllib.error

import pytest

from exit_world import ENTRY, a_cache, a_config, a_platform
from fake_platform import FakePlatform
from lane_controller import EventQueue, LaneController
from lane_controller import exit_case as exit_case_module
from lane_controller.durable import OutboxStore
from lane_controller.interfaces import VehicleIdentity
from lane_controller.platform_client import PlatformClient, PlatformRejected, PlatformUnreachable
from lane_controller.service import LaneService
from lane_controller.simulated import (
    CannedCameraFeed,
    RecordingVendOutput,
    SimulatedExitDisplay,
    SimulatedLoopInput,
    StubVehicleIdentifier,
)
from lane_controller.sync import PlatformTransport
from test_exit_case import FEE, PAID, PAYMENT, Clock, an_exit, person_opens

# isort: off
# isort: on

#: The number the driver types, as typed and as digits: neither may be kept.
PHONE = "(202) 555-0143"
DIGITS = "2025550143"
OTHER_PHONE = "202-555-0177"

#: The case priced again with the validation: half off, the line named.
VALIDATION_LINE = {"code": "validation", "rule_id": None,
                   "text": "Validation from Example Shop (50%): -$4.50", "delta_minor": -450}
LOWERED = {**FEE, "fee_minor": 450, "subtotal_minor": 450,
           "breakdown": [*FEE["breakdown"], VALIDATION_LINE]}
#: The case waiting, its fee on the reader (the platform's open intent).
WAITING = {**PAYMENT, "payment": {"status": "open"}}
LOWERED_WAITING = {**WAITING, "fee": LOWERED}
#: 100% off: the platform settles a fee of zero on its own.
ZERO_FEE = {"settled": True, "why": "zero_fee"}

HELD = {"outcome": "held", "on_this_case": False}
HELD_HERE = {"outcome": "held", "on_this_case": True}


def requests(exits, kind):
    return [r for r in exits.exit_requests if r[0] == kind]


def waiting(answer=WAITING, **kwargs):
    """An exit lane whose car's case waits for payment, its fee on the reader."""
    display = SimulatedExitDisplay()
    controller, vend, exits, clock, _ = an_exit(answer=answer, display=display, **kwargs)
    controller.run_once()
    assert controller._exit_case is not None and controller._exit_case.exit_id == "exit-1"
    assert requests(exits, "pay") == [("pay", "exit-1")]
    return controller, vend, exits, clock, display


def turn(controller, clock, seconds=None):
    """One idle turn of the lane with the car still on the loop."""
    if seconds is None:
        clock.tick()
    else:
        clock.tick(seconds)
    controller.observe_exit_case()


def on_the_reader(exits):
    """The cases whose fee went to the reader (sent again while it waits)."""
    return {r[1] for r in requests(exits, "pay")}


def told(exits):
    """What a person was told, past the reader's own count of tries."""
    return [e["detail"].get("needs") for e in exits.events.values()
            if e["kind"] == "fallback_needs_human"
            and e["detail"].get("needs") != "payment_attempts"]


def asked_again(exits):
    return requests(exits, "supersede") == [("supersede", "exit-1", "exit-2")]


# ---------------------------------------------------------------------------
# 1 -- the typed phone is claimed, once, before any card
# ---------------------------------------------------------------------------


def test_a_phone_typed_while_the_case_waits_is_claimed_once_for_that_case():
    controller, vend, exits, clock, display = waiting()
    display.give_receipt_phone(PHONE)
    for _ in range(4):
        turn(controller, clock)
    assert requests(exits, "validation") == [("validation", "exit-1", PHONE)], (
        "the typed phone is claimed for the case it was typed at, once")
    assert vend.vend_count == 0 and controller._exit_case.validation == "not_found"


def test_a_number_typed_before_the_cars_case_is_not_claimed_for_it():
    """A new case clears the screen, and what was typed with it: a number left
    from the car before is never claimed on this car's stay."""
    display = SimulatedExitDisplay(receipt_phone=PHONE)
    controller, _, exits, clock, _ = an_exit(answer=WAITING, display=display)
    controller.run_once()
    turn(controller, clock)
    assert requests(exits, "validation") == []


def test_each_number_typed_is_claimed_once():
    controller, _, exits, clock, display = waiting()
    display.give_receipt_phone(PHONE)
    turn(controller, clock)
    display.give_receipt_phone(OTHER_PHONE)
    turn(controller, clock)
    turn(controller, clock)
    assert requests(exits, "validation") == [
        ("validation", "exit-1", PHONE), ("validation", "exit-1", OTHER_PHONE)]


# ---------------------------------------------------------------------------
# 2 -- held, not on this case: the case is asked again for the lowered fee
# ---------------------------------------------------------------------------


def test_a_held_validation_asks_the_case_again_and_the_lowered_fee_goes_to_the_reader():
    controller, vend, exits, clock, display = waiting()
    exits.exit_validation_answer = dict(HELD)
    display.give_receipt_phone(PHONE)
    # The fee is due to go to the reader again on this turn: the held claim
    # comes first, and no fee goes out.
    turn(controller, clock, exit_case_module.EXIT_RESEND_SECONDS + 1)
    assert len(requests(exits, "open")) == 1
    assert requests(exits, "pay") == [("pay", "exit-1")], "a fee went out on the held turn"
    # The platform prices the new case with the validation.
    exits.exit_answer = dict(LOWERED_WAITING)
    turn(controller, clock)
    first, second = requests(exits, "open")
    assert second[2] == first[2] == "s-7", "the new case names the same stay"
    assert second[3] == first[3], "with the old case's ID fields"
    assert asked_again(exits)
    controller.retry_cancels()
    assert ("pay_cancel", "exit-1") in exits.exit_requests, "the old payment off the reader"
    assert "exit-1" not in controller._cancels
    assert requests(exits, "pay") == [("pay", "exit-1"), ("pay", "exit-2")]
    assert controller._exit_case.exit_id == "exit-2"
    assert display.shown[-1]["fee"] == LOWERED and display.shown[-1]["validation"] == "held"
    assert vend.vend_count == 0
    # Paid at the lowered fee: the gate opens once, the close names the new case.
    exits.exit_answer = dict(PAID)
    turn(controller, clock)
    assert vend.vend_count == 1
    assert [c["exit_id"] for c in exits.closed] == ["exit-2"]


def test_a_validation_for_the_whole_fee_opens_the_gate():
    controller, vend, exits, clock, display = waiting()
    exits.exit_validation_answer = dict(HELD)
    display.give_receipt_phone(PHONE)
    turn(controller, clock)
    exits.exit_answer = dict(ZERO_FEE)
    turn(controller, clock)
    assert asked_again(exits)
    assert requests(exits, "pay") == [("pay", "exit-1")], "no fee of zero goes to the reader"
    assert vend.vend_count == 1
    [vended] = [e for e in exits.events.values() if e["kind"] == "vended"]
    assert vended["detail"]["exit_id"] == "exit-2"
    for _ in range(3):
        turn(controller, clock)
    assert vend.vend_count == 1, "one settled case, one opening"


# ---------------------------------------------------------------------------
# 3 -- not found: the fee as priced, the phone kept for the receipt
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("outcome", ["not_found", "not_linked", "longer_than_a_day"])
def test_no_validation_leaves_the_fee_and_keeps_the_phone_for_the_receipt(outcome):
    controller, vend, exits, clock, display = waiting()
    exits.exit_validation_answer = {"outcome": outcome}
    display.give_receipt_phone(PHONE)
    turn(controller, clock)
    turn(controller, clock)
    assert len(requests(exits, "open")) == 1 and requests(exits, "supersede") == []
    assert on_the_reader(exits) == {"exit-1"}
    assert display.shown[-1]["fee"] == FEE and display.shown[-1]["validation"] == outcome
    exits.exit_answer = dict(PAID)
    turn(controller, clock)
    assert vend.vend_count == 1
    assert requests(exits, "receipt") == [("receipt", "exit-1", PHONE)]


# ---------------------------------------------------------------------------
# 4 -- a second number asks nothing again
# ---------------------------------------------------------------------------


def test_a_number_typed_once_the_fee_carries_a_validation_is_not_sent():
    controller, vend, exits, clock, display = waiting(answer=LOWERED_WAITING)
    display.give_receipt_phone(OTHER_PHONE)
    turn(controller, clock)
    turn(controller, clock)
    assert requests(exits, "validation") == [], "a number sent for a fee already validated"
    assert len(requests(exits, "open")) == 1 and requests(exits, "supersede") == []
    exits.exit_answer = dict(PAID)
    turn(controller, clock)
    assert requests(exits, "receipt") == [("receipt", "exit-1", OTHER_PHONE)], (
        "the number is the receipt's")


def test_a_second_number_on_the_asked_again_case_is_not_sent():
    controller, _, exits, clock, display = waiting()
    exits.exit_validation_answer = dict(HELD)
    display.give_receipt_phone(PHONE)
    turn(controller, clock)
    exits.exit_answer = dict(LOWERED_WAITING)
    turn(controller, clock)
    assert asked_again(exits)
    display.give_receipt_phone(OTHER_PHONE)
    turn(controller, clock)
    turn(controller, clock)
    assert requests(exits, "validation") == [("validation", "exit-1", PHONE)]
    assert len(requests(exits, "open")) == 2, "a second number opened a case"


def test_held_on_this_case_opens_no_new_case():
    controller, _, exits, clock, display = waiting()
    exits.exit_validation_answer = dict(HELD_HERE)
    display.give_receipt_phone(PHONE)
    for _ in range(3):
        turn(controller, clock)
    assert len(requests(exits, "open")) == 1 and requests(exits, "supersede") == []
    assert not controller._exit_case.validation_ask_again
    assert on_the_reader(exits) == {"exit-1"}


# ---------------------------------------------------------------------------
# 5 -- the card wins
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", ["processing", "requires_capture", "succeeded"])
def test_a_card_being_taken_before_the_ask_again_is_never_asked_again(status):
    """The card is on its way when the claim comes back held: the full fee
    stands, nothing more is asked, and the platform's close gives the claim
    back."""
    controller, vend, exits, clock, display = waiting()
    exits.exit_answer = {**WAITING, "payment": {"status": status}}
    exits.exit_validation_answer = dict(HELD)
    display.give_receipt_phone(PHONE)
    turn(controller, clock)
    assert requests(exits, "validation") == [("validation", "exit-1", PHONE)]
    for _ in range(3):
        turn(controller, clock, 1.0)
    assert len(requests(exits, "open")) == 1 and requests(exits, "supersede") == []
    assert requests(exits, "pay_cancel") == [], "the card being taken was canceled"
    exits.exit_answer = dict(PAID)
    turn(controller, clock)
    assert vend.vend_count == 1 and [c["exit_id"] for c in exits.closed] == ["exit-1"]


def a_platform_waiting_out_a_card(exits, clock, *, fail=None):
    """The platform answers the ask-again 503 `payment_unsettled` (a card being
    authorised on the old case) -- every time, or `fail` times."""
    real = exits.open_exit
    tried = []

    def unsettled(**kwargs):
        if fail is None or len(tried) < fail:
            tried.append(clock.now)
            exits.exit_requests.append(("open", kwargs["event_id"], kwargs.get("session_id"),
                                        dict(kwargs.get("id_fields") or {})))
            raise PlatformUnreachable("HTTP 503", status=503, code="payment_unsettled")
        return real(**kwargs)

    exits.open_exit = unsettled
    return tried


def test_a_card_being_authorised_is_waited_out_then_let_go_telling_nobody():
    controller, vend, exits, clock, display = waiting()
    exits.exit_validation_answer = dict(HELD)
    display.give_receipt_phone(PHONE)
    turn(controller, clock)
    tried = a_platform_waiting_out_a_card(exits, clock)
    for _ in range(40):
        turn(controller, clock, 1.0)
    assert len(tried) == 1 + exit_case_module.EXIT_QR_RETRIES, tried
    gaps = [b - a for a, b in zip(tried, tried[1:], strict=False)]
    assert all(gap >= exit_case_module.EXIT_QR_RETRY_SECONDS for gap in gaps), gaps
    assert {r[1] for r in requests(exits, "open")[1:]} == {requests(exits, "open")[1][1]}, (
        "every try is the same request")
    assert controller._exit_case.exit_id == "exit-1" and vend.vend_count == 0
    assert not controller._exit_case.validation_ask_again
    assert told(exits) == []
    # The case goes on as it was: paid at the full fee, the gate opens.
    exits.exit_answer = dict(PAID)
    turn(controller, clock)
    assert vend.vend_count == 1 and [c["exit_id"] for c in exits.closed] == ["exit-1"]


def test_a_waited_ask_again_goes_through_once_the_platform_takes_it():
    controller, _, exits, clock, display = waiting()
    exits.exit_validation_answer = dict(HELD)
    display.give_receipt_phone(PHONE)
    turn(controller, clock)
    a_platform_waiting_out_a_card(exits, clock, fail=2)
    exits.exit_answer = dict(LOWERED_WAITING)
    for _ in range(6):
        turn(controller, clock, 1.0)
    assert asked_again(exits) and controller._exit_case.exit_id == "exit-2"
    assert ("pay", "exit-2") in exits.exit_requests


def test_a_refused_ask_again_tells_nobody_and_the_case_goes_on():
    controller, vend, exits, clock, display = waiting()
    exits.exit_validation_answer = dict(HELD)
    display.give_receipt_phone(PHONE)
    turn(controller, clock)
    exits.closed_stays.add("s-7")  # the platform refuses the new case: 409
    for _ in range(3):
        turn(controller, clock, 1.0)
    assert len(requests(exits, "open")) == 2, "a refused ask-again was asked again"
    assert controller._exit_case.exit_id == "exit-1"
    assert told(exits) == []


# ---------------------------------------------------------------------------
# 5b -- the close says the reader showed the discounted fee; once per
#        validation; a fee being taken is never lowered; a failure said plainly
# ---------------------------------------------------------------------------

#: The lowered fee as the reader is handed it.
LOWERED_SHOWN = {"fee_minor": LOWERED["fee_minor"], "currency": LOWERED["currency"]}


def test_the_close_says_the_reader_showed_the_discounted_fee():
    controller, vend, exits, clock, display = waiting()
    exits.exit_validation_answer = dict(HELD)
    display.give_receipt_phone(PHONE)
    turn(controller, clock)
    exits.exit_answer = dict(LOWERED_WAITING)
    turn(controller, clock)
    assert ("pay", "exit-2") in exits.exit_requests, "the premise: the lowered fee went out"
    exits.exit_answer = dict(PAID)
    turn(controller, clock)
    assert vend.vend_count == 1
    [close] = exits.closed
    assert close["exit_id"] == "exit-2"
    assert close.get("reader_shown") == LOWERED_SHOWN, (
        "the close does not say the reader showed the discounted fee")


@pytest.mark.parametrize("sent", [False, "unknown"])
def test_a_lowered_fee_the_reader_did_not_take_is_not_reported_shown(sent):
    """The platform says the lowered fee was not handed to the reader, or
    cannot say: the close carries no discounted `reader_shown`."""
    controller, vend, exits, clock, display = waiting()
    exits.exit_validation_answer = dict(HELD)
    display.give_receipt_phone(PHONE)
    turn(controller, clock)
    exits.exit_pay_sent = sent
    exits.exit_answer = dict(LOWERED_WAITING)
    turn(controller, clock)
    assert ("pay", "exit-2") in exits.exit_requests, "the premise: the lowered fee was asked"
    exits.exit_answer = dict(PAID)
    turn(controller, clock)
    assert vend.vend_count == 1
    [close] = exits.closed
    assert close["exit_id"] == "exit-2" and "reader_shown" not in close, (
        "a fee the reader did not take was reported shown")


def test_the_readers_own_seal_goes_ahead_of_the_cases_figure():
    """A screen that sealed a figure for the stay: that figure rides the
    close, not the case's."""
    controller, vend, exits, clock, display = waiting()
    sealed = {"fee_minor": 123, "currency": "USD"}
    controller._reader_shown = lambda exit_pricing: {"reader_shown": dict(sealed)}
    exits.exit_validation_answer = dict(HELD)
    display.give_receipt_phone(PHONE)
    turn(controller, clock)
    exits.exit_answer = dict(LOWERED_WAITING)
    turn(controller, clock)
    exits.exit_answer = dict(PAID)
    turn(controller, clock)
    assert vend.vend_count == 1
    [close] = exits.closed
    assert close.get("reader_shown") == sealed, "the case's figure went ahead of the seal"


def test_a_fee_without_the_line_drops_a_kept_discounted_figure():
    """The same case later answers a fee without the validation line, and the
    reader takes it: the kept discounted figure goes, and the close carries
    none."""
    controller, vend, exits, clock, display = waiting()
    exits.exit_validation_answer = dict(HELD)
    display.give_receipt_phone(PHONE)
    turn(controller, clock)
    exits.exit_answer = dict(LOWERED_WAITING)
    turn(controller, clock)
    assert controller._validated_on_reader.get("exit-2") == LOWERED_SHOWN, "the premise"
    exits.exit_answer = dict(WAITING)
    turn(controller, clock, exit_case_module.EXIT_RESEND_SECONDS + 1)
    assert "exit-2" not in controller._validated_on_reader
    exits.exit_answer = dict(PAID)
    turn(controller, clock)
    assert vend.vend_count == 1
    assert "reader_shown" not in exits.closed[-1]


def test_a_fee_as_priced_is_not_reported_as_a_discounted_one():
    """No validation on the fee: the close carries no figure from the case,
    so the platform keeps nothing it should not."""
    controller, vend, exits, clock, display = waiting()
    exits.exit_answer = dict(PAID)
    turn(controller, clock)
    assert vend.vend_count == 1
    [close] = exits.closed
    assert "reader_shown" not in close


def test_a_validation_asks_the_case_again_once():
    """The new case's fee does not carry the line (the platform priced it
    without), and a second number comes back held again: nothing is asked
    again, and that number is the receipt's only."""
    controller, _, exits, clock, display = waiting()
    exits.exit_validation_answer = dict(HELD)
    display.give_receipt_phone(PHONE)
    turn(controller, clock)
    exits.exit_answer = dict(WAITING)  # priced again, but no validation line
    turn(controller, clock)
    assert asked_again(exits)
    assert controller._exit_case.exit_id == "exit-2"
    display.give_receipt_phone(OTHER_PHONE)
    for _ in range(4):
        turn(controller, clock, 1.0)
    assert requests(exits, "validation") == [("validation", "exit-1", PHONE)], (
        "a number was claimed on a case a validation already asked again")
    assert len(requests(exits, "open")) == 2 and len(requests(exits, "supersede")) == 1, (
        "the case was asked again twice")


def test_the_asked_again_case_is_never_asked_again_for_a_validation():
    """The guard behind the claim's: a held answer on the new case, set by
    hand, still asks nothing again."""
    controller, _, exits, clock, display = waiting()
    exits.exit_validation_answer = dict(HELD)
    display.give_receipt_phone(PHONE)
    turn(controller, clock)
    exits.exit_answer = dict(WAITING)
    turn(controller, clock)
    fresh = controller._exit_case
    assert fresh.exit_id == "exit-2"
    fresh.validation_ask_again = True
    for _ in range(3):
        turn(controller, clock, 1.0)
    assert len(requests(exits, "open")) == 2 and len(requests(exits, "supersede")) == 1, (
        "the case was asked again twice")
    assert not fresh.validation_ask_again


@pytest.mark.parametrize("status", ["processing", "requires_capture", "succeeded"])
def test_a_held_claim_on_a_fee_being_taken_is_not_put_on_the_fee(status):
    controller, vend, exits, clock, display = waiting()
    exits.exit_answer = {**WAITING, "payment": {"status": status}}
    exits.exit_validation_answer = dict(HELD)
    display.give_receipt_phone(PHONE)
    turn(controller, clock)
    case = controller._exit_case
    assert not case.validation_ask_again, "a fee being taken was set to be lowered"
    assert case.validation_not_applied and case.view().get("validation_not_applied") is True


def test_a_card_taken_while_the_ask_again_waits_is_never_lowered():
    """Held on an open fee; the ask-again waits out a 503, and meanwhile the
    card is taken on the old case: the ask-again is not tried again, and the
    close carries no discounted figure."""
    controller, vend, exits, clock, display = waiting()
    exits.exit_validation_answer = dict(HELD)
    display.give_receipt_phone(PHONE)
    turn(controller, clock)
    tried = a_platform_waiting_out_a_card(exits, clock, fail=1)
    turn(controller, clock, 1.0)
    assert len(tried) == 1, "the premise: the first ask-again waited"
    exits.exit_answer = {**WAITING, "payment": {"status": "processing"}}
    for _ in range(6):
        turn(controller, clock, 1.0)
    assert requests(exits, "supersede") == [], "a fee being taken was lowered"
    assert controller._exit_case.exit_id == "exit-1"
    assert controller._exit_case.validation_not_applied
    exits.exit_answer = dict(PAID)
    turn(controller, clock)
    assert vend.vend_count == 1
    [close] = exits.closed
    assert close["exit_id"] == "exit-1" and "reader_shown" not in close


@pytest.mark.parametrize("how", ["refused", "let_go"])
def test_a_failed_ask_again_keeps_the_fee_and_says_so_plainly(how, caplog):
    caplog.set_level(logging.DEBUG)
    controller, vend, exits, clock, display = waiting()
    exits.exit_validation_answer = dict(HELD)
    display.give_receipt_phone(PHONE)
    turn(controller, clock)
    if how == "refused":
        exits.closed_stays.add("s-7")
    else:
        a_platform_waiting_out_a_card(exits, clock)
    for _ in range(40):
        turn(controller, clock, 1.0)
    case = controller._exit_case
    assert case.exit_id == "exit-1" and not case.validation_ask_again
    assert case.validation_not_applied
    assert display.shown[-1]["fee"] == FEE, "the fee as priced is not what is shown"
    assert display.shown[-1].get("validation_not_applied") is True
    warned = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert any("not on the fee" in m and "stays as priced" in m for m in warned), warned
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert PHONE not in text and DIGITS not in text
    assert told(exits) == []
    exits.exit_answer = dict(PAID)
    turn(controller, clock)
    assert vend.vend_count == 1
    assert "reader_shown" not in exits.closed[-1]


# ---------------------------------------------------------------------------
# 6 -- one phone, both uses
# ---------------------------------------------------------------------------


def test_the_receipt_goes_to_the_number_that_got_the_validation():
    controller, _, exits, clock, display = waiting()
    exits.exit_validation_answer = dict(HELD)
    display.give_receipt_phone(PHONE)
    turn(controller, clock)
    exits.exit_answer = dict(LOWERED_WAITING)
    turn(controller, clock)
    exits.exit_answer = dict(PAID)
    turn(controller, clock)
    assert requests(exits, "receipt") == [("receipt", "exit-2", PHONE)]


def test_the_receipt_goes_to_the_validated_number_ahead_of_a_later_one():
    """A second number typed on the asked-again case is not sent for a
    validation; the receipt still goes to the number that got it."""
    controller, _, exits, clock, display = waiting()
    exits.exit_validation_answer = dict(HELD)
    display.give_receipt_phone(PHONE)
    turn(controller, clock)
    exits.exit_answer = dict(LOWERED_WAITING)
    turn(controller, clock)
    assert asked_again(exits)
    display.give_receipt_phone(OTHER_PHONE)
    turn(controller, clock)
    assert controller._exit_case.typed_phone == OTHER_PHONE, "the premise: the later number read"
    exits.exit_answer = dict(PAID)
    turn(controller, clock)
    assert requests(exits, "receipt") == [("receipt", "exit-2", PHONE)]


def test_a_phone_typed_after_paying_is_for_the_receipt_only():
    controller, vend, exits, clock, display = waiting()
    exits.exit_validation_answer = dict(HELD)
    exits.exit_answer = dict(PAID)
    turn(controller, clock)
    assert vend.vend_count == 1
    display.give_receipt_phone(PHONE)
    turn(controller, clock)
    controller.run_once()
    assert requests(exits, "validation") == [], "a phone typed after paying was claimed"
    assert len(requests(exits, "open")) == 1


# ---------------------------------------------------------------------------
# 6b -- a case a person has taken claims nothing and is asked nothing again
# ---------------------------------------------------------------------------


def test_a_number_typed_as_a_person_takes_the_case_is_not_claimed():
    """The race: a person opens while the case's step asks the platform how it
    stands, and the driver types a number on the keypad just after. The step
    that follows claims nothing for a case the person has taken."""
    controller, vend, exits, clock, display = waiting()
    service = LaneService(controller)
    exits.exit_validation_answer = dict(HELD)
    real = exits.get_exit

    def person_opens_then_a_number_is_typed(exit_id):
        worker = threading.Thread(target=lambda: person_opens(service, controller))
        worker.start()
        worker.join(10)
        display.give_receipt_phone(PHONE)
        return real(exit_id)

    exits.get_exit = person_opens_then_a_number_is_typed
    turn(controller, clock)
    assert vend.vend_count == 1, "the premise: the person let the car out"
    assert requests(exits, "validation") == [], "a number was claimed for a case a person took"
    assert len(requests(exits, "open")) == 1 and requests(exits, "supersede") == []


def test_a_case_a_person_has_taken_is_never_asked_again():
    """Taking a case clears it from the lane under the same lock, so this
    guard stands behind that one: should taking ever leave the case in place,
    a held validation still asks nothing again for a car a person let out.
    The state is set by hand for that reason."""
    controller, _, exits, clock, display = waiting()
    exits.exit_validation_answer = dict(HELD)
    display.give_receipt_phone(PHONE)
    turn(controller, clock)
    case = controller._exit_case
    assert case.validation_ask_again, "the premise: the case is to be asked again"
    exits.exit_answer = dict(LOWERED_WAITING)
    case.taken = True
    controller._validation_asks_case_again(case)
    assert len(requests(exits, "open")) == 1 and requests(exits, "supersede") == []
    assert controller._exit_case is case


# ---------------------------------------------------------------------------
# 7 -- the number is kept nowhere
# ---------------------------------------------------------------------------


def a_lane_on_disk(tmp_path, display):
    """`an_exit`, its outbox on disk."""
    held = None  # a lane holding no register: no car is covered
    rules = a_platform(gp=held, stays=[("s-7", "TRNS-7", ENTRY)])
    exits = FakePlatform()
    exits.reject_close_without_open = False
    exits.exit_answer = dict(WAITING)
    clock = Clock()
    vend = RecordingVendOutput()
    path = tmp_path / "lane" / "decision-cache.outbox.sqlite"
    events = EventQueue(PlatformTransport(exits), store=OutboxStore(path))
    controller = LaneController(
        a_config(), loop=SimulatedLoopInput(arrivals=1), camera=CannedCameraFeed(), vend=vend,
        identifier=StubVehicleIdentifier([VehicleIdentity(
            plate="TRNS-7", plate_region="FL", make=None, model=None, color=None,
            confidence=0.99)]),
        cache=a_cache(rules), events=events, clock=clock, exits=exits, exit_display=display)
    return controller, vend, exits, clock, events


def test_the_number_is_in_no_event_outbox_line_log_line_or_file(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    display = SimulatedExitDisplay()
    controller, vend, exits, clock, events = a_lane_on_disk(tmp_path, display)
    controller.run_once()
    exits.exit_validation_answer = dict(HELD)
    display.give_receipt_phone(PHONE)
    turn(controller, clock)
    case = controller._exit_case
    assert PHONE not in repr(case) and DIGITS not in repr(case)
    exits.exit_answer = dict(LOWERED_WAITING)
    turn(controller, clock)
    assert asked_again(exits), "the cancel and the new case were written"
    exits.exit_answer = dict(PAID)
    turn(controller, clock)
    assert vend.vend_count == 1
    controller.retry_cancels()
    events.flush()
    assert events.wait_written(5)
    # CONTROL: the number did reach the platform, in the two direct calls.
    assert ("validation", "exit-1", PHONE) in exits.exit_requests
    assert ("receipt", "exit-2", PHONE) in exits.exit_requests
    sent = json.dumps([list(exits.events.values()), exits.closed, list(exits.pictures.values())],
                      default=str)
    assert "vended" in sent, "the scan read the lane's events"
    written = b"".join(p.read_bytes() for p in tmp_path.rglob("*") if p.is_file())
    assert written, "the scan read the outbox on disk"
    for planted in (PHONE, DIGITS, "555-0143"):
        assert planted not in sent, f"{planted} in an event or close"
        assert planted.encode() not in written, f"{planted} in a file"
        assert planted not in caplog.text, f"{planted} in a log line"
    # CONTROL: the log does carry the lane's words about the validation.
    assert "validation" in caplog.text


# ---------------------------------------------------------------------------
# 8 -- out of reach, refused, too many tries: the fee as priced
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("refusal", ["UNREACHABLE", "exit_settled", "nothing_to_discount",
                                     "stay_not_open", "too_many_phone_tries"])
def test_a_claim_that_fails_leaves_the_fee_as_priced_and_queues_nothing(refusal):
    controller, vend, exits, clock, display = waiting()
    exits.exit_validation_refusal = refusal
    display.give_receipt_phone(PHONE)
    for _ in range(4):
        turn(controller, clock)
    assert requests(exits, "validation") == [("validation", "exit-1", PHONE)], "asked again"
    assert len(requests(exits, "open")) == 1 and requests(exits, "supersede") == []
    assert on_the_reader(exits) == {"exit-1"}
    assert display.shown[-1]["fee"] == FEE and "validation" not in display.shown[-1]
    assert len(controller._cancels) == 0
    controller.events.flush()
    kinds = {e["kind"] for e in exits.events.values()}
    assert not any("validation" in kind for kind in kinds), kinds
    assert told(exits) == []
    exits.exit_answer = dict(PAID)
    turn(controller, clock)
    assert vend.vend_count == 1
    assert requests(exits, "receipt") == [("receipt", "exit-1", PHONE)], "kept for the receipt"


# ---------------------------------------------------------------------------
# The call itself, through the real client
# ---------------------------------------------------------------------------


def a_client(answers):
    """A `PlatformClient` whose platform answers `(status, body)` in turn."""
    seen = []

    class Answer:
        def __init__(self, body):
            self._body = body

        def read(self):
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def opener(request, timeout):
        seen.append((request.get_method(), request.full_url, json.loads(request.data)))
        status, body = answers.pop(0)
        if status >= 400:
            raise urllib.error.HTTPError(request.full_url, status, "refused", {},
                                         io.BytesIO(json.dumps(body).encode()))
        return Answer(json.dumps(body).encode())

    return PlatformClient("http://platform.test", "tok", opener=opener), seen


def test_the_client_claims_on_the_cases_own_route_with_the_number_in_the_body_only():
    client, seen = a_client([(200, {"validation": {"outcome": "held", "on_this_case": False}})])
    assert client.exit_validation("e 1", PHONE) == {"outcome": "held", "on_this_case": False}
    assert seen == [("POST", "http://platform.test/api/v1/lane/exits/e%201/validation",
                     {"phone": PHONE})]


@pytest.mark.parametrize("status, code", [(409, "exit_settled"), (429, "too_many_phone_tries")])
def test_the_client_reads_a_refused_claim_by_its_name(status, code):
    client, _ = a_client([(status, {"error": "refused", "code": code})])
    with pytest.raises(PlatformRejected) as refused:
        client.exit_validation("exit-1", PHONE)
    assert (refused.value.status, refused.value.code) == (status, code)
    assert PHONE not in str(refused.value)


@pytest.mark.parametrize("body", [{}, {"validation": None}, {"validation": {"outcome": 1}}],
                         ids=["none", "null", "not-text"])
def test_an_answer_without_an_outcome_is_a_refusal_not_a_guess(body):
    client, _ = a_client([(200, body)])
    with pytest.raises(PlatformRejected):
        client.exit_validation("exit-1", PHONE)
