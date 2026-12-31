"""The car at an exit this lane could not let out on its own copy: a case on
the platform, and the barrier opens only when that case is settled.

THE GATE OPENS ONLY WHEN SETTLED (the exit rule, 2026-10-27):
a fee of zero, covered by a pass or monthly agreement, paid, or decided by a
person. The lane settles the first two itself, from its copy
(`exit_pricing`), in about a second and with nothing on the network. Every
other car at an exit is a CASE (platform 0037):

  priced          the lane priced the stay at a fee above zero. The case names
                  the stay (`session_id`, method `lane`) and the fee is paid at
                  the lane's reader (platform 0038): the platform hands its
                  PaymentIntent to the reader bound to this lane, and the case
                  is settled when Stripe says it succeeded at that amount.
  not found here  no stay in the lane's copy (`no_cached_entry`), a copy too
                  old to price from, an engine that refused, or a car whose
                  plate the lane could not stand behind. The platform finds
                  the stay by the car's ID -- its positioned plate characters,
                  colour code and size -- or asks the picker, and when none is
                  found the driver's word: the exit display asks for the entry
                  date and time, and the platform prices it.

THERE IS NO "OPEN AND COLLECT NOTHING". The exit that once let a car out
whose entry the lane did not hold, and collected nothing, is gone: that car
is a case like any other. A platform that cannot be reached leaves the gate
down and the car to a person (`fallback_needs_human`), who can let it out at
the lane (`POST /v1/lane/vend`) or on the platform (the case's let-out).

ONE CAR AT A TIME. A case is advanced on the lane's idle turns while the car
is still on the arming loop, the platform asked at most every
`EXIT_POLL_SECONDS` (the platform reads Stripe at most that often). A car
that leaves the loop leaves its case to a person; nothing opens for it. Nor
for a car that rolled on after it: a loop that read clear for longer than a
flicker and is occupied again drops the case, since the car on it was not
read. The loop is watched while the platform is asked too (`LoopWatch`), and
a settled answer opens only for a car that is still there when it comes back.

WHAT TRAVELS. The case carries the car's ID fields (`id_fields`) and nothing
of the plate text. A low-confidence plate gives no characters at all: an ID
the lane cannot stand behind is not sent as one. The driver's entry time and
receipt phone go in one request each, and the phone is kept nowhere here.

A PHONE TYPED WHILE THE CASE WAITS FOR PAYMENT is claimed for a validation
first (platform 0019, 0037; `claim_typed_phone`), before any card: held, and
the case's fee not carrying it yet, the case is asked again as the same stay
(the controller, as a covered QR asks it), and the new case's fee is the
lowered one. The number is held on the case IN MEMORY only -- never on an
event, the outbox, a log line or disk -- and dropped with the case: it is also
the number the text receipt goes to once paid. A number typed once the fee
carries a validation, or after paying, is for the receipt only.

AN EMPTY ID. The identity service does not fill the positioned characters,
colour code or size yet (its contract for them has not landed), so a plate
the lane could not stand behind opens a case with no ID fields at all. That
excludes no stay: every open stay of the garage is a candidate, and the case
goes to the picker (10 or fewer) or to the driver's word.

THE READER IS THE PLATFORM'S ONCE THE FEE IS ON IT. The platform hands the
case's PaymentIntent to the reader bound to this lane; from then until the
car's close the lane's own reader screen is not driven for it, since a cart
or a clear it put up would take the intent off the reader. A case the lane
lets go of without opening for it -- the car left, a new car arrived, a
person opened at the lane -- has its payment taken off the reader through
the platform, so the next car is never shown this car's fee: the lane's
thread queues the cancel (`PendingCancels`), the drain's asks it, and no
other case's fee goes to the reader until it is confirmed.

A FEE MAY BE ON THE READER BEFORE THE LANE HEARS SO. A `/pay` whose answer is
lost -- a timeout, a 5xx -- may still have handed the fee over. So before every
`/pay` the case is marked "its fee may be on the reader" (`ExitCase.pay_asked`),
and the mark is kept on disk with the pending cancels (`PendingCancels.mark`)
before the request goes: every let-go of a marked case queues the cancel, and a
restart asks it too. The platform answers `no_payment` when nothing needed
cancelling, which is a confirmed cancel.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime

from .exit_pricing import PRICED, ExitPricing
from .interfaces import ExitDisplay, VehicleIdentity
from .platform_client import PlatformRejected, PlatformUnreachable

log = logging.getLogger(__name__)

#: How often a case is asked about while it waits. The platform reads Stripe
#: at most once every 2 seconds per payment; asking faster learns nothing.
EXIT_POLL_SECONDS = 2.0

#: How long a fee handed to the reader is left before it is handed over again
#: with nothing new from the platform. The answer carries no reader state and
#: a second decline with the same code looks like the first, so a fee waiting
#: for a card is offered again on this interval; a reader still showing it
#: answers `reader_busy`, which is not an attempt.
EXIT_RESEND_SECONDS = 6.0

#: How many times the fee may reach the reader before a person is told. The
#: lane goes on offering it after that; the person decides.
EXIT_PAY_ATTEMPTS = 3

#: How long the arming loop must read clear before the waiting car is taken
#: to have left. One clear sample is a loop flicker as often as a car gone,
#: and a paid car whose case is dropped needs a person to get out.
EXIT_LEFT_SECONDS = 2.0

#: The longest clear a loop flicker is taken to be. A clear at least this
#: long that ends with the loop occupied again may be another car rolled on
#: unarmed, so the case is dropped rather than opened for whoever is there.
EXIT_FLICKER_SECONDS = 0.5

#: How often the arming loop is sampled while a car waits on its case: short
#: enough that a flicker reads as one clear sample, under `EXIT_FLICKER_SECONDS`.
EXIT_SAMPLE_SECONDS = 0.25

#: How many clear samples in a row are a car gone rather than a flicker.
EXIT_CLEAR_SAMPLES = 2

#: How many `reader_busy` answers in a row before a person is told the reader
#: is stuck: at `EXIT_RESEND_SECONDS` apart, half a minute of a reader that
#: never frees up.
EXIT_READER_BUSY = 5

#: The platform's refusals of a `/pay` that are not refusals of the case: the
#: reader still has the intent (`reader_busy`), or it was paid since the case
#: was last asked about (`exit_settled`).
_PAY_NOT_REFUSED = frozenset({"reader_busy", "exit_settled"})

#: The positioned-characters rule a whole plate read at the lane's confidence
#: is sent under, folded as the platform folds it (platform `exitMatch.js`).
PLATE_RULE = "opvid-plate-chars/1"
_FOLD = str.maketrans({"O": "0", "I": "1", "B": "8", "S": "5"})
_PATTERN_MAX = 16

#: What a case can answer it needs (platform `exits.settledOf`).
NEEDS_PAYMENT = "payment"
NEEDS_DRIVER_WORD = "driver_word"
NEEDS_PERSON = "person"

#: What a person is told when the fee reached the reader `EXIT_PAY_ATTEMPTS`
#: times and the case is still not paid.
NEEDS_PAY_ATTEMPTS = "payment_attempts"

#: What a person is told when the reader answered `reader_busy`
#: `EXIT_READER_BUSY` times in a row.
NEEDS_READER_BUSY = "reader_busy"

#: The platform's `why` for a case settled by a pass or monthly agreement.
COVERED = "covered"
#: The platform's `why` for a case settled by a payment.
PAID = "paid"

#: What `advance` answers.
SETTLED = "settled"
WAITING = "waiting"
UNANSWERED = "unanswered"

#: The refusals the lane makes itself.
OTHER_CASE = "another_exit_case"
ENTRY_WITHOUT_OFFSET = "entry_time_without_offset"


def fold(plate: str) -> str:
    """A plate as the platform compares it: upper case, letters and digits
    only, O/I/B/S folded to 0/1/8/5."""
    return "".join(c for c in plate.upper() if c.isascii() and c.isalnum()).translate(_FOLD)


def id_fields(identity: VehicleIdentity, *, plate_confident: bool) -> dict:
    """The car's ID as the platform's exit matching takes it.

    The plate's positioned characters as the identity service stated them;
    failing that, a whole plate the lane read at its confidence, every
    position sure; failing that, nothing about the plate -- which excludes no
    stay, where `unreadable` would exclude every stay that was read. The
    colour code and size only when measured.
    """
    fields: dict = {}
    characters = identity.plate_characters
    if characters is not None:
        fields["plate_characters"] = {
            "state": characters.state,
            "rule": characters.rule,
            "pattern": characters.pattern,
        }
    elif identity.plate and plate_confident:
        pattern = fold(identity.plate)
        if 0 < len(pattern) <= _PATTERN_MAX:
            fields["plate_characters"] = {"state": "read", "rule": PLATE_RULE, "pattern": pattern}
    if identity.color_code:
        fields["color_code"] = identity.color_code
    if identity.size:
        fields["size"] = identity.size
    return fields


def named_stay(pricing: ExitPricing | None) -> str | None:
    """The stay the lane priced, named on the case (method `lane`), or None.
    Only a priced stay: a stay the engine refused is the platform's to find
    and price again."""
    if pricing is not None and pricing.status == PRICED and pricing.session_id:
        return pricing.session_id
    return None


@dataclass
class ExitCase:
    """One car at this exit, from the moment the lane could not settle it
    until the barrier opens or the car leaves the loop."""

    event_id: str
    exit_at: str
    identity: VehicleIdentity
    pricing: ExitPricing | None
    fields: dict
    session_id: str | None = None
    exit_id: str | None = None
    #: The case as the platform last answered it.
    answer: dict | None = None
    asked_at: float | None = None
    #: When the fee was last handed to the reader, or None: never.
    sent_at: float | None = None
    #: The decline the payment was last sent after (None: sent before any).
    paid_after: str | None = None
    #: How many times the reader took the fee (`sent` true or unknown).
    attempts: int = 0
    #: How many `reader_busy` answers in a row the last sends got.
    busy: int = 0
    #: When the arming loop first read clear under the waiting car, or None.
    clear_since: float | None = None
    look_unchecked: bool = False
    #: Whether this case was counted in `COVERS_HELD`.
    held_counted: bool = False
    word_given: bool = False
    receipt_sent: bool = False
    #: The case's pictures as an event names them (`events.picture_listing`):
    #: a car that leaves unsettled is recorded with them (`left_unpaid`).
    pictures: tuple = ()
    #: The receipt was put on the driver's screen instead of texted
    #: (`send_receipt`): the lane leaves it there rather than clearing the
    #: screen behind the opening barrier.
    receipt_on_screen: bool = False
    #: The fee this case last showed the driver, for that receipt.
    fee_seen: dict | None = None
    #: Whether the last ask went unanswered, so it is said once per outage.
    unanswered: bool = False
    #: The last refusal the driver should be told about, or None.
    refused: str | None = None
    #: What a person was last told this case needs, so it is said once.
    told: str | None = None
    #: What the last step answered (`SETTLED`, `WAITING`, `UNANSWERED`).
    outcome: str | None = None
    #: Set before each step: an earlier case's cancel is unconfirmed, so this
    #: case's fee is not handed to the reader yet.
    fee_held: bool = False
    #: When this case's fee was first held, or None: not held now.
    held_since: float | None = None
    #: The registration QRs (by enrolment id) a covered answer already acted on
    #: for this car's case: a QR asks the case again, or tells a person, once.
    qr_used: frozenset = frozenset()
    #: Set under the exit lock when a person at the lane takes this case (their
    #: vend): from then nothing hands its fee to the reader, and a fee handed
    #: over in the same instant has its cancel queued (`_after_step`).
    taken: bool = False
    #: A covered QR whose ask-again the platform could not take yet (503
    #: `payment_unsettled`: a card is being authorised on this case; or out of
    #: reach): asked again at `qr_retry_at`, at most `EXIT_QR_RETRIES` times.
    qr_waiting: dict | None = None
    qr_retry_at: float | None = None
    qr_retries: int = 0
    #: The event id of the case a QR asks this case again as, kept for its
    #: retries: the same request, answered by the platform with the same case.
    qr_fresh_event: str | None = None
    #: Whether a person was told this car waits on an earlier car's payment.
    held_told: bool = False
    #: Set BEFORE every `/pay`, and never cleared: from then on this case's fee
    #: may be on the reader, whether or not the answer came back. A let-go of
    #: a case with this set queues its cancel (`may_be_on_reader`).
    pay_asked: bool = False
    #: Called with the case just before each `/pay` goes: it keeps the mark
    #: on disk first, and answers False when a person has taken the case
    #: meanwhile, so no fee goes (`LaneController._mark_on_reader`). None: the
    #: mark is in memory only.
    on_pay: Callable[[ExitCase], bool] | None = field(default=None, repr=False, compare=False)
    #: True while a `/pay` is on the network. A person who takes the case then
    #: leaves its cancel to the end of the step (`LaneController._after_step`),
    #: so the cancel is never asked before the `/pay` it is for has finished.
    pay_in_flight: bool = False
    #: THE PHONE THE DRIVER TYPED while the case waited for payment, and the
    #: one that got the validation: held in memory on the case only, never
    #: written anywhere, dropped with the case; the text receipt's number.
    typed_phone: str | None = field(default=None, repr=False, compare=False)
    validated_phone: str | None = field(default=None, repr=False, compare=False)
    #: What the platform answered the last number claimed for a validation
    #: (`held`, `not_found`, `not_linked`, `longer_than_a_day`), for a screen.
    validation: str | None = None
    #: A validation held that this case's fee does not carry yet: the case is
    #: asked again (`LaneController._validation_asks_case_again`), its 503
    #: waited out at `validation_retry_at`, at most `EXIT_QR_RETRIES` times.
    validation_ask_again: bool = False
    validation_retry_at: float | None = None
    validation_retries: int = 0
    #: The event id of the case a validation asks this case again as, kept
    #: for its retries: the same request, answered with the same case.
    validation_fresh_event: str | None = None
    #: True once a validation has asked this car's case again: on the case
    #: asked, and carried to the case it was asked as. A validation asks the
    #: case again ONCE: a later held answer is for the receipt only.
    validation_asked_again: bool = False
    #: True when a held validation could not be put on the fee (the ask-again
    #: refused, or let go after its waits): the fee stays as priced.
    validation_not_applied: bool = False
    #: The fee this case handed the reader (`{fee_minor, currency}`), read
    #: from the case's answer to its `/pay`: the close reports it as
    #: `reader_shown` when it carries a validation.
    reader_fee: dict | None = None

    @property
    def may_be_on_reader(self) -> bool:
        """Whether this case's fee may be on the reader: a `/pay` was asked
        for it, answered or not."""
        return self.pay_asked or self.sent_at is not None

    @property
    def cover_set_aside(self) -> bool:
        """Whether the lane set a plate's cover aside for this car (the look
        check, `ExitPricing.look_refused`): its plate covered it, its look or
        its entry inside did not -- or the check was on and could not run
        (`ExitPricing.look_unchecked`, a stale copy)."""
        return (
            self.look_unchecked
            or bool(getattr(self.pricing, "look_refused", ()))
            or bool(getattr(self.pricing, "look_unchecked", False))
        )

    def look_fields(self) -> dict:
        """What every `POST /api/v1/lane/exits` for this car says of the look
        check, while it holds: `look_refused`, the modules whose cover the
        lane set aside (each once), and `look_unchecked: true` when the check
        was on and no look was compared. Empty for every other car."""
        fields: dict = {}
        modules = []
        for row in getattr(self.pricing, "look_refused", ()) or ():
            module = row.get("module") if isinstance(row, dict) else None
            if isinstance(module, str) and module not in modules:
                modules.append(module)
        if modules:
            fields["look_refused"] = modules
        if self.look_unchecked or getattr(self.pricing, "look_unchecked", False):
            fields["look_unchecked"] = True
        return fields

    @property
    def cover_refused(self) -> bool:
        """A platform answer of settled-as-covered on a car whose cover the
        lane set aside itself. The lane holds on its own: that answer settles
        nothing, and the case is a person's. "Covered" is `why: covered`, and
        also `why: paid` on a quote whose outcome is covered (the platform
        answers `paid` when an earlier case's payment is credited against a
        covered quote): no money was taken for this exit either way. A `paid`
        on a priced quote is a real payment, and settles."""
        if not (self.answer and self.answer.get("settled") is True and self.cover_set_aside):
            return False
        why = self.answer.get("why")
        if why == COVERED:
            return True
        fee = self.answer.get("fee")
        return why == PAID and isinstance(fee, dict) and fee.get("outcome") == COVERED

    @property
    def needs(self) -> str | None:
        if self.cover_refused:
            return NEEDS_PERSON
        return None if self.answer is None else self.answer.get("needs")

    @property
    def settled(self) -> bool:
        if self.cover_refused:
            return False
        return bool(self.answer and self.answer.get("settled") is True)

    @property
    def why(self) -> str | None:
        return None if self.answer is None else self.answer.get("why")

    def view(self) -> dict:
        """What the exit display shows while the case waits."""
        fee = (self.answer or {}).get("fee")
        if fee:
            self.fee_seen = fee
        view = {"needs": self.needs, "fee": fee}
        if self.refused:
            view["refused"] = self.refused
        if self.validation:
            view["validation"] = self.validation
        if self.validation_not_applied:
            view["validation_not_applied"] = True
        return view

    def receipt_view(self) -> dict:
        """What the exit display shows when the text receipt the driver asked
        for cannot be sent: the line saying so, and the receipt itself -- what
        was paid, as the platform answered it. No phone, no plate."""
        return {
            "needs": None,
            "fee": (self.answer or {}).get("fee") or self.fee_seen,
            "paid": True,
            "receipt_on_screen": True,
            "text_receipt": TEXT_RECEIPT_UNAVAILABLE,
            "message": dict(TEXT_RECEIPT_UNAVAILABLE_LINE),
        }


class LoopWatch:
    """The arming loop, sampled every `EXIT_SAMPLE_SECONDS` on its own thread
    while the lane's thread waits on the platform for a case: a call can take
    up to the client's timeout, and a car can back off in that time.

    `stayed()` after `stop()`: the loop was occupied at the start and at the
    end, and no clear in between was longer than a flicker --
    `EXIT_CLEAR_SAMPLES` clear samples in a row, or `EXIT_FLICKER_SECONDS` on
    the lane's clock. A loop read that raises is taken as the car gone: a
    watch that cannot see the loop vouches for nothing."""

    def __init__(self, loop, clock) -> None:
        self._loop = loop
        self._clock = clock
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._clear_since: float | None = None
        self._clear_run = 0
        self._left = False
        self._sample()
        self._thread = threading.Thread(target=self._run, name="exit-loop-watch", daemon=True)

    def start(self) -> LoopWatch:
        self._thread.start()
        return self

    def stop(self) -> None:
        """Stop sampling, and read the loop as the call returns. A clear
        reading then is read once more after `EXIT_SAMPLE_SECONDS`, so a
        flicker at that moment is not taken for the car gone."""
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join()
        self._sample()
        if self._clear_since is not None and not self._left:
            time.sleep(EXIT_SAMPLE_SECONDS)
            self._sample()

    def stayed(self) -> bool:
        with self._lock:
            return not self._left and self._clear_since is None

    def _run(self) -> None:
        while not self._stop.wait(EXIT_SAMPLE_SECONDS):
            self._sample()

    def _fail(self, err: Exception) -> None:
        log.warning("exit case: the arming loop could not be read while the platform "
                    "was asked; the car is taken as gone: %s", err.__class__.__name__)
        with self._lock:
            self._left = True

    def _sample(self) -> None:
        try:
            occupied = self._loop.is_occupied()
        except Exception as err:  # noqa: BLE001 -- an unread loop fails shut
            self._fail(err)
            return
        now = self._clock()
        with self._lock:
            if occupied:
                since = self._clear_since
                if since is not None and now - since >= EXIT_FLICKER_SECONDS:
                    self._left = True
                self._clear_since, self._clear_run = None, 0
                return
            if self._clear_since is None:
                self._clear_since = now
            self._clear_run += 1
            if self._clear_run >= EXIT_CLEAR_SAMPLES:
                self._left = True


def _own(case: ExitCase, answer: dict) -> dict:
    """The answer, when it is about this case: its id, and the car's own event
    the case was opened under. An answer naming another case or another event
    -- settled or not -- says nothing about this car, and opens nothing."""
    if answer.get("event_id") != case.event_id or (
        case.exit_id is not None and answer.get("id") != case.exit_id
    ):
        raise PlatformRejected(None, "the platform answered another exit case", OTHER_CASE)
    return answer


def has_offset(entry_at: str) -> bool:
    """Whether the driver's entry time is ISO 8601 with a timezone offset. The
    platform reads a time without one on its own clock, which is not the
    garage's, and would charge for hours the car was not there."""
    try:
        parsed = datetime.fromisoformat(entry_at)
    except (TypeError, ValueError):
        return False
    return parsed.utcoffset() is not None


