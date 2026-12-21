# API Design

Datamailer client apps use the native API to sync contacts, check subscription and verification state, import/export contacts, send transactional emails, and retrieve scoped contact history.

The in-app staff API docs at `/api-docs/` are the primary runnable reference. They include copy-pasteable local examples, request/response bodies, common errors, and the endpoint reference generated alongside OpenAPI JSON.

## Authentication

Relay management uses a separate [admin API](admin-api.md) under `/api/admin/`
with dedicated admin keys. It includes operator actions and client-scoped
import/export; the credentials are separate from the client API described here.

All client API endpoints under `/api/...` require Bearer authentication:

```text
Authorization: Bearer <client-api-key>
```

Clients can have multiple named API keys for separate integrations. Datamailer stores only key hashes and displays each key's safe `dm_<prefix>` identifier for support and audit trails. Staff users create and revoke keys from the client detail page in the operator UI.

Local demo data creates stable named keys for examples:

- `dtc-courses` / `Course platform transactional`: `dm_dtccourses_demo_transactional_email_key`
- `dtc-newsletter` / `Newsletter import/export`: `dm_dtcnews_demo_newsletter_import_export_key`
- `asl-platform` / `ASL platform transactional`: `dm_aslplatform_demo_transactional_email_key`

Sandbox deployment provisions the CMP scope explicitly:

```bash
python manage.py provision_client_scope \
  --organization datatalksclub \
  --organization-name DataTalksClub \
  --audience dtc-courses \
  --audience-name "DataTalksClub Courses" \
  --client dtc-courses \
  --client-name "DTC Courses"

python manage.py set_client_senders dtc-courses \
  --organization datatalksclub \
  --default-sender courses \
  --sender 'courses=DataTalks.Club Courses <courses@dtcdev.click>'
```

That keeps `DATAMAILER_AUDIENCE=dtc-courses` and
`DATAMAILER_CLIENT=dtc-courses` valid for CMP contact sync, status lookups,
history lookups, recipient lists, and transactional sends. The sender command
keeps CMP payloads using `from_email=courses` while making delivered mail show
`DataTalks.Club Courses`.

The same sender mapping is available through the client-scoped API:

```bash
curl -sS -X PUT "$DATAMAILER_URL/api/client/senders" \
  -H "Authorization: Bearer $DATAMAILER_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "default_sender_id": "courses",
    "senders": [
      {
        "id": "courses",
        "email": "DataTalks.Club Courses <courses@dtcdev.click>"
      }
    ]
  }'
```

The in-app examples default to `DATAMAILER_API_DOCS_BASE_URL`, falling back to `PUBLIC_BASE_URL`. Override `DATAMAILER_URL` when running an example against a different environment:

```bash
export DATAMAILER_URL="${DATAMAILER_URL:-https://datamailer.example.com}"
export DATAMAILER_API_KEY="dm_dtccourses_demo_transactional_email_key"
```

## Contact APIs

### Upsert Contact

```text
POST /api/contacts
```

```json
{
  "email": "learner@example.com",
  "audience": "dtc-courses",
  "client": "dtc-courses",
  "status": "subscribed",
  "tags": ["course-ml-zoomcamp"],
  "verified": true,
  "email_validation": {
    "status": "externally_validated",
    "reason": "client signup validation"
  }
}
```

Creates or updates the contact and adds audience-scoped tags. Omitting status leaves membership unchanged. An explicit status can create a missing subscription or record an unsubscribe. Generic updates cannot reactivate an opted-out or pending subscription or clear suppression flags. Use the dedicated consent and suppression endpoints for deliberate changes.

`verified=true` with omitted status or `status=subscribed` marks an active audience/client subscription as verified for the authenticated client scope. Marketing, campaign, and recipient-list eligibility treat a contact as verified when the global contact, audience subscription, or client subscription has a verification timestamp.

### Contact Status

```text
GET /api/contacts/status?email=learner@example.com&audience=dtc-courses&client=dtc-courses
```

Returns contact existence, subscription, verification, validation, suppression, and sendability state for the authenticated client scope.

### Verification, Validation, and Suppression

```text
PATCH /api/contacts/{contact_id}/verification
PATCH /api/contacts/{contact_id}/validation
PATCH /api/contacts/{contact_id}/suppression
```

These endpoints update state for an existing contact visible to the authenticated client scope. Verification is typically called after the user verifies in the client app. Validation stores external hygiene decisions. Suppression records global unsubscribe, hard bounce, or complaint state.

### Tags

```text
PUT /api/contacts/{contact_id}/tags
POST /api/contacts/{contact_id}/tags/{tag_slug}
DELETE /api/contacts/{contact_id}/tags/{tag_slug}
```

Use `PUT` to replace the audience tag set. Use single-tag `POST` and `DELETE` for toggle-style client workflows.

### Tag-triggered welcome send

```text
POST /api/contacts/tag-welcome-send
```

Mailchimp cohort journeys are retired: no Mailchimp automation may be created
or re-enabled for course welcomes. This endpoint is their Relay replacement.
One call ensures an audience tag on every targeted contact and queues the
approved (active, client-owned) welcome template server-side, so the caller
never loops per-recipient transactional sends:

```json
{
  "audience": "dtc-courses",
  "client": "dtc-courses",
  "tag": "ml-zoomcamp-2026",
  "template_key": "registration-welcome",
  "idempotency_key": "welcome:ml-zoomcamp-2026:2026-12-12",
  "context": {"course_name": "ML Zoomcamp", "name": "Learner"},
  "emails": ["learner@example.com"]
}
```

Target exactly one of `emails` (up to 100; unknown addresses are created),
`contact_ids` (up to 1000; must already be visible to the authenticated
client scope), or neither to welcome the whole currently tagged cohort.
`add_tag` defaults to true; pass `add_tag: false` to welcome only contacts
that already carry the tag and report the rest as `not_tagged` instead of
tagging them. Per-contact messages use `{idempotency_key}:contact-{id}`, so
repeating a call replays without duplicating mail. Suppressed contacts
(hard bounce, complaint) are recorded as `skipped` with a reason, never
sent. See [tag-triggered-welcome](tag-triggered-welcome.md) for the operator
runbook (CLI and management command).

## Subscription APIs

```text
POST /api/subscriptions/subscribe
POST /api/subscriptions/unsubscribe
POST /api/subscriptions/request-verification
POST /api/subscriptions/confirm
```

### Canonical preference categories

Subscription preferences use one canonical category vocabulary. A canonical
category name is stored as the `CategoryPreference` tag, so send-time
suppression works through the same tag path as free-form `category_tag`
values.

| Category | Opt-out | Meaning |
|---|---|---|
| `newsletter` | yes | Newsletter and marketing digest sends. |
| `events` | yes | Event announcements, reminders, and recaps. |
| `courses` | yes | Course announcements and cohort communication. |
| `product` | yes | Product updates and release notes. |
| `transactional` | never | Account, security, and delivery-critical messages. Always on. |

The `transactional` category is always on: a contact cannot opt out of it, and
a transactional send tagged with `category_tag: "transactional"` is never
suppressed by the category check.

`GET /api/contacts/preferences` also returns the contact's suppression
(`global_unsubscribed`, `suppressed`, `suppression_reasons`) and
`audience_unsubscribed` (the contact unsubscribed from the whole audience)
and `client_unsubscribed` (the contact unsubscribed from the calling client). Both hold at send time for every client of the audience, so a
client deciding whether to push consent can see them even before the contact
has a subscription under that client.

### Batch preference lookup

