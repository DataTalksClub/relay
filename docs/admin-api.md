# Relay admin API

The management API lives under `/api/admin/`. It authenticates with dedicated
`relay_admin_...` Bearer keys. Client keys cannot authenticate here, and admin
keys cannot authenticate on the client API. Browser login cookies do not
authenticate the admin API.

Admin keys grant management access across organizations and clients. Each key
belongs to an active staff user; disabling that user or removing staff status
immediately disables their keys. Secrets are hashed in the database and displayed
only when created. Successful mutations record the staff user and admin key ID in
operator audits. List and detail responses omit credential hashes and secrets.

## Create the first key

Apply the migration and create a key for an existing staff account:

```bash
uv run python manage.py migrate
uv run python manage.py create_admin_api_key --user YOUR_USERNAME --name automation
```

The command prints the secret once. Store it securely. Staff can also create and
revoke keys at `/admin-api-keys/`, linked from the operator API docs page. The
management command can create a replacement if all existing keys are revoked.

```bash
export RELAY_ADMIN_API_KEY='<new-admin-key>'
export RELAY_URL='https://relay.datatalks.club'
curl "$RELAY_URL/api/admin/" \
  -H "Authorization: Bearer $RELAY_ADMIN_API_KEY"
```

The authenticated index lists all routes. Paths below are relative to
`/api/admin/`, without trailing slashes except for the index itself. JSON writes
require `Content-Type: application/json`. Responses use `Cache-Control: no-store`.

## Management resources

| Resource | Operations | Write contract |
| --- | --- | --- |
| `organizations` | GET list, POST create; GET/PATCH `/{id}` | `name`, `slug` |
| `audiences` | GET list, POST create; GET/PATCH `/{id}` | `name`, `slug`, `organization_id` |
| `clients` | GET list, POST create; GET/PATCH `/{id}` | `name`, `slug`, `organization_id`, `is_active` |
| `clients/{id}/settings` | GET, PATCH | Operator client form fields, including sender configuration and write-only integration secrets |
| `api-keys` | GET list, POST create | `name`; new key belongs to the calling staff user |
| `api-keys/{id}/revoke` | POST | Revokes an admin key; repeat calls are harmless |
| `clients/{id}/api-keys` | GET list, POST create | `name`, optional `notes` |
| `clients/{id}/api-keys/{key_id}/revoke` | POST | Revokes that client's key |
| `tags` | GET list, POST create; GET/PATCH `/{id}` | `name`, `slug`, `audience_id` |
| `inbound-addresses` | GET list, POST create; GET/PATCH `/{id}` | `local_part`, `domain`, `note`, `is_active` |
| `blocked-senders` | GET list; GET/DELETE `/{id}` | DELETE unblocks the sender |

Create responses return 201. Key creation returns `api_key` once; subsequent
reads return only ID, name, safe prefix, creation/usage/revocation timestamps,
and the admin key's owner ID. PATCH preserves omitted settings. Organization
ownership cannot be changed on existing clients or audiences. Tag audience
ownership is also immutable.

Client settings use the same field names and validation as the operator form:
`organization`, `name`, `slug`, `default_sender_id`, `sender_emails`,
`cmp_webhook_url`, `cmp_webhook_token`, `mailchimp_api_key`, `mailchimp_list_id`,
`mailchimp_enabled`, `is_active`. Here `sender_emails` is newline-separated
`sender-id=Display Name <email@example.com>` text. An omitted secret is preserved;
an empty Mailchimp key preserves the current key, matching the UI. For structured
sender mappings use `clients/{id}/client/senders`, with the client API contract.

List responses contain `items`, `total`, `limit`, and `offset`. `limit` defaults to
100 and must be 1–200. Operator read collections accept the foreign-key filters
present on their projection (`client_id`, `audience_id`, `contact_id`,
`campaign_id`, `tag_id`, `transactional_message_id`). Contact search accepts the operator explorer filters, including `q`,
`subscription_status`, `verified`, suppression, validation, engagement and tag
filters. Inbound messages accept `state`, `q` and `address`. Scoped client operations retain their
existing pagination and filtering contracts.

