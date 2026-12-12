#!/usr/bin/env bash
# AISL email pipeline alert (alert audit GAP-12, intake 04298cb8).
# Runs `manage.py check_email_pipeline` in the production AISL web container (read only):
#   * published announcement with email_queued_at IS NULL > 15m  -> ops-only mail
#   * failed payment/signup email job in the last 15m            -> [USER-FACING] mail
# Both go to dev@dtcdev.click (From alerts@dtcdev.click) through incident-gate.sh
# (one FAIL + one RECOVERED per incident, 5m green, flap dampening). Never to Alexey.
# DRILL=1: isolated state, [DRILL] prefix, forced failures, no [USER-FACING] marker.
# Test seams: AISL_CHECK_CMD (prints the JSON), AISL_MAIL_CMD (stdin message), NOW_EPOCH.
# Installed copy: /home/alexey/tmp/bin/aisl-email-pipeline-alert.sh next to incident-gate.sh; cron every 5m.
set -uo pipefail

SSH_TARGET="${AISL_SSH_TARGET:-contabo-b}"
COOLIFY_RESOURCE="${AISL_COOLIFY_RESOURCE:-aishl-production-rolling-web}"
SSH_DEADLINE="${AISL_SSH_DEADLINE:-120}"
ALERT_FROM="alerts@dtcdev.click"
ALERT_TO="dev@dtcdev.click"
DRILL="${DRILL:-0}"
GATE="${AISL_INCIDENT_GATE:-$(dirname "$(readlink -f "$0")")/incident-gate.sh}"
if [ "$DRILL" = 1 ]; then STATE_DIR="${AISL_STATE_DIR:-/home/alexey/.local/state/aisl-email-pipeline-drill}"
else STATE_DIR="${AISL_STATE_DIR:-/home/alexey/.local/state/aisl-email-pipeline}"; fi
LOG_FILE="${AISL_LOG_FILE:-$STATE_DIR/pipeline.log}"
mkdir -p "$STATE_DIR" || exit 2
NOW="${NOW_EPOCH:-$(date +%s)}"
log() { echo "$(date -Is) [drill=$DRILL] $*" >> "$LOG_FILE"; }
# shellcheck disable=SC1090
source "$GATE" || exit 2

send_mail() { # subject body
  local tag=""; [ "$DRILL" = 1 ] && tag="[DRILL] "
  local msg="From: $ALERT_FROM
To: $ALERT_TO
Subject: ${tag}$1

$2"
  if [ -n "${AISL_MAIL_CMD:-}" ]; then printf '%s\n' "$msg" | $AISL_MAIL_CMD
  else printf '%s\n' "$msg" | msmtp -a "${ALERT_MSMTP_ACCOUNT:-alerts}" -f "$ALERT_FROM" -- "$ALERT_TO"; fi
}

collect() {
  if [ -n "${AISL_CHECK_CMD:-}" ]; then $AISL_CHECK_CMD; return; fi
  if [ "$DRILL" = 1 ]; then
    echo '{"status":"FAIL","stuck_announcements":[{"id":0,"title":"DRILL"}],"failed_user_facing_jobs":[{"id":"drill","func":"DRILL"}]}'; return
  fi
  local c
  c="$(timeout "$SSH_DEADLINE" ssh -o BatchMode=yes -o ConnectTimeout=15 "$SSH_TARGET" \
    "sudo -n docker ps --filter label=coolify.resourceName=$COOLIFY_RESOURCE --format '{{.Names}}' | head -n1")" || return 3
  [ -n "$c" ] || return 3
  # exit 1 means "stalled" (JSON still printed); only a missing JSON is a check failure.
  timeout "$SSH_DEADLINE" ssh -o BatchMode=yes -o ConnectTimeout=15 "$SSH_TARGET" \
    "sudo -n docker exec $c python manage.py check_email_pipeline" || true
}

OUT="$(collect | tail -n1)"
read -r stuck failed < <(python3 -I -c '
import json,sys
d=json.loads(sys.argv[1]); print(len(d["stuck_announcements"]), len(d["failed_user_facing_jobs"]))' "$OUT" 2>/dev/null) \
  || { stuck=-1; failed=0; }

handle() { # check label count marker detail
  local check="$1" label="$2" n="$3" marker="$4" detail="$5" verdict
  if [ "$n" -gt 0 ]; then
    verdict="$(incident_fail "$check" "$check" "aisl-$check")"
    log "check=$check n=$n gate=${verdict%% *}"
    case "$verdict" in send|escalate*)
      [ "$DRILL" = 1 ] && marker=""   # a drill never carries a wake marker
      send_mail "${marker:+$marker }[aisl-alert] ${verdict%% *} $label" "$label (count=$n).
$detail
${verdict#escalate }
Raw: $OUT
Route: ${marker:-ops-only} -> dev@dtcdev.click" || rm -f "$STATE_DIR/svc-$check.incident" ;;
    esac
  else
    verdict="$(incident_green "$check" "$check")"
    log "check=$check ok gate=$verdict"
    [ "$verdict" = recover ] && send_mail "[aisl-alert] RECOVERED $label" "$label is clear."
  fi
  return 0
}

if [ "$stuck" -lt 0 ]; then
  # Unreadable output: the monitor itself is blind (ops-only).
  handle pipeline-check-blind "AISL email pipeline check could not run" 1 "" "check_email_pipeline produced no JSON"
else
  handle pipeline-check-blind "AISL email pipeline check could not run" 0 "" ""
  handle pipeline-announcement-stall "AISL announcement email stalled >15m (email_queued_at IS NULL)" "$stuck" "" "Published announcement(s) never claimed email_queued_at; check django-q worker / send_course_announcement_email."
  handle pipeline-payment-signup-email "AISL payment/signup email job failed" "$failed" "[USER-FACING]" "A buyer or new member may not have received their email; inspect django_q Failure."
fi
echo "$OUT"
[ "$stuck" -eq 0 ] && [ "$failed" -eq 0 ]