`POST /api/contacts/preferences/batch` reads preference and suppression state
for up to 100 supplied addresses in one client and audience. Use the same
client Bearer key as the single-contact lookup. For website newsletter
reconciliation, use the `dtc-newsletter` key and the `dtc` audience.

```json
{
  "audience": "dtc",
  "client": "dtc-newsletter",
  "emails": ["learner@example.com", "reader@example.net"],
  "category_tags": ["newsletter"]
}
```

The response has a `results` array with one single-contact preference
response per input, in order, including repeated addresses. Email values
are normalized. Each row has the requested category states and the global
suppression, audience unsubscribe, and client unsubscribe fields. A category
with no saved preference defaults to enabled, including for an unknown address.
Apply the unsubscribe and suppression fields along with the category state
when reconciling consent.

The endpoint accepts 1–100 addresses and 1–20 category tags, each at most
80 characters. Omit `category_tags` to request `newsletter`. The JSON body may
be up to 48 KiB. An invalid input rejects the batch with an error that identifies
the field or array index. The endpoint is read-only and returns
`Cache-Control: no-store`. Keep addresses in the JSON body and report only
aggregate counts when logging reconciliation. Send batches serially and honor
`Retry-After` on HTTP 429. Relay allows 20 batch requests per client per minute
per web worker, with the existing edge limits also in effect.

### Subscribe and unsubscribe with a category

Subscribe creates the contact if needed and marks the client-scoped subscription subscribed. The optional `category` field also enables the canonical category preference for the scoped contact:

```json
{
  "email": "subscriber@example.com",
  "audience": "datatalks-club",
  "client": "dtc-newsletter",
  "category": "events"
}
```

Unsubscribe accepts `scope` values:

- `client`: unsubscribe from one client.
- `audience`: unsubscribe from the whole audience.
- `global`: unsubscribe from all marketing email managed by Datamailer.

The optional `category` field also disables the canonical category preference for the scoped contact:

```json
{
  "email": "subscriber@example.com",
  "audience": "datatalks-club",
  "client": "dtc-newsletter",
  "scope": "client",
  "category": "events",
  "reason": "user_requested"
}
```

Validation rules for `category` on both endpoints:

- Unknown values are rejected with `400` and `{"category": "unknown"}`.
- `unsubscribe` with `category: "transactional"` is rejected with `400` and
  `{"category": "transactional_cannot_be_disabled"}`.

Requests without `category` behave exactly as before: no preference row is
created or changed.

### Double opt-in

Double opt-in proves a recipient wants a category before it is enabled. The
flow is stateless on the Datamailer side: the confirmation token is signed and
expiring, carries only ids and the category name (never a raw email), and
requires no database row.

1. The client calls `POST /api/subscriptions/request-verification`:

```json
{
  "email": "subscriber@example.com",
  "audience": "datatalks-club",
  "client": "dtc-newsletter",
  "category": "newsletter",
  "template_key": "newsletter-double-opt-in"
}
```

   Datamailer validates the scope, rejects `category: "transactional"` with
   `400` and `{"category": "transactional_not_allowed"}`, and fails closed
   with `404` and `{"template_key": "not_found"}` when the template is
   missing, inactive, or owned by another client. It then enqueues one
   transactional message through that template. The message context carries
   `confirm_url`, `verification_token`, and `category`; `confirm_url` is built
   from the `SUBSCRIPTION_CONFIRM_BASE_URL` setting plus the token, so the
   link lands on the client site's public confirm page:

```text
{SUBSCRIPTION_CONFIRM_BASE_URL}?token=<opaque signed token>
```

   The response repeats the request scope without the token:

```json
{
  "status": "verification_requested",
  "email": "subscriber@example.com",
  "audience": "datatalks-club",
  "client": "dtc-newsletter",
  "category": "newsletter",
  "template_key": "newsletter-double-opt-in"
}
```

2. The recipient opens `confirm_url` on the client site. The site extracts the
   `token` query parameter and calls
   `POST /api/subscriptions/confirm` with its own API key:

```json
{
  "token": "<opaque signed token from confirm_url>"
}
```

   Datamailer validates the signature, expiry (48 hours), and that the token
   was issued for the authenticated client, then enables the category
   preference (creating it when needed) and returns the resulting preference
   state:

```json
{
  "email": "subscriber@example.com",
  "audience": "datatalks-club",
  "client": "dtc-newsletter",
  "category": {
    "tag": "newsletter",
    "label": "Newsletter",
    "enabled": true
  }
}
```

   Confirmation is idempotent: repeating it returns the same state. A
   malformed, tampered, expired, or foreign-client token is rejected with
   `400` and `{"token": "invalid"}`.

## Import and Export APIs

```text
POST /api/contacts/imports
POST /api/contacts/imports/csv
GET /api/contacts
GET /api/contacts.csv
```

JSON and CSV imports are idempotent by normalized email plus audience/client scope. Invalid items are returned in partial errors while valid items continue. CSV export returns safe recreatable contact, subscription, tag, verification, validation, suppression, unsubscribe, and update timestamp columns.

### Finding contacts by email

Both exports accept two email filters on top of `audience`/`client` scope,
`tags`, `subscription_status`, `verified`, `email_validation_status`,
`suppression`, `updated_since`, `limit` and `cursor`:

| Parameter | Matches | Example |
|---|---|---|
| `domain` | The domain and any subdomain, case-insensitive; a leading `@` is ignored. Served by the `contacts_norm_email_rev_idx` index. | `domain=fsu.edu` matches `a@fsu.edu`, `b@cs.fsu.edu`, not `c@notfsu.edu` |
| `email_contains` (alias `q`) | Case-insensitive substring of the email. | `email_contains=netcup` |

```bash
curl -H "Authorization: Bearer $RELAY_API_KEY" \
  "https://relay.datatalks.club/api/contacts?audience=dtc&client=dtc-newsletter&domain=fsu.edu&limit=500"
```

An invalid `domain` (whitespace or an inner `@`) returns `400` with
`{"domain": "invalid"}`. The operator Contacts page offers the same two
filters as "Email contains" and "Email domain".

## Recipient List APIs

Recipient lists are client-scoped audience nodes for later list sends. CMP writes path keys such as `ml-zoomcamp-2026`, `ml-zoomcamp-2026:@e`, and `ml-zoomcamp-2026:@e:@homework:homework-1`. Adding a member to a child path also adds cascade memberships to each parent path, including `<all>`. CMP writes the most specific node, and Datamailer keeps the ancestors current.

```text
PUT /api/recipient-lists/{list_key}
GET /api/recipient-lists/{list_key}
PUT /api/recipient-lists/{list_key}/members/{source_object_key}
POST /api/recipient-lists/{list_key}/members/bulk-upsert
POST /api/recipient-lists/{list_key}/members/bulk-remove
POST /api/recipient-lists/{list_key}/members/reconcile
POST /api/recipient-lists/{list_key}/transactional-send
```

Single member upsert creates the parent list when it does not exist, so CMP does not need a separate "does this batch exist?" call when the first learner submits:

```json
{
  "audience": "dtc-courses",
  "client": "dtc-courses",
  "list": {
    "type": "homework_submitters",
    "name": "ML Zoomcamp 2026 Homework 1 submitters",
    "metadata": {
      "course": "ml-zoomcamp-2026",
      "homework": "homework-1"
    }
  },
  "member": {
    "email": "learner@example.com",
    "status": "active",
    "metadata": {
      "submission_id": 42
    }
  }
}
```

Bulk upsert accepts the same scope and list metadata plus a `members` array. It is intended for retroactive creation from CMP:

