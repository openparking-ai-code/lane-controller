#!/usr/bin/env python3
"""The control for the two device drivers: the gate box and the cameras.

These are the first lines in this package that talk to equipment on a lane:
one pulses the relay that opens a barrier, one reads the cameras a car is
identified by. Every break below undoes one of their safety rules at the line
that carries it, and the suite must go red for each. A pass is the failure.

  pulse_is_a_hold           the relay is switched on and never off: the
                            barrier is held open
  url_password_allowed      a password in a device address is accepted
  secret_echoed             a refused credential file is quoted in the refusal
  unknown_reads_occupied    a box that stopped answering still reads a car on
                            the loop, so it can arm and open
  mapping_not_checked       inputs that do not match the declared loops start
  any_file_mode             a credential file anyone can read is read
  redirect_followed         a redirect is followed with the credentialed request
  vend_failure_swallowed    a pulse that did not reach the box is recorded as
                            a vend
  basic_for_the_gate_box    the barrier's credential is sent in the clear
  digest_gives_up_for_good  one refused login and the driver never logs in
                            again; six logins per refused request
  camera_raises             a camera failure is an exception into the lane
  camera_no_deadline        a camera dripping bytes holds the car for ever
  headers_not_bounded       a camera sending its reply headers a byte at a
                            time holds the car past the deadline
  not_a_jpeg_accepted       anything a camera answers is a picture
  fault_never_reported      a failed device never reaches the health route
  health_says_ok            a device nobody measured as failed reads `ok`
  failed_pulse_keeps_the_decision
                            a pulse that certainly did not happen still uses
                            the decision up: the retry opens nothing
  failed_pulse_unanswered   a failed pulse leaves the caller with no answer
  unconfirmed_pulse_given_back
                            a pulse that may have happened is taken as not
                            sent, so the barrier can open twice
  pulse_wait_excludes_the_pulse
                            the wait for a pulse's answer leaves out the pulse
  stale_answered_every_time a unit that always says "stale" is answered every
                            time, not once
  stale_false_read_as_stale a refusal that says stale=FALSE is answered again
  stale_searched_not_parsed a refusal whose realm contains "stale=true" is
                            answered again
  count_reset_only_on_refusal
                            six challenges in a scheme it cannot speak leave
                            the Digest count at its limit for the next request
  count_reset_only_on_own_refusal
                            the count is reset only where the handler raises
                            its own refusal; unusable challenges lock it
  pulse_not_bounded         the pulse is held by the socket timeout alone: a
                            box that drips its answer holds the lane
  second_pulse_while_first_waits
                            a pulse still waiting for its answer is forgotten
                            and a second one is sent
  unanswerable_challenge_unnamed
                            a challenge the driver cannot answer is reported
                            by the error's type name only
  box_url_path_allowed      a path, query or fragment on the gate box address
                            is accepted
  parser_not_line_anchored  a reading is found inside other words
  checklist_without_relay_idle
                            the checklist forgets to set the relay to rest open
  error_body_may_have_opened
                            the box's own Error answer is read as one that may
                            have opened, so the decision is kept
  allow_not_sent_used_up    an automatic open whose pulse certainly did not
                            happen is used up, and nobody can open the car
  password_trimmed          the credential line is trimmed
  unconfirmed_answer_uncoded
                            the may-have-opened answer carries no fixed code
  server_error_not_sent     a 5xx is read as a refusal before the box acted,
                            so a box that pulsed and failed is pulsed again
  held_case_left_out        a held automatic open keeps its exit case: a
                            paid car closed with no case, never let out
  held_close_unpriced       a held open a person completes closes unpriced
  held_case_closed_as_taken a held open's paid case is closed as a case a
                            person took: payment cancelled, no receipt
  hold_outlives_its_car     the hold is never cleared or compared, so the
                            next car's allow can be completed again
  qr_pulsed_before_its_claim
                            a QR's open claims nothing before the relay
  held_allow_completed_twice
                            a held allow stays completable after its one
                            completion pulsed: a second try pulses again
  held_close_at_completion_time
                            a held open a person let out closes at the
                            person's time, not its price's
  qr_claims_a_completed_refusal
                            a QR's claim takes a refusal a person's open
                            completed after the QR's last check
  box_words_hidden          an unexpected answer is reported without its words
  checklist_without_restart the checklist fixes the role and forgets the
                            restart that clears the refused pulse
"""

from __future__ import annotations

import sys

from _control import intact, judge, run

