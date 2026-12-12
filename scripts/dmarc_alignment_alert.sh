#!/usr/bin/env bash
# DMARC alignment / ingestion alert for datatalks.club, dtcdev.click and
# aishippinglabs.com (alert audit GAP-11, intake 04298cb8).
#
# MODE=weekly (7d window, default) or MODE=monthly (30d window). For each domain the
# deployed Relay runs `manage.py dmarc_alignment_check` (read only) and prints one
# JSON line per domain: status OK | FAIL | MONITORING_GAP (0 reports in the window).
# STATUS != OK mails dev@dtcdev.click (From alerts@dtcdev.click) through
# incident-gate.sh: one FAIL + one RECOVERED per domain incident, flap-dampened.
# Ops-only: never a [USER-FACING] marker, never an alexey@ / gmail recipient.
#
# DRILL=1 proves the mail path in isolation: separate state dir, subject prefixed
# [DRILL], status forced by DRILL_STATUS (default FAIL), real state never touched.
#
# Test seams: DMARC_CHECK_CMD (command printing the JSON lines instead of ssh),
# DMARC_MAIL_CMD (reads the full message on stdin instead of msmtp), NOW_EPOCH.
# Installed copy: /home/alexey/tmp/bin/dmarc-alignment-alert.sh (must match this file).
set -uo pipefail

MODE="${MODE:-weekly}"
DOMAINS="${DMARC_DOMAINS:-datatalks.club dtcdev.click aishippinglabs.com}"
SSH_TARGET="${DMARC_SSH_TARGET:-contabo-b}"
COOLIFY_RESOURCE="${DMARC_COOLIFY_RESOURCE:-relay-staging}"
SSH_DEADLINE="${DMARC_SSH_DEADLINE:-240}"
ALERT_FROM="alerts@dtcdev.click"
ALERT_TO="dev@dtcdev.click"
GATE="${DMARC_INCIDENT_GATE:-$(dirname "$(readlink -f "$0")")/incident-gate.sh}"
DRILL="${DRILL:-0}"
case "$MODE" in weekly) DAYS=7 ;; monthly) DAYS=30 ;; *) echo "bad MODE=$MODE" >&2; exit 2 ;; esac

if [ "$DRILL" = 1 ]; then
  STATE_DIR="${DMARC_STATE_DIR:-/home/alexey/.local/state/dmarc-alignment-drill}"
else
  STATE_DIR="${DMARC_STATE_DIR:-/home/alexey/.local/state/dmarc-alignment}"
fi
LOG_FILE="${DMARC_LOG_FILE:-$STATE_DIR/alignment.log}"
mkdir -p "$STATE_DIR" || exit 2
NOW="${NOW_EPOCH:-$(date +%s)}"
log() { echo "$(date -Is) [$MODE${DRILL:+ drill=$DRILL}] $*" >> "$LOG_FILE"; }

# One run per domain per cadence; green recovery is immediate (the cadence is the dwell),
# and an open incident re-escalates at most every 8 days (weekly runs stay held).
export INCIDENT_GREEN_SEC="${INCIDENT_GREEN_SEC:-0}"
export INCIDENT_ESCALATE_AFTER_SEC="${INCIDENT_ESCALATE_AFTER_SEC:-691200}"
# shellcheck disable=SC1090
source "$GATE" || { echo "cannot source incident gate $GATE" >&2; exit 2; }

send_mail() { # subject body
  local subject="$1" body="$2" tag=""
  [ "$DRILL" = 1 ] && tag="[DRILL] "
  case "$ALERT_TO" in *alexey*|*gmail*) echo "refusing non-ops recipient" >&2; return 1 ;; esac
  local msg
  msg="From: $ALERT_FROM
To: $ALERT_TO
Subject: ${tag}${subject}

$body"
  if [ -n "${DMARC_MAIL_CMD:-}" ]; then
    printf '%s\n' "$msg" | $DMARC_MAIL_CMD
  else
    printf '%s\n' "$msg" | msmtp -a "${ALERT_MSMTP_ACCOUNT:-alerts}" -f "$ALERT_FROM" -- "$ALERT_TO"
  fi
}