```json
{
  "audience": "dtc-courses",
  "client": "dtc-courses",
  "list": {
    "type": "registrants",
    "name": "ML Zoomcamp 2026 registrants"
  },
  "members": [
    {
      "source_object_key": "registration:1",
      "email": "one@example.com",
      "metadata": {"user_id": 1}
    },
    {
      "source_object_key": "registration:2",
      "email": "two@example.com",
      "metadata": {"user_id": 2}
    }
  ]
}
```

Reconcile uses the provided member array as the current desired list. With `remove_absent=true`, existing members missing from the payload are marked removed instead of deleted. This gives CMP an idempotent backfill path for "everyone registered" and "everyone who submitted this homework/project" lists.

Bulk remove (`POST /api/recipient-lists/{list_key}/members/bulk-remove`) accepts `audience`, `client`, and a nonempty `source_object_keys` array (up to 100 keys per request). It removes only the explicitly named keys using single-member removal semantics—preserving inherited child cascade reasons, unrelated list members, and existing contact statuses/consent—and returns aggregated counts (`requested_count`, `unique_count`, `removed_count`, `already_removed_count`, `absent_count`, `retained_active_count`).

List transactional send creates one transactional message per active list member using a shared template and context. The caller must provide a base `idempotency_key`; Datamailer appends each member `source_object_key` so retrying the same list send does not duplicate per-member email.

The response reports `created_count`, `enqueued_count`, `skipped_count`, and
`idempotent_replay_count`, plus a `skipped` array with one item per member
that was not sent. Each item has `message_id`, `contact_id`, `email`,
`source_object_key`, and a machine-readable `reason`. The reason is the
stored message `last_error`, for example `category_unsubscribe`,
`global_unsubscribe`, `hard_bounce`, `complaint`, or `suppressed`. Members
skipped by an earlier send of the same `idempotency_key` are reported again
on replay. The transient list send
(`POST /api/transient-recipient-lists/transactional-send`) returns the same
array.

#### Transient batch controls

A transient list send is one batch, identified by its base `idempotency_key`.
For a one-off service batch the operator can:

- **Pin the template version.** Pass `template_version` (a positive integer)
  in the send request. Every message renders exactly that published version,
  even if a newer one is published meanwhile; an unknown version returns 404
  `{"template_version": "not_found"}` and creates nothing. Without it, the
  latest published version renders. The response reports `template_version`.
- **Read the batch back.** `GET /api/transient-recipient-lists/batches/<idempotency_key>`
  returns aggregate counts only, with no addresses: `message_count`,
  `status_counts`, `pending_count` (queued plus sending), `skip_reasons`,
  `template_keys`, `template_versions`, `first_created_at` and `last_updated_at`.
  It returns 404 when the calling client has no such batch.
- **Cancel before delivery.** `POST /api/transient-recipient-lists/batches/<idempotency_key>/cancel`
  withdraws every message that is still `queued`: under the sender's row lock,
  each becomes `skipped` with reason `batch_cancelled` and a `skipped` event,
  and the sender acknowledges it without sending. Messages already `sending`
  or finished are left alone and counted in `not_cancellable_count`. The
  response is the readback plus `cancelled_count`. Repeating the cancel is a
  no-op.

Replaying the same send with the same `idempotency_key` creates and enqueues
nothing new (`idempotent_replay_count`).

The request can include `list` and `members`. When `members` is present, Datamailer syncs the recipient list before sending. The default `member_sync` mode is `reconcile`, which marks existing active members absent from the request as removed. Use `member_sync=upsert` to only add or update the provided members. Each member's metadata is merged into that recipient's template context and is also available under `member`.

```json
{
  "audience": "dtc-courses",
  "client": "dtc-courses",
  "template_key": "homework-score-notification",
  "idempotency_key": "homework-score:ml-zoomcamp-2026:homework-1",
  "context": {
    "course_title": "ML Zoomcamp 2026",
    "homework_title": "Homework 1",
    "scores_url": "https://courses.example.com/courses/ml-zoomcamp-2026/"
  },
  "list": {
    "type": "homework_submitters",
    "name": "ML Zoomcamp 2026 Homework 1 submitters"
  },
  "members": [
    {
      "source_object_key": "homework-submission:123",
      "email": "learner@example.com",
      "status": "active",
      "metadata": {
        "submission_id": 123,
        "questions_score": 6,
        "learning_in_public_score": 2,
        "faq_score": 1,
        "total_score": 9
      }
    }
  ],
  "metadata": {
    "source": "course-management-platform",
    "event": "homework_score_publication"
  }
}
```

## Transactional Email API

### Transactional Template Upsert

```text
PUT /api/transactional/templates/{template_key}
GET /api/transactional/templates/{template_key}
```

Templates are scoped to the authenticated client. Use `PUT` to create or update a transactional template, and `GET` to verify the current configuration. `PUT` replaces the whole editable draft: a field omitted from the payload is cleared.

```json
{
  "name": "Homework Submission Confirmation",
  "description": "Confirm that the course platform saved a homework submission.",
  "subject": "Homework submission received: {{ homework_title }}",
  "html_body": "<p>Your homework submission for <strong>{{ homework_title }}</strong> in {{ course_title }} was saved.</p>",
  "text_body": "Your homework submission for {{ homework_title }} in {{ course_title }} was saved.",
  "markdown_body": "",
  "markdown_layout_context": false,
  "category": "homework",
  "required_context": [
    {"name": "course_title", "description": "Course title."},
    {"name": "homework_title", "description": "Homework title."}
  ],
  "example_context": {
    "course_title": "ML Zoomcamp",
    "homework_title": "Homework 1"
  },
  "is_active": true
}
```

Set `markdown_body` to store a markdown draft instead of raw `html_body`/`text_body`. Markdown drafts are rendered at send and preview time with the shared email shell (header, footer, and external links opened in a new tab); the `text` part carries the substituted markdown source. Set `markdown_layout_context` to `true` only when the template should expose the allowlisted `footer_note`, `verify_email_url`, and `unsubscribe_url` values from its normal render context to the client-owned layout and matching text part. Relay never passes other context values to the layout. This opt-in is valid only for Markdown drafts and is snapshotted into every published version. `category` is a free-form label (for example `events` or `onboarding`). The `GET` response also reports `latest_version`, the newest published version number, or `null` when the template was never published.

CMP transactional templates can be provisioned through the API with:

```bash
DATAMAILER_URL="https://datamailer.example.com" \
DATAMAILER_API_KEY="<client-api-key>" \
python scripts/upsert_cmp_templates.py
```

The script provisions these template keys:

```text
homework-submission-confirmation
project-submission-confirmation
homework-score-notification
project-score-notification
certificate-availability-notification
deadline-reminder
```

### Markdown Template Format

Markdown templates are markdown bodies with a YAML frontmatter block. The frontmatter keys map to template fields:

| Frontmatter key | Template field | Required |
|---|---|---|
| `subject` | `subject` | yes |
| `required_context` | `required_context` | no |
| `category` | `category` | no |
| `name` | `name` | no, defaults to the file stem |
| `example_context` | `example_context` | no |
| body | `markdown_body` | yes |

```markdown
---
subject: "You're registered: {{ event_title }}"
category: events
required_context:
  - name: user_name
    description: "Recipient name."
  - join_url
---

Hi {{ user_name }},

You're registered for **{{ event_title }}**.

Join link: {{ join_url }}
```

`required_context` entries are either names or `name`/`description` mappings. Sends validate that every required key is present and non-empty in the context; missing keys fail the send with one `context.<name>: required` error per key before any contact, message, or queue work happens.

Import a directory of these files as drafts with:

