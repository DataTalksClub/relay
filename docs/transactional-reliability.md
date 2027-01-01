# Transactional send reliability

Relay's database task backend records failed attempts but has no automatic retry
policy. `mailing.tasks.send_transactional_email` queues a delayed replacement
when its sender raises, then lets the original task record the failure.
Retry scheduling requires the task database to be writable. A database outage
that also prevents enqueueing leaves the original task failed; queued-age
monitoring raises the backlog alert once the database is readable again.

Environment configuration:

| Setting | Default | Meaning |
| --- | --- | --- |
| `RELAY_TRANSACTIONAL_MAX_ATTEMPTS` | `5` | Total attempts, including the first send |
| `RELAY_TRANSACTIONAL_RETRY_BASE_SECONDS` | `60` | First retry delay; doubles after each failure |
| `RELAY_TRANSACTIONAL_RETRY_MAX_SECONDS` | `900` | Maximum retry delay |
| `RELAY_TRANSACTIONAL_QUEUED_ALERT_MINUTES` | `15` | Alert when any queued message exceeds this age |
| `RELAY_TRANSACTIONAL_ALERT_REPEAT_SECONDS` | `300` | Repeat alerts while the backlog persists |
| `RELAY_TRANSACTIONAL_ALERT_WEBHOOK_URL` | empty | Optional HTTP endpoint receiving the alert JSON |

The default retry delays are 60, 120, 240 and 480 seconds. Exhaustion sets the
message to `failed` and records a `failed` event with reason `retry_exhausted`.
Permanent SES failures still fail immediately. Already terminal messages do not
send again. A failure after SES acceptance can leave a `sending` claim; retries
never release that claim or call SES again. On exhaustion this is recorded as
`failed` with `delivery_uncertain=true`. Reconcile SES evidence before any manual
release of such a message.

`run_relay_scheduler` checks queued age every pass (normally 15 seconds), using
creation time so error updates cannot hide a stuck message. It emits an ERROR
log event `relay_transactional_queued_too_long` and optionally POSTs the same
JSON to the configured webhook. On Contabo, Vector collects scheduler logs in
central logging. Use that ERROR event for log alerts, or configure an HTTP
receiver for paging. The payload includes
count, threshold, oldest age, and at most 50 numeric message IDs. It contains no
recipient addresses, message bodies, idempotency keys or credentials. Webhook
errors emit a separate ERROR containing only the exception type. Repeats are
limited per scheduler process; restarting the scheduler allows an immediate
alert. This monitor never resends historical messages.

Retry tasks must be persisted in the database. A database outage that prevents
that insert leaves the original task failed; once database access returns,
the queued-age monitor reports the unresolved message for operator recovery.

## Acceptance gaps and API errors

`run_relay_scheduler` also checks transactional acceptance every 15 seconds. A
client with at least 70 acceptances in the trailing seven days (10/day) pages
when its latest acceptance exceeds three expected inter-arrival periods from the
matching hour seven days earlier, with rate-tiered floors (`180` minutes for
`<=2/hr`, `90` minutes for `3..11/hr`, `45` minutes for `12..59/hr`, `15` minutes for `>=60/hr`) and an
adaptive floor of `1.5x` the client's 98th-percentile inter-arrival gap over
the trailing seven days so routine overnight silence on bursty websites does
not page. All hours are active by
default: CMP serves a global audience. Clients with no traffic history do not
page. An explicitly configured quiet hour suppresses the gap check until a
full active hour has elapsed. With a healthy scheduler, detection is at the
60-minute threshold plus at most one 15-second scheduler tick.

An `acceptance_gap` payload also carries `requests_in_gap` and
`errors_in_gap`: the client's API calls counted by the monitor middleware after
the minute of its last acceptance (at most the last 24 hours, the counter
retention). `requests_in_gap: 0` means the caller sent nothing: either it
stopped or it simply had nothing to send. Non-zero errors mean sends are
failing before acceptance, so investigate Relay. Calls rejected at the edge
never reach the middleware, so zero requests does not rule out an edge
failure. Check the caller's own log.

Event-driven callers produce expected gaps. Client 7 (`contabo-monitors`) sends
only `coolify-healthcheck` incident mail (FAIL, hourly ESCALATION, RECOVERED)
and the 07:00 UTC ops digest. A long incident's hourly escalations set a
1/hour weekly baseline, so the first quiet day after the incident closes pages
`acceptance_gap`. Example: 2026-12-19 10:00Z, after the `dump-cmp` incident
recovered at 2026-12-18 22:20Z. Confirm that every `ALERT ... via=relay` line
in `/var/log/coolify-healthcheck.log` on contabo-b has a matching acceptance.
Then the gap is expected. It resolves on the client's next accepted message,
usually the next digest.

