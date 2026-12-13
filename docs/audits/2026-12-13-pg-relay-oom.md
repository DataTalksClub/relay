# pg-relay (contabo-b) OOM kill 2026-12-13 — intake d8834a62

Investigation from Hetzner worker lane (read-only, no Contabo access).
Source intake: `e11da500-1f67-4fc5-bfde-c6c11ed9450c` (agent-hub).
Oncall signal: `ab3c9891` logged 8 `H2_container_memory_high`
RESOLVED/FIRING pairs 02:36Z–03:06Z; OOM kill (`OBS H2_container_oom_kill`)
at 2026-12-13T03:24Z for Coolify resource `pg-relay`
(Docker name `mqimefrti7ratmaliirnikov`) on contabo-b.

## Timeline (UTC, as reported)

| Time | Event |
|---|---|
| 02:09Z | aisl prod 5xx burst 19/5m on the same host (intake `f0c36cdc`, archived) — possible host-level precursor, correlation only |
| 02:36–03:06Z | 8 × `H2_container_memory_high` FIRING/RESOLVED pairs, ~5–7 min period (sawtooth, not monotonic) |
| 03:24Z | `pg-relay` OOM-killed |
| 03:26Z | Oncall: relay prod `/health/` 200 |
| ~03:34Z | This session (Hetzner, read-only): `aishippinglabs.com` 200, `datatalks.club` 200, `relay.datatalks.club/health/` 200, `/health/ready` 200 `{"status":"ready", ... "image_tag":"20261212-192539-348463b"}`; dev `/health/ready` 200 (`20261212-233425-7ab9394`) |

`/health/ready` is DB-backed, so Postgres accepted connections and served
reads after the kill (Coolify restarted the container; exact restart time and
`pg_up` need owner-lane confirmation).

## AC1 — container state (Hetzner read-only portion)

- Prod and dev readiness are 200 with expected baked image tags (above), so
  `pg-relay` is up and serving both `relay` (prod) and `relay_dev` (dev) databases.
- No further user impact at verification time.
- Still required via owner lane (this session has no Contabo access and made
  no host changes): `docker inspect` restart time + health, configured Coolify
  memory limit value, `pg_up==1` from the exporter, and absence of further
  OOM events in `docker events` / journal since 03:24Z. The owner should record
  the limit value here.

Attribution (verified in repo): the prod memory limit is Coolify resource
config on contabo-b, not in this repo. `docker-compose.yml` `db` is dev-only
(`postgres:17`, no limits); `deploy/coolify/` holds only
`docker-compose.dev.yml` / `docker-compose.staging.yml` (app services only,
no `db` service; app `mem_limit`s live there but pg-relay's does not).

## AC2 — analysis and decision

App-side load facts (repo evidence):

- Prod compose defines 36 app containers; dev defines 11. Both environments
  share the same pg-relay host (`relay_dev` vs `relay`, per dev compose
  comment), so backend count is the sum of both.
- Campaign lane is pooled: 8 prod workers × `RELAY_DB_POOL_MAX_SIZE=6`
  = 48 max (`deploy/coolify/docker-compose.staging.yml`,
  `relay/settings.py`, `mailing/services/campaign_sender.py` — pool 3–6,
  `CONN_MAX_AGE=0` when pooled, twelve-connection guard otherwise).
- All other lanes use persistent connections (`CONN_MAX_AGE=600`), one or
  more per container: 11 transactional + 6 provider-events + tracking +
  scheduler + 4 ingress/callback/import lanes ≈ 25+ backends, plus 2 gunicorn
  web workers, plus the 11 dev containers. Worst case approaches the
  `campaign_sender.py`-documented 100-slot budget.
- Worker query guards exist (web `lock_timeout`/`statement_timeout` opt-ins,
  campaign queue `INSERT...SELECT` timeout handling, complaint-query local
  timeout), but no worker-wide `statement_timeout` bounds a pathological
  sort/hash join.

Pattern reading:

- 8 FIRING/RESOLVED oscillations over 30 min look like load-driven sawtooth
  (allocations released between peaks: periodic batches, scheduler sweeps,
  campaign sends) rather than a monotonic app/Postgres leak, which would
  climb without resolving.
- The 02:09Z aisl 5xx burst 27 min before the first memory-high episode is
  consistent with host-level contention (shared RAM with the aisl stack)
  rather than proof of a Relay query regression. No Relay deploy sits between
  the episodes and the kill (prod still on `348463b` from Dec 12).

Decision (recorded, owner to execute — hands-off from Hetzner):

1. **Do not bump the limit blindly and do not start a leak hunt in app code.**
   First the owner records the configured limit and checks, for
   02:30–03:30Z: `docker events` / journal OOM lines, `pg_stat_activity`
   backend count by `application_name`/`datname`, `pg_stat_statements` top
   by `temp_bytes`/`mean_exec_time`, autovacuum/vacuum activity, and which
   Relay scheduler/campaign batches ran in that window.
2. **Limit bump is justified only if** the limit is small relative to
   ~70–90 backends × (`work_mem` × parallel workers + per-backend overhead)
   + `shared_buffers`, with no single runaway query in the window.
3. **Leak investigation is justified only if** the same sawtooth returns at
   the same limit with flat traffic, or a specific backend/query is seen
   holding/growing memory across RESOLVED boundaries.
4. No app-code change in this session: connection/timeout tuning without the
   owner data above would be guessing, and any such change rides the normal
   dev→prod promotion (required reviewer), never a direct host edit.

## AC3 — guardrails observed

- No Docker/Coolify/host access from this Hetzner session; no container,
  volume, or data deletion; no prod deploy or approval bypass (this is a
  docs-only record; prod promotion stays manual with required reviewer).
- No HIGH-effort model use claimed.
