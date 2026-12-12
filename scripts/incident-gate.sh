#!/usr/bin/env bash
# Vendored verbatim from alexeygrigorev/machine-management monitors/incident-gate.sh (origin/main 2026-12-12).
# One incident = one FAIL mail + one RECOVERED mail (Alexey t2813u/t2814u).
# Sourced by coolify-healthcheck.sh and contabo-deadman.sh. Callers provide
# STATE_DIR, NOW (epoch seconds) and log(); this file only decides, it never
# sends mail itself.
#
# Policy
#  * Checks are grouped by service (relay, cmp, aisl, website, ...). The first
#    FAIL of any check in a service opens an incident and is paged at once
#    (fail-loud). Every further FAIL of a sibling check is logged, not mailed.
#  * RECOVERED goes out only when every failing check of the service has been
#    green for INCIDENT_GREEN_SEC (5 min). A re-FAIL inside that window is the
#    same incident: no new FAIL mail.
#  * After RECOVERED, a new FAIL inside INCIDENT_FLAP_WINDOW_SEC (15 min) is
#    held until it has lasted INCIDENT_FLAP_CONFIRM_SEC (5 min), then paged
#    once, so a flapping endpoint never yields FAIL/RECOVERED/FAIL/RECOVERED.
#  * dev/staging checks never mail: log + one DataOps task per incident.
#  * A held incident never swallows a different failure (dd66c01a, 2026-12-07:
#    a permanent DNS FAIL on a retired alias held the real 503 outage silent).
#    Every FAIL carries a reason signature (dns, connect, timeout, tls,
#    http-503, marker, ...). While the incident is open an ESCALATION mail
#    ("still failing, new reason: ...") goes out when a signature not yet seen
#    in this incident appears, or once the incident has been open for
#    INCIDENT_ESCALATE_AFTER_SEC (30 min); escalations are rate-limited to one
#    per INCIDENT_ESCALATE_EVERY_SEC (1 h). Otherwise one FAIL + one RECOVERED.
#  * Name-resolution failures (curl rc 6, or rc 7 on a host that does not
#    resolve) are class `monitor-misconfig`: one mail per episode, never a
#    service incident (see monitor_misconfig below).

INCIDENT_GREEN_SEC="${INCIDENT_GREEN_SEC:-300}"
INCIDENT_FLAP_WINDOW_SEC="${INCIDENT_FLAP_WINDOW_SEC:-900}"
INCIDENT_FLAP_CONFIRM_SEC="${INCIDENT_FLAP_CONFIRM_SEC:-300}"
INCIDENT_ESCALATE_AFTER_SEC="${INCIDENT_ESCALATE_AFTER_SEC:-1800}"
INCIDENT_ESCALATE_EVERY_SEC="${INCIDENT_ESCALATE_EVERY_SEC:-3600}"
MONITOR_MISCONFIG_CONFIRM_SEC="${MONITOR_MISCONFIG_CONFIRM_SEC:-120}"

# incident_class <check-name> -> "dev" | "prod"
incident_class() {
  local n="${1,,}"
  case "$n" in
    *_dev|*-dev|*_dev_*|*-dev-*|*dev.*|*_staging|*-staging|*_stage|*-stage) echo dev ;;
    *) echo prod ;;
  esac
}

# incident_service <check-name> -> service key. Strips the check-type prefix and
# any dev/staging suffix, then folds aliases of the same service together.
incident_service() {
  local n="${1,,}"
  case "$n" in node-*) echo contabo; return ;; esac   # both Contabo nodes = one provider incident
  n="${n#http-}"; n="${n#content-}"; n="${n#latency-}"; n="${n#probe-}"; n="${n#ext-}"
  n="${n%_dev}"; n="${n%-dev}"; n="${n%_staging}"; n="${n%-staging}"
  case "$n" in
    relay*) echo relay ;;
    courses*|cmp*) echo cmp ;;
    aishl*|aisl*) echo aisl ;;
    website*) echo website ;;
    *) echo "$n" ;;
  esac
}

_incident_file() { printf '%s/svc-%s.incident' "$STATE_DIR" "$1"; }

