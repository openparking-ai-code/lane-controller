#!/usr/bin/env python3
"""The control for a validation at the exit case.

Runs tests/test_exit_validation.py once intact, where it must pass, and once
for each break below, where it must FAIL. Every break is a plant in a COPY of
the tree -- `src/` of the copy goes first on the path -- and never in the
fixture that drives it; no tracked file is edited.

  never_claimed              a phone typed while the case waits is never claimed
  claimed_on_validated_fee   a number is claimed though the fee carries a validation
  claim_failure_raises       a 409 or 429 on the claim stops the case
  held_here_asks_again       `held` on this case still asks the case again
  fee_out_on_held_turn       the fee goes to the reader on the turn the claim is held
  asked_again_while_paid     a case whose card is being taken is asked again
  unsettled_never_let_go     a 503 on the ask-again is waited out forever
  unsettled_not_waited       a 503 on the ask-again is asked again at once
  refused_asked_again        a refused ask-again is asked again
  old_payment_on_reader      the old case's payment is left on the reader
  phone_not_carried          the asked-again case loses the driver's number
  receipt_not_validated      the receipt ignores the number that got the validation
  phone_logged               the number is in a log line
  phone_in_repr              the number is in the case's printed form
  wrong_route                the client claims somewhere the platform does not serve
  outcome_guessed            an answer without an outcome is taken as one
  validated_phone_unset      the receipt goes to a later number, not the validated one
  claim_while_taken          a number is claimed for a case a person has taken
  ask_again_while_taken      a case a person has taken is asked again
  never_asked_again          a held validation never asks the case again
  asked_again_twice          the asked-again case may be asked again for a validation
  claimed_after_ask_again    a number is claimed once the case was asked again
  lowered_while_taken        a held claim on a fee being taken sets it to be lowered
  close_not_shown            the close does not say the reader showed the discounted fee
  shown_unvalidated          a fee as priced is reported on the close as shown
  shown_not_sent             a fee the reader did not take is reported on the close
  case_over_seal             the case's figure goes ahead of the reader's own seal
  failure_silent             a failed ask-again is not said plainly

Each run has a time limit (EXIT_VALIDATION_RUN_LIMIT_SECONDS, five minutes by
default) and runs in its own process group. A run past it is stopped with
every process it started and reported as not measured -- never counted as
caught. An interrupt or a stop signal ends the current run the same way, with
nothing counted, and the staged copies are removed. Each run's temporary
folder (pytest's own included) is inside its staged copy, so a stopped run
leaves nothing behind once the copy goes, and no run touches the temporary
folders pytest keeps for anything else.
"""

from __future__ import annotations

import atexit
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

from _control import counts, judge, tail

ROOT = Path(__file__).resolve().parent.parent
SUITE = ["-q", "tests/test_exit_validation.py"]
RUN_LIMIT_SECONDS = (
    float(os.environ["EXIT_VALIDATION_RUN_LIMIT_SECONDS"])
    if float(os.environ.get("EXIT_VALIDATION_RUN_LIMIT_SECONDS") or 0) > 0
    else 300.0
)

CONTROLLER = "src/lane_controller/controller.py"
EXIT_CASE = "src/lane_controller/exit_case.py"
CLIENT = "src/lane_controller/platform_client.py"