collect() {
  if [ "$DRILL" = 1 ] && [ -z "${DMARC_CHECK_CMD:-}" ]; then
    local d
    for d in $DOMAINS; do
      printf '{"domain": "%s", "days": %s, "status": "%s", "reason": "DRILL forced status", "reports": 0}\n' \
        "$d" "$DAYS" "${DRILL_STATUS:-FAIL}"
    done
    return 0
  fi
  if [ -n "${DMARC_CHECK_CMD:-}" ]; then $DMARC_CHECK_CMD; return; fi
  local container args=() d
  container="$(timeout "$SSH_DEADLINE" ssh -o BatchMode=yes -o ConnectTimeout=15 "$SSH_TARGET" \
    "sudo -n docker ps --filter label=coolify.resourceName=$COOLIFY_RESOURCE --filter label=coolify.serviceName=web --format '{{.Names}}' | head -n1")" || return 3
  [ -n "$container" ] || return 3
  for d in $DOMAINS; do args+=(--domain "$d"); done
  timeout "$SSH_DEADLINE" ssh -o BatchMode=yes -o ConnectTimeout=15 "$SSH_TARGET" \
    "sudo -n docker exec $container python manage.py dmarc_alignment_check ${args[*]} --days $DAYS"
}

OUT="$(collect)"; RC=$?
if [ "$RC" -ne 0 ] || [ -z "$OUT" ]; then
  # The check itself is blind: that is a monitoring gap for every domain.
  OUT=""
  for d in $DOMAINS; do
    OUT+="{\"domain\": \"$d\", \"days\": $DAYS, \"status\": \"MONITORING_GAP\", \"reason\": \"monitoring-gap: alignment check failed rc=$RC\"}"$'\n'
  done
fi

# The monthly selector review (dmarc_monthly_check.sh) hands over its own verdict.
if [ -n "${DMARC_SELECTOR_STATUS:-}" ]; then
  OUT+=$'\n'"{\"domain\": \"selectors-aishippinglabs.com\", \"days\": 30, \"status\": \"$DMARC_SELECTOR_STATUS\", \"reason\": \"${DMARC_SELECTOR_REASON:-selector review}\"}"
fi

WORST=0
while IFS= read -r line; do
  [ -n "$line" ] || continue
  read -r domain status reason < <(python3 -I -c '
import json,sys
d=json.loads(sys.argv[1]); print(d["domain"], d["status"], d.get("reason","").replace("\n"," ") or "-")' "$line") \
    || { log "unparseable line: $line"; WORST=2; continue; }
  check="dmarc-$domain"; svc="dmarc-$domain"
  if [ "$status" = OK ]; then
    verdict="$(incident_green "$svc" "$check")"
    log "domain=$domain status=OK gate=$verdict"
    if [ "$verdict" = recover ]; then
      send_mail "[dmarc-alert] RECOVERED DMARC $domain" "DMARC $domain is OK again ($MODE check, ${DAYS}d window).
Detail: $line"
    fi
  else
    [ "$WORST" -ge 1 ] || WORST=1
    verdict="$(incident_fail "$svc" "$check" "dmarc-$status")"
    log "domain=$domain status=$status gate=${verdict%% *} reason=$reason"
    case "$verdict" in
      send|escalate*)
        label="FAIL"; [ "${verdict%% *}" = escalate ] && label="ESCALATION"
        send_mail "[dmarc-alert] $label DMARC $domain STATUS=$status" "DMARC $MODE check for $domain: STATUS=$status
Reason: $reason
Window: ${DAYS}d. Ops-only alert (dev@dtcdev.click); not user-facing.
${verdict#escalate }
Detail: $line
Runbook: docs/dmarc-selector-2026-10-26.md; reports: Relay /dmarc/summary/?domain=$domain" \
          || { log "mail delivery failed for $domain"; WORST=2; rm -f "$STATE_DIR/svc-$svc.incident"; }
        ;;
    esac
  fi
done <<< "$OUT"
echo "$OUT"
exit "$WORST"
