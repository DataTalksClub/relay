#!/bin/sh
set -eu

# Every image role (web, worker, scheduler, dispatcher) inherits this gate.
# A failed migration exits here before any new application process starts.
heartbeat_file="${RELAY_DB_HEARTBEAT_FILE:-/tmp/relay-db-heartbeat}"
heartbeat_interval="${RELAY_STARTUP_HEARTBEAT_INTERVAL_SECS:-45}"
heartbeat_ticks="${RELAY_STARTUP_HEARTBEAT_TICKS:-2}"
touch "$heartbeat_file"

# Keep the startup heartbeat fresh while the migration gate boots Django
# (bounded so a wedged migration still trips the healthcheck), then refresh
# once more before exec so the application gets a full window to boot under
# low CPU limits.
(
    sleep_pid=""
    trap 'if [ -n "$sleep_pid" ]; then kill "$sleep_pid" 2>/dev/null || true; fi; exit 0' TERM INT
    i=0
    while [ "$i" -lt "$heartbeat_ticks" ]; do
        sleep "$heartbeat_interval" &
        sleep_pid=$!
        wait "$sleep_pid" || exit 0
        touch "$heartbeat_file"
        i=$((i + 1))
    done
) &
heartbeat_pid=$!

cleanup_heartbeat() {
    kill "$heartbeat_pid" 2>/dev/null || true
    wait "$heartbeat_pid" 2>/dev/null || true
}
trap cleanup_heartbeat EXIT INT TERM

python /app/manage.py migrate_before_start
cleanup_heartbeat
trap - EXIT INT TERM

touch "$heartbeat_file"
exec "$@"