_incident_load() { # $1=svc ; sets I_* vars
  I_OPEN=0 I_OPEN_SINCE=0 I_MAILED_AT=0 I_FAILING="" I_GREEN_SINCE=0 I_RECOVERED_AT=0 I_PENDING_SINCE=0
  I_REASONS="" I_ESCALATED_AT=0
  local f; f="$(_incident_file "$1")"
  # shellcheck disable=SC1090
  [[ -f "$f" ]] && source "$f" || true
  I_OPEN="${OPEN:-0}" I_OPEN_SINCE="${OPEN_SINCE:-0}" I_MAILED_AT="${MAILED_AT:-0}"
  I_FAILING="${FAILING:-}" I_GREEN_SINCE="${GREEN_SINCE:-0}"
  I_RECOVERED_AT="${RECOVERED_AT:-0}" I_PENDING_SINCE="${PENDING_SINCE:-0}"
  I_REASONS="${REASONS:-}" I_ESCALATED_AT="${ESCALATED_AT:-0}"
  unset OPEN OPEN_SINCE MAILED_AT FAILING GREEN_SINCE RECOVERED_AT PENDING_SINCE REASONS ESCALATED_AT
}

_incident_save() { # $1=svc
  mkdir -p "$STATE_DIR"
  printf 'OPEN=%s\nOPEN_SINCE=%s\nMAILED_AT=%s\nFAILING="%s"\nGREEN_SINCE=%s\nRECOVERED_AT=%s\nPENDING_SINCE=%s\nREASONS="%s"\nESCALATED_AT=%s\n' \
    "$I_OPEN" "$I_OPEN_SINCE" "$I_MAILED_AT" "$I_FAILING" "$I_GREEN_SINCE" "$I_RECOVERED_AT" "$I_PENDING_SINCE" \
    "$I_REASONS" "$I_ESCALATED_AT" > "$(_incident_file "$1")"
}

_incident_has() { [[ " $I_FAILING " == *" $2 "* ]]; }

# incident_reason_sig <failure text> -> short, stable failure signature.
# Numbers that change every run (durations, ages) never enter the signature,
# so the same outage keeps the same signature run after run.
incident_reason_sig() {
  local t="${1,,}" rc=""
  if [[ "$t" =~ marker ]] && [[ "$t" =~ (lacks|absent) ]]; then echo marker; return; fi
  if [[ "$t" =~ curl\ rc=([0-9]+) ]] || [[ "$t" =~ curl:\ \(([0-9]+)\) ]]; then rc="${BASH_REMATCH[1]}"; fi
  case "$rc" in
    6) echo dns; return ;;
    7) echo connect; return ;;
    28) echo timeout; return ;;
    35|51|58|59|60|77|83|90|91) echo tls; return ;;
    52|56) echo conn-reset; return ;;
    "") ;;
    *) echo "curl-rc${rc}"; return ;;
  esac
  if [[ "$t" =~ (returned\ status|returned\ http|status)\ ([0-9]{3}) ]]; then echo "http-${BASH_REMATCH[2]}"; return; fi
  # Generic checks (pg, disk, wal, ...): first words with digits stripped.
  t="${t//[0-9]/}"; t="${t//[^a-z ]/}"
  # shellcheck disable=SC2086
  set -- $t
  local IFS=-; echo "other-${*:1:4}"
}