#: THE LOOK CHECK'S HELD COVERS: how many cases a platform's "covered" did
#: not settle, because the lane set the cover aside (`look_refused`) or could
#: not compare the look with the check on (`look_unchecked` -- a plate read
#: below the confidence, a stale copy). Each case counted once, by lane id.
COVERS_HELD: Counter[tuple[str, str]] = Counter()


def covers_held(lane_id: str | None) -> dict[str, int]:
    """This lane's held covers since the process started, by why."""
    return {why: n for (lane, why), n in COVERS_HELD.items() if lane == str(lane_id)}


def _look_kwargs(case: ExitCase) -> dict:
    """`look=` for `open_exit`, only when there is something to say: a
    platform client written before the look check takes the call unchanged."""
    look = case.look_fields()
    return {"look": look} if look else {}


def count_held(case: ExitCase, lane_id: str | None) -> None:
    """Count this case in `COVERS_HELD` once, when its cover is held."""
    if case.cover_refused and not case.held_counted:
        case.held_counted = True
        why = "look_refused" if getattr(case.pricing, "look_refused", ()) else "look_unchecked"
        COVERS_HELD[(str(lane_id), why)] += 1


def advance(case: ExitCase, platform, display: ExitDisplay | None, *, now: float) -> str:
    """One step of the case: open it, or ask how it stands; then do what it
    needs that the lane can do. `SETTLED` when the barrier may open,
    `UNANSWERED` when the platform could not be reached, otherwise `WAITING`.

    Every request here goes to this lane's own platform under its device
    token, and nothing in a request or a log line names the plate.
    """
    try:
        if case.exit_id is None:
            case.answer = _own(case, platform.open_exit(
                event_id=case.event_id,
                exit_at=case.exit_at,
                session_id=case.session_id,
                id_fields=case.fields,
                **_look_kwargs(case),
            ))
            case.exit_id = case.answer["id"]
        elif case.asked_at is not None and now - case.asked_at < EXIT_POLL_SECONDS:
            return SETTLED if case.settled else WAITING
        else:
            case.answer = _own(case, platform.get_exit(case.exit_id))
        case.asked_at = now
        case.unanswered = False
        if case.settled:
            return SETTLED
        _act(case, platform, display, now=now)
    except PlatformUnreachable as err:
        if not case.unanswered:
            log.warning("exit case unanswered; the gate stays down: %s", err)
        case.unanswered = True
        case.asked_at = now
        return UNANSWERED
    except PlatformRejected as err:
        # A case the platform will not open or act on: refused by name, kept
        # for a person. The gate stays down.
        log.warning("exit case refused; the gate stays down: %s", err.code or err.status)
        case.refused = err.code or "refused"
        case.asked_at = now
    if display is not None:
        display.show_exit(case.view())
    return SETTLED if case.settled else WAITING


