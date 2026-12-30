#!/bin/bash
#
# Daily unattended run, started by the LaunchAgent com.kindle-deals.daily
# (see launchd/com.kindle-deals.daily.plist).
#
# - Sundays: library sync + deal check; other days: deal check only (--skip-sync).
#   One job instead of two, so a Mac waking after both scheduled times never
#   starts the sync and the deal check at once on the same browser profile.
# - A lock stops a second run from starting while one is in progress.
#
# Why launchd and not cron: cron skips a job while the Mac is asleep and never
# runs it later (2026-12-30: lid closed at 6 AM, no run). launchd runs a missed
# StartCalendarInterval job as soon as the Mac wakes.

SCRIPT_DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" && pwd )"
cd "$SCRIPT_DIR" || exit 1

LOCK_DIR="$HOME/.kindle-deals/run.lock"
mkdir -p "$HOME/.kindle-deals"

if ! mkdir "$LOCK_DIR" 2>/dev/null; then
    OTHER_PID=$(cat "$LOCK_DIR/pid" 2>/dev/null)
    if [ -n "$OTHER_PID" ] && kill -0 "$OTHER_PID" 2>/dev/null; then
        echo "$(date '+%Y-%m-%d %H:%M:%S') - scheduled_run: run $OTHER_PID still in progress, skipping"
        exit 0
    fi
    echo "$(date '+%Y-%m-%d %H:%M:%S') - scheduled_run: removing stale lock (pid $OTHER_PID)"
    rm -rf "$LOCK_DIR"
    mkdir "$LOCK_DIR" || exit 1
fi
echo $$ > "$LOCK_DIR/pid"
trap 'rm -rf "$LOCK_DIR"' EXIT

# Shown on the Mac when a run can't do its job (an email alert can't help when
# email is what is broken).
notify() {
    osascript -e "display notification \"$1\" with title \"Kindle Deals\"" >/dev/null 2>&1
}

# 2026-12-29: Homebrew removed openssl@1.1, the old Python 3.7 lost SSL, and the
# run did all its work but could not send the email. Check before a 2.5 h run.
if ! venv/bin/python -c "import ssl, smtplib" 2>/dev/null; then
    echo "$(date '+%Y-%m-%d %H:%M:%S') - scheduled_run: venv Python cannot load SSL - email would fail; not running"
    notify "Daily run skipped: Python in venv has no SSL (email would fail). Rebuild the venv."
    exit 1
fi

echo "$(date '+%Y-%m-%d %H:%M:%S') - scheduled_run: starting"
if [ "$(date +%u)" = "7" ]; then
    ./check_all_deals.sh
else
    ./check_all_deals.sh --skip-sync
fi
STATUS=$?
echo "$(date '+%Y-%m-%d %H:%M:%S') - scheduled_run: finished (exit $STATUS)"
if [ "$STATUS" != "0" ]; then
    notify "Daily run had errors (exit $STATUS) - see ~/Library/Logs/kindle-deals.log"
fi
exit $STATUS