BREAKAGES = [
    ("never_claimed", "a typed phone is never claimed", EXIT_CASE,
     '    claim = getattr(platform, "exit_validation", None)\n',
     "    claim = None\n"),
    ("claimed_on_validated_fee", "a validated fee is claimed again", EXIT_CASE,
     "    if claim is None or carries_validation(case) or case.validation_asked_again:\n",
     "    if claim is None or case.validation_asked_again:\n"),
    ("claim_failure_raises", "a refused claim stops the case", EXIT_CASE,
     "    except (PlatformUnreachable, PlatformRejected) as err:\n"
     '        log.info("exit case: a typed phone was not claimed',
     "    except PlatformUnreachable as err:\n"
     '        log.info("exit case: a typed phone was not claimed'),
    ("held_here_asks_again", "held on this case asks again", EXIT_CASE,
     '    if answer.get("on_this_case") is True:\n',
     "    if False:\n"),
    ("fee_out_on_held_turn", "the fee goes out on the held turn", EXIT_CASE,
     "            # again for the lowered fee, and no fee goes to the reader now.\n"
     "            return\n",
     "            # again for the lowered fee, and no fee goes to the reader now.\n"
     "            pass\n"),
    ("asked_again_while_paid", "a paying case is asked again", CONTROLLER,
     "            if exit_case.payment_status(case) not in exit_case.SUPERSEDE_PAYMENTS"
     " or stay is None:\n",
     "            if stay is None:\n"),
    ("unsettled_never_let_go", "a 503 is waited out forever", CONTROLLER,
     "                    if case.validation_retries < exit_case.EXIT_QR_RETRIES:\n",
     "                    if True:\n"),
    ("unsettled_not_waited", "a 503 is asked again at once", CONTROLLER,
     "                        case.validation_retry_at = self._clock()"
     " + exit_case.EXIT_QR_RETRY_SECONDS\n",
     "                        case.validation_retry_at = self._clock()\n"),
    ("refused_asked_again", "a refused ask-again is asked again", CONTROLLER,
     "                with self._exit_lock:\n"
     "                    case.validation_ask_again = False\n"
     "                    case.validation_retry_at = None\n"
     "                    case.validation_not_applied = True\n"
     "                self._validation_not_applied(\n"
     '                    f"the platform refused to ask the case again',
     "                self._validation_not_applied(\n"
     '                    f"the platform refused to ask the case again'),
    ("old_payment_on_reader", "the old payment stays on the reader", CONTROLLER,
     "        # asked off this thread until the platform confirms it.\n"
     "        self._cancel_on_reader(case)\n",
     "        # asked off this thread until the platform confirms it.\n"),
    ("phone_not_carried", "the asked-again case loses the number", CONTROLLER,
     "            typed_phone=case.typed_phone,\n"
     "            validated_phone=case.validated_phone,\n",
     ""),
    ("receipt_not_validated", "the receipt ignores the validated number", EXIT_CASE,
     "    phone = case.validated_phone or display.receipt_phone() or case.typed_phone\n",
     "    phone = display.receipt_phone()\n"),
    ("phone_logged", "the number is logged", EXIT_CASE,
     '    log.info("exit case: a validation is held for this stay; the case is asked again")\n',
     '    log.info("exit case: a validation is held for %s; the case is asked again", phone)\n'),
    ("phone_in_repr", "the number is printed with the case", EXIT_CASE,
     "    typed_phone: str | None = field(default=None, repr=False, compare=False)\n",
     "    typed_phone: str | None = None\n"),
    ("wrong_route", "the client claims on another route", CLIENT,
     '/validation", {"phone": phone})',
     '/validations", {"phone": phone})'),
    ("outcome_guessed", "an answer with no outcome is taken", CLIENT,
     '        if not isinstance(validation, dict) or not isinstance(validation.get("outcome"),'
     " str):\n"
     '            raise PlatformRejected(None, "the platform answered no validation outcome")\n',
     '        if not isinstance(validation, dict):\n'
     '            validation = {"outcome": None}\n'),
    ("validated_phone_unset", "the receipt goes to a later number", EXIT_CASE,
     "    case.validated_phone = phone\n",
     ""),
    ("claim_while_taken", "a taken case's number is claimed", EXIT_CASE,
     "        if not case.taken and claim_typed_phone(case, platform, display):\n",
     "        if claim_typed_phone(case, platform, display):\n"),
    ("ask_again_while_taken", "a taken case is asked again", CONTROLLER,
     "            if self._exit_case is not case or case.taken or not case.validation_ask_again:\n",
     "            if self._exit_case is not case or not case.validation_ask_again:\n"),
    ("never_asked_again", "a held validation never asks the case again", CONTROLLER,
     "        if case.validation_ask_again:\n"
     "            self._validation_asks_case_again(case)\n",
     "        if False:\n"
     "            self._validation_asks_case_again(case)\n"),
    ("asked_again_twice", "the asked-again case may be asked again", CONTROLLER,
     "            # Asked again once: a later held answer on the new case asks nothing.\n"
     "            validation_asked_again=True,\n",
     ""),
    ("claimed_after_ask_again", "a number is claimed once the case was asked again", EXIT_CASE,
     "    if claim is None or carries_validation(case) or case.validation_asked_again:\n",
     "    if claim is None or carries_validation(case):\n"),
    ("lowered_while_taken", "a held claim on a fee being taken lowers it", EXIT_CASE,
     "    if payment_status(case) not in SUPERSEDE_PAYMENTS:\n"
     "        # A card is being taken, or was: that fee is never lowered here.\n",
     "    if False:\n"),
    ("close_not_shown", "the close does not say the discounted fee was shown", CONTROLLER,
     '            {"reader_shown": case_shown} if case_shown else {}\n',
     "            {}\n"),
    ("shown_unvalidated", "a fee as priced is reported as shown", CONTROLLER,
     "            if not exit_case.carries_validation(case):\n",
     "            if False:\n"),
    ("shown_not_sent", "a fee the reader did not take is reported shown", EXIT_CASE,
     "        if sent is True:\n"
     "            # ONLY WHEN THE READER TOOK IT",
     "        if True:\n"
     "            # ONLY WHEN THE READER TOOK IT"),
    ("case_over_seal", "the case's figure goes ahead of the reader's seal", CONTROLLER,
     "        reader_shown = self._reader_shown(exit_pricing) or (\n",
     "        reader_shown = (\n"),
    ("failure_silent", "a failed ask-again is not said", CONTROLLER,
     '        log.warning("lane %s: a validation is held but is not on the fee',
     '        log.debug("lane %s: a validation is held but is not on the fee'),
]