```bash
uv run python manage.py import_templates --dir <templates-directory> --client <client-slug>
```

The command creates one draft per `*.md` file, keyed by file stem. Re-running it updates the existing drafts. Files without a frontmatter `subject` are reported as errors and the command exits non-zero.

### Publish a Template Version

```text
POST /api/transactional/templates/{template_key}/publish
```

Publishing snapshots the current draft into a new immutable version numbered `1`, `2`, ... Response `201`:

```json
{
  "template_key": "event-registration",
  "latest_version": 2,
  "version": {
    "version": 2,
    "subject": "You're registered: {{ event_title }}",
    "html_body": "",
    "text_body": "",
    "markdown_body": "Hi {{ user_name }} ...",
    "markdown_layout_context": true,
    "required_context": [
      {"name": "user_name", "description": "Recipient name."},
      {"name": "join_url", "description": "Join link."}
    ],
    "category": "events",
    "created_at": "2026-09-08T12:00:00Z"
  }
}
```

Published versions never change: editing the draft does not touch existing versions, and version rows cannot be updated or deleted.

### List Template Versions

```text
GET /api/transactional/templates/{template_key}/versions
```

```json
{
  "template_key": "event-registration",
  "latest_version": 2,
  "versions": [
    {"version": 2, "subject": "...", "...": "..."},
    {"version": 1, "subject": "...", "...": "..."}
  ]
}
```

Versions are listed newest first. A template that was never published returns `"latest_version": null` and an empty list.

### Preview a Template

```text
POST /api/transactional/templates/{template_key}/preview
```

```json
{
  "context": {"user_name": "Ada", "event_title": "Community Lunch", "join_url": "https://example.com/join"},
  "draft": true
}
```

Set `draft` to `true` to preview the current saved draft, or omit it and name an explicit `template_version` to preview an immutable version. The two selectors are mutually exclusive. With neither selector, Relay keeps send-like resolution (latest published version, or the draft if the template has never been published). The preview writes nothing and returns the rendered message plus which required context keys would have produced values:

```json
{
  "template_key": "event-registration",
  "template_version": 1,
  "published": true,
  "subject": "You're registered: Community Lunch",
  "html_body": "<!DOCTYPE html> ... </html>",
  "text_body": "Hi Ada, ...",
  "missing_context": []
}
```

Preview rendering matches sends exactly: for the same published version and context, `subject`, `html_body`, and `text_body` equal what a send stores. When the selected Markdown draft or version has `markdown_layout_context=true`, preview and send both validate and render the allowlisted `footer_note`, `verify_email_url`, and `unsubscribe_url` values already present in `context`; the request has no second layout-context field. `published` is `false` for an explicit draft preview. Missing required context keys do not fail a preview; they are listed in `missing_context` (the affected placeholders render empty).

### Test Send a Template

```text
POST /api/transactional/templates/{template_key}/test-send
```

```json
{
  "email": "staff@example.com",
  "template_version": 1,
  "context": {"user_name": "Ada", "event_title": "Community Lunch", "join_url": "https://example.com/join"}
}
```

Sends one message through the normal transactional pipeline to the given address, with `"test_send": true` in the message metadata. Relay checks the recipient against the `TRANSACTIONAL_TEST_SEND_ALLOWLIST` deployment setting. The authenticated operator route at `POST /api/admin/clients/{client_id}/transactional/templates/{template_key}/test-send` can also use a scoped grant configured in `TRANSACTIONAL_TEST_SEND_SCOPED_ALLOWLIST`. Each grant names a client, one mailbox, a template key, an explicit published version, and a UUID. Repeating a send through the grant returns the original message ID without enqueuing a second message.

A missing applicable allowlist returns `403 test_send: allowlist_not_configured`. An unlisted mailbox returns `403 email: not_in_test_send_allowlist`, and a scoped grant used with the wrong template or version returns `403 test_send: template_version_not_allowlisted`. Required context is validated like a normal send. To check a grant without writing a message, send the specified mailbox and version with `"context": []`. A response of `400 context: must_be_object` shows the grant accepted the tuple and validation stopped before the send.

### Send Transactional Email

```text
POST /api/transactional/send
```

```json
{
  "email": "learner@example.com",
  "template_key": "registration-welcome",
  "template_version": 2,
  "idempotency_key": "registration-user-123",
  "context": {
    "name": "Learner",
    "course_name": "ML Zoomcamp"
  },
  "metadata": {
    "source": "registration"
  }
}
```

`template_version` is optional. With it, the send renders exactly that published version; without it, the send renders the latest published version, or the draft for templates that were never published. An unknown version fails with `404 template_version: not_found`. The created message records the version it rendered, and the queue payload carries the same `template_version`.

Transactional sends validate required template context before Datamailer creates a contact, message, event, or queue payload. An opted-in Markdown version additionally requires each non-empty layout value to be a string, limits `footer_note` to 500 characters, and accepts only absolute HTTP(S) verify/unsubscribe URLs up to 2048 characters. These values are rendered into both HTML and text, are never logged by validation, and remain part of the ordinary stored message context. Reusing an idempotency key returns the existing message.

Local transactional send examples require the Datamailer server to be started with `SQS_TRANSACTIONAL_EMAIL_QUEUE_URL` configured, for example through LocalStack. With the default empty queue URL, the endpoint is documented but is not runnable because queueing provider work will fail.

Transactional sends do not require marketing subscription, but they are blocked for hard bounces and complaints.

A send with a `category_tag` is also suppressed when the contact opted out of
that category (the canonical categories from the Subscription APIs section use
the same tag path). The send is rejected with `409`, the message is stored as
`skipped`, and the error payload names the reason and confirms the
suppression:

```json
{
  "error": {
    "code": "transactional_suppressed",
    "message": "Contact is hard-suppressed for transactional email.",
    "reason": "category_unsubscribe",
    "suppressed": true
  }
}
```

A send with `category_tag: "transactional"` is never suppressed by the
category check.

### Transactional Message Status

```text
GET /api/transactional/messages/{message_id}
```

Returns the current status for a transactional message created by the authenticated client, plus its event timeline. Use the `message.id` returned by `POST /api/transactional/send`.

## Task API

Relay runs background work on behalf of clients. A client submits a task, gets a
task id, and reads status from the same service. See the README for a
copy-pasteable `system.echo` example.

```text
POST /api/tasks
GET  /api/tasks
GET  /api/tasks/{task_id}
POST /api/tasks/{task_id}/complete
POST /api/tasks/{task_id}/fail
```

Every submission needs an `idempotency_key`. Repeating the same request returns
the original task; reusing the key for different work returns `409 Conflict`.

### Listing tasks

```text
GET /api/tasks
GET /api/tasks?status=failed
GET /api/tasks?task_type=webhook
GET /api/tasks?limit=25&cursor=<next_cursor>
```

Newest first, and always scoped to the authenticated client — a filter narrows
within a client's own work and never widens past it.

| Parameter | Meaning |
|---|---|
| `status` | One of `queued`, `running`, `retrying`, `succeeded`, `failed`, `cancelled` |
| `task_type` | One of `system.echo`, `email.send`, `webhook` |
| `limit` | Page size, 1-100. Defaults to 100, which is the cap the list always had |
| `cursor` | The `next_cursor` from the previous page |

The response is `{"tasks": [...], "next_cursor": ...}`. `next_cursor` is null on
the last page. A call with no query returns the same capped list of recent
tasks it always did; the cursor is what makes the older ones reachable.

Pagination is a cursor rather than an offset because the list is ordered by
creation time and a busy client submits while it is being read — an offset
silently skips or repeats a row when that happens.

