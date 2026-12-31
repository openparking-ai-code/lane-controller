#!/usr/bin/env python3
"""The control for a car that left with nothing paid (`left_unpaid`).

Runs `tests/test_left_unpaid.py` once intact, where it must pass, and once for
each break below, where it must FAIL.

  crossed_unrecorded an exit crossed with nothing pending is a log line again
  waiting_unrecorded a car that left its waiting case is only left to a person
  unsure_plate_sent  a plate below the lane's confidence goes out as the plate
  on_the_read_window it is a log event, so the plate reaches the read window
  pictures_unlisted  the pictures are queued and the event does not name them
  no_side            a picture's side is dropped from the listing
  no_car_recorded    a crossing no car made is recorded as a car that left
  refused_is_dropped a refused left_unpaid is dropped, as every refused item was
  retried_for_ever   no cap: a refused left_unpaid is sent again on every flush
  held_off_the_disk  past the cap it leaves the outbox file too, lost at a start
  any_drop_is_left   every dropped case is a car that left: a re-arm, a settled one
  no_route_for_ever  with the switch off, a 404 is retried on every start
  kept_said_dropped  a kept refusal is logged as dropped
  empty_region_sent  a plate region read empty goes out as ""
"""

from __future__ import annotations

import sys

from _control import intact, judge, run

SUITE = ["-q", "tests/test_left_unpaid.py"]
BREAKAGES = [
    ("crossed_unrecorded", "an exit crossed with nothing pending is a log line again"),
    ("waiting_unrecorded", "a car that left its waiting case is only left to a person"),
    ("unsure_plate_sent", "a plate below the lane's confidence goes out as the plate"),
    ("on_the_read_window", "it is a log event, so the plate reaches the read window"),
    ("pictures_unlisted", "the pictures are queued and the event does not name them"),
    ("no_side", "a picture's side is dropped from the listing"),
    ("no_car_recorded", "a crossing no car made is recorded as a car that left"),
    ("refused_is_dropped", "a refused left_unpaid is dropped, as every refused item was"),
    ("retried_for_ever", "no cap: a refused left_unpaid is sent again on every flush"),
    ("held_off_the_disk", "past the cap it leaves the outbox file too, lost at a start"),
    ("any_drop_is_left", "every dropped case is a car that left: a re-arm, a settled one"),
    ("no_route_for_ever", "with the switch off, a 404 is retried on every start"),
    ("kept_said_dropped", "a kept refusal is logged as dropped"),
    ("empty_region_sent", "a plate region read empty goes out as an empty string"),
]

failures = 0
print("== control A: the left-unpaid suite must PASS intact ==")
collected, _ = intact(SUITE, {"BREAK_LEFT_UNPAID": ""})
if collected < 0:
    failures += 1

print("\n== control B: each breakage must make it FAIL ==")
for mode, description in BREAKAGES:
    if not judge(mode, description, collected, run(SUITE, {"BREAK_LEFT_UNPAID": mode})):
        failures += 1

if failures:
    print(f"\n{failures} control(s) failed. Do not trust the left-unpaid tests.", file=sys.stderr)
    sys.exit(1)
print("\nall controls OK — the left-unpaid suite fails when the guarantee is broken, as it must.")
