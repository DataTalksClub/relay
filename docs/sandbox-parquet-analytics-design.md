# Sandbox Parquet analytics design (Mailchimp opens + email events)

Status: design only. No code, no Terraform, no bucket, no IAM change in
this commit. Implementation starts only after Alexey confirms Sandbox
access (see section 8).

Source ask: t4369u. Related intake: 32664c16 (backfill slowness and
completeness). Existing implementation: `docs/event-archive.md` plus
`mailing/services/event_archive.py` (scheduler-owned Postgres to S3
Parquet archive, prefix `relay-event-archive/`, bucket
`aishippinglabs.com-ses-emails`). That work stays the archive of record.
This document designs the Sandbox analytics copy and the later recurring
Postgres to S3 export for analytics. Postgres stays the source of truth.
Nothing is deleted from Postgres by this design.

## 1. Goal and non-goals

Goal: keep every Mailchimp open (and later click, bounce, complaint,
unsubscribe) plus every Relay email event available as Parquet in S3 in
the AWS Sandbox account, so analytics (DuckDB today, Athena later) can
run without touching production Postgres or the production archive
bucket.

Non-goals for this design:

- No change to sending, tracking, suppression, list-health, or stats.
- No deletion from Postgres (the production archive has its own
  delete-after-verify path; this export never deletes).
- No new scheduler, no Coolify scheduled task, no AWS rule. When built,
  the export is owned by `run_relay_scheduler`, same single-owner rule
  as the production archive.
- No raw email addresses in Parquet (same privacy rule as the archive:
  `email_sha256` only, raw addresses stay in Postgres).
- No prod DB schema change in this design. If a later implementation
  needs one, it follows the prod DB rule in section 8.

## 2. Current state (what exists today)

- `email_events` is the fastest-growing Relay table (8 GB at 5.8M rows
  in December 2026). The scheduler rolls each complete UTC day into
  `ContactMonthlyEngagement`, `ContactEngagementSummary`,
  `CampaignLinkStat`, and the `EngagementRollupDay` ledger, then the
  archive writes one Parquet file per `(source, day)` under
  `relay-event-archive/`, verifies by sha256 round-trip, appends to the
  cumulative `manifest.json`, and only then deletes the verified pks.
- Mailchimp history flows through the same pipeline as
  `source=mailchimp`. The one-off `backfill_mailchimp_opens` command
  folds a normalized `opens.jsonl` into Parquet parts (Parquet-only,
  never into Postgres) and into the engagement summaries additively.
- The real scheduled offload is still disabled
  (`RELAY_EVENT_ARCHIVE_ENABLED` defaults to `0`; the coordinator
  enables it after reviewing a prod dry-run). Rollup keeps running
  regardless.
- Scheduler S3 identity holds only `s3:PutObject` + `s3:GetObject` on
  the archive bucket (no `ListBucket`, no `DeleteObject`). Readers use
  exact manifest keys. Write access was proven live with a `_canary`
  marker. A missing manifest key surfaces as `AccessDenied`, which the
  loader treats as empty and bootstraps.
- Machine-open caution (from `event-archive.md`): per-contact open
  events carry no Apple MPP flag (Mailchimp splits proxy opens only at
  the aggregate level). Treat clicks as the reliable engagement signal;
  opens are directional.

## 3. What moves to the Sandbox account and why (no duplication)

Nothing moves yet, and nothing is copied by this commit. When
implementation is approved after Sandbox access, the plan is:

- Keep: the production archive stays exactly where it is (same bucket,
  same `relay-event-archive/` prefix, same scheduler owner, same
  delete-after-verify semantics). It is the retention and compliance
  copy. Do not repoint it, do not rename it, do not give analytics
  readers its credentials.
- Add: a separate analytics export into a new bucket in the Sandbox
  account (`817685572750`; region recorded here at provisioning time,
  see section 8). New prefix, new credentials, broad read for analysts.
- Reuse, not fork: the Sandbox export uses the same Parquet schema, the
  same Hive partitioning shape, the same `manifest.json` plus sha256
  round-trip protocol, and the same `topic_for_url()` mapping as the
  production archive. When implementation is approved, it should call
  the same encode helpers in `mailing/services/event_archive.py`
  (`encode_event`, `encode_mailchimp_open`, `events_to_parquet_bytes`,
  `upload_parquet_groups` semantics) rather than a second encoder.
  Any schema change lands in both through that one module.

Why a second bucket instead of reading the production prefix:

- The production identity deliberately lacks `ListBucket` and
  `DeleteObject`, and the prefix is written by the prod scheduler.
  Analytics (DuckDB scans, Athena, experiments) needs list and broad
  read, which must not be granted on the retention copy.
- Sandbox isolation: analyst credentials and experiments cannot touch
  prod retention data or prod scheduler behavior.
- Cost and locality: analytics scans stay in the Sandbox account and
  region instead of billing and throttling the production bucket.

## 4. Storage layout