Anything unparseable is a `400` in the usual envelope:

```json
{
  "error": {
    "code": "validation_error",
    "fields": {
      "limit": "must_be_between_1_and_100"
    }
  }
}
```

### Schedules

```text
POST /api/schedules
GET  /api/schedules
GET  /api/schedules/{schedule_id}
DELETE /api/schedules/{schedule_id}
```

`POST` creates or updates one schedule by `name`, and takes `cron`, `type`,
`params`, `max_attempts`, `enabled`, and `timezone`. It returns the stored
schedule with its resolved `next_run_at`, `201` when it created one and `200`
when it updated one.

Every schedule carries a `timezone`, defaulting to `UTC`. It is an IANA zone
name — `Europe/Berlin`, `America/New_York` — not a numeric offset. A cron
expression is wall-clock arithmetic in a place: `0 9 * * *` in
`Europe/Berlin` is 08:00 UTC in winter and 07:00 UTC in summer, and a named
zone is the only representation that keeps it that way. Anything that is not a
real IANA name, including `+02:00` and `UTC+2`, is rejected with
`timezone: unknown`.

`DELETE` pauses a schedule: it stops future submissions but does not cancel
queued or running work, and the record and its history stay readable.

### Webhook tasks

`type: "webhook"` sends a signed HTTPS request to a registered client origin.
The origin must be registered on the client (with the webhook signing secret)
before submission; every other origin is rejected.

Relay adds these headers to each request:

| Header | Meaning |
|---|---|
| `X-Relay-Task-Id` | task id, so the receiver can deduplicate retries |
| `X-Relay-Correlation-Id` | stable id shared by all attempts of one logical task |
| `X-Relay-Timestamp` | unix timestamp of the attempt, used in the signature |
| `X-Relay-Attempt` | 1-based attempt counter (1 on the first delivery) |
| `X-Relay-Signature` | `sha256=` + HMAC-SHA256 over `<timestamp>.<raw-json-body>` with the client's webhook secret |

The signature scheme and body layout are identical on every attempt; only the
timestamp, signature, and attempt header change.

### Timeout ceiling and the 202 lease protocol

A synchronous webhook may run for at most 60 seconds (`timeout_seconds`, default
30). This ceiling is decided: work that cannot finish in 60 seconds does not
belong in the synchronous path.

For longer work the receiver can acknowledge instead of finishing. When it
responds `202` with `{"lease_seconds": N}`, Relay marks the task `running` under
a lease that expires after `N` seconds (cap: 3600). The receiver then resolves
the task with a client-authenticated callback:

```text
POST /api/tasks/{task_id}/complete    {"result": {...}}   # optional body
POST /api/tasks/{task_id}/fail       {"error": "...", "retryable": false}
```

- `complete` marks the task `succeeded` and stores the optional `result`.
- `fail` marks the task `failed` with the optional `error`. By default it does
  not retry: the receiver reported on work it already owns. Passing
  `"retryable": true` asks Relay to redeliver the task: while attempts remain
  it becomes `retrying` with the usual backoff, and once attempts are
  exhausted it fails.
- Repeating the same callback is a harmless idempotent `200`; the opposite
  resolution on a finished task is `409 task_already_finished`; a callback for
  a task with no lease in progress is `409 no_lease_in_progress`.
- If the lease expires without a callback, Relay fails the task with
  `lease expired without a completion callback`. An expired lease never
  re-executes the request: the receiver already took the work, and re-running
  it could repeat a side effect. Callbacks that arrive after expiry are
  rejected with `409 lease_expired`.

### Retry table

Retries use exponential backoff (base 5 seconds: 5s, 10s, 20s, ...) up to the
per-task `max_attempts` (default 5, range 1-10).

| Outcome | Class |
|---|---|
| Connection error or response timeout | retry with backoff |
| HTTP `429` | retry with backoff |
| HTTP `5xx` | retry with backoff |
| `fail` callback with `"retryable": true`, attempts left | retry with backoff |
| Any other `4xx` (including `408`, `425`) | fail immediately |
| `202` without a valid `lease_seconds` | fail immediately |
| Lease expiry without a callback | fail, no retry |

On every failure Relay stores the HTTP response status and the response body,
truncated to 2 KB, on the task. A webhook task that fails with no detail is
undebuggable.

### Per-client limits on webhook tasks

| Limit | Default | Effect |
|---|---|---|
| Concurrent in-flight tasks | 4 | a submission that would exceed it is rejected with `429 concurrency_limit_exceeded` |
| Task creation rate | 60 per rolling minute | a submission beyond it is rejected with `429 rate_limit_exceeded` |

Tasks created by Relay schedules do not consume these limits; schedules are
operator-configured and bounded by their cron expression. Replays of an
existing idempotency key do not consume them either — they return the original
task instead of creating a new one.

Tasks that end in the `failed` state after their attempts (or a client `fail`
callback, or lease expiry) appear in the staff dead-letter list at
`/jobs/dead-letters/` with a retry button.

### Reference receiver

A receiver verifies origin and freshness with the shared webhook secret. The
window is part of the receiver's contract, not Relay's; 5 minutes is a
workable default. A captured request replayed later fails the timestamp check.

```python
import hashlib
import hmac
import time

REPLAY_WINDOW_SECONDS = 300


class Reject(Exception):
    pass


def verify_relay_webhook(body: bytes, headers: dict, secret: str, *, now=None) -> None:
    """Verify X-Relay-* headers on a webhook task delivery. Raises Reject."""
    now = now or time.time()
    timestamp = headers.get("X-Relay-Timestamp", "")
    signature = headers.get("X-Relay-Signature", "")
    try:
        stamp = int(timestamp)
    except ValueError:
        raise Reject("missing or malformed timestamp") from None
    if abs(now - stamp) > REPLAY_WINDOW_SECONDS:
        raise Reject("timestamp outside replay window")
    expected = hmac.new(
        secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest("sha256=" + expected, signature):
        raise Reject("bad signature")
```

Relay's own test suite replays a correctly signed request with an old timestamp
against this exact function and asserts the rejection.

## Contact History

```text
GET /api/contacts/{contact_id}/history?audience=dtc-courses&client=dtc-courses&limit=25
```

Returns safe scoped campaign recipient, transactional message, and event history. Secret hashes and delivery link tokens are never returned.

## Transactional Dry-Run (test-only)

```text
POST /api/transactional/send      { ..., "dry_run": true }
```

For end-to-end tests, the real send endpoint accepts a `"dry_run": true` flag.
It is **the same endpoint, path, auth, request body, and validation** as a normal
send -- a test hits `/api/transactional/send` exactly as production does, adding
only this one flag -- so the whole production send path is exercised. With
`dry_run` set, Datamailer runs the identical validate/render pipeline but stops
before delivery: it **sends nothing, queues nothing, and persists nothing**, so
there are no message rows to poll and no teardown to run.

The response is a superset of the real send response. Alongside the usual
`message`, `idempotent_replay`, and `enqueued` fields it adds the rendered
`subject`/`html_body`/`text_body` plus a `would_deliver` flag and a
`delivery_decision` explaining whether the real send would have been allowed. The
returned `message.id` and `message.created_at` are always `null` because nothing
is stored, and `enqueued` is always `false`.