def _act(case: ExitCase, platform, display: ExitDisplay | None, *, now: float) -> None:
    """What the lane does for a case that is not settled: hand the fee to the
    reader (at once after a new decline, otherwise again every
    `EXIT_RESEND_SECONDS` while it waits for a card), or pass on the driver's
    word."""
    needs = case.needs
    if needs == NEEDS_PAYMENT:
        if not case.taken and claim_typed_phone(case, platform, display):
            # HELD, AND THIS CASE'S FEE DOES NOT CARRY IT: the case is asked
            # again for the lowered fee, and no fee goes to the reader now.
            return
        payment = case.answer.get("payment") or {}
        if payment.get("status") not in (None, "open"):
            return
        if case.taken:
            # A PERSON HAS TAKEN THIS CASE (their vend at the lane): its car is
            # let out, and no fee goes to the reader for it.
            return
        if case.fee_held:
            # AN EARLIER CASE'S PAYMENT MAY STILL BE ON THE READER: its cancel
            # is queued and not yet confirmed (`PendingCancels`). This car's
            # fee waits for it, so the next driver is never shown the last
            # one's -- the order the lane used to keep by asking the cancel on
            # its own thread. The case waits; nothing blocks. Past
            # `EXIT_FEE_HELD_TELL_SECONDS` a person is told about this car.
            if case.held_since is None:
                case.held_since = now
            return
        case.held_since = None
        failure = payment.get("last_failure")
        due = (
            case.sent_at is None
            or (failure is not None and failure != case.paid_after)
            or now - case.sent_at >= EXIT_RESEND_SECONDS
        )
        if not due:
            return
        # THE FEE MAY BE ON THE READER FROM HERE ON, answered or not: a `/pay`
        # whose answer is lost may still have handed it over. Marked, and kept
        # on disk, before the request goes.
        case.pay_asked = True
        if case.on_pay is not None and not case.on_pay(case):
            # A person took the case while the mark was written: no fee goes.
            return
        try:
            answer, sent = platform.exit_pay(case.exit_id)
        except PlatformRejected as err:
            if err.code not in _PAY_NOT_REFUSED:
                raise
            if err.code == "reader_busy":
                case.busy += 1
            case.sent_at = now
            return
        finally:
            case.pay_in_flight = False
        case.answer = _own(case, answer)
        case.sent_at = now
        if sent is True:
            # ONLY WHEN THE READER TOOK IT: a fee the platform says it did not
            # hand over, or cannot say ("unknown"), is not what the reader showed.
            case.reader_fee = reader_fee_of(case)
        case.busy = 0
        case.paid_after = failure
        if sent is True or sent == "unknown":
            case.attempts += 1
        log.info("exit case: the fee was handed to the lane's reader (sent=%s, attempt %d)",
                 sent, case.attempts)
        return
    if needs == NEEDS_DRIVER_WORD and display is not None and not case.word_given:
        entry_at = display.entry_time()
        if entry_at is None:
            return
        if not has_offset(entry_at):
            # Refused here and never sent: the display asks again.
            case.refused = ENTRY_WITHOUT_OFFSET
            return
        try:
            answer = platform.exit_word(case.exit_id, entry_at)
        except PlatformRejected as err:
            # Not a time the platform takes (in the future, before the 90
            # days, not a time at all): the display asks again.
            case.refused = err.code or "entry_time_refused"
            return
        case.answer = _own(case, answer)
        case.word_given = True
        case.refused = None


