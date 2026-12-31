"""What the exit tests build their lanes from: the garage's plans, its clock,
a platform serving them, a cache loaded from it, and an exit lane. Shared by
the exit suites. `a_platform(gp=..., mb=...)` attaches registers only where
the coverage check's own test helpers are there; without them they are
accepted and not attached.
"""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from fake_platform import FakePlatform
from lane_controller import CameraConfig, DecisionCache, GateConfig, LaneConfig
from lane_controller.controller import LaneController
from lane_controller.events import EventQueue
from lane_controller.interfaces import VehicleIdentity
from lane_controller.simulated import (
    CannedCameraFeed,
    RecordingVendOutput,
    SimulatedLoopInput,
    StubVehicleIdentifier,
)

PLAN = json.loads((Path(__file__).resolve().parent / "documents" / "flat_plan.json").read_text())
#: The keys the tests hold a module's register under. The platform's own keys
#: where the coverage check is attached; any key does for the rest, which only
#: keep, restore or drop a register.
REGISTER_KEY = "a_module"
OTHER_REGISTER_KEY = "another_module"

NEW_YORK = "America/New_York"
#: 2026-06-10 14:00 New York = 18:00 UTC. A day the fixtures' passes cover.
NOW = datetime(2026, 6, 10, 14, 0, tzinfo=ZoneInfo(NEW_YORK)).timestamp()
TODAY = date(2026, 6, 10)


def a_config(**overrides) -> LaneConfig:
    fields = dict(
        lane_id="lane-exit",
        site_id="site-exit",
        camera=CameraConfig(camera_id="sim-cam", rtsp_url="", frames_per_read=1),
        gate=GateConfig(),
        direction="exit",
    )
    fields.update(overrides)
    return LaneConfig(**fields)


#: This exit lane's id as the platform names it (`lane_id` in /lane/rules).
PLATFORM_LANE = "lane-uuid-exit-a"


def a_platform(*, gp=None, mb=None, stays=(), timezone=NEW_YORK, lane_id=PLATFORM_LANE):
    platform = FakePlatform()
    platform.rate_plans = [PLAN]
    platform.timezone = timezone
    original = FakePlatform.get_rules

    def get_rules():
        payload = original(platform)
        payload["timezone"] = timezone
        if lane_id is not None:
            payload["lane_id"] = lane_id
        return payload

    platform.get_rules = get_rules
    for session_id, plate, entry_at in stays:
        stay = platform.stay_opened(session_id, plate=plate)
        stay["entry_at"] = entry_at
    return platform


def a_cache(platform, *, now=None) -> DecisionCache:
    """Refreshed NOW on the wall clock (the lane's `decide` judges staleness on
    it), unless a test says when; the decision's own clock is `NOW`, June
    2026, which is the day the fixtures' passes cover."""
    cache = DecisionCache(max_age_seconds=3600)
    cache.load_payload(platform.get_rules(), now=now)
    return cache


ENTRY = "2026-06-10T15:30:00+00:00"  # 2.5 h before NOW (18:00 UTC): three hourly periods at 300


def lane(
    cache, plate, *, direction="exit", confidence=0.99, transport=None, identifier=None, clock=None,
    exits=None,
):
    """An exit lane; its cases go to `exits`, by default a platform that
    settles every case at once (paid)."""
    identity = VehicleIdentity(plate=plate, plate_region="FL", make=None, model=None, color=None,
                               confidence=confidence)
    vend = RecordingVendOutput()
    controller = LaneController(
        a_config(direction=direction),
        loop=SimulatedLoopInput(arrivals=1),
        camera=CannedCameraFeed(),
        vend=vend,
        identifier=identifier or StubVehicleIdentifier([identity]),
        cache=cache,
        events=EventQueue(transport) if transport else EventQueue(),
        clock=clock or (lambda: NOW),
        exits=exits if exits is not None else FakePlatform(),
    )
    return controller, vend


def recorded(controller, kind):
    return [e for e in controller.events._log if e.kind == kind]
