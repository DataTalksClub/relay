# Email Event Archive (Postgres -> S3 Parquet)

Raw `email_events` is the fastest-growing Relay table (8 GB at 5.8M rows in
December 2026, +4.8M rows in 45 bursty campaign days). Rows older than
`RELAY_EVENT_ARCHIVE_MAX_AGE_DAYS` (default 31, configurable) move to S3
Parquet, verified by sha256 round-trip, and only then deleted from Postgres.
S3 is the full-fidelity archive: nothing is pruned, and per-campaign /
per-contact summaries stay in Postgres so stats, list-health and
suppression/unsubscribe logic keep working.

## Ownership

`run_relay_scheduler` (the existing 15-second loop) is the single owner --
no second scheduler, no Coolify scheduled task, no AWS rule. Two daily sweeps:

1. **Engagement rollup** (`rollup_finished_engagement_days`, up to
   `RELAY_ENGAGEMENT_ROLLUP_DAYS_PER_RUN` pending days per pass, oldest
   first). Folds each complete UTC day into:
   - `ContactMonthlyEngagement` (per contact/audience/client/month opens/clicks),
   - `ContactEngagementSummary` (exact first/last open/click, last
     bounce/complaint/unsubscribe instants),
   - `CampaignLinkStat` (per campaign/link totals; unique clickers is a
     documented approximation -- day-uniques summed, so a cross-day repeat
     clicker on one link counts twice; negligible for newsletters, exact for
     recent campaigns read live).
   - `EngagementRollupDay` ledger marks the day rolled. Re-running an intact
     day yields identical values.
2. **Archive** (`run_event_archive`, up to `RELAY_EVENT_ARCHIVE_MAX_ROWS_PER_RUN`
   rows per pass, oldest first). Selects rows older than the cutoff whose day
   is in the ledger, writes one Parquet file per `(source, day)`, uploads,
   re-downloads and compares sha256, appends to the cumulative manifest,
   then deletes exactly the verified pks. Any verification failure raises
   before any delete. `RELAY_EVENT_ARCHIVE_ENABLED=0` disables the delete
   path (rollup keeps running).

`--dry-run` on `archive_email_events` selects and encodes in memory (no
upload, no delete) and reports rows/groups/estimated bytes.

## Storage

Bucket `RELAY_EVENT_ARCHIVE_S3_BUCKET` (default
`aishippinglabs.com-ses-emails`), prefix
`RELAY_EVENT_ARCHIVE_S3_PREFIX` (default `relay-event-archive/`), layout:

```text
relay-event-archive/source=relay/year=2026/month=12/day=01/events-<run>-<n>.parquet
relay-event-archive/source=mailchimp/year=2025/month=11/day=10/events-<run>-<n>.parquet
relay-event-archive/manifest.json   # cumulative index: key, sha256, rows, day, id range
```

The runtime IAM user needs only `s3:PutObject` + `s3:GetObject` on the
bucket (no `ListBucket`: readers use exact manifest keys; no `DeleteObject`:
S3 objects are never deleted). An optional scoped role
(`RELAY_EVENT_ARCHIVE_ROLE_ARN`) follows the DMARC reader pattern. Write
access was proven live with the prod scheduler identity (PutObject +
GetObject round-trip of `relay-event-archive/_canary/2026-12-12.json`, kept
as a permanent marker since the identity cannot delete). Note: the
email-intake `dapier-main-...-inbound-mail` bucket denies this user despite
similar Terraform text -- do not point the prefix there without a grant.

Row schema: `source` (relay|mailchimp), `event_id`, `source_event_id`,
`event_type`, `occurred_at`, `campaign_id`, `campaign_external_key`,
`campaign_recipient_id`, `transactional_message_id`, `template_key`,
`contact_id`, `client_id`, `audience_id`, `email_sha256` (sha256 of the
normalized address; raw addresses stay in Postgres), `topic` (URL interest
topic for clicks, see below), `url`, `ip`, `country`, `city`,
`metadata_json` (remaining metadata, canonical JSON).

## What keeps working, what degrades

- Keep working: campaign counters (recipient/message rows, never archived),
  suppression and eligibility (contact/subscription/recipient state),
  engagement filters and list-health (recipient columns + monthly summaries +
  live events), campaign link stats (summary + live union), SES outcome and
  reconcile monitors (recent windows only), operator audits (one receipt per
  archive run, `action=event.archive`).
