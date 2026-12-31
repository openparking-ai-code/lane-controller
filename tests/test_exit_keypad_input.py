"""What a driver types at the exit keypad belongs to that driver's case only.

The exit display's two inputs -- a phone for a text receipt, and the driver's
entry time -- are polled. A display driver may keep what was typed until it is
read, so the lane drains and throws both away whenever a case ends (let out,
taken by a person, dropped) and whenever a new car arrives. A phone typed for
one car never receives the next driver's receipt, and an entry time typed for
one car is never sent as the next car's word.

These tests use a display that KEEPS input across cases (it does not reset on
`show_exit(None)`, which the interface asks of it), so what they show is the
lane's own drain.
"""

from __future__ import annotations

from exit_world import ENTRY, a_cache, a_config, a_platform
from fake_platform import FakePlatform
from lane_controller import EventQueue, LaneController, VehicleIdentity
from lane_controller.exit_case import EXIT_LEFT_SECONDS
from lane_controller.service import LaneService
from lane_controller.simulated import (
    CannedCameraFeed,
    RecordingVendOutput,
    SimulatedLoopInput,
    StubVehicleIdentifier,
)
from lane_controller.sync import PlatformTransport
from test_exit_case import PAID, PAYMENT, Clock, person_opens

# isort: off
# isort: on

#: Made-up values: a reserved fictional number and a time in the stays' past.
FIRST_DRIVERS_PHONE = "+15555550188"
FIRST_DRIVERS_ENTRY = "2026-06-10T09:00:00-04:00"
WORD = {"settled": False, "needs": "driver_word"}


class KeepsInputDisplay:
    """An exit display whose keypad keeps what was typed until it is read,
    across cases: the driver the lane must be safe with."""

    def __init__(self) -> None:
        self.shown: list = []
        self._phone: str | None = None
        self._entry: str | None = None

    def show_exit(self, view):
        self.shown.append(view)  # and keeps whatever was typed

    def entry_time(self):
        given, self._entry = self._entry, None
        return given

    def receipt_phone(self):
        given, self._phone = self._phone, None
        return given

    def type_phone(self, phone: str) -> None:
        self._phone = phone

    def type_entry(self, entry_at: str) -> None:
        self._entry = entry_at


def a_pass_register():
    """A pass register beside the two cars, where the coverage check is
    attached; none without it. Neither car is on it."""
    return None


def two_cars_at_one_exit(display):
    """An exit lane two cars arrive at, one after the other, each a case."""
    rules = a_platform(gp=a_pass_register(),
                       stays=[("s-7", "TRNS-7", ENTRY), ("s-8", "TRNS-8", ENTRY)])
    exits = FakePlatform()
    exits.reject_close_without_open = False
    exits.exit_answer = dict(PAYMENT)
    clock = Clock()
    vend = RecordingVendOutput()
    controller = LaneController(
        a_config(), loop=SimulatedLoopInput(arrivals=2), camera=CannedCameraFeed(), vend=vend,
        identifier=StubVehicleIdentifier([
            VehicleIdentity(plate=p, plate_region="FL", make=None, model=None, color=None,
                            confidence=0.99)
            for p in ("TRNS-7", "TRNS-8")]),
        cache=a_cache(rules), events=EventQueue(PlatformTransport(exits)), clock=clock,
        exits=exits, exit_display=display)
    return controller, vend, exits, clock


def receipts(exits):
    return [r for r in exits.exit_requests if r[0] == "receipt"]


def words(exits):
    return [r for r in exits.exit_requests if r[0] == "word"]


def the_second_car_pays(controller, exits, clock):
    controller.run_once()
    assert controller._exit_case is not None and controller._exit_case.exit_id == "exit-2"
    exits.exit_answer = dict(PAID)
    clock.tick()
    controller.observe_exit_case()


def test_a_phone_typed_for_a_car_a_person_let_out_never_gets_the_next_receipt():
    display = KeepsInputDisplay()
    controller, vend, exits, clock = two_cars_at_one_exit(display)
    controller.run_once()
    display.type_phone(FIRST_DRIVERS_PHONE)
    # The first car's card is declined; a person lets it out. Its phone was
    # never read: no receipt for an unpaid case.
    status, _ = person_opens(LaneService(controller), controller)
    assert status == 202 and vend.vend_count == 1
    the_second_car_pays(controller, exits, clock)
    assert vend.vend_count == 2, "the premise: the second car paid and was let out"
    assert receipts(exits) == [], "the second driver's receipt went to the first driver's phone"


def test_a_phone_typed_for_a_car_that_left_never_gets_the_next_receipt():
    display = KeepsInputDisplay()
    controller, vend, exits, clock = two_cars_at_one_exit(display)
    controller.run_once()
    display.type_phone(FIRST_DRIVERS_PHONE)
    controller.loop.clear()
    clock.tick()
    controller.observe_exit_case()
    clock.tick(EXIT_LEFT_SECONDS)
    controller.observe_exit_case()
    assert controller._exit_case is None, "the premise: the first car's case was dropped"
    the_second_car_pays(controller, exits, clock)
    assert vend.vend_count == 1
    assert receipts(exits) == [], "the second driver's receipt went to the first driver's phone"


def test_a_phone_typed_after_a_case_ended_is_not_read_for_the_next_car():
    """Typed between two cars -- the first already let out -- and the next
    car's arrival drains it."""
    display = KeepsInputDisplay()
    controller, vend, exits, clock = two_cars_at_one_exit(display)
    controller.run_once()
    exits.exit_answer = dict(PAID)
    clock.tick()
    controller.observe_exit_case()
    assert vend.vend_count == 1 and receipts(exits) == []
    display.type_phone(FIRST_DRIVERS_PHONE)
    exits.exit_answer = dict(PAYMENT)
    the_second_car_pays(controller, exits, clock)
    assert vend.vend_count == 2
    assert receipts(exits) == []


def test_an_entry_time_typed_for_one_car_is_never_the_next_cars_word():
    display = KeepsInputDisplay()
    controller, vend, exits, clock = two_cars_at_one_exit(display)
    controller.run_once()
    # Typed while the first case waited for a card, never read: that case
    # needed no word.
    display.type_entry(FIRST_DRIVERS_ENTRY)
    controller.loop.clear()
    clock.tick()
    controller.observe_exit_case()
    clock.tick(EXIT_LEFT_SECONDS)
    controller.observe_exit_case()
    # The second car's case needs the driver's word.
    exits.exit_answer = dict(WORD)
    controller.run_once()
    clock.tick()
    controller.observe_exit_case()
    assert words(exits) == [], "the first driver's entry time was sent as the second car's"


def test_the_control_the_drivers_own_input_still_reaches_their_own_case():
    display = KeepsInputDisplay()
    controller, vend, exits, clock = two_cars_at_one_exit(display)
    controller.run_once()
    display.type_phone(FIRST_DRIVERS_PHONE)
    exits.exit_answer = dict(PAID)
    clock.tick()
    controller.observe_exit_case()
    assert receipts(exits) == [("receipt", "exit-1", FIRST_DRIVERS_PHONE)]
    exits.exit_answer = dict(WORD)
    controller.run_once()
    display.type_entry(FIRST_DRIVERS_ENTRY)
    clock.tick()
    controller.observe_exit_case()
    assert words(exits) == [("word", "exit-2", FIRST_DRIVERS_ENTRY)]
