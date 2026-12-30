#!/bin/bash
# Runs the app on a timer with macOS launchd (the Mac's built-in cron):
#   night job  NIGHT_AT (01:00)  Claude reads LinkedIn in Brave, writes the emails, drafts due follow-ups,
#                                refreshes data/leads.csv. Only inside NIGHT_WINDOW (.env, default 00:00-05:00).
#   send job   SEND_AT  (09:00)  sends what is approved (HR reads mail in the morning, not at 2 AM)
#   learning   LEARN_DAY_AT (17:30) and LEARN_NIGHT_AT (06:30): learning log entries and post drafts (never posts)
#
#   scripts/schedule.sh install      (NIGHT_AT=00:30 SEND_AT=10:00 scripts/schedule.sh install to change times)
#   scripts/schedule.sh remove
#   scripts/schedule.sh status
#   scripts/schedule.sh run-night    start the night job right now, to test it
set -euo pipefail
DIR="$(cd "$(dirname "$0")/.." && pwd)"
AGENTS="$HOME/Library/LaunchAgents"
NIGHT="local.job-outreach.night"
SEND="local.job-outreach.send"
LEARN_DAY="local.job-outreach.learn-day"
LEARN_NIGHT="local.job-outreach.learn-night"
envtime() { grep -E "^$1=" "$DIR/.env" 2>/dev/null | cut -d= -f2- || true; }
LEARN_DAY_AT="${LEARN_DAY_AT:-$(envtime LEARN_DAY_AT)}"; LEARN_DAY_AT="${LEARN_DAY_AT:-17:30}"
LEARN_NIGHT_AT="${LEARN_NIGHT_AT:-$(envtime LEARN_NIGHT_AT)}"; LEARN_NIGHT_AT="${LEARN_NIGHT_AT:-06:30}"
NIGHT_AT="${NIGHT_AT:-01:00}"
SEND_AT="${SEND_AT:-09:00}"
UV="$(command -v uv)"
CLAUDE_BIN="$(grep -E '^CLAUDE_BIN=' "$DIR/.env" 2>/dev/null | cut -d= -f2- || true)"
CLAUDE_BIN="${CLAUDE_BIN:-$(command -v claude)}"
# launchd starts jobs with an almost empty PATH: give it uv, claude and node (claude runs on node).
JOB_PATH="$(dirname "$CLAUDE_BIN"):$(dirname "$UV"):/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

plist() {  # label "HH:MM" command...
  local label=$1 at=$2; shift 2
  local hour=$((10#${at%%:*})) minute=$((10#${at##*:})) args=""
  for a in "$@"; do args+="    <string>$a</string>"$'\n'; done
  cat <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$label</string>
  <key>ProgramArguments</key>
  <array>
$args  </array>
  <key>WorkingDirectory</key><string>$DIR</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>$JOB_PATH</string>
    <key>HOME</key><string>$HOME</string>
  </dict>
  <key>StartCalendarInterval</key>
  <dict><key>Hour</key><integer>$hour</integer><key>Minute</key><integer>$minute</integer></dict>
  <key>StandardOutPath</key><string>$DIR/data/logs/$label.log</string>
  <key>StandardErrorPath</key><string>$DIR/data/logs/$label.log</string>
</dict>
</plist>
EOF
}

case "${1:-}" in
  install)
    mkdir -p "$AGENTS" "$DIR/data/logs"
    # caffeinate -i: the Mac may not fall asleep while the night job runs
    plist "$NIGHT" "$NIGHT_AT" /usr/bin/caffeinate -i "$UV" run --project "$DIR" outreach-cli night > "$AGENTS/$NIGHT.plist"
    plist "$SEND" "$SEND_AT" "$UV" run --project "$DIR" outreach-cli send > "$AGENTS/$SEND.plist"
    plist "$LEARN_DAY" "$LEARN_DAY_AT" "$UV" run --project "$DIR" outreach-cli learning --slot day > "$AGENTS/$LEARN_DAY.plist"
    plist "$LEARN_NIGHT" "$LEARN_NIGHT_AT" "$UV" run --project "$DIR" outreach-cli learning --slot night > "$AGENTS/$LEARN_NIGHT.plist"
    for label in "$NIGHT" "$SEND" "$LEARN_DAY" "$LEARN_NIGHT"; do
      launchctl bootout "gui/$UID/$label" 2>/dev/null || true
      launchctl bootstrap "gui/$UID" "$AGENTS/$label.plist"
    done
    echo "Scheduled: night job at $NIGHT_AT, send job at $SEND_AT, learning log at $LEARN_DAY_AT and $LEARN_NIGHT_AT. Logs: data/logs/"
    echo "If the Mac sleeps through the night window, the night job is skipped (not run during your day)."
    echo "To wake the Mac on time (plugged in, lid open, Brave open), run once:"
    wake=$(( (10#${NIGHT_AT%%:*} * 60 + 10#${NIGHT_AT##*:} - 5 + 1440) % 1440 ))
    printf '  sudo pmset repeat wakeorpoweron MTWRFSU %02d:%02d:00\n' $((wake / 60)) $((wake % 60))
    ;;
  remove)
    for label in "$NIGHT" "$SEND" "$LEARN_DAY" "$LEARN_NIGHT"; do
      launchctl bootout "gui/$UID/$label" 2>/dev/null || true
      rm -f "$AGENTS/$label.plist"
    done
    echo "Schedule removed. (A wake time set with pmset stays until: sudo pmset repeat cancel)"
    ;;
  status)
    for label in "$NIGHT" "$SEND" "$LEARN_DAY" "$LEARN_NIGHT"; do
      if launchctl print "gui/$UID/$label" >/dev/null 2>&1; then
        echo "$label: scheduled ($(launchctl print "gui/$UID/$label" | grep -E 'last exit code' | xargs))"
      else
        echo "$label: not scheduled"
      fi
    done
    pmset -g sched | sed -n '/Repeating power events/,/^$/p' | grep -q . \
      && pmset -g sched | sed -n '/Repeating power events/,/^$/p' \
      || echo "no nightly wake set (run the sudo pmset line from: scripts/schedule.sh install)"
    ;;
  run-night)
    launchctl kickstart "gui/$UID/$NIGHT" && echo "Night job started. Follow it: tail -f data/logs/$NIGHT.log"
    ;;
  *)
    sed -n '2,11p' "$0"; exit 1 ;;
esac
