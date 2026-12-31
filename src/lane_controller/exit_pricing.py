"""The exit's local decision: covered from the cache, or priced on the box.

THE REQUIREMENT (2026-09-21): identify the car and show the fee in about a
second; when no fee is due, open the gate in about a second. Until this
existed the exit vended and the platform priced the stay afterwards, from
the close: the fee was computed after the car had gone, and nothing on the
lane could have shown it. Now the lane answers, from what it
already holds, before the barrier moves -- and NOTHING ON THIS PATH OPENS A
SOCKET TO THE PLATFORM. The cache is memory; the engine is in-process. The
one socket an exit read opens is to Vehicle ID on loopback, and our test
suite counts every connection the barrier's path makes to prove that sentence
rather than state it.

THREE ANSWERS, AND THE THIRD IS PRODUCT-VISIBLE:

  covered            the attached coverage check (`exit_cover`) finds a
                     register row that covers this identity at this garage
                     today, by the garage's own local day, on the cover's own
                     terms at an exit. No fee. Which module and which row
                     said so is on the record. With no coverage check
                     attached, no car is covered here.
  priced             no register covers it, and the garage's OPEN STAYS hold
                     an entry for it: `rate_engine.contract.run_quote` prices
                     the stay from the cached plans -- the same one function
                     behind the platform's /v1/quote, so this number and the
                     platform's are one computation -- and
                     `rate_engine.contract.run_tax` takes the garage's tax on
                     that subtotal at the exit, the function behind its
                     /v1/tax (platform 0023). The fee is the taxed total.
  no_cached_entry    no register covers it and the cache holds no entry for
                     it: it entered inside one refresh interval, or during an
                     outage, or at a lane whose events have not propagated.
                     IT CANNOT BE PRICED AT THE BARRIER. The barrier opens as
                     it always has, the platform settles the stay at the
                     close -- covered if a module it asks there covers it,
                     priced through the engine if none does -- and nothing is
                     collected at the reader -- on the record, never silent.
                     The stays interval in `config.py` is the size of this
                     class in ordinary operation.

...and two refusals of the engine's own, kept verbatim: `engine_refused`
(422: the plans cannot price this stay -- the close's unpriced backstop, 0013,
still catches it) and `engine_invalid` (400: a request this lane built wrong,
which is a bug and is said as one).

THE CLOCK IS THE GARAGE'S. The registers are written to be read with the
reader's own day, and the lane's day is the garage's local
day from the timezone the payload names -- never UTC's, which is a different
day for six hours out of every twenty-four.

THIS DECIDES WHAT THE BARRIER SHOWS AND WHETHER IT ASKS FOR MONEY, AND SINCE
PLATFORM 0017 IT DECIDES THE RECORD TOO. The answer travels on the close as
`local_decision`, and a close the platform can CONSUME -- `covered`, or
`priced` for this stay, in this stay's currency, in the GARAGE'S space class
(the stay has none of its own until it is closed), on a plan version the
garage holds, taxed with the garage's current tax sets (platform 0023: the
`tax_sets_held` facts below are how it tells) -- is written as the lane decided
it, covered or at the lane's fee, with NEITHER MODULE'S DOOR ASKED AND NO
ENGINE CALL. A validation recorded at the close is the one exception: the
platform then takes the tax again, on the discounted subtotal.

THE DOORS ARE FOR THE PATHS THAT ARE NOT CONSUMED, and they are every other
one: a close carrying no decision at all; a `priced` decision that names
another session, another currency, another space class or a plan version the
garage does not hold; and the four this file can answer when it cannot price
-- `no_cached_entry`, `stale_facts`, `engine_refused`, `engine_invalid`. Each
of those asks every module the garage LINKS, each through its own door (0015):
two doors when both are linked, one when one is, none when neither is. THE
ENGINE IS ASKED ONLY WHEN NO MODULE COVERS THE STAY. A module that covers it
closes it `covered`, with no engine call, whatever the lane decided; a stay no
module covers is priced through the engine (0013), and one the engine refuses
closes unpriced with the refusal on the row. A decision the close carried and
did not take is kept on the row with the reason.

WHAT LOOKS AT A CONSUMED DECISION AFTERWARDS IS THE RECONCILER, out of band,
correcting nothing. A `priced` row is re-derived through the engine FROM THE
INPUTS THE LANE ITSELF STORED -- by the reconciliation route (0017) for the
period an operator asks about, and by the sweep (0018) unprompted. A `covered`
row is listed by the route (0017) and recorded `covered` by the sweep (0018),
and neither re-consults the modules. Nothing anywhere compares a covered close
with what the modules would have said.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from rate_engine.contract import run_quote, run_tax

from .decision import DecisionCache

log = logging.getLogger(__name__)

COVERED = "covered"
PRICED = "priced"
NO_CACHED_ENTRY = "no_cached_entry"
ENGINE_REFUSED = "engine_refused"
ENGINE_INVALID = "engine_invalid"
STALE_FACTS = "stale_facts"
#: The answer for a car whose stay goes on a card on file. Given only by a build
#: with that optional part; never in a build without it.
CARD_ON_FILE = "card_on_file"


@dataclass(frozen=True, slots=True)
class ExitPricing:
    """What the exit decided about money, and what it decided it from."""

    status: str
    #: Modules whose register covered the identity, and the rows that did
    #: (pass or agreement id; never the identity text -- this travels in an
    #: event detail, and plate text is kept out of those on purpose).
    covered_by: tuple[str, ...] = ()
    matched: tuple[dict, ...] = ()
    fee_minor: int | None = None
    currency: str | None = None
    plan_version: str | None = None
    breakdown: list = field(default_factory=list)
    entry_at: str | None = None
    exit_at: str | None = None
    session_id: str | None = None
    space_class: str | None = None
    #: How full the garage was when the stay came in (platform 0034), as the
    #: platform's copy of the open stay carried it, or None. The quote was
    #: made on it; the platform takes the decision only when it is the stay's
    #: own figure.
    occupancy_at_entry_bp: int | None = None
    #: The fee before tax: the quote's total, on which the tax was taken.
    subtotal_minor: int | None = None
    #: Two facts about the cache's tax sets -- how many it held and the newest
    #: `effective_from` among them -- and NEVER which set was used: that choice
    #: is the engine's alone (`tax.select_tax_set`) and is not reported. The
    #: platform judges a stale copy by these (platform 0023).
    tax_sets_held: dict | None = None
    #: The engine's own words on a refusal, verbatim.
    refusal: dict | None = None
    #: What the answer was made from: when the facts were last refreshed, the
    #: stays cursor, the day the registers were read against and whose clock.
    computed_from: dict = field(default_factory=dict)
    #: More than one open stay under this identity: the newest entry was
    #: priced and the count is said.
    ambiguous_stays: int = 0
    look_refused: tuple[dict, ...] = ()
    look_unchecked: bool = False

    def to_detail(self) -> dict:
        detail = {
            "status": self.status,
            "covered_by": list(self.covered_by),
            "matched": list(self.matched),
            "computed_from": self.computed_from,
        }
        if self.status in (PRICED, CARD_ON_FILE, ENGINE_REFUSED, ENGINE_INVALID):
            detail.update(
                entry_at=self.entry_at,
                exit_at=self.exit_at,
                session_id=self.session_id,
                space_class=self.space_class,
                occupancy_at_entry_bp=self.occupancy_at_entry_bp,
            )
        if self.status in (PRICED, CARD_ON_FILE):
            detail.update(
                fee_minor=self.fee_minor,
                currency=self.currency,
                plan_version=self.plan_version,
                breakdown=self.breakdown,
                subtotal_minor=self.subtotal_minor,
                tax_sets_held=self.tax_sets_held,
            )
        if self.look_refused:
            detail["look_refused"] = list(self.look_refused)
        if self.look_unchecked:
            detail["look_unchecked"] = True
        if self.refusal is not None:
            detail["refusal"] = self.refusal
        if self.ambiguous_stays:
            detail["ambiguous_stays"] = self.ambiguous_stays
        return detail


def local_day(now: float, timezone: str | None) -> tuple[date, str]:
    """The garage's local day at `now`, and whose clock it was. A zone the
    payload did not name, or one this box does not carry, falls to UTC and
    SAYS so -- a day judged on the wrong clock is a wrong day for six hours
    of every twenty-four, and the record must be able to show which."""
    if timezone:
        try:
            return datetime.fromtimestamp(now, ZoneInfo(timezone)).date(), timezone
        except (ZoneInfoNotFoundError, ValueError):
            pass
    return datetime.fromtimestamp(now, UTC).date(), "UTC (the garage's zone was not usable)"


def local_clock(now: float, timezone: str | None) -> datetime | None:
    """The instant `now` on the garage's wall clock, or None when the zone the
    payload named is missing or cannot be read on this box. NEVER UTC'S CLOCK
    IN ITS PLACE: a pass's hours read on the wrong clock are wrong by hours at
    every edge (`pass_hours_cover`), where a day on the wrong clock is wrong
    for some hours of the night (`local_day`)."""
    if timezone:
        try:
            return datetime.fromtimestamp(now, ZoneInfo(timezone))
        except (ZoneInfoNotFoundError, ValueError):
            return None
    return None




def register_cover(
    identity_text: str, cache: DecisionCache, day: date, *, same_look=None,
    refused: list | None = None,
) -> tuple[list[str], list[dict]]:
    """Which attached coverage check covers this identity on `day`, and the
    rows that do (never the identity text). The lookup the ENTRIES use -- a
    lane closed `full`, a garage that lets in covered cars only. With no
    coverage check attached, no car is covered: `([], [])`. The look check is
    the exit's alone (`exit_cover`): an entry is answered as before."""
    return [], []


