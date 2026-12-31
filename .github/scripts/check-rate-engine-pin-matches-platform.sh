#!/usr/bin/env bash
# The lane's rate-engine pin must be the platform's.
#
# The platform prices the exit case (the fee a card is charged); this lane
# prices the number the driver reads on the display, with the engine
# in-process. Two different engine commits can give two different numbers for
# the same stay. So the commit pinned in pyproject.toml must equal the
# platform's `rate-engine.pin` on the platform's main.
#
# Needs read access to the platform (PLATFORM_READ_KEY, through
# sibling-read.sh). Without it the check cannot see the platform's pin, and it
# fails rather than pass unseen -- except in the published copy, where the
# platform's copy is published later: there it says so in one line and skips.
# Every other check runs there as normal.
set -euo pipefail

PIN=$(grep -oE 'openparking-rate-engine @ git\+https://github\.com/openparking-ai-code/rate-engine@[0-9a-f]{40}' pyproject.toml \
      | grep -oE '[0-9a-f]{40}$' || true)
if [ -z "$PIN" ]; then
  echo "no 40-character rate-engine commit pin found in pyproject.toml"
  exit 1
fi

TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
if ! git clone --quiet --depth 1 --branch main https://github.com/openparking-ai-code/platform.git "$TMP/platform" 2>/dev/null; then
  case "${GITHUB_REPOSITORY:-}" in
    openparking-ai-code/*)
      echo "Skipped: needs the platform copy, published later."
      exit 0
      ;;
  esac
  echo "FAIL: cannot read the platform's main, so its rate-engine pin cannot be compared."
  echo "      This job needs PLATFORM_READ_KEY (a read-only deploy key on openparking-ai-code/platform)."
  exit 1
fi

PLATFORM_PIN=$(tr -d '[:space:]' < "$TMP/platform/rate-engine.pin")
echo "lane pin:     $PIN"
echo "platform pin: $PLATFORM_PIN"
if [ "$PIN" != "$PLATFORM_PIN" ]; then
  echo "FAIL: the lane and the platform run different rate-engine commits."
  echo "      Re-pin pyproject.toml to the platform's rate-engine.pin, in its own PR."
  exit 1
fi
echo "OK: the lane runs the platform's rate engine."
