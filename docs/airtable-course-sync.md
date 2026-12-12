# Airtable course registrations → Relay

Course signups start in an Airtable form. The former path
(`airtable-mailchimp-poller` → Mailchimp) is retired and **stays disabled**:
Mailchimp is gone ("Да переводить на рилей мейлчимпа больше нет"), so new
course registrations must land in Relay directly, with the cohort tag, and
never pass through Mailchimp.

The Relay-side replacement is the `sync_airtable_registrations` management
command. It reads eligible rows from the Airtable REST API and subscribes
them in Relay with the cohort tag. Re-running it over the same rows is
idempotent.

## What it does per row

- Extracts the email from the configured Airtable field (default `Email`).
- Normalizes + validates it; malformed or missing emails are reported, not imported.
- Skips (never resubscribes): globally suppressed contacts (unsubscribed,
  hard-bounced, complained), contacts Relay flagged as undeliverable, and
  subscriptions that already opted out. Skips are listed in the report so the
  operator can clean the Airtable row.
- Otherwise subscribes + verifies the contact in the course
  organization/audience/client scope (same single opt-in semantics as the
  website signup: a form submit is consent), assigns the cohort tag used for
  campaign targeting, and stores the Airtable record id as signup evidence
  (`ContactSourceMetadata` source `airtable-course`).

## Configuration

The command takes flags; secrets and stable identifiers can also come from
the environment:

| Flag | Env | Default |
|---|---|---|
| `--api-token` | `AIRTABLE_API_TOKEN` | (required) Airtable personal access token |
| `--base-id` | `AIRTABLE_BASE_ID` | (required) Airtable base ID (`app…`) |
| `--table` | `AIRTABLE_COURSE_TABLE` | (required) table ID or name |
| `--view` | `AIRTABLE_COURSE_VIEW` | empty = whole table; set to the view of eligible rows |
| `--email-field` | `AIRTABLE_EMAIL_FIELD` | `Email` |
| `--name-field` | `AIRTABLE_NAME_FIELD` | empty = not stored |

The token travels only in the `Authorization` header and is never echoed in
reports or logs.

## Course SOP (exact commands)

Run inside a Relay checkout (locally with `uv run`, or in a Relay container
without the prefix). Replace the slugs/ids with the course's values.

1. Dry-run against the eligibility view and review the report:

```bash
uv run python manage.py sync_airtable_registrations \
  --organization datatalksclub \
  --audience courses \
  --client dtc-courses \
  --cohort-tag mlops-zoomcamp-2026 \
  --base-id appXXXXXXXXXXXXXX \
  --table Registrations \
  --view Eligible \
  --dry-run \
  --report /tmp/airtable-course-dry-run.json
```

Check `records_seen`, `invalid_rows`, and every `skipped_rows` entry before
proceeding. Skipped suppressed/opted-out addresses must be cleaned in
Airtable; they are never resubscribed.

2. Sync for real (same command without `--dry-run`):

```bash
uv run python manage.py sync_airtable_registrations \
  --organization datatalksclub \
  --audience courses \
  --client dtc-courses \
  --cohort-tag mlops-zoomcamp-2026 \
  --base-id appXXXXXXXXXXXXXX \
  --table Registrations \
  --view Eligible \
  --report /tmp/airtable-course-sync.json
```

3. Verify the cohort in Relay before sending the course campaign:

```bash
uv run python manage.py export_contacts_csv \
  --organization datatalksclub \
  --audience courses \
  --client dtc-courses \
  --tags mlops-zoomcamp-2026 \
  --subscription-status subscribed \
  --output /tmp/cohort-check.csv
```

Then target the campaign at include tag `<cohort-tag>`.

A partial run (e.g. first 50 rows) uses `--max-records 50`; the token can be
passed per-invocation with `--api-token` instead of the environment.

## Mailchimp stays out of this path

- Do not re-enable `airtable-mailchimp-poller` (or any Mailchimp sync) for
  course registrations. It is not part of this solution.
- `sync_airtable_registrations` makes no Mailchimp API calls and reads no
  Mailchimp state; the client-level Mailchimp outbox (`process_mailchimp_syncs`,
  `mailchimp_enabled` on the client form) is unrelated and must stay off for
  the course audience.