#: What the platform answers a claimed phone that has a validation for the stay.
VALIDATION_HELD = "held"
#: The ledger line's code for a validation (platform `validations.js`).
VALIDATION_LINE = "validation"
#: Why a case is asked again (`LaneController._open_superseding`).
ASKED_FOR_QR = "qr"
ASKED_FOR_VALIDATION = "validation"


def carries_validation(case: ExitCase) -> bool:
    """Whether the case's fee already carries a validation line."""
    fee = (case.answer or {}).get("fee") or {}
    return any(
        isinstance(line, dict) and line.get("code") == VALIDATION_LINE
        for line in fee.get("breakdown") or []
    )


def reader_fee_of(case: ExitCase) -> dict | None:
    """`{fee_minor, currency}` of the fee in the case's answer, or None when
    it names no whole fee. Read as it came, never added up."""
    fee = (case.answer or {}).get("fee") or {}
    minor, currency = fee.get("fee_minor"), fee.get("currency")
    if not isinstance(minor, int) or isinstance(minor, bool) or not isinstance(currency, str):
        return None
    return {"fee_minor": minor, "currency": currency}


def claim_typed_phone(case: ExitCase, platform, display: ExitDisplay | None) -> bool:
    """A phone the driver typed while the case waits for payment, claimed for
    a validation on the case's stay, once per number typed, before any card
    (platform 0019, 0037). True when the claim is held and this case's fee
    does not carry it yet: the case is to be asked again.

    The number is held on the case in memory -- for the receipt too -- and
    sent in one direct request, never queued. Once the fee carries a
    validation line a number is for the receipt only. Not reached, refused
    (409), or too many tries (429): the fee as priced, the case goes on, and
    nothing is asked again. No log line or event names the number.
    """
    if display is None or case.exit_id is None:
        return False
    phone = display.receipt_phone()
    if phone is None:
        return False
    case.typed_phone = phone
    claim = getattr(platform, "exit_validation", None)
    if claim is None or carries_validation(case) or case.validation_asked_again:
        # A fee that carries a validation, or a car whose case a validation
        # has already asked again: the number is the receipt's only.
        return False
    try:
        answer = claim(case.exit_id, phone)
    except (PlatformUnreachable, PlatformRejected) as err:
        log.info("exit case: a typed phone was not claimed for a validation: %s",
                 getattr(err, "code", None) or getattr(err, "status", None))
        return False
    case.validation = answer.get("outcome")
    if case.validation != VALIDATION_HELD:
        return False
    case.validated_phone = phone
    if answer.get("on_this_case") is True:
        return False
    if payment_status(case) not in SUPERSEDE_PAYMENTS:
        # A card is being taken, or was: that fee is never lowered here.
        case.validation_not_applied = True
        log.warning("exit case: a validation is held but is not on the fee (a card is already "
                    "on it); the fee stays as priced and the platform gives the validation back "
                    "at the close")
        return False
    case.validation_ask_again = True
    case.validation_retries = 0
    case.validation_retry_at = None
    log.info("exit case: a validation is held for this stay; the case is asked again")
    return True