```json
{
  "message": {
    "id": null,
    "email": "learner@example.com",
    "from_email": "courses",
    "from_email_address": "DataTalks.Club Courses <courses@dtcdev.click>",
    "reply_to": "",
    "cc": [],
    "bcc": [],
    "status": "queued",
    "template_key": "registration-welcome",
    "idempotency_key": "registration-user-123",
    "created_at": null
  },
  "idempotent_replay": false,
  "enqueued": false,
  "rendered": {
    "subject": "Welcome to ML Zoomcamp",
    "html_body": "<p>Thanks ...</p>",
    "text_body": "Thanks ..."
  },
  "would_deliver": true,
  "delivery_decision": {"allowed": true, "reason": ""}
}
```

`status` is `queued` when the real send would deliver and `skipped` when it would
be suppressed; in the suppressed case `would_deliver` is `false` and
`delivery_decision.reason` names the reason.

## Public and Provider Routes

Public tracking, unsubscribe, and provider webhook routes are documented in OpenAPI and the in-app endpoint reference for integration context:

```text
GET /t/o/{tracking_token}.gif
GET /t/c/{tracking_token}
GET /unsubscribe/{unsubscribe_token}
POST /unsubscribe/{unsubscribe_token}
POST /webhooks/ses
```

These are not client Bearer API routes.

## CMP Contact Event Callbacks

When configured, Datamailer queues hard-bounce, complaint, public unsubscribe,
resubscribe, and transactional skipped/failed events for CMP after the local
Datamailer transaction commits. A background dispatcher posts queued callbacks
and retries failures with backoff.

```text
CMP_WEBHOOK_URL=https://courses.example.com/api/datamailer/events
CMP_WEBHOOK_TOKEN=shared-secret
```

These global settings are the fallback. A Datamailer client can also configure
its own CMP webhook URL and token from the operator client form.

Datamailer sends:

```text
Authorization: Bearer <CMP_WEBHOOK_TOKEN>
```

Implemented callback event types:

```text
contact.hard_bounced
contact.complained
subscription.unsubscribed
subscription.resubscribed
transactional.skipped
transactional.failed
```

Callbacks are stored in the `cmp_callbacks` outbox. Run the dispatcher with:

```bash
python manage.py process_cmp_callbacks --batch-size 25
```

Sandbox deploys install this dispatcher as `datamailer-cmp-callbacks-worker`.
Operators can inspect recent callback status, attempt counts, next retry time,
delivery time, and the last error from the client detail page and Django admin.

## Client Callbacks

When a callback endpoint is configured for a client, Relay announces delivery
and engagement transitions for that client with signed, versioned, redacted
JSON events. This channel is additive to the CMP callback contract above. It
carries transactional deliveries and client-level subscription changes for
unification-plan clients; campaign-recipient transitions stay on the CMP
channel. Payloads carry identifiers and safe reason codes only, so a consumer
can log and store them as-is.

### Configuration

One endpoint per client, managed by operators on the client record:

| Field | Meaning |
|---|---|
| URL | The one HTTPS endpoint Relay posts to. Per-message URLs and redirects to other origins are not permitted. |
| Signing secret | Dedicated HMAC signing secret, separate from every client API key. Write-only: it is shown once at provisioning and never returned afterwards. |
| Previous signing secret | Retained during a rotation for a bounded verification overlap; the receiver accepts either secret until the overlap ends. |
| Contract version | Integer version of the event payload, currently `1`. |
| Enabled | Disablement stops all deliveries immediately; in-flight pending callbacks fail terminally with `endpoint_disabled`. |

Real secret provisioning is infrastructure work and uses approved
server-side secret handling; secrets never appear in URLs, logs, errors, or
docs examples.

### Event types and reason codes

Relay posts these event types after the corresponding transport state commits:

| Event type | Fired on | Reason codes |
|---|---|---|
| `delivery.accepted` | message queued, then handed to the provider | none |
| `delivery.delivered` | provider confirmed delivery | none |
| `delivery.bounced` | provider reported a bounce | `hard_bounce`, `soft_bounce` |
| `delivery.complained` | recipient filed a complaint | `complaint` |
| `delivery.suppressed` | send was suppressed before delivery | `unverified`, `invalid_email`, `global_unsubscribe`, `client_unsubscribe`, `audience_unsubscribe`, `hard_bounce`, `complaint`, `duplicate`, `category_unsubscribe`, `missing_category_scope`, `suppressed` |
| `engagement.opened` | tracked open | none |
| `engagement.clicked` | tracked click | none |
| `subscription.changed` | subscribe or unsubscribe state changed | `subscribed`, `unsubscribed` |

`reason_code` is omitted when the table shows "none". A permanently failed
send is not announced on this channel; the synchronous send response and the
reconciliation endpoint below carry that outcome.

### Payload

The body is the canonical JSON serialization of the event (sorted keys, no
whitespace), signed exactly as sent on every attempt:

```json
{
  "bounce_type": "hard",
  "client_reference": "registration-user-123",
  "contract_version": 1,
  "event_id": "dd8b8f17-6d55-5094-ae45-83cd8ac37b96",
  "event_type": "delivery.bounced",
  "message_id": "1042",
  "reason_code": "hard_bounce",
  "sequence": 3,
  "template_key": "registration-welcome",
  "timestamp": "2026-09-08T12:00:00+00:00"
}
```

| Field | Meaning |
|---|---|
| `contract_version` | Payload contract version. Additive changes do not bump it; removing or repurposing a field does. |
| `event_id` | Stable UUID for one transition. Duplicate deliveries of the same event reuse the id, so receivers can deduplicate on it. |
| `event_type` | One of the types above. |
| `timestamp` | When the transition committed (ISO 8601). |
| `sequence` | 1-based counter per message. Ordering of deliveries is best-effort (retries reorder); use `sequence` to reorder if you need strict ordering. |
| `message_id` | Relay transactional message id as a string; `null` for contact-level transitions such as subscription changes. |
| `client_reference` | Your idempotency key from the original send; `null` when the transition has no transactional message. |
| `template_key` | Template key for transactional messages, empty otherwise. |
| `bounce_type` | `hard` or `soft`; present only on `delivery.bounced`. |
| `reason_code` | Safe reason code from the table above, when applicable. |

The payload contains nothing else. No recipient address, subject, body,
template context, custom headers, credentials, raw provider payload, or
arbitrary metadata is ever included.

### Signature headers

Every request carries:

| Header | Meaning |
|---|---|
| `X-Relay-Timestamp` | Unix timestamp of the attempt |
| `X-Relay-Signature` | `sha256=` + HMAC-SHA256 over `<timestamp>.<raw-json-body>` with the callback signing secret |
| `X-Relay-Event-Id` | the `event_id`, for quick routing and dedup |
| `X-Relay-Event-Type` | the `event_type` |
| `X-Relay-Contract-Version` | the `contract_version` |
| `X-Relay-Attempt` | 1-based attempt counter |

There is no `Authorization` header and no Bearer credential. The signature
scheme is identical to webhook task deliveries.

A deterministic verification fixture lives at
`tests/fixtures/client_callback_contract_v1.json`: it contains a canonical
body, a signing secret, a timestamp, and the expected signature, plus a
rotated-secret signature. Consumer contract tests should verify the fixture
instead of inventing their own vectors.

### Reference receiver

The receiver verifies origin and freshness with the callback signing secret.
The replay window is part of the receiver's contract; 5 minutes is a workable
default. During a rotation, verify against the current secret and then the
previous one.

