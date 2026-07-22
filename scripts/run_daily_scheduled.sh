#!/bin/bash
# Wrapper invoked by the com.weekendwarrior.mugshop.daily LaunchAgent
# (~/Library/LaunchAgents/com.weekendwarrior.mugshop.daily.plist) at 9:00 AM,
# 1:00 PM, and 5:00 PM daily (2026-07-21: spread across 3 separate runs
# instead of one run publishing all 3 lanes back-to-back — see HANDOFF.md's
# "What changed 2026-07-21" item 7). Runs the real, live `daily` command
# capped to 1 lane per invocation via `--max-lanes 1` (no --dry-run/
# --printify-draft — see HANDOFF.md's "READ THIS FIRST") and fires a macOS
# notification only on a real failure (`daily`'s own exit code is 0 unless a
# lane hit "skipped_error" — normal QC rejections keep exit 0, see src/cli.py,
# and a run landing after the day's 3 lanes are already published is also
# exit 0 — "daily_limit_reached" is expected, not a failure, if a run ever
# overlaps with itself).
#
# Fix (2026-07-22, live incident): the 9am run once sat frozen for ~6 hours
# because the Mac went to sleep moments after the script started — launchd's
# calendar trigger fired fine, but macOS suspended the whole process mid-run
# until the lid was opened again, and the 1pm trigger never fired at all
# since launchd won't start a second instance while the first is still
# "running" (even frozen-asleep counts). `caffeinate -i` below holds a
# "prevent idle sleep" assertion for exactly the lifetime of the `daily`
# process — it does NOT guarantee the Mac is awake at the scheduled trigger
# time in the first place (that's an Energy Saver / physically-keep-it-awake
# concern, outside what this script can control), only that a run which DID
# start won't get suspended partway through.
set -uo pipefail

PROJECT_DIR="/Users/evanoconnor/Library/CloudStorage/OneDrive-UniversityofTennessee/Claude/Etsy Mug Shop"
LOG_DIR="$PROJECT_DIR/logs/scheduled_runs"
mkdir -p "$LOG_DIR"
LOG_FILE="$LOG_DIR/$(date -u +%Y-%m-%d_%H%M%S).log"

cd "$PROJECT_DIR" || exit 1
caffeinate -i "$PROJECT_DIR/.venv/bin/python" -m src.cli daily --max-lanes 1 >"$LOG_FILE" 2>&1
STATUS=$?

if [ "$STATUS" -ne 0 ]; then
    osascript -e "display notification \"Daily publish run failed (exit $STATUS) — see logs/scheduled_runs/$(basename "$LOG_FILE")\" with title \"Weekend Warrior Co. pipeline\" sound name \"Basso\""
fi

exit "$STATUS"
