#!/bin/sh
# test_doors.sh — every door listed in README "Requirements and floor" must probe WORKS or
# REASON at the base floor (never CRASH, never SILENT). Run: sh tests/test_doors.sh
# The probe classifier (floor-sandbox.sh): WORKS = exit 0 + stdout; REASON = non-zero +
# a stderr line naming the dependency or an install command; SILENT/CRASH fail here.
set -u
HERE=$(cd "$(dirname "$0")" && pwd)
ROOT=$(cd "$HERE/.." && pwd)
fail=0
STEPS=$(mktemp)
printf 'true\n' > "$STEPS"

probe() { # <name> <cmd>
  name=$1; cmd=$2
  out=$(floor-sandbox.sh macos "$STEPS" --probe "$cmd" 2>/dev/null | tail -1)
  case $out in
    WORKS*|REASON*) printf 'ok   %s: %s\n' "$name" "$out" ;;
    *) printf 'FAIL %s: %s\n' "$name" "$out"; fail=1 ;;
  esac
}

# the hook door (all four hooks.json events): base floor -> ONE reason on stdout, exit 0
# (no DOOR_SESSION pin: each probe run is its own session — a pinned key would leave its
# once-per-session marker in /tmp and every later run would read SILENT)
probe hook-door "sh '$ROOT/bin/ss-door' --hook '$ROOT/bin/summon-skills.py' hook prompt"
# the CLI door (README + SKILL.md document this route): base floor, no TTY -> ONE reason on stderr
probe cli-door "sh '$ROOT/bin/ss-door' '$ROOT/bin/summon-skills.py' --help"

rm -f "$STEPS"
if [ "$fail" -eq 0 ]; then
  echo "all doors WORKS/REASON at the base floor"
fi
exit "$fail"