```python
import hashlib
import hmac
import time

REPLAY_WINDOW_SECONDS = 300


class Reject(Exception):
    pass


def verify_relay_callback(body: bytes, headers: dict, secrets: list[str], *, now=None) -> None:
    """Verify X-Relay-* headers on a client callback delivery. Raises Reject."""
    now = now or time.time()
    timestamp = headers.get("X-Relay-Timestamp", "")
    signature = headers.get("X-Relay-Signature", "")
    try:
        stamp = int(timestamp)
    except ValueError:
        raise Reject("missing or malformed timestamp") from None
    if abs(now - stamp) > REPLAY_WINDOW_SECONDS:
        raise Reject("timestamp outside replay window")
    expected = [
        "sha256="
        + hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()
        for secret in secrets
    ]
    if not any(hmac.compare_digest(candidate, signature) for candidate in expected):
        raise Reject("bad signature")
```

### Delivery, retries, and deduplication

Callback rows are created in the same transaction as the transport state they
announce and dispatched only after that transaction commits, so a committed
transition is never silently missing its callback. A duplicate transition
never creates a second row: work is deduplicated on client plus `event_id`.

Delivery responds to a receiver that answers `2xx`. Duplicate successful
acknowledgements are treated as success. Relay retries:

| Outcome | Class |
|---|---|
| Connection error or timeout | retry with bounded exponential backoff |
| HTTP `429` | retry with bounded exponential backoff |
| HTTP `5xx` | retry with bounded exponential backoff |
| Any other `4xx` | fail terminally |
| Redirect (`3xx`) | fail terminally; redirects are never followed |
| Endpoint disabled | fail terminally as `endpoint_disabled` |
| Retry exhaustion | fail terminally |

Backoff starts at 60 seconds and doubles per attempt, capped at 6 hours, with
a small deterministic jitter. Relay records the attempt count, the response
status class (`2xx`/`3xx`/`4xx`/`5xx`), a safe error code, and the next
attempt time. Response bodies and headers are never stored.

Callback failure never regresses Relay transport state: a delivered message
stays delivered whether or not the callback succeeded. If callbacks are
delayed or lost, reconcile against `GET /api/transactional/messages?since=`
(described next).

Run the dispatcher with:

```bash
python manage.py process_client_callbacks --batch-size 25
```

Sandbox deploys install this dispatcher as
`datamailer-client-callbacks-worker`. Operators can inspect recent callback
status, attempt counts, next retry time, delivery time, and the last safe
error from the client detail page and Django admin.

## Transactional Message Reconciliation

`GET /api/transactional/messages?since=<iso8601>` returns every transactional
message of the authenticated client whose `updated_at` is at or after
`since`, oldest first, capped at 1000 rows. It is the pull-based complement
to client callbacks and the authoritative view for recovery after missed or
failed callback deliveries.

Authentication and errors are the same as the rest of the client API: Bearer
client API key; a missing or unparseable `since` returns `validation_error`.

```text
GET /api/transactional/messages?since=2026-09-08T00:00:00%2B00:00
```

Response:

```json
{
  "messages": [
    {
      "id": "1042",
      "client_reference": "registration-user-123",
      "status": "bounced",
      "template_key": "registration-welcome",
      "template_version": 1,
      "reason_code": "hard_bounce",
      "updated_at": "2026-09-08T12:00:00+00:00"
    }
  ]
}
```

| Field | Meaning |
|---|---|
| `id` | Transactional message id as a string. |
| `client_reference` | The idempotency key from the original send. |
| `status` | `queued`, `retrying` (in flight to the provider), `sent` (accepted by the provider), `delivered`, `suppressed`, `failed`, `bounced` (hard bounce), or `complained`. |
| `template_key` | Template key the message was sent with. |
| `template_version` | Published template version the message was sent with; `1` for messages sent before versions were recorded. |
| `reason_code` | Safe reason code, empty when there is nothing to report; provider diagnostics are never included. |
| `updated_at` | ISO 8601; use it as the next poll's `since`. |

Messages without an idempotency key are never reported.

## Mailchimp Sync

Relay can tag existing Mailchimp members when they join a recipient-list tree node.
Sync never creates or subscribes a Mailchimp member. This is a one-way sync (Datamailer →
Mailchimp); Datamailer never reads Mailchimp state back.

Each client configures its own Mailchimp credentials, so different clients sync
into different Mailchimp accounts. Configuration is **write-only**: the key can
be set but is never returned.

### Configure credentials (set-only)

```text
PUT /api/client/mailchimp
```

```json
{
  "api_key": "abc123def456xxxxxxxxxxxxxxxxxxxx-us21",
  "list_id": "1a2b3c4d5e",
  "enabled": true
}
```

- `api_key` — Mailchimp API key **including** the `-<datacenter>` suffix (e.g.
  `-us21`). The datacenter is derived from the key; there is no separate field.
- `list_id` — the Mailchimp audience (list) ID to sync tagged contacts into.
- `enabled` — turn sync on/off without resending the key.

Only the fields present in the body are updated. The response is a non-secret
status; the stored key is never echoed back:

```json
{
  "client": "dtc-courses",
  "enabled": true,
  "configured": true,
  "list_id": "1a2b3c4d5e",
  "datacenter": "us21",
  "api_key_set": true
}
```

There is no `GET` for this endpoint. Operators can also set the key, audience ID,
and enabled flag on the client edit form in the product UI.

### Map audience subtrees to tags (set-only)

Each recipient-list tree node can carry a Mailchimp tag. When a contact becomes
an active member of that node — including every ancestor node the cascade
creates, up to the audience root `<all>` — the mapped tag is applied in
Mailchimp. So registering for `ai-dev-tools-zoomcamp-2026:@registered` applies
that node's tag, and a mapping on `<all>` applies an audience-wide tag to anyone
added to any list.

```text
PUT /api/client/mailchimp/tag-mappings
```

```json
{
  "audience": "dtc-courses",
  "mappings": [
    {"list_key": "ai-dev-tools-zoomcamp-2026:@registered", "tag": "ai-dev-tools-zoomcamp-2026"},
    {"list_key": "<all>", "tag": "dtc-courses-audience", "enabled": true}
  ]
}
```

The request is a full reconcile for that audience: mappings not present in the
payload are removed. The response returns the resulting mapping set. The same
mappings can be edited per audience from the client detail page.

### Delivery

Syncs are queued in the `mailchimp_syncs` outbox after the triggering
transaction commits, then dispatched with exponential backoff using only
`POST /lists/{id}/members/{hash}/tags`. `4xx` responses other than `429` are treated as
permanent failures; `429`, `5xx`, and transport errors retry.

```bash
python manage.py process_mailchimp_syncs --batch-size 25
```

Operators can inspect recent sync status, attempt counts, next retry time, and
the last error from the client detail page and Django admin.

## Newsletter blocks

