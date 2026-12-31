"""A car still listed as parked cannot go in.

With `[lane] listed_as_parked_check` on, an ENTRY refuses a car whose plate (read
at the lane's confidence) has an open stay in the lane's copy AND whose look the
identity service says is that stay's entry look: DENY, reason `listed_as_parked`,
the gate shut, never a refusal a QR may open. Nothing is refused on this ground
when the car has no look, the stay has none, the comparison says another car or
fails, the copy is older than its age (offline, the copy may not know the car
left), or the plate is below the confidence. Off, nothing changes.
`scripts/listed_as_parked_fail_control.py` breaks each guarantee here.
"""

from __future__ import annotations

import time
from dataclasses import replace

import pytest

from fake_platform import FakePlatform
from lane_controller import VehicleIdentity
from lane_controller.config import LaneConfig
from lane_controller.decision import Outcome, qr_may_open
from lane_controller.events import SESSION_KINDS
from lane_controller.sync import (
    LISTED_AS_PARKED_REFUSAL,
    REASON_LISTED_AS_PARKED,
    PlatformTransport,
)
from test_config import EXAMPLE, edited
from test_unadmitted import build

PLATE = "TST-0000"
CAR = VehicleIdentity(plate=PLATE, confidence=0.97, presence=True, descriptor="d:this-car")


class Matcher:
    def __init__(self, answer="s-1", fails=False):
        self.answer, self.fails, self.asked = answer, fails, []

    def match(self, descriptor, candidates):
        self.asked.append((descriptor, candidates))
        if self.fails:
            raise RuntimeError("the identity service did not answer")
        return self.answer


def an_entry(identity=CAR, *, entry_descriptor="d:entry-look", matcher=None, on=True,
             age=0.0, direction="entry", transport=None):
    controller, vend, _ = build(direction=direction, identities=[identity], closing_loops=0,
                                transport=transport)
    stay = {"session_id": "s-1", "plate": PLATE, "entry_at": "2026-11-28T10:00:00+00:00",
            "open": True}
    if entry_descriptor is not None:
        stay["entry_descriptor"] = entry_descriptor
    controller.cache.replace_stays([stay], "c-1", now=time.time() - age)
    controller.config = replace(controller.config, listed_as_parked_check=on)
    controller.banned_matcher = matcher if matcher is not None else Matcher()
    return controller, vend


def test_a_car_still_listed_as_parked_is_refused_and_no_qr_opens_it():
    controller, vend = an_entry()
    decision = controller.run_once()
    assert decision.outcome is Outcome.DENY and decision.reason == REASON_LISTED_AS_PARKED
    assert vend.vend_count == 0
    assert qr_may_open(decision, "entry") is False
    assert controller.banned_matcher.asked == [
        ("d:this-car", [{"id": "s-1", "descriptor": "d:entry-look"}])
    ]


@pytest.mark.parametrize("why, kwargs", [
    ("the car has no look read", dict(identity=replace(CAR, descriptor=None))),
    ("the stay has no entry look", dict(entry_descriptor=None)),
    ("the comparison says another car", dict(matcher=Matcher(answer=None))),
    ("the comparison fails", dict(matcher=Matcher(fails=True))),
    ("the copy is older than its age", dict(age=901.0)),
    ("the copy's stamp is in the future", dict(age=-60.0)),
    ("the check is off", dict(on=False)),
])
def test_nothing_is_refused_on_this_ground_when(why, kwargs):
    controller, _ = an_entry(**kwargs)
    decision = controller.run_once()
    assert decision.reason != REASON_LISTED_AS_PARKED, why


def test_a_plate_below_the_confidence_is_never_taken_as_the_stays_plate():
    """Asked of the rule itself: such a car is decided another way at most
    lanes, and the rule must not refuse it wherever it is asked."""
    controller, _ = an_entry()
    assert controller._listed_as_parked(replace(CAR, confidence=0.40)) is None
    assert controller._listed_as_parked(CAR) == "s-1", "the control: read at the confidence"


def test_an_exit_lane_never_refuses_on_this_ground():
    controller, _ = an_entry(direction="exit")
    assert controller._listed_as_parked(CAR) is None


def test_the_check_is_off_by_default_and_the_copy_age_is_published():
    assert LaneConfig.__dataclass_fields__["listed_as_parked_check"].default is False
    config = LaneConfig.from_file(EXAMPLE)
    assert config.listed_as_parked_check is False
    assert config.listed_as_parked_copy_max_age_s == 900.0