## Import/export and client workflows

Every existing mailing client API operation has an admin counterpart. Replace
`/api/` with `/api/admin/clients/{client_id}/` and use an admin key. The selected
client is explicit in the path; payload audience/client slugs still follow the
existing scope validation. These endpoints reuse the existing implementation,
including validation, dry runs, CSV handling and import result counts.

```bash
curl "$RELAY_URL/api/admin/clients/1/contacts/imports" \
  -H "Authorization: Bearer $RELAY_ADMIN_API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"audience":"dtc-courses","client":"dtc-courses","dry_run":true,"contacts":[{"email":"person@example.com","status":"subscribed"}]}'

curl "$RELAY_URL/api/admin/clients/1/contacts.csv?audience=dtc-courses&client=dtc-courses" \
  -H "Authorization: Bearer $RELAY_ADMIN_API_KEY" \
  -o contacts.csv
```

CSV imports use `clients/{id}/contacts/imports/csv`, with the same JSON `csv`
string or multipart `file` upload as the client endpoint. This namespace also
covers recipient lists, transactional sends/templates, campaign workflows,
contact history and Mailchimp settings. The tag-triggered welcome send
(`clients/{id}/contacts/tag-welcome-send`, CLI
`relay operator contacts tag-welcome --client-id {id} --confirm --data-file`)
is the Mailchimp cohort-journey replacement; see the
[tag-triggered welcome runbook](tag-triggered-welcome.md). See [client API contracts](api.md).

## Full-data transfer

The host-to-host transfer services are also available with admin authentication:
GET `transfer/export` returns the manifest; add `resource`, `offset`, and `limit`
to export a resource page. POST `transfer/load` accepts the existing
`version`/`resource`/`rows` document. Load resources in manifest order. These
endpoints do not require enabling the temporary `RELAY_TRANSFER_TOKEN`.

The transfer format intentionally includes client key hashes and integration
secrets so that a restored host can continue serving existing integrations.
Keep these archives private. Admin key records are not included in transfers.

## Operator interface parity

Operator reads and actions have JSON counterparts. The API uses explicit client
IDs rather than the browser's selected-client session. Presentation concerns
(forms, redirects, badges and HTML pages) are represented by data and actions.

| Operator capability | Admin API counterpart |
| --- | --- |
| Dashboard and worker health | GET `dashboard` (optional `client_id`), GET `workers` |
| Client, audience and tag management | Management resources above |
| Draft campaign creation/editing | POST `clients/{id}/campaign-drafts`; PATCH `clients/{id}/campaign-drafts/{campaign_id}` |
| Campaign queue estimate and queueing | GET `campaigns/{id}/queue`; POST with `{"confirm":true}` |
| Resolve failed recipient as sent | POST `campaigns/{id}/recipients/{recipient_id}/assume-sent` |
| Contact verification, validation and suppression | POST `contacts/{id}/state`, using `ContactStateForm` fields |
| Contact subscription updates | POST `clients/{id}/contacts/{contact_id}/subscriptions`, using operator form fields |
| Delete subscription rows by id (dry run by default) | POST `clients/{id}/subscriptions/delete`, with `ids` and `confirm` |
| Erase one suppression-only orphan contact (dry run by default) | POST `contacts/erase-suppression-orphan`, with `email`, `reason`, `contact_id` and `confirm` |
| Add contact tag, including creating a new tag | POST `clients/{id}/contacts/{contact_id}/tags/add`, using operator form fields |
| Remove contact tag | POST `clients/{id}/contacts/{contact_id}/tags/remove`, with `tag_id` |
| Mailchimp tag mappings | GET/PUT `clients/{id}/client/mailchimp/tag-mappings` |
| Retire/reactivate inbound address | PATCH `inbound-addresses/{id}`, with boolean `is_active` |
| Mark inbound message read | POST `inbound-messages/{id}/mark-read` |
| Block sender/domain | POST `inbound-messages/{id}/block`, with `scope` = `address` or `domain` |
| Unblock message sender | POST `inbound-messages/{id}/unblock` |
| Inspect/retry dead letters | GET `dead-letters`; POST `dead-letters/{uuid}/retry` |
| Manage admin credentials | `/admin-api-keys/` in UI; admin `api-keys` routes |