- Recent-window only after the cutoff: per-event forensic views (contact
  timeline, campaign event list, Mailchimp per-identity history, admin bounce
  diagnostics). Full history for these lives in Parquet (see DuckDB below).

## URL -> topic mapping (interest segments, v1)

`topic_for_url()` in `mailing/services/event_archive.py` maps a clicked URL
to a topic: course families (`course-de/ml/mlops/llm/ai-dev-tools/ai-agents`,
then generic `course`), `podcast`, `events`, `jobs`, `book-of-week`,
`sponsored` (UTM), `articles`, `other`. It is a documented heuristic: refine
in Parquet-side SQL as patterns emerge; per-contact interest scores are
`count(distinct campaign) per topic` rollups (example 1).

Machine-open caution: per-contact open events carry no Apple MPP flag (the
Mailchimp API only splits proxy opens at the aggregate level, kept in the
raw archive inventory). Treat clicks as the reliable engagement signal;
opens are directional.

## Analytics with DuckDB (reads Parquet directly from S3)

```sql
-- Interest segments: distinct issues clicked per topic, engaged contacts only
SELECT email_sha256, topic, COUNT(DISTINCT campaign_id) AS issues_clicked
FROM read_parquet('s3://aishippinglabs.com-ses-emails/relay-event-archive/source=*/year=*/month=*/day=*/*.parquet', hive_types={'year':'INTEGER','month':'INTEGER','day':'INTEGER'})
WHERE event_type = 'click' AND topic <> 'other'
GROUP BY email_sha256, topic
HAVING issues_clicked >= 2
ORDER BY issues_clicked DESC;
```

```sql
-- Inactive 12 months: contacts with zero opens AND zero clicks in the window
WITH window AS (
  SELECT * FROM read_parquet('s3://aishippinglabs.com-ses-emails/relay-event-archive/source=*/year=*/month=*/day=*/*.parquet')
  WHERE occurred_at >= now() - INTERVAL 12 MONTH
)
SELECT contact_id, email_sha256
FROM window
GROUP BY contact_id, email_sha256
HAVING SUM(CASE WHEN event_type = 'open' THEN 1 ELSE 0 END) = 0
  AND SUM(CASE WHEN event_type = 'click' THEN 1 ELSE 0 END) = 0;
```

```sql
-- Issues received vs opened vs clicked per contact, last 12 months
-- (received: campaign_recipients in Postgres; opened/clicked: Parquet)
SELECT contact_id,
  SUM(CASE WHEN event_type = 'open' THEN 1 ELSE 0 END) AS opens,
  SUM(CASE WHEN event_type = 'click' THEN 1 ELSE 0 END) AS clicks,
  COUNT(DISTINCT campaign_id) AS issues_engaged
FROM read_parquet('s3://aishippinglabs.com-ses-emails/relay-event-archive/source=*/year=*/month=*/day=*/*.parquet')
WHERE occurred_at >= now() - INTERVAL 12 MONTH AND contact_id <> 0
GROUP BY contact_id;
```

(DuckDB needs `httpfs` + the same AWS credentials the scheduler uses;
partition pruning on year/month/day keeps these scans cheap.)

## Operations

Backfill a fresh deployment (the scheduler rolls a few days per pass, so
history would take months unattended):

```bash
python manage.py rollup_contact_engagement --days 100000
python manage.py archive_email_events --dry-run   # report rows/MB first
```

The archive deletes nothing until days are rolled, so the first scheduled
passes after deploy are no-ops. Promote first, backfill, dry-run, then let
the schedule delete on its own. Never run the real offload by hand.

Restore a date range (incident recovery; original pks/timestamps restored,
existing pks skipped):

```bash
python manage.py rehydrate_email_events --since 2026-09-01 --until 2026-09-30
python manage.py rehydrate_email_events --since 2026-09-01 --until 2026-09-30 --dry-run  # preview first
```

New S3 permission needed only if the bucket/prefix changes: `s3:PutObject` +
`s3:GetObject` on the archive prefix for the scheduler identity (or set
`RELAY_EVENT_ARCHIVE_ROLE_ARN` to a DMARC-style scoped role).

## Sandbox analytics export (design, not implemented)

The Sandbox analytics copy (t4369u) is designed separately in
[`sandbox-parquet-analytics-design.md`](sandbox-parquet-analytics-design.md):
same Parquet schema, same Hive partitioning shape, same manifest plus
sha256 protocol, new bucket in the Sandbox account, export never deletes.
The production archive above stays the archive of record. No Sandbox
bucket, code, or IAM change ships until Alexey confirms Sandbox access.