# The run in progress, as its process group, and the staged copies not yet
# removed: an exit or a stop signal ends the one and removes the others.
_current_group: int | None = None
_staged: set[Path] = set()


def stop_current_run() -> None:
    global _current_group
    group, _current_group = _current_group, None
    if group is None:
        return
    try:
        os.killpg(group, signal.SIGKILL)
    except ProcessLookupError:
        pass  # the group is already gone


def _clean_up() -> None:
    stop_current_run()
    for copy in list(_staged):
        shutil.rmtree(copy, ignore_errors=True)


def _stopped_by(signum: int, _frame) -> None:
    _clean_up()
    name = signal.Signals(signum).name
    print(f"\n{name}: the current run was stopped with every process it started; "
          "nothing counted.", file=sys.stderr)
    sys.exit(128 + signum)


atexit.register(_clean_up)
signal.signal(signal.SIGINT, _stopped_by)
signal.signal(signal.SIGTERM, _stopped_by)


def stage() -> Path:
    copy = Path(tempfile.mkdtemp(prefix="lane-exit-validation-control-"))
    _staged.add(copy)
    for entry in ("src", "tests", "scripts"):
        shutil.copytree(ROOT / entry, copy / entry)
    shutil.copy(ROOT / "pyproject.toml", copy / "pyproject.toml")
    (copy / "tmp").mkdir()
    return copy


def plant(path: Path, before: str, after: str) -> bool:
    """Exactly once, or the plant measures nothing."""
    text = path.read_text()
    if text.count(before) != 1:
        return False
    path.write_text(text.replace(before, after))
    return True


def unstage(copy: Path) -> None:
    shutil.rmtree(copy, ignore_errors=True)
    _staged.discard(copy)


def run_in(copy: Path) -> tuple[subprocess.CompletedProcess, str | None]:
    """One run of the suite in its own process group, and why it was stopped
    (None: it ran to its end). A stopped run measured nothing."""
    global _current_group
    # The run's temporary folder is in its copy: removed with it, however the run ends.
    env = {**os.environ, "PYTHONPATH": str(copy / "src"), "TMPDIR": str(copy / "tmp")}
    args = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", *SUITE]
    child = subprocess.Popen(
        args, cwd=copy, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, start_new_session=True,
    )
    _current_group = child.pid
    stopped = None
    try:
        out, err = child.communicate(timeout=RUN_LIMIT_SECONDS)
    except subprocess.TimeoutExpired:
        stopped = f"past {RUN_LIMIT_SECONDS:g} s"
        stop_current_run()
        out, err = child.communicate()
    # Anything the run left behind in its group goes with it.
    stop_current_run()
    if stopped is None and child.returncode < 0:
        stopped = signal.Signals(-child.returncode).name
    return subprocess.CompletedProcess(args, child.returncode, out, err), stopped


failures = 0

print("== control A: the exit-validation suite must PASS intact, in a copy ==")
copy = stage()
try:
    result, stopped = run_in(copy)
finally:
    unstage(copy)
if stopped is not None:
    print(f"  CONTROL A STOPPED ({stopped}) — not measured", file=sys.stderr)
    sys.exit(1)
got = counts(result)
if result.returncode != 0 or got["failed"] or got["errors"] or got["passed"] < 1:
    print(f"  CONTROL A FAILED — {tail(result)}", file=sys.stderr)
    print(result.stdout, file=sys.stderr)
    sys.exit(1)
collected = got["passed"]
print(f"  control A OK — {collected} passed")

print("\n== control B: each breakage must make it FAIL ==")
for name, why, file, before, after in BREAKAGES:
    copy = stage()
    try:
        if not plant(copy / file, before, after):
            print(f"  {name.ljust(26)} *** ANCHOR NOT FOUND in {file} ***", file=sys.stderr)
            failures += 1
            continue
        result, stopped = run_in(copy)
        if stopped is not None:
            print(f"  {name.ljust(26)} *** STOPPED ({stopped}) — not measured, not counted as "
                  "caught ***", file=sys.stderr)
            failures += 1
        elif not judge(name, why, collected, result, width=26):
            failures += 1
    finally:
        unstage(copy)

if failures:
    print(f"\n{failures} control(s) failed. Do not trust the exit-validation tests.",
          file=sys.stderr)
    sys.exit(1)
print("\nall controls OK — the exit-validation suite fails when a validation at the exit "
      "is broken.")
