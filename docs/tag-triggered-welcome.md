# Tag-triggered course welcome email

Mailchimp course welcome journeys are retired. Do not create or re-enable a
Mailchimp journey for cohort welcomes. Relay replaces them with a single
server-side call that ensures the cohort tag and queues the approved welcome
template: no Mailchimp, no client loop over per-recipient transactional sends.

## What the path does

`POST /api/contacts/tag-welcome-send` (client API; the admin API mounts the
same operation at
`/api/admin/clients/<client_id>/contacts/tag-welcome-send`):

1. Ensures the audience tag on every targeted contact (`add_tag` defaults to
   true; new addresses in `emails` are created first).
2. Queues one transactional message per targeted contact from the active
   client-owned template, rendered with the shared `context`.
3. Fans out through one batch queue task, reported as
   `targeted/enqueued/skipped/idempotent_replay/not_tagged` counts.

Safety properties:

- The template must be an active transactional template of the calling
  client (`template_key: not_found` otherwise). Approving a welcome means
  activating the template; no separate approval list exists.
- Per-contact idempotency keys are `{base}:contact-{id}`: repeating a call
  with the same base key replays without duplicating mail.
- Hard-bounced and complained-about contacts are stored as `skipped` with a
  reason, never sent. Transactional welcomes do not require marketing
  subscription.
- Target at most 100 `emails` or 1000 `contact_ids` per call; omit both to
  welcome the whole currently tagged cohort. `emails` and `contact_ids` are
  mutually exclusive.

## Operator: one new registration

After the registration contact is created, tag it and welcome it in one call:

```bash
cat > /data/tmp/opencode/welcome.json <<'EOF'
{
  "audience": "dtc-courses",
  "client": "dtc-courses",
  "tag": "ml-zoomcamp-2026",
  "template_key": "registration-welcome",
  "idempotency_key": "welcome:ml-zoomcamp-2026:2026-12-12",
  "context": {"course_name": "ML Zoomcamp", "name": "Learner"},
  "emails": ["learner@example.com"]
}
EOF

relay operator contacts tag-welcome --client-id 3 --confirm --data-file /data/tmp/opencode/welcome.json
```

Or without the CLI, on the Relay host:

```bash
uv run python manage.py send_tag_welcome --client dtc-courses \
  --audience dtc-courses --tag ml-zoomcamp-2026 \
  --template-key registration-welcome \
  --idempotency-key welcome:ml-zoomcamp-2026:2026-12-12 \
  --emails learner@example.com \
  --context '{"course_name": "ML Zoomcamp", "name": "Learner"}' \
  --operator <your-username> --dry-run   # validate first; changes nothing

uv run python manage.py send_tag_welcome --client dtc-courses \
  --audience dtc-courses --tag ml-zoomcamp-2026 \
  --template-key registration-welcome \
  --idempotency-key welcome:ml-zoomcamp-2026:2026-12-12 \
  --emails learner@example.com \
  --context '{"course_name": "ML Zoomcamp", "name": "Learner"}' \
  --operator <your-username> --confirm   # tags and queues
```

## Operator: whole-cohort catch-up

Omit `--emails`/`--contact-ids` (or `emails`/`contact_ids` in JSON) to welcome
every contact currently carrying the cohort tag. Use a fresh idempotency key
per catch-up run so it never replays an earlier send.

## Automation: course platform call

The course platform replaces its Mailchimp tag trigger with one Relay call
per registration batch (not one transactional send per recipient):

```bash
curl -sS -X POST "$RELAY_URL/api/contacts/tag-welcome-send" \
  -H "Authorization: Bearer $RELAY_API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{
    "audience": "dtc-courses",
    "client": "dtc-courses",
    "tag": "ml-zoomcamp-2026",
    "template_key": "registration-welcome",
    "idempotency_key": "welcome:ml-zoomcamp-2026:2026-12-12",
    "context": {"course_name": "ML Zoomcamp"},
    "emails": ["learner@example.com"]
  }'
```

`202` returns the counts. A repeated `idempotency_key` returns
`idempotent_replay_count` instead of resending.