# incident_fail <svc> <check> [failure text]
#   -> echoes "send" | "hold" | "escalate <note>"
#   send:     first FAIL of a new incident (the one FAIL mail).
#   escalate: incident already open, but a new failure reason appeared or it
#             has been open >= INCIDENT_ESCALATE_AFTER_SEC; at most one per
#             INCIDENT_ESCALATE_EVERY_SEC. <note> is the human summary.
incident_fail() {
  local svc="$1" chk="$2" reason="${3:-}" verdict=hold sig note=""
  sig="$(incident_reason_sig "$reason")"
  _incident_load "$svc"
  _incident_has "$svc" "$chk" || I_FAILING="${I_FAILING:+$I_FAILING }$chk"
  I_GREEN_SINCE=0
  if [[ "$I_OPEN" == 1 ]]; then
    local new_reason=0 age=$(( NOW - I_OPEN_SINCE )) rate_ok=0
    [[ " $I_REASONS " == *" $sig "* ]] || new_reason=1
    if [[ "$I_ESCALATED_AT" -eq 0 || $(( NOW - I_ESCALATED_AT )) -ge "$INCIDENT_ESCALATE_EVERY_SEC" ]]; then rate_ok=1; fi
    if [[ "$rate_ok" == 1 && "$new_reason" == 1 ]]; then
      verdict=escalate
      note="still failing, new reason: ${sig} (check ${chk}; incident open $(( age / 60 ))m; earlier reasons: ${I_REASONS:-none})"
    elif [[ "$rate_ok" == 1 && "$age" -ge "$INCIDENT_ESCALATE_AFTER_SEC" ]]; then
      verdict=escalate
      note="still failing after $(( age / 60 ))m, reason: ${sig} (check ${chk}; reasons seen: ${I_REASONS:-none})"
    fi
    if [[ "$verdict" == escalate ]]; then
      I_ESCALATED_AT="$NOW"; I_MAILED_AT="$NOW"
      [[ "$new_reason" == 1 ]] && I_REASONS="${I_REASONS:+$I_REASONS }$sig"
    fi
    # A new reason held by the rate limit stays unseen, so it escalates as
    # soon as the limit allows instead of being swallowed for good.
  elif [[ "$I_RECOVERED_AT" -gt 0 && $(( NOW - I_RECOVERED_AT )) -lt "$INCIDENT_FLAP_WINDOW_SEC" ]]; then
    # Flapping right after a RECOVERED: page only if it persists.
    [[ "$I_PENDING_SINCE" -gt 0 ]] || I_PENDING_SINCE="$NOW"
    if [[ $(( NOW - I_PENDING_SINCE )) -ge "$INCIDENT_FLAP_CONFIRM_SEC" ]]; then
      verdict=send; I_OPEN=1; I_OPEN_SINCE="$I_PENDING_SINCE"; I_MAILED_AT="$NOW"; I_PENDING_SINCE=0
      I_REASONS="$sig"; I_ESCALATED_AT=0
    fi
  else
    verdict=send; I_OPEN=1; I_OPEN_SINCE="$NOW"; I_MAILED_AT="$NOW"; I_PENDING_SINCE=0
    I_REASONS="$sig"; I_ESCALATED_AT=0
  fi
  _incident_save "$svc"
  if [[ "$verdict" == escalate ]]; then echo "escalate ${note}"; else echo "$verdict"; fi
}

# incident_green <svc> <check> -> echoes recover | hold | none
#   recover: caller must send the single RECOVERED mail for the service.
incident_green() {
  local svc="$1" chk="$2" verdict=none f
  f="$(_incident_file "$svc")"
  [[ -f "$f" ]] || { echo none; return; }
  _incident_load "$svc"
  local rest="" t
  for t in $I_FAILING; do [[ "$t" == "$chk" ]] || rest="${rest:+$rest }$t"; done
  I_FAILING="$rest"
  if [[ -z "$I_FAILING" ]]; then
    if [[ "$I_OPEN" == 1 ]]; then
      [[ "$I_GREEN_SINCE" -gt 0 ]] || I_GREEN_SINCE="$NOW"
      if [[ $(( NOW - I_GREEN_SINCE )) -ge "$INCIDENT_GREEN_SEC" ]]; then
        verdict=recover; I_OPEN=0; I_RECOVERED_AT="$NOW"; I_GREEN_SINCE=0
      else
        verdict=hold
      fi
    else
      I_PENDING_SINCE=0   # a held flap went green again: never paged, stays silent
    fi
  fi
  _incident_save "$svc"
  echo "$verdict"
}

# incident_open_since <svc> -> epoch the open incident started (0 if none)
incident_open_since() { _incident_load "$1"; echo "$I_OPEN_SINCE"; }