#: The platform's name for "the receipt for this payment was already sent"
#: (409 on the receipt route): the one refusal that is not a text that failed.
#: The driver has their text, so the screen says nothing about it.
RECEIPT_ALREADY_SENT = "receipt_sent"
#: What the view says of the text receipt when it did not go.
TEXT_RECEIPT_UNAVAILABLE = "unavailable"
#: THE LINE THE DRIVER SEES THEN, word for word, at no text credits and for a
#: text receipt that failed for any other reason. English is approved. No
#: other language is here: a translation needs its wording approved first, so
#: a display shows this line as it is until one is.
TEXT_RECEIPT_UNAVAILABLE_LINE = {"en": "Text receipts aren't available right now."}


def text_did_not_go(code: str | None) -> bool:
    """Whether a receipt call that raised is a text that did not go. Every
    failure is -- no credits, texts off, a number outside the United States
    and Canada, the provider refusing it, the platform not reached -- except
    the platform saying the receipt was already sent."""
    return code != RECEIPT_ALREADY_SENT


def send_receipt(case: ExitCase, platform, display: ExitDisplay | None) -> bool:
    """A text receipt for a paid case, when the driver gave a phone: once,
    best effort, the number passed on and kept nowhere. True when sent.

    WHEN THE TEXT DID NOT GO, for any reason (`text_did_not_go`) -- the
    account has no text credits left, texts are off, the number is outside
    the United States and Canada, the provider refused it, the platform could
    not be reached -- the driver who typed a number is told, on the screen,
    with the receipt shown there instead (`ExitCase.receipt_view`). Nothing
    is asked of the driver, and the reason is not shown. The one answer that shows nothing is
    the platform saying the receipt was already sent: that driver has it.
    """
    if display is None or case.receipt_sent or case.why != "paid" or case.exit_id is None:
        return False
    # ONE PHONE, BOTH USES: the number that got the validation; else the last
    # number typed -- after paying, or while the case waited.
    phone = case.validated_phone or display.receipt_phone() or case.typed_phone
    if phone is None:
        return False
    case.receipt_sent = True
    try:
        platform.exit_receipt(case.exit_id, phone)
    except (PlatformUnreachable, PlatformRejected) as err:
        code = getattr(err, "code", None)
        log.info("exit case: the text receipt was not sent: %s", code)
        if text_did_not_go(code):
            case.receipt_on_screen = True
            display.show_exit(case.receipt_view())
        return False
    return True