## Delete subscription rows by id

`update_subscription` can only create or change a Subscription (for example,
mark it unsubscribed). Rows that should never have existed, such as contacts
added to an audience without consent, are removed with this endpoint instead.
It never sends email and never creates subscriptions or contacts.

POST `clients/{client_id}/subscriptions/delete`

```json
{"ids": [101, 102], "confirm": true}
```

- `ids`: required, non-empty list of positive integer Subscription ids, no
  duplicates, at most 1000.
- Dry run is the default. Without `"confirm": true` nothing is deleted and the
  response lists the matched rows. `"dry_run": true` may be sent explicitly.
  `"dry_run": false` without `"confirm": true` is refused with
  `400 confirm_required`; `confirm` and `dry_run` both true is a `400
  validation_error`.
- Fail-closed scope: every id must exist and belong to `client_id`. If any id
  is missing or belongs to another client (or to no client), the whole request
  is refused with `409 ids_not_deletable` and `fields.missing` /
  `fields.out_of_scope` listing the offending ids. Nothing is deleted.
- Response: `dry_run`, `client_id`, `requested`, `matched`, `deleted`, and
  `subscriptions` with `id`, `audience_id`, `client_id`, `status`,
  `verified_at` for each row. Contact emails and names are never returned.
- Audit: every dry run and every confirmed delete writes an `OperatorAudit`
  row on the client (`subscription.delete.dry_run` or `subscription.delete`)
  with the actor, `admin_key_id`, `ids`, `dry_run`, `confirm`, `requested`,
  `matched` and `deleted`. Read it with GET `audits`. Refused requests write
  nothing and change nothing.
- Only the Subscription rows are deleted. Contacts, tags, events and other
  subscriptions are untouched.

CLI:

```bash
relay operator subscriptions delete --client-id 2 --ids 101,102            # dry run
relay operator subscriptions delete --client-id 2 --ids 101,102 --confirm  # delete
```

## Erase one suppression-only orphan contact

A global unsubscribe (`POST /api/subscriptions/unsubscribe` with
`"scope": "global"`) creates or updates a contact and sets
`global_unsubscribed_at` without linking it to any client. Scoped erasure
(`POST /api/contacts/erase` and `clients/{id}/contacts/erase`) returns
`erased: false` for that contact by design. The row is the suppression that
keeps Relay from mailing the address again, and ordinary erasure preserves it.

Use this endpoint only when the privacy owner has explicitly approved removing
that suppression for one address. Removing it lets a later signup or import
add the address again.

POST `contacts/erase-suppression-orphan`

```json
{"email": "person@example.com", "reason": "case 0efd037c owner approval", "dry_run": true}
{"email": "person@example.com", "reason": "case 0efd037c owner approval", "contact_id": 41, "confirm": true}
```

- Admin API keys only. Client keys get `401` and the route is not exposed
  under `/api/`.
- `email`: exactly one address, matched exactly against the stored
  normalized address (trimmed and case-folded). It must not contain wildcards,
  lists or brackets. `reason` is required, is at most 500 characters and must
  not contain the address.
- A dry run is the default. It returns `eligible`, `contact_id`, the
  `suppression` fields that are set, and non-zero `related` and `unlinked`
  counts. `confirm: true` also requires the `contact_id` from the dry run.
- The contact is eligible only if it carries a suppression mark
  (`global_unsubscribed_at`, `hard_bounced_at` or `complained_at`), no row in
  any table references it, and no campaign recipient, transactional message,
  list member, send fingerprint, dedupe override, newsletter test send or
  blocked-sender row holds the address. Contacts with relationships go
  through scoped erasure instead.