# --- the refusal reaches the platform (the platform's listed-as-parked route) ---------


def reported(controller) -> list:
    return [e for e in controller.events._queue if e.kind == LISTED_AS_PARKED_REFUSAL]


def test_the_refusal_goes_to_the_platform_naming_the_visit_and_its_pictures():
    platform = FakePlatform()
    controller, _ = an_entry(transport=PlatformTransport(platform))
    controller.run_once()
    controller.events.flush()
    [body] = platform.listed_as_parked.values()
    assert set(body) == {"event_id", "occurred_at", "session_id", "pictures"}
    assert body["session_id"] == "s-1"
    assert body["pictures"] and all(
        set(p) == {"picture_ref", "taken_at", "side"} for p in body["pictures"])
    assert LISTED_AS_PARKED_REFUSAL in SESSION_KINDS, "outbox only: it names a visit"
    assert body["event_id"] not in platform.events, "never a log event"


def test_the_refusal_is_recorded_once_in_the_outbox():
    controller, _ = an_entry()
    controller.run_once()
    [event] = reported(controller)
    assert event.detail["session_id"] == "s-1" and "pictures" in event.detail


def test_a_car_not_refused_on_this_ground_is_never_reported():
    controller, _ = an_entry(matcher=Matcher(answer=None))
    controller.run_once()
    assert reported(controller) == []


@pytest.mark.parametrize("text", [
    "listed_as_parked_copy_max_age_s = 0", "listed_as_parked_copy_max_age_s = -1",
    "listed_as_parked_copy_max_age_s = nan", "listed_as_parked_copy_max_age_s = inf",
])
def test_the_copy_age_is_a_real_positive_number_of_seconds(tmp_path, text):
    path = edited(tmp_path, r"^listed_as_parked_copy_max_age_s\b", text)
    with pytest.raises(ValueError, match="listed_as_parked_copy_max_age_s"):
        LaneConfig.from_file(path)


# --- one refusal, one report ---------------------------------------------


def rearming(identities, transport=None):
    """An entry where each car in `identities` arms in turn."""
    from lane_controller.simulated import SimulatedLoopInput, StubVehicleIdentifier

    controller, vend = an_entry(transport=transport)
    controller.identifier = StubVehicleIdentifier(list(identities))

    def arm():
        controller.loop = SimulatedLoopInput(arrivals=1)
        return controller.run_once()

    return controller, arm


def test_a_re_arm_of_the_same_refused_car_is_the_same_report_under_the_same_event():
    # Still in the outbox: the re-arm adds nothing to it.
    controller, arm = rearming([CAR, CAR])
    assert arm().reason == REASON_LISTED_AS_PARKED
    assert arm().reason == REASON_LISTED_AS_PARKED
    assert len(reported(controller)) == 1
    # Already taken: sent again under the same event id, one row at the platform.
    sent: list = []
    platform = FakePlatform()
    original = platform.post_listed_as_parked
    platform.post_listed_as_parked = lambda body: sent.append(body["event_id"]) or original(body)
    controller, arm = rearming([CAR, CAR, CAR], PlatformTransport(platform))
    for _ in range(3):
        assert arm().reason == REASON_LISTED_AS_PARKED
        controller.events.flush()
    assert len(sent) == 3 and len(set(sent)) == 1, "one event id for the one refusal"
    assert len(platform.listed_as_parked) == 1, "one refusal, one exception row, one alert"


def test_another_arrival_in_between_ends_the_episode():
    other = replace(CAR, plate="TST-9999", descriptor="d:another-car")
    platform = FakePlatform()
    controller, arm = rearming([CAR, other, CAR], PlatformTransport(platform))
    arm()
    controller.events.flush()
    assert arm().reason != REASON_LISTED_AS_PARKED
    arm()
    controller.events.flush()
    assert len(platform.listed_as_parked) == 2, "a new episode is a new report"


def test_the_copys_age_is_read_on_the_lanes_own_clock():
    controller, _ = an_entry()
    controller.cache.replace_stays(
        [{"session_id": "s-1", "plate": PLATE, "entry_at": "2026-11-28T10:00:00+00:00",
          "open": True, "entry_descriptor": "d:entry-look"}], "c-2", now=1_000.0)
    controller._clock = lambda: 1_010.0
    assert controller._listed_as_parked(CAR) == "s-1", "young on the lane's clock"
    controller._clock = lambda: 1_000.0 + 901.0
    assert controller._listed_as_parked(CAR) is None, "the control: old on the lane's clock"
