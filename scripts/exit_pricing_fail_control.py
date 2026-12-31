"""The control for the exit's price on the box.

Runs tests/test_exit_pricing.py once intact, where it must pass, and once per
break, where it must fail. An exit that has never been seen to price wrongly
is not known to price rightly.

  no_folding            the camera's spelling must match the registrar's.
  o_and_i_not_folded    O and I are not read as 0 and 1, so a stay opened
                        under TOOL-1 is not found under the T00L-1 the
                        reader reads.
"""

from __future__ import annotations

import sys

from _control import intact, judge, run

SUITE = ["-q", "tests/test_exit_pricing.py"]
BREAKAGES = [
    ("no_folding", "the camera's spelling must match the registrar's"),
    ("o_and_i_not_folded", "O and I are not read as 0 and 1"),
]


failures = 0

print("== control A: the exit-pricing suite must PASS intact ==")
collected, _ = intact(SUITE, {"BREAK_EXIT_DECISION": ""})
if collected < 0:
    failures += 1

print("\n== control B: each breakage must make it FAIL ==")
for mode, description in BREAKAGES:
    if not judge(mode, description, collected, run(SUITE, {"BREAK_EXIT_DECISION": mode})):
        failures += 1

if failures:
    print(
        f"\n{failures} control(s) failed. Do not trust the exit-pricing tests.",
        file=sys.stderr,
    )
    sys.exit(1)
print("\nall controls OK — the exit-pricing suite fails when the price is broken, as it must.")