- Guards: the contact row is locked before it is assessed. The delete must
  remove exactly one row (`mailing.Contact`), and the address must be absent
  afterwards. Otherwise the delete is rolled back and the endpoint refuses
  with `delete_count_mismatch`. The endpoint never creates contacts or
  subscriptions, and `subscriptions_created` is always `0`.
- A refused confirm returns `409` with `refusal`. The possible values are
  `not_found`, `not_suppressed`, `has_related_rows`,
  `address_in_unlinked_rows`, `contact_mismatch` and `delete_count_mismatch`.
  A successful confirm returns `erased: true`, `rows_deleted: 1` and
  `verified_absent: true`.
- Audit: every dry run, refusal and erase writes an `OperatorAudit` row
  (`contact.erase_suppression_orphan.dry_run` or
  `contact.erase_suppression_orphan`) on `contact:{id}`, or on `contact:0`
  when nothing matched. The row records the actor, `admin_key_id`, `reason`
  and the outcome. Responses and audit rows never contain the address.
  Malformed requests (`400`) change nothing and write nothing.

CLI (`orphan.json` holds `email` and `reason` and stays out of logs):

```bash
relay operator contacts erase-suppression-orphan --data-file orphan.json                    # dry run
relay operator contacts erase-suppression-orphan --data-file orphan.json --id 41 --confirm  # erase
```

Read collections and `/{id}` detail endpoints are available for `contacts`,
`subscriptions`, `contact-tags`, `campaigns`, `campaign-recipients`, `templates`,
`transactional-messages`, `events`, `audits`, `client-callbacks`, `cmp-callbacks`,
`inbound-messages`, `inbound-addresses`, `blocked-senders` and `dead-letters`.
Inbound message detail includes the body; marking it read is an explicit POST.
`transactional-messages` list and detail include `bounce`: `null`, or the
latest SES bounce with `occurred_at`, `provider_event_id`, `bounce_type`,
`bounce_sub_type`, `bounce_status`, `bounce_action` and `diagnostic_code` (the
remote MTA's reason, addresses redacted; `null` for bounces recorded before
2026-11-23). The list accepts `status` (e.g. `bounced`, `skipped`) besides
`client_id`/`contact_id`, so suppression questions do not need a full crawl:
`relay operator messages list --status bounced`.

The `relay.datatalks.club` edge (CloudFront WAF) blocks any single IP above 300
requests per 5 minutes with a bare HTTP 403 that never reaches Relay, including
authenticated admin GETs. Page with filters and `limit=200`, and keep crawls
under 1 request/second; a blocked IP is released automatically within minutes.
Related histories and subscriptions can be fetched through the filtered read
collections. GET `contacts/{id}/overview`, `audiences/{id}/overview` and
`campaigns/{id}/overview` expose the UI metrics, eligibility, breakdowns and send
progress; pass optional `client_id` for a selected-client view. Template authoring/publishing and other client workflows use their
scoped counterparts above. Draft campaign fields match the UI, including
`audience`, `client`, `subject`, `preview_text`, `html_body`, `text_body`,
`scheduled_at`, and arrays of tag IDs for `include_tags`/`exclude_tags`.

Contact state accepts `verified_state` (`unchanged`, `verified`, `unverified`),
`email_validation_status`, optional `email_validation_reason`, and booleans
`global_unsubscribed`, `hard_bounced`, `complained`. Subscription updates accept
`audience`, `status`, optional `verified` and `unsubscribe_reason`; the path
selects the client. Tag addition accepts `audience`, optional existing `tag`, or
`new_tag_name`/`new_tag_slug` to create one.

`OPERATOR_API_PARITY` in `mailing/admin_urls.py` maps staff UI capabilities to API
routes. Tests fail when a staff UI view is added without a counterpart. A second
test ensures each mailing client API route has an admin route. These checks
protect route coverage; service integration tests check shared behavior.

## Errors

