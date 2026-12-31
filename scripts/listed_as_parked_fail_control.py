#!/usr/bin/env python3
"""The control for the "listed as parked" refusal at an entry.

Runs `tests/test_listed_as_parked.py` once intact, where it must pass, and once
for each break below, where it must FAIL.

  never_refused      a car still listed as parked goes in
  plate_alone        an open stay under the plate refuses the car whatever its look
  stale_copy_refuses a copy past its age still refuses
  failure_refuses    a comparison that fails refuses the car
  qr_may_open_it     a registration QR may open the refusal
  unsure_plate       a plate below the lane's confidence is taken as the plate
  unreported         the refusal never reaches the platform: no row, no alert
  visit_unnamed      the report leaves out the visit the car matched
  future_is_fresh    a refresh stamp in the future reads as a fresh copy
  any_copy_age       the copy age is taken whatever it is (0, negative, nan)
  new_event_per_arm  each re-arm of the same refused car is a new report
  wall_clock_age     the copy's age is read on the wall clock, not the lane's
"""

from __future__ import annotations

import sys

from _control import intact, judge, run

SUITE = ["-q", "tests/test_listed_as_parked.py"]
BREAKAGES = [
    ("never_refused", "a car still listed as parked goes in"),
    ("plate_alone", "an open stay under the plate refuses the car whatever its look"),
    ("stale_copy_refuses", "a copy past its age still refuses"),
    ("failure_refuses", "a comparison that fails refuses the car"),
    ("qr_may_open_it", "a registration QR may open the refusal"),
    ("unsure_plate", "a plate below the lane's confidence is taken as the plate"),
    ("unreported", "the refusal never reaches the platform: no row, no alert"),
    ("visit_unnamed", "the report leaves out the visit the car matched"),
    ("future_is_fresh", "a refresh stamp in the future reads as a fresh copy"),
    ("any_copy_age", "the copy age is taken whatever it is (0, negative, nan)"),
    ("new_event_per_arm", "each re-arm of the same refused car is a new report"),
    ("wall_clock_age", "the copy's age is read on the wall clock, not the lane's"),
]

failures = 0
print("== control A: the listed-as-parked suite must PASS intact ==")
collected, _ = intact(SUITE, {"BREAK_LISTED_AS_PARKED": ""})
if collected < 0:
    failures += 1

print("\n== control B: each breakage must make it FAIL ==")
for mode, description in BREAKAGES:
    if not judge(mode, description, collected, run(SUITE, {"BREAK_LISTED_AS_PARKED": mode})):
        failures += 1

if failures:
    print(f"\n{failures} control(s) failed. Do not trust the listed-as-parked tests.",
          file=sys.stderr)
    sys.exit(1)
print("\nall controls OK — the listed-as-parked suite fails when the guarantee is broken.")