Bucket: new, in the Sandbox account. Name and region are TBD until
Alexey confirms access; record both here at provisioning time. Do not
reuse the email-intake `dapier-main-...-inbound-mail` bucket pattern:
that bucket denied the scheduler identity despite similar Terraform
text. Provision through `DataTalksClub/aws-infra` (one root per
workload) with this minimal grant set:

- Writer (scheduler export identity): `s3:PutObject` + `s3:GetObject`
  on the analytics prefix only (same shape as the production grant,
  plus an optional DMARC-style scoped role
  `RELAY_ANALYTICS_EXPORT_ROLE_ARN`).
- Readers (analysts, DuckDB, Athena): `s3:GetObject` + `s3:ListBucket`
  on the analytics prefix. Listing is allowed here (unlike the
  production prefix) so ad-hoc discovery works; the manifest stays the
  authoritative index.
- Never grant `s3:DeleteObject` to either. Parquet objects are
  immutable; corrections are new parts plus a manifest append.

Prefix layout (Hive-partitioned, same shape as the production archive):

```text
analytics-events/source=relay/year=2026/month=12/day=01/events-<run>-<n>.parquet
analytics-events/source=mailchimp/year=2025/month=11/day=10/events-<run>-<n>.parquet
analytics-events/manifest.json   # cumulative index: key, sha256, rows, bytes, day, source
```

Partitioning rationale: `source` first (relay vs mailchimp have
different identity completeness), then year/month/day (campaign
analytics is almost always a date range; DuckDB and Athena prune on
these). One part per `(source, day)` per run keeps files large enough
to scan well (tens of MB after zstd) without holding more than
`PARQUET_ROWS_PER_FILE` (50000) rows in memory. Re-exports of the same
day write a new `events-<run>-<n>.parquet` part; readers union by day.

Manifest (`manifest.json`, versioned, same `MANIFEST_VERSION`
convention): the authoritative file list so readers never need
`ListBucket` to be correct. Each entry records `key`, `sha256`,
`rows`, `bytes`, `source`, `day`. Writers append only after the
round-trip check below passes.

Checksums (same protocol as the production archive): for each part,
compute sha256 of the encoded bytes, `PutObject`, immediately
`GetObject` the same key, compare digests, and only then append to the
manifest and save it. Any mismatch raises before any manifest write.
The first run bootstraps an empty manifest if the key is missing (S3
answers a missing key as `AccessDenied` when the identity lacks
`ListBucket`; that case means empty, anything else raises).

## 5. Schema (v1, shared with the production archive)

Same `PARQUET_SCHEMA` as `mailing/services/event_archive.py`. Columns:

| Column | Type | Notes |
|---|---|---|
| `source` | string | `relay` or `mailchimp` |
| `event_id` | int64 | Postgres pk, or `0` for Parquet-only Mailchimp opens |
| `source_event_id` | string | provider id, or `relay:<pk>` |
| `event_type` | string | open, click, bounce, complaint, unsubscribe, delivery, send |
| `occurred_at` | timestamp(us, UTC) | event time, not upload time |
| `campaign_id` | int64 | `0` when not a campaign event |
| `campaign_external_key` | string | stable external key when present |
| `campaign_recipient_id` | int64 | `0` when absent |
| `transactional_message_id` | int64 | `0` when absent |
| `template_key` | string | transactional template when present |
| `contact_id` | int64 | `0` for unmatched Mailchimp rows |
| `client_id` | int64 | `0` when unknown |
| `audience_id` | int64 | `0` for transactional events (same rule as rollup) |
| `email_sha256` | string | sha256 of normalized address; no raw addresses |
| `topic` | string | `topic_for_url()` for clicks, else empty |
| `url` | string | clicked URL, else empty |
| `ip` | string | as recorded, else empty |
| `country` | string | as recorded, else empty |
| `city` | string | as recorded, else empty |
| `metadata_json` | string | remaining metadata, canonical JSON |

Compression: zstd. Identity notes: Relay rows join on `contact_id`;
unmatched Mailchimp rows join on the exact Mailchimp source id
(`list_id` + `email_id`, same `link_identity()` convention) or on
`email_sha256` for aggregate work. Mailchimp per-contact rows that do
match a contact carry the contact id (set at import or backfill time).

## 6. Recurring Postgres to S3 export (later; data stays in Postgres)

This export is designed now and built later. It never deletes. The
production archive's delete path is untouched and stays gated by its
own flag and ledger.

- Owner: `run_relay_scheduler`, daily sweep, default-off until the
  coordinator enables it after a dry-run review (same gate as the
  production archive).
- Gate: export only UTC days present in `EngagementRollupDay`, so every
  exported day is already folded into the Postgres summaries first.
- Scope, phase 1: `email_events` extracts for the rolled days (both
  `relay` and `mailchimp` sources), plus the Parquet-only Mailchimp
  opens parts copied (not re-derived) into the Sandbox prefix.
- Scope, phase 2 (optional, same design): snapshots of
  `ContactMonthlyEngagement`, `ContactEngagementSummary`, and
  `CampaignLinkStat` per export run, so analytics can answer
  received-vs-opened-vs-clicked without Postgres access. Received
  counts stay derived from `campaign_recipients` in Postgres until
  phase 2 snapshots them too.