Client 7 (`contabo-monitors`) paged again on 2026-12-31T18:56:10Z with
`gap_minutes: 60`, `expected_hour_count: 3`, `threshold_minutes: 60`,
`baseline_count: 231`. Prod DB on contabo-b (read at 18:57Z, still on image
`20261218-063330-ad251c9` with `RELAY_TRANSACTIONAL_MONITOR_CLIENTS={}`): last
acceptance before the alert was 2026-12-31T17:56:02Z (`sent`, template
`cli-message`), zero API requests and zero errors since that acceptance, 7-day
status 231/231 `sent` with 0 failed/bounced/queued/sending, 51 messages for
other clients accepted during 17:56Z-18:56Z, healthy SES/SQS ingress
reconciliation in scheduler logs, and `ALL_OK` with zero `ALERT`/`FAIL` lines
in `/var/log/coolify-healthcheck.log`. The reference hour 2026-12-24 19:00
Europe/Berlin had 3 sends (18:05Z, 18:25Z, 18:30Z), so deployed `ad251c9`
computed `ceil(180/3)=60m` and fired on a normal quiet hour (trailing-7-day
gaps: p50 30.15m, p95 105.02m, p98 145.16m, max 860.24m). On main, both the
90m sparse-hour floor (`6ca397a`) and the adaptive p98 floor (`07f807c`,
`ceil(1.5 x 145.16) = 218m`) keep this 60m gap silent;
`test_client7_60m_gap_with_three_expected_does_not_page` replays the exact
prod inter-arrival gaps. Prod also supports opting client 7 out via
`RELAY_TRANSACTIONAL_MONITOR_CLIENTS={"7":{"acceptance_gap":false}}`. The
alert stops recurring once main is promoted to production (gated on the manual
production deploy approval).

Client 6 (Hetzner Maintenance) is an hourly cron sender, not event-driven. On
2026-12-22 13:00Z it paged `acceptance_gap` with `gap_minutes: 40`,
`expected_hour_count: 7`, `threshold_minutes: 26`. That is a normal gap for an
hourly sender: the 26m threshold comes from the pre-floor formula. The 90m
floor for hours with fewer than 12 expected requests (`6ca397a`, `07f807c`)
stops this page, and
`test_hourly_cron_40m_gap_with_seven_expected_does_not_page` (`a06a4c6`) covers
it. Live check at 2026-12-22 ~13:20Z: `/health/ready` returned 200 with
`image_tag=20261218-063330-ad251c9`. That image predates the floor commits
(none is an ancestor of `ad251c9`), so the alert came from the old deploy. No
Relay bug or config change is needed. The gap clears once main is deployed
(the Deploy workflow for `a06a4c6` was still running). The production DB was
not queried, so failed/stuck delivery counts for client 6 are not
independently verified here. Run the `acceptance_gap` payload's
`requests_in_gap` / `errors_in_gap` check if it pages again after the deploy.

Client 6 paged again on 2026-12-31T03:35:21Z with `gap_minutes: 90`,
`expected_hour_count: 2`, `threshold_minutes: 90`, `baseline_count: 460`.
Prod DB on contabo-b (read at 03:41Z, still on image
`20261218-063330-ad251c9`): last acceptance before the alert was
2026-12-31T02:05:02Z (`sent`, template `cli-message`), zero API requests
and zero errors since that acceptance, 7-day status 352 sent / 60 bounced /
48 duplicate-blocked with 0 failed, and no queued/sending messages for any
client; 52 messages for other clients were accepted in the same gap
window. The reference hour 2026-12-24 04:00 Europe/Berlin had only the
03:45Z and 03:55Z sends, so the old `ceil(180/2)=90m` threshold fires on a
routine overnight gap for this hourly cron (trailing-7-day gaps: p98
84.2m, max 157.9m). On main the adaptive floor lifts the threshold to
127m (`1.5 x` p98), so the 90m gap stays silent;
`test_client6_90m_gap_with_two_expected_does_not_page` replays the exact
prod inter-arrival gaps: it fails on `ad251c9` and passes on main. The
incident resolved live on prod at 04:40:03Z, when the next acceptance
(`sent`, 155m after the previous one) cleared the monitor state; a
minute-by-minute replay of main's logic over the whole 02:05Z-04:40Z gap
never pages (04:00 Berlin hour: threshold 127m; 05:00 Berlin hour:
`expected_hour_count=1`, threshold 180m). The alert stops recurring once
main is promoted to production (a manual, human-approved step); the
deploy-dev run for current main was still pending.

Client 6 paged on 2027-01-01T16:00:22Z with `gap_minutes: 105`,
`expected_hour_count: 2`, `threshold_minutes: 90`, `baseline_count: 340`.
Production still ran `ad251c9`, which has only `ceil(180/2)=90m`. The 90m
floor then on main would also fire at 105m unless the adaptive p98 floor
happened to exceed it, so hours with `<=2` expected sends now have a 180m
floor. Hours with 3 or more keep their previous thresholds. The trade-off:
a real stoppage during a sparse hour pages after 3h, not 90m. Production
history was not queried for this incident.

