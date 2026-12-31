"""The lane prices a stay as the platform does: the same rate-engine commit.

The platform prices the exit case, which is what the card is charged. This
lane prices the number the driver reads, with the engine in-process
(`exit_pricing.charge`). If the two run different engine commits, the display
and the charge can disagree for the same stay.

These are the platform's own pin cases (its test/rate-engine-pin.test.js),
priced here through the lane's one pricing call, with the platform's figures:

  * a fixed discount and a fixed increase charge the same whichever order the
    garage lists them in;
  * a stay cheaper than its fixed discount is free, not refused;
  * a percent and a fixed discount charge the cheaper order whichever the
    garage lists.

The control is the pin. At the lane's earlier pin (9acb5e5) the second and
third go red: a stay cheaper than its discount was refused (422), and a
percent and a fixed discount were charged in the order listed (1.60, not
1.40). The first passes at 9acb5e5 too: it checks that the two agree, not
which pin runs.
`.github/scripts/check-rate-engine-pin-matches-platform.sh` holds the two pins
equal from now on.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from types import SimpleNamespace

from lane_controller.exit_pricing import charge

#: 3.00 an hour, America/New_York, as the platform's flatHourlyPlan(300).
FLAT = json.loads((Path(__file__).resolve().parent / "documents" / "flat_plan.json").read_text())

#: A stated tax set with no rules, as tests/conftest.py gives a garage with no taxes: the engine
#: refuses an empty list of sets, and the lane treats no sets as stale facts.
NO_TAX = [{"effective_from": "2000-01-01T00:00:00Z", "rules": []}]

#: One Saturday hour, as the platform's pin test tries it: 2026-09-12 10:00-11:00 New York.
ENTRY = "2026-09-12T10:00:00-04:00"
EXIT = "2026-09-12T11:00:00-04:00"


def weekend(rule_id: str, direction: str, amount: int, kind: str = "fixed") -> dict:
    return {
        "id": rule_id, "type": "time_window", "stage": "ADJUST", "space_classes": ["standard"],
        "label": rule_id,
        "applies_on": {"kind": "days_of_week", "days": ["sat", "sun"]},
        "enter_from": "00:00", "enter_by": "23:59", "exit_by": "23:59", "day_span": "any_span",
        "effect": {
            "kind": "adjust", "direction": direction,
            "amount": (
                {"kind": kind, "minor": amount} if kind == "fixed"
                else {"kind": kind, "percent_bp": amount}
            ),
            "rounding": "down",
        },
    }


def plan(specials: list[dict]) -> dict:
    p = copy.deepcopy(FLAT)
    p["plan_version"] = "pin-specials"
    p["rules"].extend(specials)
    p["adjust_order"] = [s["id"] for s in specials] if len(specials) > 1 else None
    return p


def saturday_hour(specials: list[dict]) -> tuple[int, int]:
    """(status, fee_minor) for one Saturday hour on `specials`.

    No taxes, as the platform's pin garage."""
    cache = SimpleNamespace(
        plans=[plan(specials)], currency="USD", space_class="standard", tax_sets=NO_TAX,
    )
    status, quote, tax = charge(cache, ENTRY, EXIT)
    if status != 200:
        return status, -1
    return status, quote["fee_minor"] + tax.get("total_minor", 0)


def test_a_fixed_discount_and_increase_charge_the_same_in_either_order():
    off = weekend("weekend-off", "discount", 500)
    fee = weekend("event-fee", "increase", 400)
    assert saturday_hour([off, fee]) == (200, 200), "3.00 - 5.00 + 4.00"
    assert saturday_hour([fee, off]) == (200, 200), "3.00 + 4.00 - 5.00"


def test_a_stay_cheaper_than_its_fixed_discount_is_free_not_refused():
    assert saturday_hour([weekend("weekend-off", "discount", 500)]) == (200, 0)


def test_a_percent_and_a_fixed_discount_charge_the_cheaper_order():
    fifth = weekend("fifth-off", "discount", 2000, "percent")
    dollar = weekend("dollar-off", "discount", 100)
    # 20% off then 1.00 off is 1.40; 1.00 off then 20% off is 1.60.
    assert saturday_hour([fifth, dollar]) == (200, 140)
    assert saturday_hour([dollar, fifth]) == (200, 140), "the cheaper order, not the order listed"


def test_the_control_a_plain_hour_is_three_dollars():
    """Not a pin case: the plain plan, so a broken harness can't pass the three
    above by returning zeros."""
    assert saturday_hour([]) == (200, 300)