#: What `cancel_on_reader` found: the payment canceled at Stripe; the card had
#: already paid (409 `exit_paid`); the case had no payment to cancel (409
#: `no_payment`); a card still being authorised (409 `payment_in_progress`);
#: the platform not reached, a 5xx or a 429 (`failed`); or a refusal no retry
#: can change (`refused`: the case is not this lane's or not there, or Stripe
#: took another amount -- a person decides).
CANCELED = "canceled"
CANCEL_FOUND_PAID = "paid"
CANCEL_NOTHING = "nothing"
#: DEFENSIVE, never answered today: the platform's `/pay/cancel` answers a
#: superseded case 200 canceled (the supersede canceled its payment) or 409
#: `exit_paid`; it has no `exit_closed`. Read as confirmed should it ever come
#: -- a closed case has nothing left on the reader -- and harmless until then.
CANCEL_CLOSED = "closed"
CANCEL_IN_PROGRESS = "in_progress"
CANCEL_FAILED = "failed"
CANCEL_REFUSED = "refused"

#: The platform has the payment off the reader, or never had one on it: the
#: cancel is done and is not asked again.
CANCEL_CONFIRMED = frozenset({CANCELED, CANCEL_FOUND_PAID, CANCEL_NOTHING, CANCEL_CLOSED})
#: Asked again, with a bounded backoff, until the platform confirms
#: (`PendingCancels`): never dropped, and never on the lane's thread.
CANCEL_RETRY = frozenset({CANCEL_IN_PROGRESS, CANCEL_FAILED})