Client 4 (aisl-website) is event-driven by site signups. On 2026-12-22
20:26:37Z it paged `acceptance_gap` with `gap_minutes: 180`,
`expected_hour_count: 1`, `threshold_minutes: 180`. Prod DB on contabo-b (read
at 20:34Z): last accepted messages 17:26:12Z/17:26:32Z (both `sent`),
`TransactionalRequestMinute` 0 errors and 0 server errors since, 7-day status
127 sent / 7 bounced. Root cause: a normal quiet evening; the deployed image
`ad251c9` uses `ceil(180/expected)` with no adaptive floor. On main the p98
gap floor (`07f807c`) lifts the threshold far above 180m because the trailing
week has routine 7-12h gaps.
`test_sparse_evening_180m_gap_with_one_expected_does_not_page` replays the
prod hourly counts: it fails on `ad251c9` and passes on main. The alert stops
once main is deployed.

`RELAY_TRANSACTIONAL_MONITOR_CLIENTS` is JSON keyed by numeric client ID, e.g.
`{"2":{"min_daily":10,"timezone":"Europe/Berlin","quiet_hours":[0,1,2,3,4,5],"error_percent":20,"min_requests":5,"min_requests_4xx":20}}`.
Use `enabled:false` for a client to disable its checks. Use `acceptance_gap:false` to disable only the silence check for event-driven callers (client 7 `contabo-monitors`); its API error checks stay active. Relay-side HTTP 5xx page
at >=20% over the last 15 minutes with at least 5 requests, including at night,
so a real server outage is never muted. Client-side HTTP 4xx (bad input, bad or
revoked key, operator auth probes) contribute to a combined 4xx/5xx check:
>=20% errors with at least 20 requests in 15 minutes (`min_requests_4xx`).
Mixed failures therefore count even when neither class alone reaches 20%.
Template-missing 404s (`template_key: not_found` or `template_version:
not_found`) stay in the error count — each one is a client email that did not
deliver — so a sustained missing-template flood pages as `api_errors`. They are
also counted separately and raise a dedicated `missing_template` alert on any
occurrence in the trailing 15 minutes (paced by the usual one-hour per-kind
cooldown), so even a single lost email stays visible. Read-only
`GET /api/campaigns/<external_key>` `404` (`external_key: not_found`) responses
are pre-upsert existence checks for client-chosen campaign keys rather than
failed email sends, so they increment `total` without incrementing `errors`.
Other 404s, validation failures, authentication failures and all 5xx count as
before. The HTTP response contract is unchanged. Missing templates must still be
provisioned by
the integration owner; no counting exemption makes a failed reminder deliver.
A template with no published versions falls
back to its draft unless the caller explicitly requests a version.
A single 4xx probe at low traffic does not
page (2026-10-24: one 401 probe among 5 requests for client 2 paged before this
split and would stay silent now). A total 4xx stoppage with zero acceptances is
still covered by the acceptance-gap check. Minute counters expire after a day.
The boundary minute is excluded, giving up to one minute of rounding at the
start of that window.

The middleware stores only client ID, minute, total, error, server-error (5xx)
and missing-template (404 `template_key`/`template_version: not_found`) counts.
It uses
the authenticated client or, on authentication failure, the key's public ID as
an attribution hint (including revoked keys). An unknown/missing key cannot be
assigned to a client. Public-ID attribution is not proof of caller identity.
Responses rejected by a CDN/WAF/load balancer never reach this middleware;
those require edge telemetry. A total stoppage is still covered by the gap
check. Database outages can also prevent counters and the scheduler from
working; existing external ops availability checks remain necessary.

Production alerts use the same msmtp/SES SMTP path as the host's ops alerts.
The scheduler alone mounts the host `/etc/msmtprc` read-only at
`/run/relay-ops-msmtprc`; credentials stay in the existing host file and are
never copied into git or environment variables. Two host-side requirements
(intake c4c61e75): the file must be owned by the container user (uid 10001,
mode 600) because msmtp refuses a secrets file owned by anyone else, and
`RELAY_TRANSACTIONAL_MONITOR_FROM` must match an SES identity the mounted
file's selected account may send as (the `ses` account cannot send the
`noreply@datatalks.club` identity, so production sets
`RELAY_TRANSACTIONAL_MONITOR_FROM=alerts@dtcdev.click`, which selects the
working `alerts` account). Recreate both after any host credential rotation:
`chown 10001:10001 /etc/msmtprc && chmod 600 /etc/msmtprc`, then
`docker exec -u relay scheduler ... manage.py check_transactional_health --test-alert`. The image includes msmtp. `RELAY_TRANSACTIONAL_MONITOR_MSMTP_CONFIG`
selects this config file; without it the monitor uses Relay's SES API transport.
The production send role cannot send the ops identity, so the SMTP mount is
required there. Override From/To with `RELAY_TRANSACTIONAL_MONITOR_FROM` / `_TO`.
Delivery is synchronous and does not depend on the transactional worker queue.
Enforced Relay dry-run blocks both transports. SMTP has a bounded 20-second
process timeout, and its diagnostics are suppressed to protect credentials.
Successful pages repeat at most once per hour per client/reason, persisted in
the database across scheduler restarts; failed sends remain eligible for retry.
The scheduler emits `relay_transactional_monitor_heartbeat` each check and
`relay_transactional_alert_delivery_failed` if delivery fails, without error
text or private mail data. `RELAY_TRANSACTIONAL_MONITOR_ENABLED=0` disables it.