- Idempotency: re-exporting a day writes new parts and appends to the
  manifest; the manifest `(day, key)` pairs make double-counting
  detectable (same `manifest_files_for_range` selection the rehydrate
  path uses). `--dry-run` encodes in memory and reports
  rows/groups/estimated bytes without upload, same as
  `archive_email_events --dry-run`.
- Backfill: same commands as the production path
  (`rollup_contact_engagement`, dry-run first), then let the schedule
  export on its own. Never run the real export by hand.

## 7. Analytics queries (DuckDB against the Sandbox bucket)

DuckDB with `httpfs` and the Sandbox reader credentials reads the
Sandbox prefix directly; partition pruning on year/month/day keeps
scans cheap. Replace `BUCKET` with the provisioned Sandbox bucket name
once known.

```sql
-- Interest segments: distinct issues clicked per topic, engaged contacts only
SELECT email_sha256, topic, COUNT(DISTINCT campaign_id) AS issues_clicked
FROM read_parquet('s3://BUCKET/analytics-events/source=*/year=*/month=*/day=*/*.parquet', hive_types={'year':'INTEGER','month':'INTEGER','day':'INTEGER'})
WHERE event_type = 'click' AND topic <> 'other'
GROUP BY email_sha256, topic
HAVING issues_clicked >= 2
ORDER BY issues_clicked DESC;
```

```sql
-- Inactive 12 months: contacts with zero opens AND zero clicks in the window
WITH window AS (
  SELECT * FROM read_parquet('s3://BUCKET/analytics-events/source=*/year=*/month=*/day=*/*.parquet')
  WHERE occurred_at >= now() - INTERVAL 12 MONTH
)
SELECT contact_id, email_sha256
FROM window
GROUP BY contact_id, email_sha256
HAVING SUM(CASE WHEN event_type = 'open' THEN 1 ELSE 0 END) = 0
  AND SUM(CASE WHEN event_type = 'click' THEN 1 ELSE 0 END) = 0;
```

```sql
-- Opens vs clicks per contact, last 12 months (received counts join from
-- campaign_recipients snapshots once phase 2 lands; until then from Postgres)
SELECT contact_id,
  SUM(CASE WHEN event_type = 'open' THEN 1 ELSE 0 END) AS opens,
  SUM(CASE WHEN event_type = 'click' THEN 1 ELSE 0 END) AS clicks,
  COUNT(DISTINCT campaign_id) AS issues_engaged
FROM read_parquet('s3://BUCKET/analytics-events/source=*/year=*/month=*/day=*/*.parquet')
WHERE occurred_at >= now() - INTERVAL 12 MONTH AND contact_id <> 0
GROUP BY contact_id;
```

Athena later: the same Hive layout maps to one `CREATE EXTERNAL TABLE`
with `PARTITIONED BY (source STRING, year INT, month INT, day INT)`
plus `MSCK REPAIR TABLE` (or manifest-driven partition registration).
No decision needed now; the layout already supports it.

## 8. Gating and rollout (Sandbox access gate, prod DB rule)

1. This commit: design only. No bucket, no IAM, no settings, no code.
2. Next: Alexey confirms Sandbox access (account `817685572750`,
   working region, and which identity the scheduler will assume).
   Record the confirmed region, bucket name, writer identity, and
   reader identity in section 4 of this document.
3. Then: provision the bucket and grants via aws-infra Terraform;
   prove write access live with a `_canary` round-trip and keep the
   marker (same pattern as the production `_canary/2026-12-12.json`).
4. Then: implement the export behind a default-off flag, dry-run
   first, coordinator review, then enable. One owner (the scheduler),
   oldest days first.
5. Prod DB rule: this design needs no prod DB change. If a later
   implementation step needs one (new index, column, or grant), it
   requires a fresh `pg_dump`, an S3 copy of the dump, and a verified
   test restore before the change ships.

## 9. Acceptance criteria mapping

- AC1 (written design with schema, partitioning, manifest/checksums,
  analytics queries): sections 4, 5, 7.
- AC2 (later recurring Postgres to S3 export; Postgres keeps the data,
  nothing deleted): section 6.
- AC3 (reconciles with `relay-event-archive` instead of duplicating;
  states what moves to Sandbox and why): sections 2 and 3, plus the
  pointer in `docs/event-archive.md`.
- AC4 (no implementation until Sandbox access is confirmed; prod DB
  change needs fresh dump plus S3 copy plus verified test restore):
  section 8 and the status line at the top.

## 10. Review record

- Self-review against the four ACs above: covered section by section.
- Consistency check against `docs/event-archive.md` and
  `mailing/services/event_archive.py`: schema, partitioning,
  manifest/checksum protocol, and DuckDB patterns match; differences
  (separate bucket, readers may list, export never deletes) are called
  out in section 3.
- CI must be green on the design commit (docs only; no behavior
  change).