#: The first wait before a cancel is asked again, doubled on each failure up
#: to `EXIT_CANCEL_RETRY_MAX_SECONDS` -- asked again for as long as it takes.
EXIT_CANCEL_RETRY_FIRST_SECONDS = 1.0
EXIT_CANCEL_RETRY_MAX_SECONDS = 30.0
#: After this many failed asks a person is told, once: another car's fee may
#: still be on the reader. The lane goes on asking.
EXIT_CANCEL_TELL_AFTER = 5
#: What a person is told then, and when the platform refuses a cancel outright.
NEEDS_CANCEL_PENDING = "cancel_pending"
NEEDS_CANCEL_REFUSED = "cancel_refused"

#: How long a car's fee may wait for an earlier case's unconfirmed cancel
#: (`ExitCase.fee_held`) before a person is told about THIS car, once. The
#: fee goes on waiting: it is never sent while an earlier cancel is
#: unconfirmed; a person's let-out or the cancel confirming ends the wait.
EXIT_FEE_HELD_TELL_SECONDS = 20.0
#: What a person is told then, naming the waiting car's own case.
NEEDS_FEE_HELD = "fee_held"

#: The longest the lane's thread waits for the outbox file to take a case's
#: "its fee may be on the reader" mark before the `/pay` goes
#: (`PendingCancels.mark`). Past it the fee goes anyway and the mark reaches the
#: disk when the disk catches up: a slow disk never keeps a driver from paying.
#: A default chosen in building, not a decided rule: a healthy disk writes the mark in
#: milliseconds, and one second is the most a car waits for it.
EXIT_PAY_MARK_WAIT_SECONDS = 1.0

#: What a person is told when a registration QR covers the car at the exit
#: but its case names no stay the lane can ask again (`stay_of`): no stay was
#: found, so the platform has nothing to price again. The case stays as it
#: is -- payment or a person -- and nothing opens on the QR.
NEEDS_QR_COVERED = "qr_covered"

#: The payment states a case may be asked again in (superseded): none yet,
#: one waiting on the reader (the platform's supersede cancels it first), or
#: one already canceled -- never a paid one. The platform's payment states are
#: open, succeeded and canceled (its 0038); a card being authorised still
#: reads `open`, and the platform answers that ask-again 503
#: `payment_unsettled`, which the lane waits out (`EXIT_QR_RETRY_SECONDS`).
SUPERSEDE_PAYMENTS = frozenset({None, "open", "canceled"})

#: How long a covered QR's ask-again waits after the platform could not take
#: it (a card being authorised on the old case, or out of reach), and how many
#: times it is tried: then the QR is let go quietly -- the old case goes on as
#: it was, and the driver can scan again.
EXIT_QR_RETRY_SECONDS = 2.0
EXIT_QR_RETRIES = 5

#: How long a person's vend at the lane waits for a QR's ask-again already on
#: the network, so that it takes the case the car is really on: longer than
#: the platform client's timeout, so the ask-again has answered or failed.
EXIT_SUPERSEDE_WAIT_SECONDS = 7.0


def stay_of(case: ExitCase) -> str | None:
    """The stay this case is for: the one the lane named, or the one the
    platform found and answered (`session_id`). None when there is none."""
    if case.session_id:
        return case.session_id
    found = (case.answer or {}).get("session_id")
    return found if isinstance(found, str) and found else None


def payment_status(case: ExitCase) -> str | None:
    """The case's payment status as last answered, or None: no payment."""
    payment = (case.answer or {}).get("payment")
    return payment.get("status") if isinstance(payment, dict) else None

#: The vend authorities the platform's close takes as `let_out_by` (platform
#: 0042; `human_open_and_flag` is marked flagged on its change-log line). It
#: refuses any other with a 400, and a refused close is dropped from the
#: outbox, not sent again: a close for another authority goes without it.
LET_OUT_AUTHORITIES = frozenset({"display_code_confirmed", "human_open_now",
                                 "human_open_and_flag"})


def cancel_on_reader(case: ExitCase, platform) -> str | None:
    """Cancel the case's payment at Stripe and take it off the lane's reader,
    through the platform (`/exits/:id/pay/cancel`): the lane let the case go,
    or a person opened for it. Only a case whose fee may be on the reader (a
    `/pay` was asked, answered or not); None for any other. One ask, on the
    caller's thread: the lane itself no longer calls this -- it queues the
    cancel on `PendingCancels`, and the drain asks (`cancel_payment`) until
    the platform confirms; a failed cancel is never dropped (it once left
    another car's fee on the reader).

    A card that had already paid (`exit_paid`) is not a failure: the platform
    has the case settled as paid, and nothing was canceled. It opens nothing
    by itself -- a case is let go only once its car has left the loop or a
    person has opened, and the barrier opens for a paid case only through
    `_let_out`, for the car still on the loop. A card still being authorised
    (`payment_in_progress`) opens nothing either."""
    if platform is None or case.exit_id is None or not case.may_be_on_reader:
        return None
    return cancel_payment(case.exit_id, platform)