Errors are JSON objects with an `error.code` and, for validation failures,
`error.fields`. Invalid/revoked credentials return 401; invalid JSON, types or
field values return 400; missing resources return 404; unsupported methods return
405; non-JSON management writes return 415; database uniqueness races return
409. Existing scoped workflows preserve the client API's error contracts.

## Jobs and schedule operations

Management keys can inspect `GET jobs`, `GET jobs/{uuid}`, `GET schedules`, and
`GET schedules/{uuid}`. Lists accept `client_id`; responses omit task payloads.
These are shared-service resources, so their client is explicit on each record.

`POST jobs/{uuid}/retry` and `POST schedules/{uuid}/action` use the same locked,
confirmed operations as the staff interface. Supply `client_id`, the record's
exact `updated_at` string as `revision`, and JSON `confirmed: true`. Schedule
operations also require `action: "pause"` or `action: "resume"`. Incomplete,
stale, or ineligible operations return HTTP 409. Only failed jobs can be retried.
A retry may repeat a receiver side effect if a completion callback was lost.

Pausing stops future submissions; queued or running jobs continue. Resuming sets
the next future cron occurrence without submitting work immediately or replaying
missed occurrences. Automatic campaign scheduling remains unavailable; these
schedules describe Relay task submissions.

Campaign queue actions complete the audience snapshot synchronously and return the final queue result, unless the send-now audience has more than `RELAY_CAMPAIGN_SYNC_QUEUE_MAX_RECIPIENTS` candidate contacts (default 10000). Such a campaign is marked `scheduled` with `scheduled_at` = now and the response has `queued: true, snapshotting: true`; the scheduler queues it on its next pass (~15 s) with no web statement timeout. If queueing still exceeds the database statement timeout, the request is rolled back and returns HTTP 504 `campaign_queue_timeout` with a campaign-specific message. The campaign is left unchanged. Client `campaigns/{key}/test-send` accepts at most two distinct explicit test addresses and returns HTTP 200 with `sent_count` and provider message IDs in `recipients`; provider acceptance does not confirm delivery. Admin transactional bulk retry completes synchronously, returns retried/skipped rows, and accepts at most 1000 matching messages per confirmed request. Import (200) and default CSV export (2000) limits remain unchanged. Use `full=true` for a complete streamed CSV backup; use the import management command for larger imports.

Campaign sends default to 1000 recipients per existing send task (override `CAMPAIGN_EMAIL_BATCH_SIZE` in Django settings). Snapshotting and task creation finish within the request; only delivery uses the existing send worker.


## Complete audience CSV backup

The weekly backup in `sop.newsletter.mailchimp.backup-mailchimp-audience` must
come from Relay. Export all subscription states of the selected audience:

```bash
umask 077
relay operator contacts csv-export --client-id 8 --client-slug dtc-newsletter \
  --audience dtc --full --output relay-dtc-YYYY-MM-DD.csv
```

Use the current CLI from `cli/` (install with `uv tool install ./cli --force`).
The output path must be new; the CLI creates it with owner-only permissions.
Without `--output`, CSV goes to stdout. Omit search and suppression filters for
a complete backup. `--full` sends `full=true` to
`GET /api/admin/clients/8/contacts.csv?client=dtc-newsletter&audience=dtc`.
The server streams batches without a total row cap; the CLI reads the response
before writing the file, so failed downloads do not leave a partial backup.
The default CSV endpoint still returns at most 1000 rows (2000 with `limit`).

Count data records with a CSV parser (not line count, since quoted fields can
contain newlines) and compare with the audience overview total before uploading.
Concurrent audience changes can affect the count: export again if they differ.
The stream bounds membership at the highest matching contact ID when it starts;
it is not a database snapshot of concurrent subscription edits.
Upload the verified dated CSV to the existing **DTC Files** Google Drive folder
under the weekly backup SOP. Treat the CSV as private contact data; report only
counts in task evidence. The CSV includes contact, tag, subscription, verification
and suppression fields; it excludes integration credentials, client keys and IPs.
Never use `relay operator archive export` for this Drive backup: transfer archives
contain client key hashes and integration secrets.