def exit_cover(
    identity_text: str, cache: DecisionCache, day: date, clock: datetime | None,
    lane_id: str | None = None, pass_clock=None, *, same_look=None,
    refused: list | None = None,
) -> tuple[list[str], list[dict]]:
    """`register_cover` at the EXIT, where a cover's own exit terms are read
    too. With `same_look`, a row that carries a registered look covers only
    when the look matches and an entry is inside; a row it stops goes into
    `refused`. With no coverage check
    attached, no car is covered: `([], [])`."""
    return [], []


def pass_garage_clock(cache: DecisionCache, now: float):
    """The clock the attached coverage check reads its covers on at this
    garage, for the exit. None with no coverage check attached."""
    return None


def price_exit(
    identity_text: str, cache: DecisionCache, *, now: float, same_look=None
) -> ExitPricing:
    """The exit's answer for one identity, from the cache alone.

    `identity_text` is the plate the camera read or the ticket the lane holds;
    `now` is the lane's clock. No argument is a network, and none of the
    cache's methods this calls open one.
    """
    day, clock = local_day(now, cache.timezone)
    exit_at = datetime.fromtimestamp(now, UTC).isoformat()
    computed_from = {
        "rules_refreshed_at": cache._refreshed_at,
        "stays_refreshed_at": cache.stays_refreshed_at,
        "stays_cursor": cache.stays_cursor,
        "day": day.isoformat(),
        "clock": clock,
    }
    if cache.is_stale(now=now):
        # With the look check on, it cannot run on a stale copy: said, so a
        # platform's "covered" for this car is never taken on the plate alone.
        return ExitPricing(status=STALE_FACTS, computed_from=computed_from,
                           look_unchecked=same_look is not None)

    # A PASS'S EXIT TERMS: its days and times at this same `now` (the instant
    # the stay is priced to), on the pass module's own clock for the garage
    # (`pass_garage_clock`), its directions, and its stated lanes at this
    # lane's platform id. The monthly rows keep the day above. With the look
    # check on, a row whose registered look does not hold is set aside.
    look_refused: list = []
    covered_by, matched = exit_cover(
        identity_text, cache, day, None, cache.lane_id, pass_garage_clock(cache, now),
        same_look=same_look, refused=look_refused,
    )
    if covered_by:
        return ExitPricing(
            status=COVERED, covered_by=tuple(covered_by), matched=tuple(matched),
            computed_from=computed_from,
        )

    stays = cache.open_stays_for(identity_text)
    if not stays:
        return ExitPricing(status=NO_CACHED_ENTRY, computed_from=computed_from,
                           look_refused=tuple(look_refused))
    # NO TAX SETS IS A STALE CACHE, never a stay taxed at zero: a garage
    # cannot be active without a set in force, so a copy holding none is a
    # copy that never received them (a platform older than 0023, or a cache
    # restored from before it).
    if not cache.tax_sets:
        return ExitPricing(status=STALE_FACTS, computed_from=computed_from,
                           look_refused=tuple(look_refused))
    # The newest entry, when the cache holds more than one under this
    # identity -- which the platform's own index forbids for one vehicle and
    # a ticket cannot share -- and the count is said rather than hidden.
    stay = max(stays, key=lambda s: s.get("entry_at") or "")
    # HOW FULL THE GARAGE WAS WHEN THIS CAR CAME IN, as the platform froze it
    # onto the stay (0034): the same figure the platform's close hands the
    # engine, so the two price the stay to the same cent.
    figure = stay.get("occupancy_at_entry_bp")
    common = dict(
        entry_at=stay.get("entry_at"), exit_at=exit_at, session_id=stay.get("session_id"),
        space_class=cache.space_class, computed_from=computed_from,
        ambiguous_stays=len(stays) if len(stays) > 1 else 0,
        occupancy_at_entry_bp=figure,
        look_refused=tuple(look_refused),
    )
    status, body, tax = charge(cache, stay.get("entry_at"), exit_at, figure)
    if status != 200:
        return ExitPricing(
            status=ENGINE_REFUSED if status == 422 else ENGINE_INVALID, refusal=body, **common,
        )
    return ExitPricing(
        status=PRICED, fee_minor=body["fee_minor"] + tax["total_minor"], currency=body["currency"],
        plan_version=body["plan_version"], breakdown=[*body["breakdown"], *tax["lines"]],
        subtotal_minor=body["fee_minor"], tax_sets_held=tax_sets_held(cache.tax_sets), **common,
    )