def cancel_payment(exit_id: str, platform) -> str:
    """One ask of `/exits/:id/pay/cancel`, read into one of the outcomes above.
    The case's id is the only thing sent; nothing here names a plate."""
    try:
        platform.exit_pay_cancel(exit_id)
    except PlatformRejected as err:
        if err.code == "exit_paid":
            log.info("exit case: the card had already paid; the platform settled the case "
                     "as paid, and nothing was canceled")
            return CANCEL_FOUND_PAID
        if err.code == "no_payment":
            log.info("exit case: the case has no payment to cancel")
            return CANCEL_NOTHING
        if err.code == "exit_closed":
            log.info("exit case: the platform has closed the case; nothing is left to cancel")
            return CANCEL_CLOSED
        if err.code == "payment_in_progress":
            log.info("exit case: a card is being authorised; the payment was not canceled yet")
            return CANCEL_IN_PROGRESS
        if err.status == 429:
            log.warning("exit case: the payment cancel was rate limited; it is asked again")
            return CANCEL_FAILED
        log.warning("exit case: the platform refused the payment cancel: %s",
                    err.code or err.status)
        return CANCEL_REFUSED
    except PlatformUnreachable as err:
        log.warning("exit case: the payment could not be canceled yet: %s",
                    err.__class__.__name__)
        return CANCEL_FAILED
    return CANCELED


@dataclass
class _Pending:
    attempts: int
    due: float
    told: bool = False


def cancel_backoff(attempts: int) -> float:
    """The wait after `attempts` failed asks: 1, 2, 4, 8, 16, then 30 seconds
    for as long as it takes."""
    return min(EXIT_CANCEL_RETRY_MAX_SECONDS,
               EXIT_CANCEL_RETRY_FIRST_SECONDS * 2 ** max(0, attempts - 1))


class PendingCancels:
    """The payment cancels the platform has not confirmed, by exit case id,
    each with the next time it is due. Kept on disk through the event queue
    (`EventQueue.keep_cancel`) when it has a store, so a restart asks again
    for every one -- due at once.

    AND THE CASES WHOSE FEE MAY BE ON THE READER (`mark`): kept on disk the
    same way before their `/pay` goes, but not asked while the case is the
    car's. A let-go turns the mark into a cancel (`add`); a case let out once
    settled drops it (`unmark`); a restart asks every mark it finds, because
    no case outlives the process.

    Two threads meet here: the lane's adds a cancel that failed, the drain's
    asks again (`LaneController.retry_cancels`). One lock, never held across
    a network call."""

    def __init__(self, clock, events=None) -> None:
        self._clock = clock
        self._events = events
        self._lock = threading.Lock()
        self._pending: dict[str, _Pending] = {}
        #: Live cases whose fee may be on the reader: on disk, not asked.
        self._marked: set[str] = set()
        held = events.held_cancels() if events is not None else []
        now = clock()
        for exit_id in held:
            self._pending[exit_id] = _Pending(attempts=0, due=now)

    def add(self, exit_id: str) -> None:
        """A cancel to ask, due at once. The lane's thread only queues it
        here; the drain's asks (`LaneController.retry_cancels`)."""
        with self._lock:
            self._marked.discard(exit_id)
            if exit_id in self._pending:
                return
            self._pending[exit_id] = _Pending(attempts=0, due=self._clock())
        if self._events is not None:
            self._events.keep_cancel(exit_id, self._clock())

    def mark(self, exit_id: str) -> None:
        """This live case's fee may be on the reader from now on: kept on disk
        as a cancel a restart asks, waiting at most
        `EXIT_PAY_MARK_WAIT_SECONDS` for the disk to take it, and not asked
        while the case is the car's. Once per case."""
        with self._lock:
            if exit_id in self._pending or exit_id in self._marked:
                return
            self._marked.add(exit_id)
        if self._events is None:
            return
        self._events.keep_cancel(exit_id, self._clock())
        if not self._events.written_so_far(EXIT_PAY_MARK_WAIT_SECONDS):
            log.warning("exit case: the outbox file did not take the mark that a fee may be "
                        "on the reader within %.1fs; the fee goes to the reader, and the mark "
                        "is written when the disk catches up", EXIT_PAY_MARK_WAIT_SECONDS)

    def unmark(self, exit_id: str | None) -> None:
        """A marked case let out once settled: there is nothing to cancel for
        it (the platform's close takes any open payment off), and its mark is
        dropped from memory and disk."""
        with self._lock:
            known = exit_id in self._marked and exit_id not in self._pending
            self._marked.discard(exit_id)
        if known and self._events is not None:
            self._events.forget_cancel(exit_id)

    def others(self, exit_id: str | None) -> bool:
        """Whether a cancel for any OTHER case is still unconfirmed: that
        case's payment may still be on the reader."""
        with self._lock:
            return any(pending != exit_id for pending in self._pending)

    def due(self) -> list[str]:
        now = self._clock()
        with self._lock:
            return [exit_id for exit_id, p in self._pending.items() if p.due <= now]

    def failed(self, exit_id: str) -> tuple[int, bool]:
        """One more failed ask: the attempts so far, and whether a person is
        to be told now (once, at `EXIT_CANCEL_TELL_AFTER`)."""
        with self._lock:
            pending = self._pending.get(exit_id)
            if pending is None:
                return 0, False
            pending.attempts += 1
            pending.due = self._clock() + cancel_backoff(pending.attempts)
            tell = pending.attempts >= EXIT_CANCEL_TELL_AFTER and not pending.told
            pending.told = pending.told or tell
            return pending.attempts, tell

    def settle(self, exit_id: str) -> None:
        """Confirmed, or refused for good: never asked again."""
        with self._lock:
            self._marked.discard(exit_id)
            known = self._pending.pop(exit_id, None) is not None
        if known and self._events is not None:
            self._events.forget_cancel(exit_id)

    def __contains__(self, exit_id: object) -> bool:
        with self._lock:
            return exit_id in self._pending

    def __len__(self) -> int:
        with self._lock:
            return len(self._pending)