Run `uv run python manage.py check_transactional_health` for an immediate check.
`--test-alert` sends a clearly marked forced test, hard-coded to
`dev@dtcdev.click` regardless of configured recipients. Neither command resends
client messages or changes their delivery state.

## SES delivery gaps and webhook ingestion monitoring

Relay guards against unconfirmed SES deliveries and dropped event notifications:

1. **SES Outcome Gap**: Sent messages older than 2 hours that have neither a delivery,
   bounce, nor complaint event are flagged. If the count reaches
   `RELAY_SES_OUTCOME_GAP_THRESHOLD` (default: 1), an alert is triggered.
   Transient delivery delays (such as SES retrying a null-MX host) keep messages in
   `sent` state until SES either succeeds or hard-bounces after its 14-hour retry window.
   An unexpired `ses.delivery_delay` audit suppresses the gap for that send until
   its `expiration_time` (fallback: 14h from the audit); after expiry with still no
   terminal event, the gap pages again.
   RFC 2606 `.invalid` recipients (such as `dev@example.invalid`) are excluded
   from `ses_outcome_gap`: SES cannot route `.invalid` domains and retries them
   for 14 hours before emitting a transient `4.4.7` expiry bounce, and sandbox
   SES does not emit `DeliveryDelay` notifications to suppress the 2-hour check.
2. **SNS ingress vs. Relay Persisted Gap**: Over a rolling 30-minute window ending
   two minutes ago (minute-aligned), exact SNS IDs from durable
   `mailing.tasks.process_ses_webhook_event` ingress receipts are checked against
   `EmailEvent` and SES `OperatorAudit` IDs. SQS is acknowledged only after the
   receipt commits. Both sides use the same `metadata.sns_timestamp` cohort.
   Late database creation and duplicate deliveries do not create deficits;
   unrelated persisted IDs cannot hide a missing notification.
   CloudWatch SNS publication counts are diagnostic context: their minute
   buckets can differ from the SNS envelope clock even by milliseconds and
   must not independently page on a cross-clock count difference.
   A first sighting only starts a pending
   window (`relay_ses_gap_pending`); the page fires only if the gap is still
   present after `RELAY_SNS_GAP_CONFIRM_MINUTES` (default: 5). Confirmation
   rechecks the original fixed publication window. Late persistence resolves
   that cohort; later publications cannot mask loss, and loss cannot age out
   during confirmation. Failed CloudWatch reads preserve the pending cohort.
   Pending state is process-local, so a restart starts a fresh confirmation.
   Task-result retention must exceed the monitoring/confirmation interval.
   `force=True` (manual
   `check_ses_delivery_gap --force`) bypasses the confirmation for verification.
3. **Transport before ingress**: For the configured SES SQS queue, SNS
   `NumberOfNotificationsFailed` pages terminal delivery failures, nonempty
   DLQ depth pages poison/unpersisted messages, and a nonempty source queue with
   oldest-message age of at least five minutes pages stalled ingestion. These
   checks do not rely on a provider task existing. Transport query failures are
   logged explicitly. All SES/SNS pages include the emitting container, image
   tag, and source SHA.

Both alerts dispatch through the existing ops alert transport (`send_monitor_alert` /
msmtp SMTP / SES fallback) with repeat throttling (1 hour per kind).
The scheduler executes `check_ses_delivery_gap()` on every tick.
Immediate checks and forced tests can be run via:
`uv run python manage.py check_ses_delivery_gap [--force] [--test-alert]`.

### SQS Consumer Ingress Safety

SQS consumers (`SqsWorker` and `process_sqs_event`) ensure that any failure during
ingress processing (handler exception, non-dict response, or unidentifiable record failure)
retains the message in SQS. Unacknowledged failed messages are retried up to `maxReceiveCount`
and routed directly to the SQS Dead Letter Queue (DLQ) for operator inspection, preventing
accidental acknowledgment or silent deletion of unpersisted messages.