Newsletter issues are built from typed blocks. Staff operators (web UI at
`/newsletters/`) and client API keys have the same abilities on the issues of
their client. Nothing here sends to an audience: the only delivery is a test
copy to explicit addresses.

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/newsletter-block-types` | Block types, their fields (`text`, `url`, `markdown`, `lines`, `html`), required flags and defaults |
| GET | `/api/newsletter-templates` | Starter structures for new issues: `{"templates": [{"key", "label", "description"}]}` (`dtc-weekly`, `blank`) |
| GET | `/api/newsletter-issues` | Latest 100 issues of the key's client |
| GET, PUT | `/api/newsletter-issues/<key>` | Read or create/update an issue: `subject` (required on create), `preview_text`, `issue_number`, `publication_date` (`YYYY-MM-DD`), and on create optionally `template`. PUT returns 201 on create |
| POST | `/api/newsletter-issues/<key>/blocks` | Add a block: `{"type": "sponsor", "data": {...}, "position": 0, "needs_review": true}`; `position` is optional (default: append); `needs_review` (default `false`) stores an unfinished draft whose required fields may still be empty |
| GET, PUT, DELETE | `/api/newsletter-issues/<key>/blocks/<id>` | Read, replace `data` (and optionally `type`, `position`), or delete one block. A successful PUT is fully validated and clears `needs_review` |
| POST | `/api/newsletter-issues/<key>/blocks/<id>/refill` | Re-fetch an auto-filled block from its source (see below) and replace its data |
| POST | `/api/newsletter-issues/<key>/assemble` | `{"audience": "<audience slug>"}`: create or update the issue's **draft** campaign; returns `{"campaign": {...}, "created": true}` (201 on create, 200 on update). Never queues or sends |
| POST | `/api/newsletter-issues/<key>/preview` | Rendered `subject`, `html_body`, `text_body`; `{"block_id": 12}` previews one block |
| POST | `/api/newsletter-issues/<key>/test-send` | `{"emails": ["alexey@datatalks.club", "sponsor@example.com"], "block_id": 12}` (block optional, max 10 addresses) |

A card block's `kicker` is its section label (`SPONSORED`, `RECORDINGS`, ...). Set it to `-` for no label, so only the first block of a section shows it.

Block field values are strings. `lines` fields also accept a list of strings.
`events` lines are `when | title | https://link | with Speaker`; `links`
lines are `title | https://link | note`. Markdown fields escape raw HTML and
only keep `http(s)`/`mailto` links; the `html` block type inserts HTML as is.
Validation errors return 400 with field codes such as
`{"data.cta_url": "invalid_url"}`.

Issue payloads include `template` (the template key or `""`), `campaign`
(`{"id", "external_key", "status"}` of the assembled draft, or `null`) and
`problems` (the number of blocks that are not ready, plus one when the issue
has no blocks). Block payloads include `needs_review`, `source` (where the
content came from: `website:events`, `website:recordings`, `website:podcast`,
`website:books`, `substack:alexey`, `computed`, `placeholder`, or `""` for
manual), `source_note` (one sentence for the editor) and `problems` (short
human-readable reasons, e.g. `"Needs your review"`, `"Title is required"`).

### Templates and auto-fill

`PUT /api/newsletter-issues/weekly-303` with
`{"template": "dtc-weekly", "subject": "DataTalks.Club Weekly #303", "issue_number": 303, "publication_date": "2026-11-16"}`
creates the issue with the standard DataTalks.Club Weekly structure, in this
order: intro (issue label computed, summary to write), sponsor, course update,
upcoming events, one recording per workshop/webinar recorded in the 7 days
before the publication date, one podcast episode per podcast recorded in that
window, Alexey's latest Substack post (8 days), and the book of the week.
Events, recordings, podcasts and the book come from the public
DataTalks.Club website repository, the article from Alexey's Substack feed.
Blocks that need writing are created with `needs_review: true`; optional
blocks without data are not created. Without a `publication_date`, the next
Monday is used. The response adds `autofill`, one entry per planned block:
`{"block_id", "type", "label", "status", "note"}` where `status` is `auto`,
`placeholder` or `skipped` (`block_id` is `null`). An unknown template returns
400 `{"template": "unknown"}`. `template` is ignored when the issue exists.

Sources are fetched with a 6 s timeout and cached for 10 minutes. A failed
fetch never fails the request: the structure blocks are still created as
placeholders and the report says so. Deployment settings:
`RELAY_NEWSLETTER_AUTOFILL` (`0` turns all fetching off),
`RELAY_NEWSLETTER_WEBSITE_RAW`, `RELAY_NEWSLETTER_WEBSITE_API` and
`RELAY_NEWSLETTER_SUBSTACK_FEED`.

`POST .../blocks/<id>/refill` works for blocks whose `source` starts with
`website:` or `substack:`. It uses the issue's `publication_date` and keeps
fields the source does not provide (such as a recording summary). Errors:
`{"block": "no_source"}`, `{"block": "source_unavailable"}`,
`{"publication_date": "required"}`.

### Assembling the campaign

`POST .../assemble` renders the issue (without test markings) into a normal
draft campaign with `external_key` = the issue key, the issue's subject and
preview text, and `metadata.newsletter` (`issue_id`, `issue_key`,
`assembled_at`, `assembled_by`). Assembling again updates the same draft. The
campaign is then reviewed, scheduled and queued through the regular campaign
flow. Errors: 400 `{"issue": "has_problems"}` while any block needs review or
fails validation (merge tags such as `{{ name }}` are not allowed in blocks),
400 `{"audience": "invalid"}` for an audience outside the client's
organization, 409 `{"campaign": "not_draft"}` once the linked campaign has left
draft, and 409 `{"campaign": "key_in_use"}` when another campaign of the client
already uses the issue key.

Test sends are synchronous. The subject is prefixed with `[TEST]`, links are
not click-tracked, no open pixel is added and no unsubscribe token is minted.
Each address gets its own result: `sent` (provider accepted, with
`message_id`), `failed` (with the provider error), `timeout` (no answer within
15 s; the email may still arrive, and later addresses are `not_attempted`),
or `dry_run`. The response is 200 when every address was accepted and 502
otherwise. Every attempt is logged and kept in the issue's test history.

## Campaign API

Client campaign definitions use `GET /api/campaigns`,
`GET, PUT /api/campaigns/<external_key>`, and
`POST /api/campaigns/<external_key>/queue`. `GET /api/campaigns` lists
campaigns scoped to the authenticated client newest first (without HTML or
plain-text bodies) with optional `audience`, `client`, `status`, `query`,
`limit` (`1..200`, default `50`), and `offset` filters, plus aggregate
delivery, open, click, unsubscribe, bounce, and complaint counts. A campaign
can use static
`html_body`/`text_body`, or a published transactional template by setting
`template_key`, `template_version`, `context`, and `sender_id`. Template
campaigns use Relay's normal campaign worker, including its open pixel,
click tracking, unsubscribe URL, suppression checks, and aggregate event stats.

`recipient_list_key` scopes a campaign to a Relay recipient list. For an
upstream immutable recipient snapshot, reconcile the exact members into that
list before queueing. A member may carry private per-recipient render data in
`metadata.relay_campaign_context`; Relay snapshots that object into the
campaign recipient and merges it over the campaign `context` during rendering.
That private key is omitted from recipient-list member responses. Set
`allow_unverified: true` only for a campaign whose explicit recipient list was
selected upstream; it bypasses the verification check while Relay still
enforces unsubscribe, bounce, complaint, and invalid-address suppressions.
List membership never creates a subscription. Relay accepts the legacy boolean
`subscribe_if_missing` but ignores it, even on queued uploads. A campaign can
send only to existing subscribers who pass all suppression checks.
An upstream application may also put a non-secret opaque identifier in
`relay_campaign_context.client_recipient_key`; Relay returns that identifier
on campaign recipient records so the application can resolve Relay's
recipient-level retry route without exposing other render context.

Campaign GET responses include `sent_count`, `delivered_count`,
`unique_open_count`, `open_count`, `unique_click_count`, `click_count`,
`unsubscribe_count`, `bounce_count`, and `complaint_count` from Relay's
campaign recipient and event records.

## Scheduled campaigns

Campaign `scheduled_at` accepts a future timestamp with an explicit UTC offset.
Saving content remains a draft operation; queueing confirms the schedule and
returns `scheduled: true`. The campaign then remains `scheduled` until Relay's
existing scheduler dispatches it. Recipients are selected at dispatch time,
using the current membership and sending policy. Cancellation is available
before sending begins. See [campaign scheduling](campaign-scheduling.md) for
timezone, worker, recovery, and confirmation behavior.