def charge(
    cache: DecisionCache,
    entry_at: str | None,
    exit_at: str,
    occupancy_at_entry_bp: int | None = None,
) -> tuple[int, dict, dict]:
    """WHAT THIS LANE CHARGES for a stay from `entry_at` to `exit_at`, from
    the cache: the engine's quote on the cached plans, then the garage's tax on
    that subtotal at the exit. `(200, quote, tax)` when both priced; otherwise
    the failing call's status and its body verbatim, and `{}` for the tax.

    `occupancy_at_entry_bp` is how full the garage was when the stay came in
    (platform 0034), handed to the engine when known. Without it a plan with
    a fill rule is refused by the engine by name -- never priced as if the
    garage were empty or full.

    ONE COMPUTATION, and both the exit's fee and the board's prices are it: a
    price on the screen is the fee the lane would put on the reader for the
    same stay at the same moment, because it is the same call.
    """
    request = {
        "plans": cache.plans,
        "currency": cache.currency,
        "space_class": cache.space_class,
        "entry_at": entry_at,
        "exit_at": exit_at,
    }
    if occupancy_at_entry_bp is not None:
        request["occupancy_at_entry_bp"] = occupancy_at_entry_bp
    status, body = run_quote(request)
    if status != 200:
        return status, body, {}
    # THE TAX, LAST, on the quote's total at the exit -- the instant the
    # platform uses for this decision too. No validation exists yet here: the
    # fee the barrier draws is the subtotal plus the engine's tax lines.
    tax_status, tax = run_tax({
        "tax_sets": cache.tax_sets,
        "subtotal_minor": body["fee_minor"],
        "currency": body["currency"],
        "at": exit_at,
    })
    if tax_status != 200:
        return tax_status, tax, {}
    return 200, body, tax


def tax_sets_held(tax_sets: list) -> dict:
    """How many sets the cache held, and the newest `effective_from` among
    them, as the payload spelled it -- the latest INSTANT, compared as one.
    Called only after the engine loaded these sets, so every instant parses."""
    newest = max(
        tax_sets, key=lambda s: datetime.fromisoformat(s["effective_from"].replace("Z", "+00:00")),
    )["effective_from"]
    return {"count": len(tax_sets), "newest_effective_from": newest}