# incident_dev_note <check> <level> <message>: dev/staging never mail. Log, and
# open one DataOps task per incident (best effort; the log line is the record).
incident_dev_note() {
  local chk="$1" lvl="$2" msg="$3" svc f
  svc="$(incident_service "$chk")"
  f="$STATE_DIR/dev-${svc}.task"
  log "DEV-ALERT check=${chk} level=${lvl}: ${msg} (no mail; dev/staging)"
  [[ "$lvl" == FAIL ]] || { [[ "$lvl" == RECOVERED ]] && rm -f "$f"; return 0; }
  [[ -f "$f" ]] && return 0
  : > "$f"
  if [[ -n "${INCIDENT_TASK_CMD:-}" ]]; then
    # shellcheck disable=SC2086
    $INCIDENT_TASK_CMD "dev alert ${chk}: ${msg}" >/dev/null 2>&1 \
      || log "WARN dev-alert task create failed for ${chk}; log line above is the record"
  elif command -v dataops >/dev/null 2>&1; then
    dataops tasks create --description "dev alert ${chk}: ${msg}" --tags dev-alert >/dev/null 2>&1 \
      || log "WARN dev-alert DataOps task create failed for ${chk}; log line above is the record"
  fi
}

# ---- monitor-misconfig class (dd66c01a) ----
# A probe whose target name does not resolve watches nothing: it must never
# open (or hold open) the service incident, or it masks the next real outage.
# It mails once per episode as `monitor-misconfig`, after it has persisted
# MONITOR_MISCONFIG_CONFIRM_SEC (one-off resolver blips stay silent).

_probe_url_host() {
  local a="${1#*://}"; a="${a%%[/?#]*}"; a="${a##*@}"
  if [[ "$a" == \[* ]]; then a="${a%%]*}"; echo "${a#[}"; return; fi
  a="${a%%:*}"; a="${a,,}"; echo "${a%.}"
}

# probe_resolution_failure <curl-rc> <url> -> 0 when the failure is name resolution
probe_resolution_failure() {
  local rc="$1" host
  host="$(_probe_url_host "$2")"
  [[ -n "$host" ]] || return 1
  [[ "$rc" == 6 ]] && return 0
  [[ "$rc" == 7 ]] || return 1
  # rc 7 is "could not connect": a real outage (refused / no route) unless the
  # name itself has no address. IP literals always resolve.
  [[ "$host" =~ ^[0-9.]+$ || "$host" == *:* ]] && return 1
  # shellcheck disable=SC2086
  if ${MONITOR_RESOLVE_CMD:-getent ahosts} "$host" >/dev/null 2>&1; then return 1; fi
  return 0
}

_misconfig_file() { printf '%s/misconfig-%s.mc' "$STATE_DIR" "$1"; }

# monitor_misconfig <check> -> echoes send | hold (send at most once per episode)
monitor_misconfig() {
  local chk="$1" f SINCE=0 MAILED=0 verdict=hold
  f="$(_misconfig_file "$chk")"
  # shellcheck disable=SC1090
  [[ -f "$f" ]] && source "$f" || true
  [[ "$SINCE" =~ ^[0-9]+$ && "$SINCE" -gt 0 ]] || SINCE="$NOW"
  if [[ "$MAILED" == 0 && $(( NOW - SINCE )) -ge "$MONITOR_MISCONFIG_CONFIRM_SEC" ]]; then
    verdict=send; MAILED="$NOW"
  fi
  mkdir -p "$STATE_DIR"
  printf 'SINCE=%s\nMAILED=%s\n' "$SINCE" "$MAILED" > "$f"
  echo "$verdict"
}

# monitor_misconfig_since <check> -> epoch the episode started (0 if none)
monitor_misconfig_since() {
  local f SINCE=0; f="$(_misconfig_file "$1")"
  # shellcheck disable=SC1090
  [[ -f "$f" ]] && source "$f" || true
  echo "${SINCE:-0}"
}

# monitor_misconfig_clear <check>: the probe resolved again; end the episode.
monitor_misconfig_clear() {
  local f; f="$(_misconfig_file "$1")"
  [[ -f "$f" ]] || return 0
  rm -f -- "$f"
  log "MISCONFIG-CLEARED check=$1: target resolves again; monitor-misconfig episode closed"
}