SUITE = [
    "-q",
    "tests/test_gate_box.py",
    "tests/test_snapshot_camera.py",
    # The lane's side of a failed pulse: the decision given back or kept, and
    # the caller answered either way.
    "tests/test_vend.py::test_a_pulse_that_certainly_did_not_happen_gives_the_decision_back",
    "tests/test_vend.py::test_a_pulse_the_relay_did_not_confirm_keeps_the_decision_and_is_answered",
    "tests/test_vend.py::test_an_automatic_open_that_certainly_did_not_happen_can_still_be_completed",
    "tests/test_vend.py::test_an_automatic_open_the_relay_did_not_confirm_is_not_completed_again",
    "tests/test_exit_case.py::test_a_settled_exit_whose_pulse_did_not_happen_opens_on_the_next_turn",
    "tests/test_exit_case.py::test_a_settled_exit_whose_pulse_was_not_confirmed_is_not_opened_twice",
    # A held automatic open: closed as the paid car it is, and ended with its car.
    "tests/test_exit_case.py::"
    "test_a_paid_exit_whose_automatic_pulse_did_not_happen_is_let_out_by_a_person_as_paid",
    "tests/test_exit_case.py::"
    "test_a_paid_exit_whose_automatic_pulse_did_not_happen_opens_once_on_the_next_turn",
    "tests/test_vend.py::test_a_held_automatic_open_ends_with_its_car",
    # A QR's open: claimed before the relay, so never a second pulse.
    "tests/test_qr_scanner.py::test_a_qr_open_the_relay_did_not_confirm_is_never_pulsed_again",
    "tests/test_qr_scanner.py::test_a_qr_open_that_certainly_did_not_happen_can_be_opened_once",
    # A held allow: a display code may complete it, once.
    "tests/test_qr_scanner.py::"
    "test_a_display_code_completes_a_held_allow_once_and_nothing_pulses_again",
    # A person's open between the QR's last check and its claim.
    "tests/test_qr_scanner.py::test_a_qr_claim_refuses_a_refusal_a_person_opened_first",
]

BREAKS = [
    ("pulse_is_a_hold", "the relay is held on"),
    ("url_password_allowed", "a password in an address is accepted"),
    ("secret_echoed", "a credential file is quoted in a refusal"),
    ("unknown_reads_occupied", "an unanswering box still reads a car"),
    ("mapping_not_checked", "inputs that do not match the loops start"),
    ("any_file_mode", "a credential file anyone can read is read"),
    ("redirect_followed", "a redirect is followed"),
    ("vend_failure_swallowed", "a pulse that failed is recorded as a vend"),
    ("basic_for_the_gate_box", "the barrier's credential goes in the clear"),
    ("digest_gives_up_for_good", "one refusal and the driver never logs in again"),
    ("camera_raises", "a camera failure reaches the lane as an exception"),
    ("camera_no_deadline", "a dripping camera holds the car"),
    ("not_a_jpeg_accepted", "anything is a picture"),
    ("fault_never_reported", "a failed device never reaches the health route"),
    ("health_says_ok", "an unmeasured device reads ok"),
    ("headers_not_bounded", "trickled reply headers hold the car"),
    ("failed_pulse_keeps_the_decision", "a pulse that did not happen uses the decision up"),
    ("failed_pulse_unanswered", "a failed pulse is not answered"),
    ("unconfirmed_pulse_given_back", "a pulse that may have happened is given back"),
    ("pulse_wait_excludes_the_pulse", "the pulse wait leaves out the pulse"),
    ("stale_answered_every_time", "a stale nonce is answered every time"),
    ("stale_false_read_as_stale", "stale=FALSE is read as stale"),
    ("count_reset_only_on_refusal", "the count is reset after a refusal only"),
    ("stale_searched_not_parsed", "the stale flag is found in the text"),
    ("count_reset_only_on_own_refusal", "the count is reset on its own refusal only"),
    ("pulse_not_bounded", "the pulse is held by the socket timeout alone"),
    ("second_pulse_while_first_waits", "a second pulse is sent while the first waits"),
    ("unanswerable_challenge_unnamed", "an unanswerable challenge is named by error type"),
    ("box_url_path_allowed", "a path on the gate box address is accepted"),
    ("parser_not_line_anchored", "a reading is found inside other words"),
    ("checklist_without_relay_idle", "the checklist forgets the relay's idle state"),
    ("error_body_may_have_opened", "the box's Error answer is read as may-have-opened"),
    ("allow_not_sent_used_up", "an automatic open that never happened is used up"),
    ("password_trimmed", "the credential line is trimmed"),
    ("unconfirmed_answer_uncoded", "the may-have-opened answer carries no code"),
    ("server_error_not_sent", "a 5xx is read as a refusal before the box acted"),
    ("held_case_left_out", "a held automatic open keeps its exit case"),
    ("held_close_unpriced", "a held open a person completes closes unpriced"),
    ("held_case_closed_as_taken", "a held open's paid case is closed as taken"),
    ("hold_outlives_its_car", "a held open outlives its car"),
    ("qr_pulsed_before_its_claim", "a QR's open claims nothing before the relay"),
    ("held_allow_completed_twice", "a completed held allow can be completed again"),
    ("held_close_at_completion_time", "a held open a person let out closes at the person's time"),
    ("qr_claims_a_completed_refusal", "a QR's claim takes a refusal a person already opened"),
    ("box_words_hidden", "the box's own words are hidden"),
    ("checklist_without_restart", "the checklist forgets the restart"),
]

CLEAN = {"BREAK_DEVICES": ""}

failures = 0

print("== control A: the device suites must PASS intact ==")
collected, _ = intact(SUITE, CLEAN)
if collected < 0:
    failures += 1

print("\n== control B: each break must make them FAIL ==")
for mode, description in BREAKS:
    if not judge(mode, description, collected, run(SUITE, {"BREAK_DEVICES": mode})):
        failures += 1

if failures:
    print(f"\n{failures} control(s) failed. Do not trust the device tests.", file=sys.stderr)
    sys.exit(1)
print("\nall controls OK — the suites fail on every safety rule the drivers carry.")
