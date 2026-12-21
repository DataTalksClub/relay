import json
from copy import deepcopy

from django.conf import settings
from django.urls import reverse

from mailing.models import (
    CampaignRecipientStatus,
    CampaignStatus,
    EmailValidationStatus,
    RecipientListImportJobStatus,
    RecipientListType,
    SubscriptionStatus,
)
from mailing.services.api import CONTACT_PREFERENCE_BATCH_MAX_EMAILS, CONTACT_PREFERENCE_BATCH_MAX_TAGS

DEMO_API_KEYS = [
    {
        "client": "dtc-newsletter",
        "audience": "datatalks-club",
        "name": "Newsletter import/export",
        "env_var": "DATAMAILER_DTC_NEWSLETTER_KEY",
        "raw_key": "relay_dtcnews_demo_newsletter_import_export_key",
        "purpose": "Contact sync, newsletter subscriptions, JSON/CSV import, CSV export.",
    },
    {
        "client": "dtc-courses",
        "audience": "dtc-courses",
        "name": "Course platform transactional",
        "env_var": "DATAMAILER_DTC_COURSES_KEY",
        "raw_key": "relay_dtccourses_demo_transactional_email_key",
        "purpose": "Course registration, password reset, email verification, course contact state.",
    },
    {
        "client": "asl-platform",
        "audience": "ai-shipping-labs",
        "name": "ASL platform transactional",
        "env_var": "DATAMAILER_ASL_PLATFORM_KEY",
        "raw_key": "relay_aslplatform_demo_transactional_email_key",
        "purpose": "AI Shipping Labs transactional and platform contact examples.",
    },
]

API_DOC_PATHS = {
    "mailing:api_contacts": "/api/contacts",
    "mailing:api_contacts_csv": "/api/contacts.csv",
    "mailing:api_contact_imports": "/api/contacts/imports",
    "mailing:api_contact_imports_csv": "/api/contacts/imports/csv",
    "mailing:api_contact_status": "/api/contacts/status",
    "mailing:api_contact_erase": "/api/contacts/erase",
    "mailing:api_contact_preferences": "/api/contacts/preferences",
    "mailing:api_contact_preferences_batch": "/api/contacts/preferences/batch",
    "mailing:api_contact_tags": "/api/contacts/{contact_id}/tags",
    "mailing:api_tag_welcome_send": "/api/contacts/tag-welcome-send",
    "mailing:api_contact_tag": "/api/contacts/{contact_id}/tags/{tag_slug}",
    "mailing:api_contact_verification": "/api/contacts/{contact_id}/verification",
    "mailing:api_contact_validation": "/api/contacts/{contact_id}/validation",
    "mailing:api_contact_suppression": "/api/contacts/{contact_id}/suppression",
    "mailing:api_contact_history": "/api/contacts/{contact_id}/history",
    "mailing:api_client_senders": "/api/client/senders",
    "mailing:api_campaigns": "/api/campaigns",
    "mailing:api_campaign": "/api/campaigns/{external_key}",
    "mailing:api_campaign_links": "/api/campaigns/{external_key}/links",
    "mailing:api_campaign_queue": "/api/campaigns/{external_key}/queue",
    "mailing:api_campaign_cancel": "/api/campaigns/{external_key}/cancel",
    "mailing:api_campaign_pause": "/api/campaigns/{external_key}/pause",
    "mailing:api_campaign_resume": "/api/campaigns/{external_key}/resume",
    "mailing:api_campaign_stop": "/api/campaigns/{external_key}/stop",
    "mailing:api_campaign_unknown_recipients": "/api/campaigns/{external_key}/unknown-recipients",
    "mailing:api_campaign_unknown_resend": "/api/campaigns/{external_key}/unknown-recipients/resend",
    "mailing:api_campaign_preview": "/api/campaigns/{external_key}/preview",
    "mailing:api_campaign_test_send": "/api/campaigns/{external_key}/test-send",
    "mailing:api_campaign_recount": "/api/campaigns/{external_key}/recount",
    "mailing:api_campaign_recipients": "/api/campaigns/{external_key}/recipients",
    "mailing:api_campaign_recipient_retry": "/api/campaigns/{external_key}/recipients/{recipient_id}/retry",
    "mailing:api_subscribe": "/api/subscriptions/subscribe",
    "mailing:api_unsubscribe": "/api/subscriptions/unsubscribe",
    "mailing:api_request_verification": "/api/subscriptions/request-verification",
    "mailing:api_confirm": "/api/subscriptions/confirm",
    "mailing:api_recipient_list": "/api/recipient-lists/{list_key}",
    "mailing:api_recipient_list_members": "/api/recipient-lists/{list_key}/members",
    "mailing:api_recipient_list_member": "/api/recipient-lists/{list_key}/members/{source_object_key}",
    "mailing:api_recipient_list_bulk_upsert": "/api/recipient-lists/{list_key}/members/bulk-upsert",
    "mailing:api_recipient_list_bulk_remove": "/api/recipient-lists/{list_key}/members/bulk-remove",
    "mailing:api_recipient_list_reconcile": "/api/recipient-lists/{list_key}/members/reconcile",
    "mailing:api_recipient_list_imports": "/api/recipient-lists/{list_key}/imports",
    "mailing:api_recipient_list_import": "/api/recipient-lists/{list_key}/imports/{job_id}",
    "mailing:api_recipient_list_transactional_send": "/api/recipient-lists/{list_key}/transactional-send",
    "mailing:api_transient_recipient_list_transactional_send": (
        "/api/transient-recipient-lists/transactional-send"
    ),
    "jobs:tasks": "/api/tasks",
    "jobs:task_detail": "/api/tasks/{task_id}",
    "jobs:task_complete": "/api/tasks/{task_id}/complete",
    "jobs:task_fail": "/api/tasks/{task_id}/fail",
    "jobs:schedules": "/api/schedules",
    "jobs:schedule_detail": "/api/schedules/{schedule_id}",
    "mailing:api_transactional_templates": "/api/transactional/templates",
    "mailing:api_transactional_template": "/api/transactional/templates/{template_key}",
    "mailing:api_transactional_send": "/api/transactional/send",
    "mailing:api_transactional_message_status": "/api/transactional/messages/{message_id}",
    "mailing:tracking_open": "/t/o/{tracking_token}.gif",
    "mailing:tracking_click": "/t/c/{tracking_token}",
    "mailing:public_unsubscribe": "/unsubscribe/{unsubscribe_token}",
    "mailing:ses_webhook": "/webhooks/ses",
}


def code_json(value):
    return json.dumps(value, indent=2)


def docs_base_url():
    return settings.API_DOCS_BASE_URL.rstrip("/")


def contact_response(
    *, contact_id=101, email="learner@example.com", audience="dtc-courses", client="dtc-courses", tags=None
):
    tags = tags or ["course-ml-zoomcamp"]
    return {
        "contact_id": contact_id,
        "email": email,
        "exists": True,
        "verified": True,
        "verified_at": "2026-05-25T09:30:00Z",
        "email_validation": {
            "status": "externally_validated",
            "reason": "client signup validation",
            "validated_at": "2026-05-25T09:29:00Z",
        },
        "global_unsubscribed": False,
        "hard_bounced": False,
        "complained": False,
        "audience": {
            "slug": audience,
            "subscribed": True,
            "status": "subscribed",
            "verified": True,
            "verified_at": "2026-05-25T09:30:00Z",
            "unsubscribed_at": None,
            "unsubscribe_reason": "",
        },
        "client": {
            "slug": client,
            "subscribed": True,
            "status": "subscribed",
            "verified": True,
            "verified_at": "2026-05-25T09:30:00Z",
            "unsubscribed_at": None,
            "unsubscribe_reason": "",
        },
        "can_send_marketing": True,
        "can_send_transactional": True,
        "tags": tags,
    }


def status_response():
    payload = contact_response()
    payload.pop("tags")
    return payload


def validation_error(fields):
    return {"error": {"code": "validation_error", "fields": fields}}


def workflow_examples(base_url=None):
    base_url = (base_url or docs_base_url()).rstrip("/")
    return [
        {
            "section": "Setup and Authentication",
            "items": [
                {
                    "id": "setup-auth",
                    "title": "Use a named demo API key",
                    "method": "Header",
                    "path": "Authorization: Bearer",
                    "key": "Course platform transactional",
                    "summary": "Seeded local data creates named keys per client. Staff users can create and revoke additional purpose-specific keys from Clients.",
                    "request": "",
                    "curl": f"""export DATAMAILER_URL="${{DATAMAILER_URL:-{base_url}}}"
export DATAMAILER_API_KEY="relay_dtccourses_demo_transactional_email_key"

curl -sS "$DATAMAILER_URL/api/contacts/status?email=alex.verified@example.com&audience=dtc-courses&client=dtc-courses" \\
  -H "Authorization: Bearer $DATAMAILER_API_KEY" """,
                    "python": """import os
import requests

base_url = os.getenv("DATAMAILER_URL", "__BASE_URL__")
headers = {"Authorization": f"Bearer {os.environ['DATAMAILER_API_KEY']}"}

response = requests.get(
    f"{base_url}/api/contacts/status",
    headers=headers,
    params={
        "email": "alex.verified@example.com",
        "audience": "dtc-courses",
        "client": "dtc-courses",
    },
    timeout=10,
)
response.raise_for_status()""".replace("__BASE_URL__", base_url),
                    "success": code_json(status_response()),
                    "error": code_json(
                        {
                            "error": {
                                "code": "invalid_api_key",
                                "message": "Authentication credentials were not accepted.",
                            }
                        }
                    ),
                },
            ],
        },
        {
            "section": "Contact Workflows",
            "items": [
                {
                    "id": "upsert-contact",
                    "title": "Create or update a contact",
                    "method": "POST",
                    "path": "/api/contacts",
                    "key": "Course platform transactional",
                    "summary": "Upserts the global contact, creates the scoped subscription, adds scoped tags, and records verification/validation state supplied by the trusted client.",
                    "request": code_json(
                        {
                            "email": "learner@example.com",
                            "audience": "dtc-courses",
                            "client": "dtc-courses",
                            "status": "subscribed",
                            "tags": ["course-ml-zoomcamp"],
                            "verified": True,
                            "email_validation": {
                                "status": "externally_validated",
                                "reason": "client signup validation",
                            },
                        }
                    ),
                    "curl": """CONTACT_ID=$(curl -sS -X POST "$DATAMAILER_URL/api/contacts" \\
  -H "Authorization: Bearer $DATAMAILER_API_KEY" \\
  -H "Content-Type: application/json" \\
  -d '{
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
  }' | python -c 'import json, sys; print(json.load(sys.stdin)["contact_id"])')
)

echo "Contact ID: $CONTACT_ID" """,
                    "python": "",
                    "success": code_json(contact_response()),
                    "error": code_json(validation_error({"email": "invalid"})),
                },
                {
                    "id": "contact-status",
                    "title": "Check contact status",
                    "method": "GET",
                    "path": "/api/contacts/status",
                    "key": "Course platform transactional",
                    "summary": "Returns subscription, verification, validation, suppression, and sendability state for one email in the authenticated client scope.",
                    "request": "email=learner@example.com&audience=dtc-courses&client=dtc-courses",
                    "curl": """curl -sS "$DATAMAILER_URL/api/contacts/status?email=learner@example.com&audience=dtc-courses&client=dtc-courses" \\
  -H "Authorization: Bearer $DATAMAILER_API_KEY" """,
                    "python": "",
                    "success": code_json(status_response()),
                    "error": code_json(validation_error({"audience": "required"})),
                },
                {
                    "id": "contact-history",
                    "title": "Retrieve contact history",
                    "method": "GET",
                    "path": "/api/contacts/{contact_id}/history",
                    "key": "Course platform transactional",
                    "summary": "Fetches safe scoped campaign, transactional, and event history for troubleshooting support questions.",
                    "request": "audience=dtc-courses&client=dtc-courses&limit=25",
                    "curl": """CONTACT_ID=$(curl -sS "$DATAMAILER_URL/api/contacts/status?email=alex.verified@example.com&audience=dtc-courses&client=dtc-courses" \\
  -H "Authorization: Bearer $DATAMAILER_API_KEY" \\
  | python -c 'import json, sys; print(json.load(sys.stdin)["contact_id"])')
)

curl -sS "$DATAMAILER_URL/api/contacts/$CONTACT_ID/history?audience=dtc-courses&client=dtc-courses&limit=25" \\
  -H "Authorization: Bearer $DATAMAILER_API_KEY" """,
                    "python": "",
                    "success": code_json(
                        {
                            "contact_id": 101,
                            "email": "learner@example.com",
                            "audience": "dtc-courses",
                            "client": "dtc-courses",
                            "campaign_recipients": [],
                            "transactional_messages": [
                                {
                                    "type": "transactional_message",
                                    "id": 901,
                                    "template_key": "registration-welcome",
                                    "status": "queued",
                                    "subject": "Welcome to ML Zoomcamp",
                                }
                            ],
                            "events": [{"type": "email_event", "id": 1201, "event_type": "queued", "metadata": {}}],
                            "next_cursor": None,
                        }
                    ),
                    "error": code_json(validation_error({"contact_id": "not_found"})),
                },
            ],
        },
        {
            "section": "Subscription and Tag Workflows",
            "items": [
                {
                    "id": "subscribe-contact",
                    "title": "Subscribe a contact",
                    "method": "POST",
                    "path": "/api/subscriptions/subscribe",
                    "key": "Newsletter import/export",
                    "summary": "Creates the contact if needed and marks the client-scoped subscription subscribed.",
                    "request": code_json(
                        {
                            "email": "subscriber@example.com",
                            "audience": "datatalks-club",
                            "client": "dtc-newsletter",
                            "tags": ["newsletter"],
                        }
                    ),
                    "curl": """NEWSLETTER_CONTACT_ID=$(curl -sS -X POST "$DATAMAILER_URL/api/subscriptions/subscribe" \\
  -H "Authorization: Bearer $DATAMAILER_DTC_NEWSLETTER_KEY" \\
  -H "Content-Type: application/json" \\
  -d '{"email":"subscriber@example.com","audience":"datatalks-club","client":"dtc-newsletter","tags":["newsletter"]}' \\
  | python -c 'import json, sys; print(json.load(sys.stdin)["contact_id"])')
)

echo "Newsletter contact ID: $NEWSLETTER_CONTACT_ID" """,
                    "python": "",
                    "success": code_json(
                        contact_response(
                            contact_id=202,
                            email="subscriber@example.com",
                            audience="datatalks-club",
                            client="dtc-newsletter",
                            tags=["newsletter"],
                        )
                    ),
                    "error": code_json(validation_error({"client": "forbidden"})),
                },
                {
                    "id": "unsubscribe-contact",
                    "title": "Unsubscribe a contact",
                    "method": "POST",
                    "path": "/api/subscriptions/unsubscribe",
                    "key": "Newsletter import/export",
                    "summary": "Applies a client, audience, or global unsubscribe while preserving an audit-friendly reason.",
                    "request": code_json(
                        {
                            "email": "subscriber@example.com",
                            "audience": "datatalks-club",
                            "client": "dtc-newsletter",
                            "scope": "client",
                            "reason": "user_requested",
                        }
                    ),
                    "curl": """curl -sS -X POST "$DATAMAILER_URL/api/subscriptions/unsubscribe" \\
  -H "Authorization: Bearer $DATAMAILER_DTC_NEWSLETTER_KEY" \\
  -H "Content-Type: application/json" \\
  -d '{"email":"subscriber@example.com","audience":"datatalks-club","client":"dtc-newsletter","scope":"client","reason":"user_requested"}'""",
                    "python": "",
                    "success": code_json(
                        {
                            **status_response(),
                            "email": "subscriber@example.com",
                            "scope": "client",
                            "client": {
                                "slug": "dtc-newsletter",
                                "subscribed": False,
                                "status": "unsubscribed",
                                "verified": False,
                                "verified_at": None,
                                "unsubscribed_at": "2026-05-25T10:00:00Z",
                                "unsubscribe_reason": "user_requested",
                            },
                        }
                    ),
                    "error": code_json(validation_error({"scope": "invalid"})),
                },
                {
                    "id": "replace-tags",
                    "title": "Replace contact tags",
                    "method": "PUT",
                    "path": "/api/contacts/{contact_id}/tags",
                    "key": "Newsletter import/export",
                    "summary": "Replaces the contact's tag set for the target audience.",
                    "request": code_json(
                        {"audience": "datatalks-club", "client": "dtc-newsletter", "tags": ["newsletter", "events"]}
                    ),
                    "curl": """NEWSLETTER_CONTACT_ID=$(curl -sS "$DATAMAILER_URL/api/contacts/status?email=alex.verified@example.com&audience=datatalks-club&client=dtc-newsletter" \\
  -H "Authorization: Bearer $DATAMAILER_DTC_NEWSLETTER_KEY" \\
  | python -c 'import json, sys; print(json.load(sys.stdin)["contact_id"])')
)

curl -sS -X PUT "$DATAMAILER_URL/api/contacts/$NEWSLETTER_CONTACT_ID/tags" \\
  -H "Authorization: Bearer $DATAMAILER_DTC_NEWSLETTER_KEY" \\
  -H "Content-Type: application/json" \\
  -d '{"audience":"datatalks-club","client":"dtc-newsletter","tags":["newsletter","events"]}'""",
                    "python": "",
                    "success": code_json(
                        contact_response(
                            contact_id=202,
                            email="subscriber@example.com",
                            audience="datatalks-club",
                            client="dtc-newsletter",
                            tags=["events", "newsletter"],
                        )
                    ),
                    "error": code_json(validation_error({"tags": "must_be_list"})),
                },
                {
                    "id": "add-remove-tag",
                    "title": "Add and remove one tag",
                    "method": "POST/DELETE",
                    "path": "/api/contacts/{contact_id}/tags/{tag_slug}",
                    "key": "Newsletter import/export",
                    "summary": "Use single-tag mutations when a client workflow toggles one audience tag at a time.",
                    "request": code_json({"audience": "datatalks-club", "client": "dtc-newsletter"}),
                    "curl": """NEWSLETTER_CONTACT_ID=$(curl -sS "$DATAMAILER_URL/api/contacts/status?email=alex.verified@example.com&audience=datatalks-club&client=dtc-newsletter" \\
  -H "Authorization: Bearer $DATAMAILER_DTC_NEWSLETTER_KEY" \\
  | python -c 'import json, sys; print(json.load(sys.stdin)["contact_id"])')
)

curl -sS -X POST "$DATAMAILER_URL/api/contacts/$NEWSLETTER_CONTACT_ID/tags/events" \\
  -H "Authorization: Bearer $DATAMAILER_DTC_NEWSLETTER_KEY" \\
  -H "Content-Type: application/json" \\
  -d '{"audience":"datatalks-club","client":"dtc-newsletter"}'

curl -sS -X DELETE "$DATAMAILER_URL/api/contacts/$NEWSLETTER_CONTACT_ID/tags/events?audience=datatalks-club&client=dtc-newsletter" \\
  -H "Authorization: Bearer $DATAMAILER_DTC_NEWSLETTER_KEY" """,
                    "python": "",
                    "success": code_json(
                        contact_response(
                            contact_id=202,
                            email="subscriber@example.com",
                            audience="datatalks-club",
                            client="dtc-newsletter",
                            tags=["newsletter"],
                        )
                    ),
                    "error": code_json(validation_error({"tag": "invalid"})),
                },
            ],
        },
        {
            "section": "Verification, Validation, and Suppression",
            "items": [
                {
                    "id": "mark-verified",
                    "title": "Mark email verified",
                    "method": "PATCH",
                    "path": "/api/contacts/{contact_id}/verification",
                    "key": "Course platform transactional",
                    "summary": "After a user verifies in the client app, mark the Datamailer contact verified for marketing eligibility.",
                    "request": code_json({"audience": "dtc-courses", "client": "dtc-courses", "verified": True}),
                    "curl": """CONTACT_ID=$(curl -sS "$DATAMAILER_URL/api/contacts/status?email=alex.verified@example.com&audience=dtc-courses&client=dtc-courses" \\
  -H "Authorization: Bearer $DATAMAILER_API_KEY" \\
  | python -c 'import json, sys; print(json.load(sys.stdin)["contact_id"])')
)

curl -sS -X PATCH "$DATAMAILER_URL/api/contacts/$CONTACT_ID/verification" \\
  -H "Authorization: Bearer $DATAMAILER_API_KEY" \\
  -H "Content-Type: application/json" \\
  -d '{"audience":"dtc-courses","client":"dtc-courses","verified":true}'""",
                    "python": "",
                    "success": code_json(contact_response()),
                    "error": code_json(validation_error({"verified": "required"})),
                },
                {
                    "id": "validation-state",
                    "title": "Set validation state",
                    "method": "PATCH",
                    "path": "/api/contacts/{contact_id}/validation",
                    "key": "Course platform transactional",
                    "summary": "Stores external validation or manual hygiene decisions used by sendability checks.",
                    "request": code_json(
                        {
                            "audience": "dtc-courses",
                            "client": "dtc-courses",
                            "status": "externally_validated",
                            "reason": "validated at signup",
                        }
                    ),
                    "curl": """CONTACT_ID=$(curl -sS "$DATAMAILER_URL/api/contacts/status?email=alex.verified@example.com&audience=dtc-courses&client=dtc-courses" \\
  -H "Authorization: Bearer $DATAMAILER_API_KEY" \\
  | python -c 'import json, sys; print(json.load(sys.stdin)["contact_id"])')
)

curl -sS -X PATCH "$DATAMAILER_URL/api/contacts/$CONTACT_ID/validation" \\
  -H "Authorization: Bearer $DATAMAILER_API_KEY" \\
  -H "Content-Type: application/json" \\
  -d '{"audience":"dtc-courses","client":"dtc-courses","status":"externally_validated","reason":"validated at signup"}'""",
                    "python": "",
                    "success": code_json(contact_response()),
                    "error": code_json(validation_error({"email_validation.status": "invalid"})),
                },
                {
                    "id": "suppression-state",
                    "title": "Set suppression state",
                    "method": "PATCH",
                    "path": "/api/contacts/{contact_id}/suppression",
                    "key": "Newsletter import/export",
                    "summary": "Records hard bounce, complaint, or global unsubscribe state when an external system owns the event source.",
                    "request": code_json(
                        {
                            "audience": "datatalks-club",
                            "client": "dtc-newsletter",
                            "hard_bounced": True,
                            "reason": "provider_hard_bounce",
                        }
                    ),
                    "curl": """NEWSLETTER_CONTACT_ID=$(curl -sS "$DATAMAILER_URL/api/contacts/status?email=alex.verified@example.com&audience=datatalks-club&client=dtc-newsletter" \\
  -H "Authorization: Bearer $DATAMAILER_DTC_NEWSLETTER_KEY" \\
  | python -c 'import json, sys; print(json.load(sys.stdin)["contact_id"])')
)

curl -sS -X PATCH "$DATAMAILER_URL/api/contacts/$NEWSLETTER_CONTACT_ID/suppression" \\
  -H "Authorization: Bearer $DATAMAILER_DTC_NEWSLETTER_KEY" \\
  -H "Content-Type: application/json" \\
  -d '{"audience":"datatalks-club","client":"dtc-newsletter","hard_bounced":true,"reason":"provider_hard_bounce"}'""",
                    "python": "",
                    "success": code_json(
                        {
                            **contact_response(
                                contact_id=202,
                                email="subscriber@example.com",
                                audience="datatalks-club",
                                client="dtc-newsletter",
                                tags=["newsletter"],
                            ),
                            "hard_bounced": True,
                            "can_send_marketing": False,
                            "can_send_transactional": False,
                        }
                    ),
                    "error": code_json(validation_error({"suppression.hard_bounced": "must_be_boolean"})),
                },
            ],
        },
        {
            "section": "Imports, Exports, and Transactional Send",
            "items": [
                {
                    "id": "transactional-send",
                    "title": "Send transactional email",
                    "method": "POST",
                    "path": "/api/transactional/send",
                    "key": "Course platform transactional",
                    "summary": "Requires the Datamailer server to be started with SQS_TRANSACTIONAL_EMAIL_QUEUE_URL configured, for example through LocalStack. With the default empty queue URL, this endpoint is documented but is not runnable because queueing provider work will fail. When configured, it validates template context, creates a transactional message, and enqueues provider work.",
                    "request": code_json(
                        {
                            "email": "learner@example.com",
                            "from_email": "courses",
                            "template_key": "registration-welcome",
                            "idempotency_key": "registration-user-123",
                            "context": {"name": "Learner", "course_name": "ML Zoomcamp"},
                            "metadata": {"source": "registration"},
                        }
                    ),
                    "curl": """curl -sS -X POST "$DATAMAILER_URL/api/transactional/send" \\
  -H "Authorization: Bearer $DATAMAILER_API_KEY" \\
  -H "Content-Type: application/json" \\
  -d '{
    "email": "learner@example.com",
    "from_email": "courses",
    "template_key": "registration-welcome",
    "idempotency_key": "registration-user-123",
    "context": {"name": "Learner", "course_name": "ML Zoomcamp"},
    "metadata": {"source": "registration"}
  }'""",
                    "python": """requests.post(
    f"{base_url}/api/transactional/send",
    headers=headers,
    json={
        "email": "learner@example.com",
        "from_email": "courses",
        "template_key": "registration-welcome",
        "idempotency_key": "registration-user-123",
        "context": {"name": "Learner", "course_name": "ML Zoomcamp"},
        "metadata": {"source": "registration"},
    },
    timeout=10,
)

requests.post(
    f"{base_url}/api/transactional/send",
    headers=headers,
    json={
        "email": "learner@example.com",
        "template_key": "password-reset",
        "idempotency_key": "password-reset-user-123-request-456",
        "context": {"reset_url": "https://client.example/reset/placeholder"},
        "metadata": {"source": "password-reset"},
    },
    timeout=10,
)

requests.post(
    f"{base_url}/api/transactional/send",
    headers=headers,
    json={
        "email": "learner@example.com",
        "template_key": "email-verification",
        "idempotency_key": "verify-user-123-email-1",
        "context": {
            "name": "Learner",
            "verification_url": "https://client.example/verify/placeholder",
        },
        "metadata": {"source": "email-verification"},
    },
    timeout=10,
)""",
                    "success": code_json(
                        {
                            "message": {
                                "id": 901,
                                "email": "learner@example.com",
                                "from_email": "courses",
                                "from_email_address": "DataTalks.Club Courses <courses@dtcdev.click>",
                                "template_key": "registration-welcome",
                                "status": "queued",
                            },
                            "idempotent_replay": False,
                            "enqueued": True,
                        }
                    ),
                    "error": code_json(validation_error({"context.course_name": "required"})),
                },
                {
                    "id": "json-import",
                    "title": "Import contacts with JSON",
                    "method": "POST",
                    "path": "/api/contacts/imports",
                    "key": "Newsletter import/export",
                    "summary": "Bulk upserts contacts. Invalid rows are reported in partial errors while valid rows continue.",
                    "request": code_json(
                        {
                            "audience": "datatalks-club",
                            "client": "dtc-newsletter",
                            "dry_run": False,
                            "idempotency_key": "newsletter-import-2026-05-25",
                            "contacts": [
                                {
                                    "email": "subscriber@example.com",
                                    "status": "subscribed",
                                    "tags": ["newsletter"],
                                    "email_validation": {"status": "externally_validated"},
                                }
                            ],
                        }
                    ),
                    "curl": """curl -sS -X POST "$DATAMAILER_URL/api/contacts/imports" \\
  -H "Authorization: Bearer $DATAMAILER_DTC_NEWSLETTER_KEY" \\
  -H "Content-Type: application/json" \\
  -d '{
    "audience": "datatalks-club",
    "client": "dtc-newsletter",
    "dry_run": false,
    "idempotency_key": "newsletter-import-2026-05-25",
    "contacts": [{"email":"subscriber@example.com","status":"subscribed","tags":["newsletter"]}]
  }'""",
                    "python": "",
                    "success": code_json(
                        {
                            "dry_run": False,
                            "idempotency_key": "newsletter-import-2026-05-25",
                            "counts": {
                                "total": 1,
                                "created": 1,
                                "updated": 0,
                                "unchanged": 0,
                                "skipped": 0,
                                "invalid": 0,
                            },
                            "results": [{"index": 0, "item": 1, "action": "created", "contact": {"contact_id": 202}}],
                            "errors": [],
                        }
                    ),
                    "error": code_json(validation_error({"contacts": "must_be_list"})),
                },
                {
                    "id": "csv-import",
                    "title": "Import contacts with CSV",
                    "method": "POST",
                    "path": "/api/contacts/imports/csv",
                    "key": "Newsletter import/export",
                    "summary": "Uploads CSV using the same column semantics as export. JSON with a csv string also works for local scripts.",
                    "request": "email,tags,subscription_status,verified\nsubscriber@example.com,newsletter,subscribed,true",
                    "curl": """curl -sS -X POST "$DATAMAILER_URL/api/contacts/imports/csv" \\
  -H "Authorization: Bearer $DATAMAILER_DTC_NEWSLETTER_KEY" \\
  -F audience=datatalks-club \\
  -F client=dtc-newsletter \\
  -F dry_run=false \\
  -F file=@contacts.csv""",
                    "python": "",
                    "success": code_json(
                        {
                            "dry_run": False,
                            "idempotency_key": "",
                            "counts": {
                                "total": 1,
                                "created": 0,
                                "updated": 1,
                                "unchanged": 0,
                                "skipped": 0,
                                "invalid": 0,
                            },
                            "results": [{"index": 0, "item": 1, "action": "updated", "contact": {"contact_id": 202}}],
                            "errors": [],
                        }
                    ),
                    "error": code_json(validation_error({"csv": "required"})),
                },
                {
                    "id": "csv-export",
                    "title": "Export contacts as CSV",
                    "method": "GET",
                    "path": "/api/contacts.csv",
                    "key": "Newsletter import/export",
                    "summary": "Exports safe recreatable contact, subscription, tag, verification, validation, suppression, and update timestamp columns.",
                    "request": "audience=datatalks-club&client=dtc-newsletter&tags=newsletter",
                    "curl": """curl -sS "$DATAMAILER_URL/api/contacts.csv?audience=datatalks-club&client=dtc-newsletter&tags=newsletter" \\
  -H "Authorization: Bearer $DATAMAILER_DTC_NEWSLETTER_KEY" \\
  -o contacts.csv""",
                    "python": "",
                    "success": "email,audience,client,tags,subscription_status,verified,verified_at,email_validation_status\nsubscriber@example.com,datatalks-club,dtc-newsletter,newsletter,subscribed,true,2026-05-25T09:30:00Z,externally_validated",
                    "error": code_json(validation_error({"subscription_status": "invalid"})),
                },
            ],
        },
    ]


def endpoint_groups():
    return [
        {
            "name": "Contacts",
            "endpoints": [
                ("POST", "/api/contacts", "Upsert one contact in an audience/client scope."),
                ("GET", "/api/contacts/status", "Look up contact status for one scoped email."),
                ("POST", "/api/contacts/erase", "Erase/anonymize one scoped contact."),
                ("GET/PUT", "/api/contacts/preferences", "Read and update scoped category preferences."),
                ("POST", "/api/contacts/preferences/batch", "Read scoped category preferences for up to 100 addresses."),
                ("GET", "/api/contacts", "List/export contacts as paginated JSON."),
                ("GET", "/api/contacts.csv", "Export contacts as CSV."),
            ],
        },
        {
            "name": "Subscriptions and Tags",
            "endpoints": [
                ("POST", "/api/subscriptions/subscribe", "Subscribe one scoped contact."),
                ("POST", "/api/subscriptions/unsubscribe", "Unsubscribe one scoped contact."),
                (
                    "POST",
                    "/api/subscriptions/request-verification",
                    "Send a double opt-in verification message for one category.",
                ),
                ("POST", "/api/subscriptions/confirm", "Confirm a double opt-in token and enable the category."),
                ("PUT", "/api/contacts/{contact_id}/tags", "Replace one contact's scoped tags."),
                ("POST", "/api/contacts/tag-welcome-send", "Ensure a cohort tag and queue the welcome template server-side."),
                ("POST", "/api/contacts/{contact_id}/tags/{tag_slug}", "Add one scoped tag."),
                ("DELETE", "/api/contacts/{contact_id}/tags/{tag_slug}", "Remove one scoped tag."),
            ],
        },
        {
            "name": "State and History",
            "endpoints": [
                ("PATCH", "/api/contacts/{contact_id}/verification", "Set verification state."),
                ("PATCH", "/api/contacts/{contact_id}/validation", "Set email validation state."),
                ("PATCH", "/api/contacts/{contact_id}/suppression", "Set suppression state."),
                ("GET", "/api/contacts/{contact_id}/history", "Return safe scoped send and event history."),
            ],
        },
        {
            "name": "Imports and Transactional",
            "endpoints": [
                ("GET", "/api/client/senders", "Get authenticated client sender policy."),
                ("PUT", "/api/client/senders", "Replace authenticated client sender policy."),
                ("POST", "/api/contacts/imports", "Bulk JSON import/upsert."),
                ("POST", "/api/contacts/imports/csv", "CSV upload/import."),
                ("PUT", "/api/transactional/templates/{template_key}", "Create or update a transactional template."),
                ("GET", "/api/transactional/templates", "List transactional templates."),
                ("GET", "/api/transactional/templates/{template_key}", "Get one transactional template."),
                ("POST", "/api/transactional/send", "Queue one transactional email (dry_run renders without sending)."),
                ("GET", "/api/transactional/messages/{message_id}", "Get transactional message status."),
            ],
        },
        {
            "name": "Campaigns",
            "endpoints": [
                ("GET", "/api/campaigns", "List campaigns for the authenticated client, newest first."),
                ("PUT", "/api/campaigns/{external_key}", "Create or update one draft campaign."),
                ("GET", "/api/campaigns/{external_key}", "Get one campaign by external key."),
                ("GET", "/api/campaigns/{external_key}/links", "Get per-link total clicks and unique clickers."),
                ("POST", "/api/campaigns/{external_key}/queue", "Snapshot and queue one draft campaign."),
                ("POST", "/api/campaigns/{external_key}/cancel", "Cancel one draft or unsent queued campaign."),
                ("POST", "/api/campaigns/{external_key}/pause", "Pause one queued or sending campaign; resume continues with the remaining recipients."),
                ("GET", "/api/campaigns/{external_key}/unknown-recipients", "List recipients whose SES send outcome is unknown (lost response, crash, expired claim) with a count. They are never resent automatically."),
                ("POST", "/api/campaigns/{external_key}/unknown-recipients/resend", "Resend selected UNKNOWN recipients: body {recipient_ids: [...], confirm: true}. Without confirm=true nothing happens; the first copy may already have been delivered."),
                ("POST", "/api/campaigns/{external_key}/resume", "Resume one paused campaign by re-queueing its remaining recipients."),
                ("POST", "/api/campaigns/{external_key}/stop", "Stop one queued or sending campaign permanently; sent email is kept."),
                ("POST", "/api/campaigns/{external_key}/preview", "Render one campaign without recipients."),
                ("POST", "/api/campaigns/{external_key}/test-send", "Send one campaign to explicit test addresses."),
                (
                    "POST",
                    "/api/campaigns/{external_key}/recount",
                    "Count the filtered audience for one campaign without exposing recipient identities.",
                ),
                (
                    "GET",
                    "/api/campaigns/{external_key}/recipients",
                    "List per-recipient dispositions for one campaign with an optional status filter.",
                ),
                (
                    "POST",
                    "/api/campaigns/{external_key}/recipients/{recipient_id}/retry",
                    "Requeue one failed recipient of a sendable campaign for delivery.",
                ),
            ],
        },
        {
            "name": "Recipient Lists",
            "endpoints": [
                ("PUT", "/api/recipient-lists/{list_key}", "Create or update a client-scoped recipient list."),
                ("GET", "/api/recipient-lists/{list_key}", "Get recipient list metadata and counts."),
                ("GET", "/api/recipient-lists/{list_key}/members", "List recipient-list members for audit."),
                (
                    "PUT",
                    "/api/recipient-lists/{list_key}/members/{source_object_key}",
                    "Create or update one list member.",
                ),
                (
                    "POST",
                    "/api/recipient-lists/{list_key}/members/bulk-upsert",
                    "Bulk create or update list members.",
                ),
                (
                    "POST",
                    "/api/recipient-lists/{list_key}/members/bulk-remove",
                    "Bulk remove explicitly named list members.",
                ),
                (
                    "POST",
                    "/api/recipient-lists/{list_key}/members/reconcile",
                    "Replace list membership from a current source snapshot.",
                ),
                (
                    "POST",
                    "/api/recipient-lists/{list_key}/imports",
                    "Create a pending JSONL import job from a fetchable URL.",
                ),
                (
                    "GET",
                    "/api/recipient-lists/{list_key}/imports/{job_id}",
                    "Get recipient-list import job status.",
                ),
                (
                    "POST",
                    "/api/recipient-lists/{list_key}/transactional-send",
                    "Queue one transactional email per active list member.",
                ),
                (
                    "POST",
                    "/api/transient-recipient-lists/transactional-send",
                    "Queue one transactional email per active inline member without persisting a list.",
                ),
            ],
        },
        {
            "name": "Tasks and Schedules",
            "endpoints": [
                ("POST", "/api/tasks", "Submit one background task."),
                ("GET", "/api/tasks", "List a client's tasks with cursor pages and optional status/type filters."),
                ("GET", "/api/tasks/{task_id}", "Get one task's status and result."),
                ("POST", "/api/tasks/{task_id}/complete", "Resolve a leased task as succeeded."),
                ("POST", "/api/tasks/{task_id}/fail", "Resolve a leased task as failed, optionally retryable."),
                ("GET", "/api/schedules", "List a client's recurring schedules."),
                ("POST", "/api/schedules", "Create or update one recurring schedule."),
                ("GET", "/api/schedules/{schedule_id}", "Get one recurring schedule."),
                ("DELETE", "/api/schedules/{schedule_id}", "Pause one recurring schedule."),
            ],
        },
        {
            "name": "Public and Provider",
            "endpoints": [
                ("GET", "/t/o/{tracking_token}.gif", "Open tracking pixel."),
                ("GET", "/t/c/{tracking_token}", "Click tracking redirect."),
                ("GET/POST", "/unsubscribe/{unsubscribe_token}", "Public unsubscribe form."),
                ("POST", "/webhooks/ses", "SES/SNS provider webhook ingress."),
            ],
        },
    ]


def build_openapi_spec(request=None):
    spec = deepcopy(OPENAPI_SPEC)
    if request is not None:
        spec["servers"] = [{"url": request.build_absolute_uri("/").rstrip("/")}]
    return spec


def route_path_map():
    return {
        API_DOC_PATHS["mailing:api_contacts"]: reverse("mailing:api_contacts"),
        API_DOC_PATHS["mailing:api_contacts_csv"]: reverse("mailing:api_contacts_csv"),
        API_DOC_PATHS["mailing:api_contact_imports"]: reverse("mailing:api_contact_imports"),
        API_DOC_PATHS["mailing:api_contact_imports_csv"]: reverse("mailing:api_contact_imports_csv"),
        API_DOC_PATHS["mailing:api_contact_status"]: reverse("mailing:api_contact_status"),
        API_DOC_PATHS["mailing:api_contact_erase"]: reverse("mailing:api_contact_erase"),
        API_DOC_PATHS["mailing:api_contact_preferences"]: reverse("mailing:api_contact_preferences"),
        API_DOC_PATHS["mailing:api_contact_preferences_batch"]: reverse("mailing:api_contact_preferences_batch"),
        API_DOC_PATHS["mailing:api_contact_tags"]: reverse("mailing:api_contact_tags", args=[123]),
        API_DOC_PATHS["mailing:api_contact_tag"]: reverse("mailing:api_contact_tag", args=[123, "newsletter"]),
        API_DOC_PATHS["mailing:api_contact_verification"]: reverse("mailing:api_contact_verification", args=[123]),
        API_DOC_PATHS["mailing:api_contact_validation"]: reverse("mailing:api_contact_validation", args=[123]),
        API_DOC_PATHS["mailing:api_contact_suppression"]: reverse("mailing:api_contact_suppression", args=[123]),
        API_DOC_PATHS["mailing:api_contact_history"]: reverse("mailing:api_contact_history", args=[123]),
        API_DOC_PATHS["mailing:api_tag_welcome_send"]: reverse("mailing:api_tag_welcome_send"),
        API_DOC_PATHS["mailing:api_client_senders"]: reverse("mailing:api_client_senders"),
        API_DOC_PATHS["mailing:api_campaigns"]: reverse("mailing:api_campaigns"),
        API_DOC_PATHS["mailing:api_campaign"]: reverse(
            "mailing:api_campaign",
            args=["cmp-course-start-2026"],
        ),
        API_DOC_PATHS["mailing:api_campaign_links"]: reverse(
            "mailing:api_campaign_links",
            args=["cmp-course-start-2026"],
        ),
        API_DOC_PATHS["mailing:api_campaign_queue"]: reverse(
            "mailing:api_campaign_queue",
            args=["cmp-course-start-2026"],
        ),
        API_DOC_PATHS["mailing:api_campaign_cancel"]: reverse(
            "mailing:api_campaign_cancel",
            args=["cmp-course-start-2026"],
        ),
        API_DOC_PATHS["mailing:api_campaign_pause"]: reverse(
            "mailing:api_campaign_pause",
            args=["cmp-course-start-2026"],
        ),
        API_DOC_PATHS["mailing:api_campaign_resume"]: reverse(
            "mailing:api_campaign_resume",
            args=["cmp-course-start-2026"],
        ),
        API_DOC_PATHS["mailing:api_campaign_stop"]: reverse(
            "mailing:api_campaign_stop",
            args=["cmp-course-start-2026"],
        ),
        API_DOC_PATHS["mailing:api_campaign_unknown_recipients"]: reverse(
            "mailing:api_campaign_unknown_recipients",
            args=["cmp-course-start-2026"],
        ),
        API_DOC_PATHS["mailing:api_campaign_unknown_resend"]: reverse(
            "mailing:api_campaign_unknown_resend",
            args=["cmp-course-start-2026"],
        ),
        API_DOC_PATHS["mailing:api_campaign_preview"]: reverse(
            "mailing:api_campaign_preview",
            args=["cmp-course-start-2026"],
        ),
        API_DOC_PATHS["mailing:api_campaign_test_send"]: reverse(
            "mailing:api_campaign_test_send",
            args=["cmp-course-start-2026"],
        ),
        API_DOC_PATHS["mailing:api_campaign_recount"]: reverse(
            "mailing:api_campaign_recount",
            args=["cmp-course-start-2026"],
        ),
        API_DOC_PATHS["mailing:api_campaign_recipients"]: reverse(
            "mailing:api_campaign_recipients",
            args=["cmp-course-start-2026"],
        ),
        API_DOC_PATHS["mailing:api_campaign_recipient_retry"]: reverse(
            "mailing:api_campaign_recipient_retry",
            args=["cmp-course-start-2026", 101],
        ),
        API_DOC_PATHS["mailing:api_subscribe"]: reverse("mailing:api_subscribe"),
        API_DOC_PATHS["mailing:api_unsubscribe"]: reverse("mailing:api_unsubscribe"),
        API_DOC_PATHS["mailing:api_request_verification"]: reverse("mailing:api_request_verification"),
        API_DOC_PATHS["mailing:api_confirm"]: reverse("mailing:api_confirm"),
        API_DOC_PATHS["mailing:api_recipient_list"]: reverse(
            "mailing:api_recipient_list",
            args=["ml-zoomcamp-2026"],
        ),
        API_DOC_PATHS["mailing:api_recipient_list_members"]: reverse(
            "mailing:api_recipient_list_members",
            args=["ml-zoomcamp-2026"],
        ),
        API_DOC_PATHS["mailing:api_recipient_list_member"]: reverse(
            "mailing:api_recipient_list_member",
            args=["ml-zoomcamp-2026:@e:@homework:homework-1", "homework-submission:42"],
        ),
        API_DOC_PATHS["mailing:api_recipient_list_bulk_upsert"]: reverse(
            "mailing:api_recipient_list_bulk_upsert",
            args=["ml-zoomcamp-2026"],
        ),
        API_DOC_PATHS["mailing:api_recipient_list_bulk_remove"]: reverse(
            "mailing:api_recipient_list_bulk_remove",
            args=["ml-zoomcamp-2026"],
        ),
        API_DOC_PATHS["mailing:api_recipient_list_reconcile"]: reverse(
            "mailing:api_recipient_list_reconcile",
            args=["ml-zoomcamp-2026"],
        ),
        API_DOC_PATHS["mailing:api_recipient_list_imports"]: reverse(
            "mailing:api_recipient_list_imports",
            args=["ml-zoomcamp-2026"],
        ),
        API_DOC_PATHS["mailing:api_recipient_list_import"]: reverse(
            "mailing:api_recipient_list_import",
            args=["ml-zoomcamp-2026", 101],
        ),
        API_DOC_PATHS["mailing:api_recipient_list_transactional_send"]: reverse(
            "mailing:api_recipient_list_transactional_send",
            args=["ml-zoomcamp-2026:@e:@homework:homework-1"],
        ),
        API_DOC_PATHS["mailing:api_transient_recipient_list_transactional_send"]: reverse(
            "mailing:api_transient_recipient_list_transactional_send"
        ),
        API_DOC_PATHS["jobs:tasks"]: reverse("jobs:tasks"),
        API_DOC_PATHS["jobs:task_detail"]: reverse("jobs:task_detail", args=[TASK_ID]),
        API_DOC_PATHS["jobs:task_complete"]: reverse("jobs:task_complete", args=[TASK_ID]),
        API_DOC_PATHS["jobs:task_fail"]: reverse("jobs:task_fail", args=[TASK_ID]),
        API_DOC_PATHS["jobs:schedules"]: reverse("jobs:schedules"),
        API_DOC_PATHS["jobs:schedule_detail"]: reverse("jobs:schedule_detail", args=[TASK_ID]),
        API_DOC_PATHS["mailing:api_transactional_templates"]: reverse(
            "mailing:api_transactional_templates",
        ),
        API_DOC_PATHS["mailing:api_transactional_template"]: reverse(
            "mailing:api_transactional_template",
            args=["homework-submission-confirmation"],
        ),
        API_DOC_PATHS["mailing:api_transactional_send"]: reverse("mailing:api_transactional_send"),
        API_DOC_PATHS["mailing:api_transactional_message_status"]: reverse(
            "mailing:api_transactional_message_status",
            args=[123],
        ),
        API_DOC_PATHS["mailing:tracking_open"]: reverse("mailing:tracking_open", args=["tracking"]),
        API_DOC_PATHS["mailing:tracking_click"]: reverse("mailing:tracking_click", args=["tracking"]),
        API_DOC_PATHS["mailing:public_unsubscribe"]: reverse("mailing:public_unsubscribe", args=["unsubscribe"]),
        API_DOC_PATHS["mailing:ses_webhook"]: reverse("mailing:ses_webhook"),
    }


def json_response(description="OK", schema_ref=None):
    content = {"application/json": {"schema": {"$ref": schema_ref}}} if schema_ref else {}
    return {"description": description, "content": content}


def csv_response(description="CSV file"):
    return {
        "description": description,
        "content": {"text/csv": {"schema": {"type": "string"}}},
    }


def json_body(schema_ref, *, required=True):
    return {
        "required": required,
        "content": {"application/json": {"schema": {"$ref": schema_ref}}},
    }


def bearer_responses(success, *, accepted=False):
    responses = {"200": success, "400": {"$ref": "#/components/responses/ValidationError"}}
    if accepted:
        responses = {"202": success, "400": {"$ref": "#/components/responses/ValidationError"}}
    responses["401"] = {"$ref": "#/components/responses/Unauthorized"}
    responses["403"] = {"$ref": "#/components/responses/Forbidden"}
    responses["405"] = {"$ref": "#/components/responses/MethodNotAllowed"}
    return responses


CONTACT_ID_PARAM = {"name": "contact_id", "in": "path", "required": True, "schema": {"type": "integer"}}
TAG_SLUG_PARAM = {"name": "tag_slug", "in": "path", "required": True, "schema": {"type": "string"}}
LIST_KEY_PARAM = {"name": "list_key", "in": "path", "required": True, "schema": {"type": "string"}}
JOB_ID_PARAM = {"name": "job_id", "in": "path", "required": True, "schema": {"type": "integer"}}
CAMPAIGN_EXTERNAL_KEY_PARAM = {
    "name": "external_key",
    "in": "path",
    "required": True,
    "schema": {"type": "string", "maxLength": 180},
}
CAMPAIGN_RECIPIENT_ID_PARAM = {
    "name": "recipient_id",
    "in": "path",
    "required": True,
    "schema": {"type": "integer"},
}
SOURCE_OBJECT_KEY_PARAM = {
    "name": "source_object_key",
    "in": "path",
    "required": True,
    "schema": {"type": "string"},
}
TRACKING_PARAM = {"name": "tracking_token", "in": "path", "required": True, "schema": {"type": "string"}}
UNSUBSCRIBE_PARAM = {"name": "unsubscribe_token", "in": "path", "required": True, "schema": {"type": "string"}}

# Reversed with a concrete value so the documented path resolves. The task and
# schedule identifiers are UUIDs; one sample stands in for all of them.
TASK_ID = "6f1a7f9c-9f7e-4d3f-8b6e-2a5c1d0e7b34"
TASK_ID_PARAM = {"name": "task_id", "in": "path", "required": True, "schema": {"type": "string", "format": "uuid"}}
SCHEDULE_ID_PARAM = {
    "name": "schedule_id",
    "in": "path",
    "required": True,
    "schema": {"type": "string", "format": "uuid"},
}

TASK_QUERY_PARAMS = [
    {"name": "status", "in": "query", "schema": {"$ref": "#/components/schemas/JobStatus"}},
    {"name": "task_type", "in": "query", "schema": {"$ref": "#/components/schemas/JobType"}},
    {"name": "limit", "in": "query", "schema": {"type": "integer", "minimum": 1, "maximum": 100}},
    {
        "name": "cursor",
        "in": "query",
        "schema": {"type": "string"},
        "description": "next_cursor from the previous page. Opaque, and inclusive of nothing.",
    },
]

SCOPE_QUERY_PARAMS = [
    {"name": "email", "in": "query", "required": True, "schema": {"type": "string", "format": "email"}},
    {"name": "audience", "in": "query", "required": True, "schema": {"type": "string"}},
    {"name": "client", "in": "query", "required": True, "schema": {"type": "string"}},
]

SCOPE_ONLY_QUERY_PARAMS = [
    {"name": "audience", "in": "query", "required": True, "schema": {"type": "string"}},
    {"name": "client", "in": "query", "required": True, "schema": {"type": "string"}},
]

EXPORT_QUERY_PARAMS = [
    {"name": "audience", "in": "query", "required": True, "schema": {"type": "string"}},
    {"name": "client", "in": "query", "required": True, "schema": {"type": "string"}},
    {"name": "tags", "in": "query", "schema": {"type": "string", "description": "Comma-separated tag slugs."}},
    {"name": "subscription_status", "in": "query", "schema": {"$ref": "#/components/schemas/SubscriptionStatus"}},
    {"name": "verified", "in": "query", "schema": {"type": "boolean"}},
    {
        "name": "email_validation_status",
        "in": "query",
        "schema": {"$ref": "#/components/schemas/EmailValidationStatus"},
    },
    {
        "name": "suppression",
        "in": "query",
        "schema": {
            "type": "string",
            "enum": ["none", "any", "global_unsubscribed", "hard_bounced", "complained"],
        },
    },
    {"name": "updated_since", "in": "query", "schema": {"type": "string", "format": "date-time"}},
    {"name": "limit", "in": "query", "schema": {"type": "integer", "minimum": 1}},
    {"name": "cursor", "in": "query", "schema": {"type": "integer", "minimum": 1}},
    {"name": "offset", "in": "query", "schema": {"type": "integer", "minimum": 1}},
]

OPENAPI_SPEC = {
    "openapi": "3.1.0",
    "info": {
        "title": "Datamailer Native API",
        "version": "1.0.0",
        "description": "Local staff reference for implemented Datamailer endpoints. Client API routes use Bearer authentication with named Datamailer client API keys.",
    },
    "servers": [{"url": "/"}],
    "tags": [
        {"name": "Contacts"},
        {"name": "Subscriptions"},
        {"name": "Tags"},
        {"name": "State"},
        {"name": "Imports"},
        {"name": "Transactional"},
        {"name": "Tasks"},
        {"name": "Schedules"},
        {"name": "Public"},
        {"name": "Provider"},
    ],
    "paths": {
        "/api/contacts": {
            "get": {
                "tags": ["Contacts"],
                "summary": "List contacts",
                "security": [{"BearerAuth": []}],
                "parameters": EXPORT_QUERY_PARAMS,
                "responses": bearer_responses(
                    json_response("Contacts list", "#/components/schemas/ContactListResponse")
                ),
            },
            "post": {
                "tags": ["Contacts"],
                "summary": "Upsert contact",
                "security": [{"BearerAuth": []}],
                "requestBody": json_body("#/components/schemas/ContactUpsertRequest"),
                "responses": bearer_responses(json_response("Contact state", "#/components/schemas/Contact")),
            },
        },
        "/api/contacts.csv": {
            "get": {
                "tags": ["Contacts"],
                "summary": "Export contacts CSV",
                "description": "Exports safe recreatable contact, subscription, tag, verification, validation, suppression, unsubscribe, and update timestamp columns. Secret hashes and delivery link tokens are never exported.",
                "security": [{"BearerAuth": []}],
                "parameters": EXPORT_QUERY_PARAMS,
                "responses": bearer_responses(csv_response()),
            }
        },
        "/api/contacts/imports": {
            "post": {
                "tags": ["Imports"],
                "summary": "Bulk import contacts",
                "description": "Imports are idempotent by normalized email plus audience/client scope. Invalid items are returned in partial errors while other items continue.",
                "security": [{"BearerAuth": []}],
                "requestBody": json_body("#/components/schemas/BulkImportRequest"),
                "responses": bearer_responses(json_response("Import result", "#/components/schemas/ImportResult")),
            }
        },
        "/api/contacts/imports/csv": {
            "post": {
                "tags": ["Imports"],
                "summary": "Import contacts CSV",
                "description": "Accepts CSV text in JSON or an uploaded file using the export column semantics. Invalid rows are reported without aborting valid rows.",
                "security": [{"BearerAuth": []}],
                "requestBody": {
                    "required": True,
                    "content": {
                        "multipart/form-data": {"schema": {"$ref": "#/components/schemas/CsvImportUpload"}},
                        "application/json": {"schema": {"$ref": "#/components/schemas/CsvImportJson"}},
                    },
                },
                "responses": bearer_responses(json_response("Import result", "#/components/schemas/ImportResult")),
            }
        },
        "/api/contacts/status": {
            "get": {
                "tags": ["Contacts"],
                "summary": "Get contact status",
                "security": [{"BearerAuth": []}],
                "parameters": SCOPE_QUERY_PARAMS,
                "responses": bearer_responses(json_response("Contact status", "#/components/schemas/ContactStatus")),
            }
        },
        "/api/contacts/erase": {
            "post": {
                "tags": ["Contacts"],
                "summary": "Erase contact",
                "description": (
                    "Deletes live subscriptions, preferences, tags, source metadata, and recipient-list "
                    "memberships, then anonymizes retained campaign and transactional history."
                ),
                "security": [{"BearerAuth": []}],
                "requestBody": json_body("#/components/schemas/ContactEraseRequest"),
                "responses": bearer_responses(
                    json_response("Contact erasure result", "#/components/schemas/ContactEraseResponse")
                ),
            }
        },
        "/api/contacts/preferences": {
            "get": {
                "tags": ["Contacts"],
                "summary": "Get category preferences",
                "security": [{"BearerAuth": []}],
                "parameters": SCOPE_QUERY_PARAMS
                + [
                    {
                        "name": "category_tags",
                        "in": "query",
                        "schema": {"type": "string"},
                        "description": "Comma-separated category tags to include with default enabled states.",
                    }
                ],
                "responses": bearer_responses(
                    json_response("Category preferences", "#/components/schemas/CategoryPreferencesResponse")
                ),
            },
            "put": {
                "tags": ["Contacts"],
                "summary": "Update category preferences",
                "security": [{"BearerAuth": []}],
                "requestBody": json_body("#/components/schemas/CategoryPreferencesUpdateRequest"),
                "responses": bearer_responses(
                    json_response("Category preferences", "#/components/schemas/CategoryPreferencesResponse")
                )
                | {"409": {"$ref": "#/components/responses/ValidationError"}},
            },
        },
        "/api/contacts/preferences/batch": {
            "post": {
                "tags": ["Contacts"],
                "summary": "Read contact preferences in a batch",
                "description": (
                    "Read-only lookup. Results follow input order, including duplicates, "
                    "with the same suppression, unsubscribe flags, and requested category states as single reads."
                ),
                "security": [{"BearerAuth": []}],
                "requestBody": json_body("#/components/schemas/CategoryPreferencesBatchRequest"),
                "responses": bearer_responses(
                    json_response("Ordered results", "#/components/schemas/CategoryPreferencesBatchResponse")
                ) | {
                    "413": json_response("Request body exceeds 48 KiB"),
                    "429": {
                        "description": "Too many batch requests",
                        "headers": {"Retry-After": {"schema": {"type": "integer"}}},
                    },
                },
            },
        },
        "/api/contacts/{contact_id}/tags": {
            "put": {
                "tags": ["Tags"],
                "summary": "Replace contact tags",
                "security": [{"BearerAuth": []}],
                "parameters": [CONTACT_ID_PARAM],
                "requestBody": json_body("#/components/schemas/TagReplaceRequest"),
                "responses": bearer_responses(json_response("Contact state", "#/components/schemas/Contact")),
            }
        },
        "/api/contacts/tag-welcome-send": {
            "post": {
                "tags": ["Tags", "Transactional"],
                "summary": "Send course welcome on cohort tag",
                "description": "Tag-triggered replacement for Mailchimp cohort journeys: ensures the audience tag on every targeted contact (new addresses are created) and queues the active client-owned welcome template server-side in one call, so callers never loop per-recipient transactional sends. Omit both emails and contact_ids to welcome the whole tagged cohort. Repeating a call with the same base idempotency key replays without duplicating per-contact messages.",
                "security": [{"BearerAuth": []}],
                "requestBody": json_body("#/components/schemas/TagWelcomeSendRequest"),
                "responses": bearer_responses(
                    json_response(
                        "Tag-triggered welcome send result",
                        "#/components/schemas/TagWelcomeSendResponse",
                    ),
                    accepted=True,
                ),
            }
        },
        "/api/contacts/{contact_id}/tags/{tag_slug}": {
            "post": {
                "tags": ["Tags"],
                "summary": "Add contact tag",
                "security": [{"BearerAuth": []}],
                "parameters": [CONTACT_ID_PARAM, TAG_SLUG_PARAM],
                "requestBody": json_body("#/components/schemas/ScopedMutationRequest"),
                "responses": bearer_responses(json_response("Contact state", "#/components/schemas/Contact")),
            },
            "delete": {
                "tags": ["Tags"],
                "summary": "Remove contact tag",
                "security": [{"BearerAuth": []}],
                "parameters": [CONTACT_ID_PARAM, TAG_SLUG_PARAM],
                "requestBody": json_body("#/components/schemas/ScopedMutationRequest", required=False),
                "responses": bearer_responses(json_response("Contact state", "#/components/schemas/Contact")),
            },
        },
        "/api/contacts/{contact_id}/verification": {
            "patch": {
                "tags": ["State"],
                "summary": "Update verification",
                "security": [{"BearerAuth": []}],
                "parameters": [CONTACT_ID_PARAM],
                "requestBody": json_body("#/components/schemas/VerificationRequest"),
                "responses": bearer_responses(json_response("Contact state", "#/components/schemas/Contact")),
            }
        },
        "/api/contacts/{contact_id}/validation": {
            "patch": {
                "tags": ["State"],
                "summary": "Update email validation",
                "security": [{"BearerAuth": []}],
                "parameters": [CONTACT_ID_PARAM],
                "requestBody": json_body("#/components/schemas/ValidationRequest"),
                "responses": bearer_responses(json_response("Contact state", "#/components/schemas/Contact")),
            }
        },
        "/api/contacts/{contact_id}/suppression": {
            "patch": {
                "tags": ["State"],
                "summary": "Update suppression",
                "security": [{"BearerAuth": []}],
                "parameters": [CONTACT_ID_PARAM],
                "requestBody": json_body("#/components/schemas/SuppressionRequest"),
                "responses": bearer_responses(json_response("Contact state", "#/components/schemas/Contact")),
            }
        },
        "/api/contacts/{contact_id}/history": {
            "get": {
                "tags": ["Contacts"],
                "summary": "Get contact history",
                "security": [{"BearerAuth": []}],
                "parameters": [
                    CONTACT_ID_PARAM,
                    {"name": "audience", "in": "query", "required": True, "schema": {"type": "string"}},
                    {"name": "client", "in": "query", "required": True, "schema": {"type": "string"}},
                    {"name": "limit", "in": "query", "schema": {"type": "integer", "minimum": 1, "maximum": 100}},
                    {"name": "cursor", "in": "query", "schema": {"type": "integer", "minimum": 1}},
                ],
                "responses": bearer_responses(json_response("Contact history", "#/components/schemas/ContactHistory")),
            }
        },
        "/api/subscriptions/subscribe": {
            "post": {
                "tags": ["Subscriptions"],
                "summary": "Subscribe contact",
                "security": [{"BearerAuth": []}],
                "requestBody": json_body("#/components/schemas/SubscribeRequest"),
                "responses": bearer_responses(json_response("Contact state", "#/components/schemas/Contact")),
            }
        },
        "/api/subscriptions/unsubscribe": {
            "post": {
                "tags": ["Subscriptions"],
                "summary": "Unsubscribe contact",
                "security": [{"BearerAuth": []}],
                "requestBody": json_body("#/components/schemas/UnsubscribeRequest"),
                "responses": bearer_responses(json_response("Contact state", "#/components/schemas/ContactStatus")),
            }
        },
        "/api/subscriptions/request-verification": {
            "post": {
                "tags": ["Subscriptions"],
                "summary": "Request category verification",
                "description": (
                    "Starts the double opt-in flow for one canonical category. Sends a verification "
                    "message through a named client-owned transactional template whose context carries a "
                    "confirm_url with an opaque, signed, expiring token; it is returned only inside the message."
                ),
                "security": [{"BearerAuth": []}],
                "requestBody": json_body("#/components/schemas/CategoryVerificationRequest"),
                "responses": bearer_responses(
                    json_response("Verification request result", "#/components/schemas/CategoryVerificationResponse")
                ),
            }
        },
        "/api/subscriptions/confirm": {
            "post": {
                "tags": ["Subscriptions"],
                "summary": "Confirm category verification",
                "description": (
                    "Validates the signed, expiring double opt-in token, enables the category preference "
                    "(creating it when missing), and returns the resulting preference state. Idempotent."
                ),
                "security": [{"BearerAuth": []}],
                "requestBody": json_body("#/components/schemas/CategoryConfirmRequest"),
                "responses": bearer_responses(
                    json_response("Resulting preference state", "#/components/schemas/CategoryConfirmResponse")
                ),
            }
        },
        "/api/campaigns": {
            "get": {
                "tags": ["Campaigns"],
                "summary": "List campaigns",
                "description": (
                    "Lists campaigns scoped to the authenticated client, ordered newest first, "
                    "with aggregate delivery and engagement counts and without HTML or plain-text bodies."
                ),
                "security": [{"BearerAuth": []}],
                "parameters": [
                    {"name": "audience", "in": "query", "schema": {"type": "string"}},
                    {"name": "client", "in": "query", "schema": {"type": "string"}},
                    {"name": "status", "in": "query", "schema": {"$ref": "#/components/schemas/CampaignStatus"}},
                    {"name": "query", "in": "query", "schema": {"type": "string"}},
                    {"name": "limit", "in": "query", "schema": {"type": "integer", "minimum": 1, "maximum": 200}},
                    {"name": "offset", "in": "query", "schema": {"type": "integer", "minimum": 0}},
                ],
                "responses": bearer_responses(json_response("Campaign list", "#/components/schemas/CampaignListResponse")),
            }
        },
        "/api/campaigns/{external_key}": {
            "get": {
                "tags": ["Campaigns"],
                "summary": "Get campaign",
                "description": "Returns one campaign scoped to the authenticated client by external key.",
                "security": [{"BearerAuth": []}],
                "parameters": [CAMPAIGN_EXTERNAL_KEY_PARAM] + SCOPE_ONLY_QUERY_PARAMS,
                "responses": bearer_responses(json_response("Campaign", "#/components/schemas/CampaignResponse")),
            },
            "put": {
                "tags": ["Campaigns"],
                "summary": "Create or update draft campaign",
                "description": "Creates or updates one draft campaign scoped to the authenticated client by external key.",
                "security": [{"BearerAuth": []}],
                "parameters": [CAMPAIGN_EXTERNAL_KEY_PARAM],
                "requestBody": json_body("#/components/schemas/CampaignUpsertRequest"),
                "responses": bearer_responses(
                    json_response("Campaign", "#/components/schemas/CampaignUpsertResponse")
                )
                | {"201": json_response("Campaign created", "#/components/schemas/CampaignUpsertResponse")},
            },
        },
        "/api/campaigns/{external_key}/links": {
            "get": {
                "tags": ["Campaigns"],
                "summary": "Get per-link campaign click statistics",
                "description": (
                    "Returns tracked click totals grouped by destination URL for the campaign owned by the "
                    "authenticated client. Unique clickers count distinct campaign recipients for each URL."
                ),
                "security": [{"BearerAuth": []}],
                "parameters": [CAMPAIGN_EXTERNAL_KEY_PARAM],
                "responses": bearer_responses(
                    json_response("Campaign link click statistics", "#/components/schemas/CampaignLinksResponse")
                ),
            }
        },
        "/api/campaigns/{external_key}/queue": {
            "post": {
                "tags": ["Campaigns"],
                "summary": "Queue draft campaign",
                "description": "Snapshots eligible contacts and queues one draft campaign for delivery.",
                "security": [{"BearerAuth": []}],
                "parameters": [CAMPAIGN_EXTERNAL_KEY_PARAM],
                "requestBody": json_body("#/components/schemas/ScopedMutationRequest"),
                "responses": bearer_responses(
                    json_response("Campaign queued", "#/components/schemas/CampaignQueueResponse"),
                    accepted=True,
                )
                | {"409": {"$ref": "#/components/responses/ValidationError"}},
            }
        },
        "/api/campaigns/{external_key}/cancel": {
            "post": {
                "tags": ["Campaigns"],
                "summary": "Cancel campaign",
                "description": "Cancels a draft campaign or a queued campaign before any recipient has been sent.",
                "security": [{"BearerAuth": []}],
                "parameters": [CAMPAIGN_EXTERNAL_KEY_PARAM],
                "requestBody": json_body("#/components/schemas/ScopedMutationRequest"),
                "responses": bearer_responses(
                    json_response("Campaign cancelled", "#/components/schemas/CampaignCancelResponse")
                )
                | {"409": {"$ref": "#/components/responses/ValidationError"}},
            }
        },
        "/api/campaigns/{external_key}/pause": {
            "post": {
                "tags": ["Campaigns"],
                "summary": "Pause campaign",
                "description": "Halts a queued or sending campaign within one in-flight email. Remaining pending recipients are left untouched and resumable.",
                "security": [{"BearerAuth": []}],
                "parameters": [CAMPAIGN_EXTERNAL_KEY_PARAM],
                "requestBody": json_body("#/components/schemas/ScopedMutationRequest"),
                "responses": bearer_responses(
                    json_response("Campaign paused", "#/components/schemas/CampaignPauseResponse")
                ),
            }
        },
        "/api/campaigns/{external_key}/resume": {
            "post": {
                "tags": ["Campaigns"],
                "summary": "Resume campaign",
                "description": "Clears a pause and re-queues batches for the remaining pending recipients only. A stopped campaign stays stopped.",
                "security": [{"BearerAuth": []}],
                "parameters": [CAMPAIGN_EXTERNAL_KEY_PARAM],
                "requestBody": json_body("#/components/schemas/ScopedMutationRequest"),
                "responses": bearer_responses(
                    json_response("Campaign resumed", "#/components/schemas/CampaignResumeResponse")
                )
                | {"409": {"$ref": "#/components/responses/ValidationError"}},
            }
        },
        "/api/campaigns/{external_key}/stop": {
            "post": {
                "tags": ["Campaigns"],
                "summary": "Stop campaign",
                "description": "Halts a queued or sending campaign permanently. Sent recipients are kept; remaining pending recipients are left untouched.",
                "security": [{"BearerAuth": []}],
                "parameters": [CAMPAIGN_EXTERNAL_KEY_PARAM],
                "requestBody": json_body("#/components/schemas/ScopedMutationRequest"),
                "responses": bearer_responses(
                    json_response("Campaign stopped", "#/components/schemas/CampaignStopResponse")
                ),
            }
        },
        "/api/campaigns/{external_key}/unknown-recipients": {
            "get": {
                "tags": ["Campaigns"],
                "summary": "List recipients with an unknown send outcome",
                "description": "Recipients whose SES call ended ambiguously (lost response, crash, expired claim). They are never resent automatically; SES events resolve them or a person resends them.",
                "security": [{"BearerAuth": []}],
                "parameters": [
                    CAMPAIGN_EXTERNAL_KEY_PARAM,
                    {"name": "audience", "in": "query", "required": True, "schema": {"type": "string"}},
                    {"name": "client", "in": "query", "required": True, "schema": {"type": "string"}},
                ],
                "responses": bearer_responses(json_response("Unknown recipients with a count")),
            }
        },
        "/api/campaigns/{external_key}/unknown-recipients/resend": {
            "post": {
                "tags": ["Campaigns"],
                "summary": "Resend selected unknown recipients",
                "description": "Requires confirm=true: the first copy may already have been delivered, so a resend can duplicate it. Logged with the calling client.",
                "security": [{"BearerAuth": []}],
                "parameters": [CAMPAIGN_EXTERNAL_KEY_PARAM],
                "requestBody": json_body("#/components/schemas/ScopedMutationRequest"),
                "responses": bearer_responses(json_response("Recipients queued for resend")),
            }
        },
        "/api/campaigns/{external_key}/preview": {
            "post": {
                "tags": ["Campaigns"],
                "summary": "Preview campaign",
                "description": "Renders one campaign with tracking and unsubscribe markup but without recipients.",
                "security": [{"BearerAuth": []}],
                "parameters": [CAMPAIGN_EXTERNAL_KEY_PARAM],
                "requestBody": json_body("#/components/schemas/ScopedMutationRequest"),
                "responses": bearer_responses(
                    json_response("Campaign preview", "#/components/schemas/CampaignPreviewResponse")
                ),
            }
        },
        "/api/campaigns/{external_key}/test-send": {
            "post": {
                "tags": ["Campaigns"],
                "summary": "Test-send campaign",
                "description": (
                    "Sends one rendered campaign to explicit test addresses (dev+...@dtcdev.click, "
                    "*@simulator.amazonses.com, alexey@datatalks.club, or alexey.s.grigoriev@gmail.com) "
                    "without creating campaign recipients or updating campaign delivery counts. "
                    "Automatically prefixes the subject with '[TEST] ' and prepends a test-send banner. "
                    "Refuses drafts with an empty/footer-only body."
                ),
                "security": [{"BearerAuth": []}],
                "parameters": [CAMPAIGN_EXTERNAL_KEY_PARAM],
                "requestBody": json_body("#/components/schemas/CampaignTestSendRequest"),
                "responses": bearer_responses(
                    json_response("Campaign test sent", "#/components/schemas/CampaignTestSendResponse"),
                    accepted=True,
                ),
            }
        },
        "/api/campaigns/{external_key}/recount": {
            "post": {
                "tags": ["Campaigns"],
                "summary": "Recount campaign audience",
                "description": (
                    "Counts the audience one send would snapshot, after the same tag, subscription, "
                    "and recipient-list filters, without returning any recipient identities."
                ),
                "security": [{"BearerAuth": []}],
                "parameters": [CAMPAIGN_EXTERNAL_KEY_PARAM],
                "requestBody": json_body("#/components/schemas/ScopedMutationRequest"),
                "responses": bearer_responses(
                    json_response("Audience recount", "#/components/schemas/CampaignRecountResponse"),
                ),
            }
        },
        "/api/campaigns/{external_key}/recipients": {
            "get": {
                "tags": ["Campaigns"],
                "summary": "List campaign recipients",
                "description": "Returns per-recipient delivery dispositions for one campaign, optionally filtered by status, with counts per status.",
                "security": [{"BearerAuth": []}],
                "parameters": [
                    CAMPAIGN_EXTERNAL_KEY_PARAM,
                    {"name": "audience", "in": "query", "required": True, "schema": {"type": "string"}},
                    {"name": "client", "in": "query", "required": True, "schema": {"type": "string"}},
                    {
                        "name": "status",
                        "in": "query",
                        "required": False,
                        "schema": {"$ref": "#/components/schemas/CampaignRecipientStatus"},
                    },
                ],
                "responses": bearer_responses(
                    json_response("Campaign recipients", "#/components/schemas/CampaignRecipientListResponse"),
                ),
            }
        },
        "/api/campaigns/{external_key}/recipients/{recipient_id}/retry": {
            "post": {
                "tags": ["Campaigns"],
                "summary": "Retry failed campaign recipient",
                "description": (
                    "Requeues one failed recipient for delivery on a campaign that can still send. "
                    "Only failed recipients are retryable; sent, skipped, bounced, and complained outcomes are rejected."
                ),
                "security": [{"BearerAuth": []}],
                "parameters": [CAMPAIGN_EXTERNAL_KEY_PARAM, CAMPAIGN_RECIPIENT_ID_PARAM],
                "requestBody": json_body("#/components/schemas/ScopedMutationRequest"),
                "responses": bearer_responses(
                    json_response("Recipient retried", "#/components/schemas/CampaignRetryResponse"),
                    accepted=True,
                )
                | {
                    "404": {"$ref": "#/components/responses/ValidationError"},
                    "409": {"$ref": "#/components/responses/ValidationError"},
                },
            }
        },
        "/api/recipient-lists/{list_key}": {
            "get": {
                "tags": ["Recipient Lists"],
                "summary": "Get recipient list",
                "security": [{"BearerAuth": []}],
                "parameters": [
                    LIST_KEY_PARAM,
                    {"name": "audience", "in": "query", "required": True, "schema": {"type": "string"}},
                    {"name": "client", "in": "query", "required": True, "schema": {"type": "string"}},
                ],
                "responses": bearer_responses(
                    json_response("Recipient list", "#/components/schemas/RecipientListResponse")
                ),
            },
            "put": {
                "tags": ["Recipient Lists"],
                "summary": "Create or update recipient list",
                "security": [{"BearerAuth": []}],
                "parameters": [LIST_KEY_PARAM],
                "requestBody": json_body("#/components/schemas/RecipientListUpsertRequest"),
                "responses": bearer_responses(
                    json_response("Recipient list", "#/components/schemas/RecipientListUpsertResponse")
                ),
            },
        },
        "/api/recipient-lists/{list_key}/members": {
            "get": {
                "tags": ["Recipient Lists"],
                "summary": "List recipient list members",
                "description": "Returns client-scoped list members for audit and drift checks. Active members are returned by default.",
                "security": [{"BearerAuth": []}],
                "parameters": [
                    LIST_KEY_PARAM,
                    {"name": "audience", "in": "query", "required": True, "schema": {"type": "string"}},
                    {"name": "client", "in": "query", "required": True, "schema": {"type": "string"}},
                    {"name": "include_removed", "in": "query", "required": False, "schema": {"type": "boolean", "default": False}},
                    {"name": "limit", "in": "query", "required": False, "schema": {"type": "integer", "minimum": 1, "maximum": 10000, "default": 1000}},
                ],
                "responses": bearer_responses(
                    json_response("Recipient list members", "#/components/schemas/RecipientListMembersResponse")
                ),
            },
        },
        "/api/recipient-lists/{list_key}/members/{source_object_key}": {
            "put": {
                "tags": ["Recipient Lists"],
                "summary": "Create or update recipient list member",
                "security": [{"BearerAuth": []}],
                "parameters": [LIST_KEY_PARAM, SOURCE_OBJECT_KEY_PARAM],
                "requestBody": json_body("#/components/schemas/RecipientListMemberUpsertRequest"),
                "responses": bearer_responses(
                    json_response("Recipient list member", "#/components/schemas/RecipientListMemberUpsertResponse")
                ),
            },
            "delete": {
                "tags": ["Recipient Lists"],
                "summary": "Remove recipient list member",
                "description": "Idempotently marks one source membership removed and updates cascade membership reasons on ancestor lists.",
                "security": [{"BearerAuth": []}],
                "parameters": [LIST_KEY_PARAM, SOURCE_OBJECT_KEY_PARAM],
                "requestBody": json_body("#/components/schemas/ScopedMutationRequest"),
                "responses": bearer_responses(
                    json_response("Recipient list member removed", "#/components/schemas/RecipientListMemberRemoveResponse")
                ),
            },
        },
        "/api/recipient-lists/{list_key}/members/bulk-upsert": {
            "post": {
                "tags": ["Recipient Lists"],
                "summary": "Bulk create or update recipient list members",
                "security": [{"BearerAuth": []}],
                "parameters": [LIST_KEY_PARAM],
                "requestBody": json_body("#/components/schemas/RecipientListBulkUpsertRequest"),
                "responses": bearer_responses(
                    json_response("Bulk recipient list result", "#/components/schemas/RecipientListBulkUpsertResponse")
                ),
            }
        },
        "/api/recipient-lists/{list_key}/members/bulk-remove": {
            "post": {
                "tags": ["Recipient Lists"],
                "summary": "Bulk remove recipient list members",
                "description": (
                    "Removes up to 100 explicitly named source_object_keys from the target list using "
                    "single-member removal semantics (preserving inherited child cascade reasons and unrelated contacts)."
                ),
                "security": [{"BearerAuth": []}],
                "parameters": [LIST_KEY_PARAM],
                "requestBody": json_body("#/components/schemas/RecipientListBulkRemoveRequest"),
                "responses": bearer_responses(
                    json_response(
                        "Bulk recipient list removal result", "#/components/schemas/RecipientListBulkRemoveResponse"
                    )
                ),
            }
        },
        "/api/recipient-lists/{list_key}/members/reconcile": {
            "post": {
                "tags": ["Recipient Lists"],
                "summary": "Reconcile recipient list members",
                "description": "Applies a current source snapshot and can mark absent active members removed.",
                "security": [{"BearerAuth": []}],
                "parameters": [LIST_KEY_PARAM],
                "requestBody": json_body("#/components/schemas/RecipientListReconcileRequest"),
                "responses": bearer_responses(
                    json_response(
                        "Recipient list reconcile result", "#/components/schemas/RecipientListReconcileResponse"
                    )
                ),
            }
        },
        "/api/recipient-lists/{list_key}/imports": {
            "post": {
                "tags": ["Recipient Lists"],
                "summary": "Create recipient list import job",
                "description": "Creates a pending job that fetches JSONL member rows from a client-owned URL. Process the job asynchronously, then poll the job status before dependent sends.",
                "security": [{"BearerAuth": []}],
                "parameters": [LIST_KEY_PARAM],
                "requestBody": json_body("#/components/schemas/RecipientListImportRequest"),
                "responses": bearer_responses(
                    json_response("Recipient list import job", "#/components/schemas/RecipientListImportJobResponse"),
                    accepted=True,
                ),
            }
        },
        "/api/recipient-lists/{list_key}/imports/{job_id}": {
            "get": {
                "tags": ["Recipient Lists"],
                "summary": "Get recipient list import job",
                "security": [{"BearerAuth": []}],
                "parameters": [
                    LIST_KEY_PARAM,
                    JOB_ID_PARAM,
                    {"name": "audience", "in": "query", "required": True, "schema": {"type": "string"}},
                    {"name": "client", "in": "query", "required": True, "schema": {"type": "string"}},
                ],
                "responses": bearer_responses(
                    json_response("Recipient list import job", "#/components/schemas/RecipientListImportJobResponse")
                ),
            }
        },
        "/api/recipient-lists/{list_key}/transactional-send": {
            "post": {
                "tags": ["Recipient Lists"],
                "summary": "Send transactional email to recipient list",
                "description": "Optionally reconciles or upserts list members, then creates one transactional message per active list member. The base idempotency key is expanded with each member source object key. Member metadata is merged into each recipient context and is also available under the member key.",
                "security": [{"BearerAuth": []}],
                "parameters": [LIST_KEY_PARAM],
                "requestBody": json_body("#/components/schemas/RecipientListTransactionalSendRequest"),
                "responses": bearer_responses(
                    json_response(
                        "Recipient list transactional send result",
                        "#/components/schemas/RecipientListTransactionalSendResponse",
                    ),
                    accepted=True,
                ),
            }
        },
        "/api/transient-recipient-lists/transactional-send": {
            "post": {
                "tags": ["Recipient Lists"],
                "summary": "Send transactional email to transient recipient list",
                "description": "Creates one transactional message per active inline member without creating recipient-list or membership records. The base idempotency key is expanded with each member source object key. Member metadata is merged into each recipient context and is also available under the member key.",
                "security": [{"BearerAuth": []}],
                "requestBody": json_body("#/components/schemas/TransientRecipientListTransactionalSendRequest"),
                "responses": bearer_responses(
                    json_response(
                        "Transient recipient list transactional send result",
                        "#/components/schemas/TransientRecipientListTransactionalSendResponse",
                    ),
                    accepted=True,
                ),
            }
        },
        "/api/client/senders": {
            "get": {
                "tags": ["Transactional"],
                "summary": "Get client sender policy",
                "description": "Returns configured sender IDs and display addresses for the authenticated client.",
                "security": [{"BearerAuth": []}],
                "responses": bearer_responses(
                    json_response("Client sender policy", "#/components/schemas/ClientSenderPolicy")
                ),
            },
            "put": {
                "tags": ["Transactional"],
                "summary": "Replace client sender policy",
                "description": "Replaces configured sender IDs and the default sender for the authenticated client. The sender email may include an RFC 5322 display name, for example DataTalks.Club Courses <courses@dtcdev.click>.",
                "security": [{"BearerAuth": []}],
                "requestBody": json_body("#/components/schemas/ClientSenderPolicyUpdateRequest"),
                "responses": bearer_responses(
                    json_response("Client sender policy", "#/components/schemas/ClientSenderPolicy")
                ),
            },
        },
        "/api/transactional/send": {
            "post": {
                "tags": ["Transactional"],
                "summary": "Send transactional email",
                "description": "Queues one transactional email for an active client-scoped template. Required context is validated from template catalog metadata before any contact, message, event, or queue mutation. Pass \"dry_run\": true to run the identical validate/render pipeline but return the rendered email inline (superset of the normal response, with message.id null) without sending, queuing, or persisting anything -- used by end-to-end tests to mimic the production send path.",
                "security": [{"BearerAuth": []}],
                "requestBody": json_body("#/components/schemas/TransactionalSendRequest"),
                "responses": bearer_responses(
                    json_response("Transactional message accepted", "#/components/schemas/TransactionalSendResponse"),
                    accepted=True,
                )
                | {"409": json_response("Contact suppressed", "#/components/schemas/TransactionalSendResponse")},
            }
        },
        "/api/transactional/templates": {
            "get": {
                "tags": ["Transactional"],
                "summary": "List transactional templates",
                "description": "Returns all transactional templates scoped to the authenticated client, ordered by key.",
                "security": [{"BearerAuth": []}],
                "responses": bearer_responses(
                    json_response("Transactional templates", "#/components/schemas/TransactionalTemplateListResponse")
                ),
            }
        },
        "/api/transactional/templates/{template_key}": {
            "get": {
                "tags": ["Transactional"],
                "summary": "Get transactional template",
                "description": "Returns one active or inactive transactional template scoped to the authenticated client.",
                "security": [{"BearerAuth": []}],
                "parameters": [
                    {
                        "name": "template_key",
                        "in": "path",
                        "required": True,
                        "schema": {"type": "string"},
                    }
                ],
                "responses": bearer_responses(
                    json_response("Transactional template", "#/components/schemas/TransactionalTemplate")
                ),
            },
            "put": {
                "tags": ["Transactional"],
                "summary": "Create or update transactional template",
                "description": "Creates or updates one transactional template scoped to the authenticated client.",
                "security": [{"BearerAuth": []}],
                "parameters": [
                    {
                        "name": "template_key",
                        "in": "path",
                        "required": True,
                        "schema": {"type": "string"},
                    }
                ],
                "requestBody": json_body("#/components/schemas/TransactionalTemplateUpsertRequest"),
                "responses": bearer_responses(
                    json_response("Transactional template", "#/components/schemas/TransactionalTemplateUpsertResponse")
                ),
            },
        },
        "/api/transactional/messages/{message_id}": {
            "get": {
                "tags": ["Transactional"],
                "summary": "Get transactional message status",
                "description": "Returns the current status and event timeline for a transactional message created by the authenticated client.",
                "security": [{"BearerAuth": []}],
                "parameters": [
                    {
                        "name": "message_id",
                        "in": "path",
                        "required": True,
                        "schema": {"type": "integer", "minimum": 1},
                    }
                ],
                "responses": bearer_responses(
                    json_response(
                        "Transactional message status",
                        "#/components/schemas/TransactionalMessageStatusResponse",
                    )
                )
                | {"404": {"$ref": "#/components/responses/ValidationError"}},
            }
        },
        "/t/o/{tracking_token}.gif": {
            "get": {
                "tags": ["Public"],
                "summary": "Open tracking pixel",
                "parameters": [TRACKING_PARAM],
                "responses": {"200": {"description": "Transparent GIF"}, "404": {"description": "Transparent GIF"}},
            }
        },
        "/t/c/{tracking_token}": {
            "get": {
                "tags": ["Public"],
                "summary": "Click tracking redirect",
                "parameters": [
                    TRACKING_PARAM,
                    {"name": "u", "in": "query", "required": True, "schema": {"type": "string", "format": "uri"}},
                    {
                        "name": "s",
                        "in": "query",
                        "required": False,
                        "schema": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                        "description": "HMAC signature generated with the destination for links sent after 2026-11-10.",
                    },
                ],
                "responses": {
                    "302": {"description": "Redirects to destination URL"},
                    "400": {"$ref": "#/components/responses/ValidationError"},
                },
            }
        },
        "/unsubscribe/{unsubscribe_token}": {
            "get": {
                "tags": ["Public"],
                "summary": "Render unsubscribe form",
                "parameters": [UNSUBSCRIBE_PARAM],
                "responses": {"200": {"description": "HTML form"}, "404": {"description": "HTML not found"}},
            },
            "post": {
                "tags": ["Public"],
                "summary": "Apply unsubscribe",
                "parameters": [UNSUBSCRIBE_PARAM],
                "responses": {
                    "200": {"description": "HTML confirmation"},
                    "400": {"description": "HTML validation error"},
                },
            },
        },
        "/webhooks/ses": {
            "post": {
                "tags": ["Provider"],
                "summary": "SES/SNS webhook ingress",
                "description": "Provider ingress for Amazon SES notification messages. Requests are validated as SNS messages by the webhook service.",
                "requestBody": {"required": True, "content": {"application/json": {"schema": {"type": "object"}}}},
                "responses": {
                    "200": json_response("Webhook accepted"),
                    "400": {"$ref": "#/components/responses/ValidationError"},
                    "403": json_response("SNS signature rejected"),
                },
            }
        },
        "/api/tasks": {
            "post": {
                "tags": ["Tasks"],
                "summary": "Submit task",
                "description": "Queues one background task. Every submission carries a client idempotency key: replaying the same key returns the original task, and reusing it for different work is a 409. Submissions participate in the transaction that caused them.",
                "security": [{"BearerAuth": []}],
                "requestBody": json_body("#/components/schemas/TaskSubmitRequest"),
                "responses": bearer_responses(
                    json_response("Task state", "#/components/schemas/Task"), accepted=True
                ),
            },
            "get": {
                "tags": ["Tasks"],
                "summary": "List tasks",
                "description": "Newest first, cursor-paged. With no query the response is the same capped list of the most recent tasks a client has always received; the cursor is what makes the rest reachable. Filters narrow within the authenticated client and never widen past it.",
                "security": [{"BearerAuth": []}],
                "parameters": TASK_QUERY_PARAMS,
                "responses": bearer_responses(
                    json_response("Task page", "#/components/schemas/TaskListResponse")
                ),
            },
        },
        "/api/tasks/{task_id}": {
            "get": {
                "tags": ["Tasks"],
                "summary": "Get task",
                "description": "Returns status, attempt count, the recorded HTTP response for webhook deliveries, and the plain-data result.",
                "security": [{"BearerAuth": []}],
                "parameters": [TASK_ID_PARAM],
                "responses": (
                    bearer_responses(json_response("Task state", "#/components/schemas/Task"))
                    | {"404": {"$ref": "#/components/responses/ValidationError"}}
                ),
            }
        },
        "/api/tasks/{task_id}/complete": {
            "post": {
                "tags": ["Tasks"],
                "summary": "Complete leased task",
                "description": "Resolves a task the receiver acknowledged with 202. Repeating the same resolution is an idempotent 200; a finished task answered the other way is a 409.",
                "security": [{"BearerAuth": []}],
                "parameters": [TASK_ID_PARAM],
                "requestBody": json_body("#/components/schemas/TaskCompleteRequest", required=False),
                "responses": (
                    bearer_responses(json_response("Task state", "#/components/schemas/Task"))
                    | {"409": {"$ref": "#/components/responses/ValidationError"}}
                ),
            }
        },
        "/api/tasks/{task_id}/fail": {
            "post": {
                "tags": ["Tasks"],
                "summary": "Fail leased task",
                "description": "Resolves a leased task as failed. retryable=true asks Relay to redeliver while attempts remain, because the receiver has not yet run out of them.",
                "security": [{"BearerAuth": []}],
                "parameters": [TASK_ID_PARAM],
                "requestBody": json_body("#/components/schemas/TaskFailRequest", required=False),
                "responses": (
                    bearer_responses(json_response("Task state", "#/components/schemas/Task"))
                    | {"409": {"$ref": "#/components/responses/ValidationError"}}
                ),
            }
        },
        "/api/schedules": {
            "post": {
                "tags": ["Schedules"],
                "summary": "Upsert schedule",
                "description": "Creates or updates one recurring schedule by name. The cron expression is evaluated in the schedule's own timezone, so a daily 09:00 firing keeps meaning 09:00 local across a daylight-saving change.",
                "security": [{"BearerAuth": []}],
                "requestBody": json_body("#/components/schemas/ScheduleUpsertRequest"),
                "responses": bearer_responses(
                    json_response("Schedule state", "#/components/schemas/Schedule")
                ),
            },
            "get": {
                "tags": ["Schedules"],
                "summary": "List schedules",
                "security": [{"BearerAuth": []}],
                "responses": bearer_responses(
                    json_response("Schedule list", "#/components/schemas/ScheduleListResponse")
                ),
            },
        },
        "/api/schedules/{schedule_id}": {
            "get": {
                "tags": ["Schedules"],
                "summary": "Get schedule",
                "security": [{"BearerAuth": []}],
                "parameters": [SCHEDULE_ID_PARAM],
                "responses": (
                    bearer_responses(json_response("Schedule state", "#/components/schemas/Schedule"))
                    | {"404": {"$ref": "#/components/responses/ValidationError"}}
                ),
            },
            "delete": {
                "tags": ["Schedules"],
                "summary": "Pause schedule",
                "description": "Pauses future submissions. Already queued or running work is not cancelled, and deleting is not deleting: the record stays so its history stays readable.",
                "security": [{"BearerAuth": []}],
                "parameters": [SCHEDULE_ID_PARAM],
                "responses": bearer_responses(
                    json_response("Schedule state", "#/components/schemas/Schedule")
                ),
            },
        },
    },
    "components": {
        "securitySchemes": {
            "BearerAuth": {
                "type": "http",
                "scheme": "bearer",
                "bearerFormat": "Datamailer client API key",
            }
        },
        "responses": {
            "Unauthorized": json_response("Authentication failed", "#/components/schemas/ErrorResponse"),
            "Forbidden": json_response("Scope forbidden", "#/components/schemas/ErrorResponse"),
            "ValidationError": json_response("Validation error", "#/components/schemas/ErrorResponse"),
            "MethodNotAllowed": json_response("Method not allowed", "#/components/schemas/ErrorResponse"),
        },
        "schemas": {
            "ErrorResponse": {
                "type": "object",
                "required": ["error"],
                "properties": {
                    "error": {
                        "type": "object",
                        "properties": {
                            "code": {"type": "string"},
                            "message": {"type": "string"},
                            "fields": {"type": "object"},
                            "allowed_methods": {"type": "array", "items": {"type": "string"}},
                        },
                    }
                },
            },
            "SubscriptionStatus": {"type": "string", "enum": [choice.value for choice in SubscriptionStatus]},
            "EmailValidationStatus": {"type": "string", "enum": [choice.value for choice in EmailValidationStatus]},
            "ScopedMutationRequest": {
                "type": "object",
                "required": ["audience", "client"],
                "properties": {"audience": {"type": "string"}, "client": {"type": "string"}},
            },
            "CampaignStatus": {"type": "string", "enum": [choice.value for choice in CampaignStatus]},
            "CampaignUpsertRequest": {
                "allOf": [
                    {"$ref": "#/components/schemas/ScopedMutationRequest"},
                    {
                        "type": "object",
                        "required": ["subject"],
                        "properties": {
                            "subject": {"type": "string", "maxLength": 255},
                            "preview_text": {"type": "string", "maxLength": 255},
                            "html_body": {"type": "string"},
                            "text_body": {"type": "string"},
                            "unsubscribe_url_template": {"type": "string", "maxLength": 500,
                                                         "description": "Optional sender-owned unsubscribe URL: https, with exactly one {token} placeholder. When set, the body link and the List-Unsubscribe / List-Unsubscribe-Post headers point there instead of Relay's /unsubscribe page; the sender's endpoint must apply the unsubscribe (e.g. by forwarding the recipient value to Relay's public one-click POST)."},
                            "scheduled_at": {"type": ["string", "null"], "format": "date-time",
                                             "description": "Future dispatch time with an explicit UTC offset. Queue confirms the schedule; recipients are selected at dispatch time."},
                            "category_tag": {"type": "string", "maxLength": 80},
                            "recipient_list_key": {"type": "string", "maxLength": 255},
                            "include_tags": {"type": "array", "items": {"type": "string"}},
                            "exclude_tags": {"type": "array", "items": {"type": "string"}},
                            "metadata": {"type": "object"},
                        },
                    },
                ]
            },
            "Campaign": {
                "type": "object",
                "properties": {
                    "external_key": {"type": "string"},
                    "audience": {"type": "string"},
                    "client": {"type": "string"},
                    "subject": {"type": "string"},
                    "preview_text": {"type": "string"},
                    "html_body": {"type": "string"},
                    "text_body": {"type": "string"},
                    "status": {"$ref": "#/components/schemas/CampaignStatus"},
                    "scheduled_at": {"type": ["string", "null"], "format": "date-time"},
                    "sent_at": {"type": ["string", "null"], "format": "date-time"},
                    "send_halted_at": {"type": ["string", "null"], "format": "date-time"},
                    "send_halt_reason": {"type": "string"},
                    "send_halted": {"type": "boolean"},
                    "category_tag": {"type": "string"},
                    "recipient_list_key": {"type": "string"},
                    "include_tags": {"type": "array", "items": {"type": "string"}},
                    "exclude_tags": {"type": "array", "items": {"type": "string"}},
                    "metadata": {"type": "object"},
                    "recipient_count": {"type": "integer"},
                    "sent_count": {"type": "integer"},
                    "skipped_count": {"type": "integer"},
                    "delivered_count": {"type": "integer"},
                    "unique_open_count": {"type": "integer"},
                    "open_count": {"type": "integer"},
                    "unique_click_count": {"type": "integer"},
                    "click_count": {"type": "integer"},
                    "unsubscribe_count": {"type": "integer"},
                    "bounce_count": {"type": "integer"},
                    "complaint_count": {"type": "integer"},
                    "created_at": {"type": "string", "format": "date-time"},
                    "updated_at": {"type": "string", "format": "date-time"},
                },
            },
            "CampaignSummary": {
                "type": "object",
                "properties": {
                    "external_key": {"type": "string"},
                    "audience": {"type": "string"},
                    "client": {"type": "string"},
                    "subject": {"type": "string"},
                    "preview_text": {"type": "string"},
                    "status": {"$ref": "#/components/schemas/CampaignStatus"},
                    "scheduled_at": {"type": ["string", "null"], "format": "date-time"},
                    "sent_at": {"type": ["string", "null"], "format": "date-time"},
                    "send_halted_at": {"type": ["string", "null"], "format": "date-time"},
                    "send_halt_reason": {"type": "string"},
                    "send_halted": {"type": "boolean"},
                    "category_tag": {"type": "string"},
                    "recipient_list_key": {"type": "string"},
                    "include_tags": {"type": "array", "items": {"type": "string"}},
                    "exclude_tags": {"type": "array", "items": {"type": "string"}},
                    "metadata": {"type": "object"},
                    "recipient_count": {"type": "integer"},
                    "sent_count": {"type": "integer"},
                    "skipped_count": {"type": "integer"},
                    "pending_count": {"type": "integer"},
                    "delivered_count": {"type": "integer"},
                    "unique_open_count": {"type": "integer"},
                    "open_count": {"type": "integer"},
                    "unique_click_count": {"type": "integer"},
                    "click_count": {"type": "integer"},
                    "unsubscribe_count": {"type": "integer"},
                    "bounce_count": {"type": "integer"},
                    "complaint_count": {"type": "integer"},
                    "created_at": {"type": "string", "format": "date-time"},
                    "updated_at": {"type": "string", "format": "date-time"},
                },
            },
            "CampaignListResponse": {
                "type": "object",
                "required": ["campaigns", "total", "limit", "offset"],
                "properties": {
                    "campaigns": {
                        "type": "array",
                        "items": {"$ref": "#/components/schemas/CampaignSummary"},
                    },
                    "total": {"type": "integer", "minimum": 0},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 200},
                    "offset": {"type": "integer", "minimum": 0},
                },
            },
            "CampaignResponse": {
                "type": "object",
                "properties": {"campaign": {"$ref": "#/components/schemas/Campaign"}},
            },
            "CampaignLinkClickStats": {
                "type": "object",
                "required": ["url", "total_clicks", "unique_clickers"],
                "properties": {
                    "url": {"type": "string", "format": "uri"},
                    "total_clicks": {"type": "integer", "minimum": 0},
                    "unique_clickers": {"type": "integer", "minimum": 0},
                },
            },
            "CampaignLinksResponse": {
                "type": "object",
                "required": ["campaign", "links"],
                "properties": {
                    "campaign": {"type": "string"},
                    "links": {
                        "type": "array",
                        "items": {"$ref": "#/components/schemas/CampaignLinkClickStats"},
                    },
                },
            },
            "CampaignUpsertResponse": {
                "type": "object",
                "properties": {
                    "campaign": {"$ref": "#/components/schemas/Campaign"},
                    "created": {"type": "boolean"},
                },
            },
            "CampaignQueueResponse": {
                "type": "object",
                "properties": {
                    "campaign": {"$ref": "#/components/schemas/Campaign"},
                    "queued": {"type": "boolean"},
                    "scheduled": {"type": "boolean", "description": "True when dispatch is waiting for scheduled_at; no audience snapshot or send has happened."},
                    "batch_count": {"type": "integer"},
                    "recipient_count": {"type": "integer"},
                    "skipped_count": {"type": "integer"},
                },
            },
            "CampaignCancelResponse": {
                "type": "object",
                "properties": {
                    "campaign": {"$ref": "#/components/schemas/Campaign"},
                    "cancelled": {"type": "boolean"},
                    "skipped_count": {"type": "integer"},
                },
            },
            "CampaignPauseResponse": {
                "type": "object",
                "properties": {
                    "campaign": {"$ref": "#/components/schemas/Campaign"},
                    "paused": {"type": "boolean"},
                },
            },
            "CampaignResumeResponse": {
                "type": "object",
                "properties": {
                    "campaign": {"$ref": "#/components/schemas/Campaign"},
                    "resumed": {"type": "boolean"},
                    "batch_count": {"type": "integer"},
                    "recipient_count": {"type": "integer"},
                },
            },
            "CampaignStopResponse": {
                "type": "object",
                "properties": {
                    "campaign": {"$ref": "#/components/schemas/Campaign"},
                    "stopped": {"type": "boolean"},
                },
            },
            "CampaignPreview": {
                "type": "object",
                "properties": {
                    "subject": {"type": "string"},
                    "preview_text": {"type": "string"},
                    "html_body": {"type": "string"},
                    "text_body": {"type": "string"},
                },
            },
            "CampaignPreviewResponse": {
                "type": "object",
                "properties": {
                    "campaign": {"$ref": "#/components/schemas/Campaign"},
                    "preview": {"$ref": "#/components/schemas/CampaignPreview"},
                },
            },
            "CampaignTestSendRequest": {
                "allOf": [
                    {"$ref": "#/components/schemas/ScopedMutationRequest"},
                    {
                        "type": "object",
                        "required": ["emails"],
                        "properties": {
                            "emails": {
                                "type": "array",
                                "items": {"type": "string", "format": "email"},
                                "minItems": 1,
                                "maxItems": 25,
                            }
                        },
                    },
                ]
            },
            "CampaignTestSendResponse": {
                "type": "object",
                "properties": {
                    "campaign": {"$ref": "#/components/schemas/Campaign"},
                    "sent_count": {"type": "integer"},
                    "recipients": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "email": {"type": "string", "format": "email"},
                                "message_id": {"type": "string"},
                            },
                        },
                    },
                },
            },
            "CampaignRecipientStatus": {
                "type": "string",
                "enum": [choice.value for choice in CampaignRecipientStatus],
            },
            "CampaignRecipient": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "email": {"type": "string", "format": "email"},
                    "status": {"$ref": "#/components/schemas/CampaignRecipientStatus"},
                    "skip_reason": {"type": "string"},
                    "sent_at": {"type": ["string", "null"], "format": "date-time"},
                    "delivered_at": {"type": ["string", "null"], "format": "date-time"},
                    "first_opened_at": {"type": ["string", "null"], "format": "date-time"},
                    "first_clicked_at": {"type": ["string", "null"], "format": "date-time"},
                    "open_count": {"type": "integer"},
                    "click_count": {"type": "integer"},
                    "ses_message_id": {"type": "string"},
                    "last_error": {"type": "string"},
                    "created_at": {"type": "string", "format": "date-time"},
                    "updated_at": {"type": "string", "format": "date-time"},
                },
            },
            "CampaignRecipientListResponse": {
                "type": "object",
                "properties": {
                    "campaign": {"$ref": "#/components/schemas/Campaign"},
                    "count": {"type": "integer"},
                    "status_counts": {
                        "type": "object",
                        "additionalProperties": {"type": "integer"},
                    },
                    "recipients": {
                        "type": "array",
                        "items": {"$ref": "#/components/schemas/CampaignRecipient"},
                    },
                },
            },
            "CampaignRecountResponse": {
                "type": "object",
                "properties": {
                    "campaign": {"$ref": "#/components/schemas/Campaign"},
                    "total_candidates": {"type": "integer"},
                    "tag_filtered_count": {"type": "integer"},
                    "recipient_count": {"type": "integer"},
                    "skipped_count": {"type": "integer"},
                    "skip_reason_counts": {
                        "type": "object",
                        "additionalProperties": {"type": "integer"},
                    },
                },
            },
            "CampaignRetryResponse": {
                "type": "object",
                "properties": {
                    "campaign": {"$ref": "#/components/schemas/Campaign"},
                    "recipient": {"$ref": "#/components/schemas/CampaignRecipient"},
                    "retried": {"type": "boolean"},
                },
            },
            "RecipientListType": {"type": "string", "enum": [choice.value for choice in RecipientListType]},
            "RecipientListImportJobStatus": {
                "type": "string",
                "enum": [choice.value for choice in RecipientListImportJobStatus],
            },
            "RecipientListInput": {
                "type": "object",
                "properties": {
                    "type": {"$ref": "#/components/schemas/RecipientListType"},
                    "name": {"type": "string"},
                    "metadata": {"type": "object"},
                },
            },
            "RecipientListMemberInput": {
                "type": "object",
                "required": ["email"],
                "properties": {
                    "source_object_key": {"type": "string"},
                    "email": {"type": "string", "format": "email"},
                    "status": {"type": "string", "enum": ["active", "removed"]},
                    "metadata": {"type": "object"},
                },
            },
            "RecipientListUpsertRequest": {
                "allOf": [
                    {"$ref": "#/components/schemas/ScopedMutationRequest"},
                    {"$ref": "#/components/schemas/RecipientListInput"},
                ]
            },
            "RecipientListMemberUpsertRequest": {
                "allOf": [
                    {"$ref": "#/components/schemas/ScopedMutationRequest"},
                    {
                        "type": "object",
                        "properties": {
                            "list": {"$ref": "#/components/schemas/RecipientListInput"},
                            "member": {"$ref": "#/components/schemas/RecipientListMemberInput"},
                        },
                    },
                ]
            },
            "RecipientListBulkUpsertRequest": {
                "allOf": [
                    {"$ref": "#/components/schemas/ScopedMutationRequest"},
                    {
                        "type": "object",
                        "required": ["members"],
                        "properties": {
                            "list": {"$ref": "#/components/schemas/RecipientListInput"},
                            "members": {
                                "type": "array",
                                "items": {"$ref": "#/components/schemas/RecipientListMemberInput"},
                            },
                        },
                    },
                ]
            },
            "RecipientListBulkRemoveRequest": {
                "allOf": [
                    {"$ref": "#/components/schemas/ScopedMutationRequest"},
                    {
                        "type": "object",
                        "required": ["source_object_keys"],
                        "properties": {
                            "source_object_keys": {
                                "type": "array",
                                "minItems": 1,
                                "maxItems": 100,
                                "items": {"type": "string", "maxLength": 255},
                            },
                        },
                    },
                ]
            },
            "RecipientListReconcileRequest": {
                "allOf": [
                    {"$ref": "#/components/schemas/RecipientListBulkUpsertRequest"},
                    {
                        "type": "object",
                        "properties": {
                            "dry_run": {"type": "boolean"},
                            "remove_absent": {"type": "boolean"},
                        },
                    },
                ]
            },
            "RecipientListImportRequest": {
                "allOf": [
                    {"$ref": "#/components/schemas/ScopedMutationRequest"},
                    {
                        "type": "object",
                        "required": ["source_url"],
                        "properties": {
                            "source_url": {"type": "string", "format": "uri"},
                            "idempotency_key": {"type": "string", "maxLength": 255},
                            "list": {"$ref": "#/components/schemas/RecipientListInput"},
                            "remove_absent": {"type": "boolean"},
                        },
                    },
                ]
            },
            "RecipientListTransactionalSendRequest": {
                "allOf": [
                    {"$ref": "#/components/schemas/ScopedMutationRequest"},
                    {
                        "type": "object",
                        "required": ["template_key", "idempotency_key"],
                        "properties": {
                            "template_key": {"type": "string"},
                            "idempotency_key": {"type": "string"},
                            "category_tag": {"type": "string"},
                            "context": {"type": "object"},
                            "metadata": {"type": "object"},
                            "list": {"$ref": "#/components/schemas/RecipientListInput"},
                            "members": {
                                "type": "array",
                                "items": {"$ref": "#/components/schemas/RecipientListMemberInput"},
                            },
                            "member_sync": {
                                "type": "string",
                                "enum": ["reconcile", "upsert"],
                                "default": "reconcile",
                            },
                            "remove_absent_members": {
                                "type": "boolean",
                                "default": True,
                            },
                            "from_email": {"type": "string"},
                            "reply_to": {"type": "string", "format": "email"},
                            "cc": {
                                "type": "array",
                                "items": {"type": "string", "format": "email"},
                            },
                            "bcc": {
                                "type": "array",
                                "items": {"type": "string", "format": "email"},
                            },
                            "headers": {
                                "type": "object",
                                "additionalProperties": {"type": "string"},
                                "description": "Optional custom non-address message headers.",
                            },
                            "message_parts": {
                                "type": "array",
                                "items": {"$ref": "#/components/schemas/StructuredMessagePart"},
                            },
                        },
                    },
                ]
            },
            "TransientRecipientListTransactionalSendRequest": {
                "allOf": [
                    {"$ref": "#/components/schemas/ScopedMutationRequest"},
                    {
                        "type": "object",
                        "required": ["template_key", "idempotency_key", "members"],
                        "properties": {
                            "template_key": {"type": "string"},
                            "idempotency_key": {"type": "string"},
                            "category_tag": {"type": "string"},
                            "context": {"type": "object"},
                            "metadata": {"type": "object"},
                            "list": {
                                "type": "object",
                                "properties": {
                                    "key": {"type": "string"},
                                    "name": {"type": "string"},
                                    "metadata": {"type": "object"},
                                },
                            },
                            "members": {
                                "type": "array",
                                "items": {"$ref": "#/components/schemas/RecipientListMemberInput"},
                            },
                            "from_email": {"type": "string"},
                            "reply_to": {"type": "string", "format": "email"},
                            "cc": {
                                "type": "array",
                                "items": {"type": "string", "format": "email"},
                            },
                            "bcc": {
                                "type": "array",
                                "items": {"type": "string", "format": "email"},
                            },
                            "headers": {
                                "type": "object",
                                "additionalProperties": {"type": "string"},
                                "description": "Optional custom non-address message headers.",
                            },
                            "message_parts": {
                                "type": "array",
                                "items": {"$ref": "#/components/schemas/StructuredMessagePart"},
                            },
                        },
                    },
                ]
            },
            "TagWelcomeSendRequest": {
                "allOf": [
                    {"$ref": "#/components/schemas/ScopedMutationRequest"},
                    {
                        "type": "object",
                        "required": ["tag", "template_key", "idempotency_key"],
                        "properties": {
                            "tag": {"type": "string"},
                            "template_key": {"type": "string"},
                            "idempotency_key": {"type": "string"},
                            "category_tag": {"type": "string"},
                            "context": {"type": "object"},
                            "metadata": {"type": "object"},
                            "from_email": {"type": "string"},
                            "add_tag": {"type": "boolean", "default": True},
                            "emails": {
                                "type": "array",
                                "items": {"type": "string", "format": "email"},
                                "description": "New or existing addresses to tag and welcome (max 100). Omit both emails and contact_ids to welcome the whole tagged cohort.",
                            },
                            "contact_ids": {
                                "type": "array",
                                "items": {"type": "integer"},
                                "description": "Existing contact ids visible to the authenticated client scope (max 1000). Mutually exclusive with emails.",
                            },
                        },
                    },
                ]
            },
            "ContactUpsertRequest": {
                "allOf": [
                    {"$ref": "#/components/schemas/ScopedMutationRequest"},
                    {
                        "type": "object",
                        "required": ["email"],
                        "properties": {
                            "email": {"type": "string", "format": "email"},
                            "tags": {"type": "array", "items": {"type": "string"}},
                            "status": {"$ref": "#/components/schemas/SubscriptionStatus"},
                            "verified": {"type": "boolean"},
                            "email_validation": {"$ref": "#/components/schemas/EmailValidationInput"},
                            "suppression": {"$ref": "#/components/schemas/SuppressionFlags"},
                        },
                    },
                ]
            },
            "CanonicalCategory": {
                "type": "string",
                "enum": ["newsletter", "events", "courses", "product", "transactional"],
                "description": (
                    "Canonical preference category. The transactional category is always on: it cannot "
                    "be opted out and a send tagged with it is never suppressed."
                ),
            },
            "SubscribeRequest": {
                "allOf": [
                    {"$ref": "#/components/schemas/ContactUpsertRequest"},
                    {
                        "type": "object",
                        "properties": {
                            "tags": {"type": "array", "items": {"type": "string"}},
                            "category": {"$ref": "#/components/schemas/CanonicalCategory"},
                        },
                    },
                ]
            },
            "UnsubscribeRequest": {
                "allOf": [
                    {"$ref": "#/components/schemas/ScopedMutationRequest"},
                    {
                        "type": "object",
                        "required": ["email", "scope"],
                        "properties": {
                            "email": {"type": "string", "format": "email"},
                            "scope": {"type": "string", "enum": ["client", "audience", "global"]},
                            "reason": {"type": "string"},
                            "category": {"$ref": "#/components/schemas/CanonicalCategory"},
                        },
                    },
                ]
            },
            "CategoryVerificationRequest": {
                "allOf": [
                    {"$ref": "#/components/schemas/ScopedMutationRequest"},
                    {
                        "type": "object",
                        "required": ["email", "category", "template_key"],
                        "properties": {
                            "email": {"type": "string", "format": "email"},
                            "category": {
                                "allOf": [{"$ref": "#/components/schemas/CanonicalCategory"}],
                                "description": "Canonical category to verify. Never transactional.",
                            },
                            "template_key": {
                                "type": "string",
                                "description": "Transactional template owned by the authenticated client.",
                            },
                        },
                    },
                ]
            },
            "CategoryVerificationResponse": {
                "type": "object",
                "properties": {
                    "status": {"type": "string"},
                    "email": {"type": "string", "format": "email"},
                    "audience": {"type": "string"},
                    "client": {"type": "string"},
                    "category": {"type": "string"},
                    "template_key": {"type": "string"},
                },
            },
            "CategoryConfirmRequest": {
                "type": "object",
                "required": ["token"],
                "properties": {
                    "token": {
                        "type": "string",
                        "description": "Opaque, signed, expiring value copied from the confirm_url query parameter.",
                    },
                },
            },
            "CategoryConfirmResponse": {
                "type": "object",
                "properties": {
                    "email": {"type": "string", "format": "email"},
                    "audience": {"type": "string"},
                    "client": {"type": "string"},
                    "category": {"$ref": "#/components/schemas/CategoryPreference"},
                },
            },
            "TagReplaceRequest": {
                "allOf": [
                    {"$ref": "#/components/schemas/ScopedMutationRequest"},
                    {
                        "type": "object",
                        "required": ["tags"],
                        "properties": {"tags": {"type": "array", "items": {"type": "string"}}},
                    },
                ]
            },
            "VerificationRequest": {
                "allOf": [
                    {"$ref": "#/components/schemas/ScopedMutationRequest"},
                    {
                        "type": "object",
                        "required": ["verified"],
                        "properties": {
                            "verified": {"type": "boolean"},
                            "verified_at": {"type": "string", "format": "date-time"},
                        },
                    },
                ]
            },
            "ValidationRequest": {
                "allOf": [
                    {"$ref": "#/components/schemas/ScopedMutationRequest"},
                    {
                        "type": "object",
                        "required": ["status"],
                        "properties": {
                            "status": {"$ref": "#/components/schemas/EmailValidationStatus"},
                            "reason": {"type": "string"},
                            "validated_at": {"type": "string", "format": "date-time"},
                        },
                    },
                ]
            },
            "EmailValidationInput": {
                "type": "object",
                "properties": {
                    "status": {"$ref": "#/components/schemas/EmailValidationStatus"},
                    "reason": {"type": "string"},
                    "validated_at": {"type": "string", "format": "date-time"},
                },
            },
            "SuppressionFlags": {
                "type": "object",
                "properties": {
                    "global_unsubscribed": {"type": "boolean"},
                    "hard_bounced": {"type": "boolean"},
                    "complained": {"type": "boolean"},
                },
            },
            "SuppressionRequest": {
                "allOf": [
                    {"$ref": "#/components/schemas/ScopedMutationRequest"},
                    {
                        "type": "object",
                        "properties": {
                            "global_unsubscribed": {"type": "boolean"},
                            "hard_bounced": {"type": "boolean"},
                            "complained": {"type": "boolean"},
                            "reason": {"type": "string"},
                        },
                    },
                ]
            },
            "BulkImportRequest": {
                "type": "object",
                "required": ["contacts"],
                "properties": {
                    "audience": {"type": "string"},
                    "client": {"type": "string"},
                    "dry_run": {"type": "boolean", "description": "Validate and report would-create/update actions."},
                    "idempotency_key": {"type": "string", "description": "Echoed for client-side run correlation."},
                    "contacts": {"type": "array", "items": {"$ref": "#/components/schemas/ContactUpsertRequest"}},
                },
            },
            "CsvImportUpload": {
                "type": "object",
                "required": ["file"],
                "properties": {
                    "file": {"type": "string", "format": "binary"},
                    "audience": {"type": "string"},
                    "client": {"type": "string"},
                    "dry_run": {"type": "boolean"},
                    "idempotency_key": {"type": "string"},
                },
            },
            "CsvImportJson": {
                "type": "object",
                "required": ["csv"],
                "properties": {
                    "csv": {"type": "string"},
                    "audience": {"type": "string"},
                    "client": {"type": "string"},
                    "dry_run": {"type": "boolean"},
                    "idempotency_key": {"type": "string"},
                },
            },
            "ContactStatus": {
                "type": "object",
                "properties": {
                    "contact_id": {"type": ["integer", "null"]},
                    "email": {"type": "string"},
                    "exists": {"type": "boolean"},
                    "verified": {"type": "boolean"},
                    "verified_at": {"type": ["string", "null"], "format": "date-time"},
                    "email_validation": {"$ref": "#/components/schemas/EmailValidationState"},
                    "global_unsubscribed": {"type": "boolean"},
                    "hard_bounced": {"type": "boolean"},
                    "complained": {"type": "boolean"},
                    "can_send_marketing": {"type": "boolean"},
                    "can_send_transactional": {"type": "boolean"},
                    "audience": {"$ref": "#/components/schemas/SubscriptionState"},
                    "client": {"$ref": "#/components/schemas/SubscriptionState"},
                },
            },
            "Contact": {
                "allOf": [
                    {"$ref": "#/components/schemas/ContactStatus"},
                    {"type": "object", "properties": {"tags": {"type": "array", "items": {"type": "string"}}}},
                ]
            },
            "ContactEraseRequest": {
                "allOf": [
                    {"$ref": "#/components/schemas/ScopedMutationRequest"},
                    {
                        "type": "object",
                        "required": ["email"],
                        "properties": {"email": {"type": "string", "format": "email"}},
                    },
                ]
            },
            "ContactEraseResponse": {
                "type": "object",
                "properties": {
                    "email": {"type": "string", "format": "email"},
                    "erased": {"type": "boolean"},
                    "contact_id": {"type": ["integer", "null"]},
                    "counts": {"type": "object", "additionalProperties": {"type": "integer"}},
                },
            },
            "CategoryPreference": {
                "type": "object",
                "properties": {
                    "tag": {"type": "string"},
                    "label": {"type": "string"},
                    "enabled": {"type": "boolean"},
                },
            },
            "CategoryPreferencesUpdateRequest": {
                "allOf": [
                    {"$ref": "#/components/schemas/ScopedMutationRequest"},
                    {
                        "type": "object",
                        "required": ["email", "categories"],
                        "properties": {
                            "email": {"type": "string", "format": "email"},
                            "categories": {
                                "type": "array",
                                "items": {"$ref": "#/components/schemas/CategoryPreference"},
                            },
                        },
                    },
                ]
            },
            "CategoryPreferencesResponse": {
                "type": "object",
                "properties": {
                    "email": {"type": "string", "format": "email"},
                    "audience": {"type": "string"},
                    "client": {"type": "string"},
                    "categories": {
                        "type": "array",
                        "items": {"$ref": "#/components/schemas/CategoryPreference"},
                    },
                    "global_unsubscribed": {"type": "boolean"},
                    "audience_unsubscribed": {"type": "boolean"},
                    "client_unsubscribed": {"type": "boolean"},
                    "suppressed": {"type": "boolean"},
                    "suppression_reasons": {"type": "array", "items": {"type": "string"}},
                },
            },
            "CategoryPreferencesBatchRequest": {
                "type": "object",
                "required": ["audience", "client", "emails"],
                "properties": {
                    "audience": {"type": "string"},
                    "client": {"type": "string"},
                    "emails": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": CONTACT_PREFERENCE_BATCH_MAX_EMAILS,
                        "items": {"type": "string", "format": "email"},
                    },
                    "category_tags": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": CONTACT_PREFERENCE_BATCH_MAX_TAGS,
                        "items": {"type": "string", "minLength": 1, "maxLength": 80},
                        "default": ["newsletter"],
                    },
                },
            },
            "CategoryPreferencesBatchResponse": {
                "type": "object",
                "required": ["results"],
                "properties": {
                    "results": {
                        "type": "array",
                        "items": {"$ref": "#/components/schemas/CategoryPreferencesResponse"},
                    },
                },
            },
            "RecipientList": {
                "type": "object",
                "properties": {
                    "key": {"type": "string"},
                    "type": {"$ref": "#/components/schemas/RecipientListType"},
                    "name": {"type": "string"},
                    "audience": {"type": "string"},
                    "client": {"type": "string"},
                    "metadata": {"type": "object"},
                    "member_count": {"type": "integer"},
                    "active_member_count": {"type": "integer"},
                    "last_reconciled_at": {"type": ["string", "null"], "format": "date-time"},
                    "created_at": {"type": ["string", "null"], "format": "date-time"},
                    "updated_at": {"type": ["string", "null"], "format": "date-time"},
                },
            },
            "RecipientListMember": {
                "type": "object",
                "properties": {
                    "source_object_key": {"type": "string"},
                    "email": {"type": "string", "format": "email"},
                    "contact_id": {"type": "integer"},
                    "status": {"type": "string", "enum": ["active", "removed"]},
                    "active": {"type": "boolean"},
                    "removed_at": {"type": ["string", "null"], "format": "date-time"},
                    "metadata": {"type": "object"},
                    "created_at": {"type": "string", "format": "date-time"},
                    "updated_at": {"type": "string", "format": "date-time"},
                },
            },
            "RecipientListResponse": {
                "type": "object",
                "properties": {"recipient_list": {"$ref": "#/components/schemas/RecipientList"}},
            },
            "RecipientListMembersResponse": {
                "type": "object",
                "properties": {
                    "recipient_list": {"$ref": "#/components/schemas/RecipientList"},
                    "members": {
                        "type": "array",
                        "items": {"$ref": "#/components/schemas/RecipientListMember"},
                    },
                    "count": {"type": "integer"},
                    "has_more": {"type": "boolean"},
                },
            },
            "RecipientListUpsertResponse": {
                "type": "object",
                "properties": {
                    "recipient_list": {"$ref": "#/components/schemas/RecipientList"},
                    "created": {"type": "boolean"},
                },
            },
            "RecipientListMemberUpsertResponse": {
                "type": "object",
                "properties": {
                    "recipient_list": {"$ref": "#/components/schemas/RecipientList"},
                    "member": {"$ref": "#/components/schemas/RecipientListMember"},
                    "created": {"type": "boolean"},
                },
            },
            "RecipientListMemberRemoveResponse": {
                "type": "object",
                "properties": {
                    "recipient_list": {"$ref": "#/components/schemas/RecipientList"},
                    "member": {"$ref": "#/components/schemas/RecipientListMember"},
                    "removed": {"type": "boolean"},
                },
            },
            "RecipientListBulkUpsertResponse": {
                "type": "object",
                "properties": {
                    "recipient_list": {"$ref": "#/components/schemas/RecipientList"},
                    "created_count": {"type": "integer"},
                    "updated_count": {"type": "integer"},
                },
            },
            "RecipientListBulkRemoveResponse": {
                "type": "object",
                "properties": {
                    "recipient_list": {"$ref": "#/components/schemas/RecipientList"},
                    "requested_count": {"type": "integer"},
                    "unique_count": {"type": "integer"},
                    "removed_count": {"type": "integer"},
                    "already_removed_count": {"type": "integer"},
                    "absent_count": {"type": "integer"},
                    "retained_active_count": {"type": "integer"},
                },
            },
            "RecipientListReconcileResponse": {
                "type": "object",
                "properties": {
                    "recipient_list": {"$ref": "#/components/schemas/RecipientList"},
                    "dry_run": {"type": "boolean"},
                    "upsert_count": {"type": "integer"},
                    "removed_count": {"type": "integer"},
                },
            },
            "RecipientListImportJob": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "list_key": {"type": "string"},
                    "audience": {"type": "string"},
                    "client": {"type": "string"},
                    "source_url": {"type": "string", "format": "uri"},
                    "idempotency_key": {"type": "string"},
                    "status": {"$ref": "#/components/schemas/RecipientListImportJobStatus"},
                    "list": {"type": "object"},
                    "remove_absent": {"type": "boolean"},
                    "row_count": {"type": "integer"},
                    "created_count": {"type": "integer"},
                    "updated_count": {"type": "integer"},
                    "removed_count": {"type": "integer"},
                    "failed_count": {"type": "integer"},
                    "failed_rows": {"type": "array", "items": {"type": "object"}},
                    "content_sha256": {"type": "string"},
                    "error": {"type": "string"},
                    "started_at": {"type": ["string", "null"], "format": "date-time"},
                    "completed_at": {"type": ["string", "null"], "format": "date-time"},
                    "created_at": {"type": "string", "format": "date-time"},
                    "updated_at": {"type": "string", "format": "date-time"},
                    "recipient_list": {
                        "anyOf": [
                            {"$ref": "#/components/schemas/RecipientList"},
                            {"type": "null"},
                        ]
                    },
                },
            },
            "RecipientListImportJobResponse": {
                "type": "object",
                "properties": {
                    "import_job": {"$ref": "#/components/schemas/RecipientListImportJob"},
                    "created": {"type": "boolean"},
                },
            },
            "RecipientListTransactionalSendResponse": {
                "type": "object",
                "properties": {
                    "recipient_list": {
                        "type": "object",
                        "properties": {
                            "key": {"type": "string"},
                            "active_member_count": {"type": "integer"},
                        },
                    },
                    "template_key": {"type": "string"},
                    "idempotency_key": {"type": "string"},
                    "created_count": {"type": "integer"},
                    "enqueued_count": {"type": "integer"},
                    "skipped_count": {"type": "integer"},
                    "idempotent_replay_count": {"type": "integer"},
                },
            },
            "TransientRecipientListTransactionalSendResponse": {
                "type": "object",
                "properties": {
                    "transient_recipient_list": {
                        "type": "object",
                        "properties": {
                            "key": {"type": "string"},
                            "name": {"type": "string"},
                            "member_count": {"type": "integer"},
                            "active_member_count": {"type": "integer"},
                        },
                    },
                    "template_key": {"type": "string"},
                    "idempotency_key": {"type": "string"},
                    "created_count": {"type": "integer"},
                    "enqueued_count": {"type": "integer"},
                    "skipped_count": {"type": "integer"},
                    "idempotent_replay_count": {"type": "integer"},
                },
            },
            "TagWelcomeSendResponse": {
                "type": "object",
                "properties": {
                    "tag": {"type": "string"},
                    "audience": {"type": "string"},
                    "client": {"type": "string"},
                    "template_key": {"type": "string"},
                    "idempotency_key": {"type": "string"},
                    "targeted_count": {"type": "integer"},
                    "created_count": {"type": "integer"},
                    "enqueued_count": {"type": "integer"},
                    "skipped_count": {"type": "integer"},
                    "idempotent_replay_count": {"type": "integer"},
                    "not_tagged_count": {"type": "integer"},
                },
            },
            "EmailValidationState": {
                "type": "object",
                "properties": {
                    "status": {"$ref": "#/components/schemas/EmailValidationStatus"},
                    "reason": {"type": "string"},
                    "validated_at": {"type": ["string", "null"], "format": "date-time"},
                },
            },
            "SubscriptionState": {
                "type": "object",
                "properties": {
                    "slug": {"type": "string"},
                    "subscribed": {"type": "boolean"},
                    "status": {"type": ["string", "null"]},
                    "verified": {"type": "boolean"},
                    "verified_at": {"type": ["string", "null"], "format": "date-time"},
                    "unsubscribed_at": {"type": ["string", "null"], "format": "date-time"},
                    "unsubscribe_reason": {"type": "string"},
                },
            },
            "ContactListResponse": {
                "type": "object",
                "properties": {
                    "audience": {"type": "string"},
                    "client": {"type": "string"},
                    "count": {"type": "integer"},
                    "next_cursor": {"type": ["string", "null"], "description": "Pass as cursor for the next page."},
                    "contacts": {"type": "array", "items": {"$ref": "#/components/schemas/Contact"}},
                },
            },
            "ImportResult": {
                "type": "object",
                "properties": {
                    "dry_run": {"type": "boolean"},
                    "idempotency_key": {"type": "string"},
                    "counts": {"type": "object", "additionalProperties": {"type": "integer"}},
                    "results": {"type": "array", "items": {"type": "object"}, "description": "Per-item/row actions."},
                    "errors": {
                        "type": "array",
                        "items": {"type": "object"},
                        "description": "Partial item/row validation errors.",
                    },
                },
            },
            "ContactHistory": {
                "type": "object",
                "properties": {
                    "contact_id": {"type": "integer"},
                    "email": {"type": "string"},
                    "audience": {"type": "string"},
                    "client": {"type": "string"},
                    "campaign_recipients": {"type": "array", "items": {"type": "object"}},
                    "transactional_messages": {"type": "array", "items": {"type": "object"}},
                    "events": {"type": "array", "items": {"type": "object"}},
                    "next_cursor": {"type": ["string", "null"]},
                },
            },
            "Sender": {
                "type": "object",
                "required": ["id", "email"],
                "properties": {
                    "id": {"type": "string", "description": "Configured sender ID used in from_email payloads."},
                    "email": {
                        "type": "string",
                        "description": "Sender address, optionally with display name.",
                        "examples": ["DataTalks.Club Courses <courses@dtcdev.click>"],
                    },
                },
            },
            "ClientSenderPolicy": {
                "type": "object",
                "properties": {
                    "client": {"type": "object"},
                    "default_sender_id": {"type": "string"},
                    "senders": {"type": "array", "items": {"$ref": "#/components/schemas/Sender"}},
                },
            },
            "ClientSenderPolicyUpdateRequest": {
                "type": "object",
                "required": ["default_sender_id", "senders"],
                "properties": {
                    "default_sender_id": {"type": "string"},
                    "senders": {"type": "array", "items": {"$ref": "#/components/schemas/Sender"}},
                },
            },
            "TransactionalSendRequest": {
                "type": "object",
                "required": ["email", "template_key"],
                "properties": {
                    "email": {"type": "string", "format": "email"},
                    "from_email": {
                        "type": "string",
                        "description": "Optional configured sender ID, such as courses. If omitted, Datamailer uses the client's default sender ID. Raw email addresses are rejected.",
                    },
                    "reply_to": {"type": "string", "format": "email"},
                    "cc": {
                        "type": "array",
                        "items": {"type": "string", "format": "email"},
                    },
                    "bcc": {
                        "type": "array",
                        "items": {"type": "string", "format": "email"},
                    },
                    "headers": {
                        "type": "object",
                        "additionalProperties": {"type": "string"},
                        "description": "Optional custom non-address message headers.",
                    },
                    "message_parts": {
                        "type": "array",
                        "items": {"$ref": "#/components/schemas/StructuredMessagePart"},
                    },
                    "template_key": {"type": "string"},
                    "idempotency_key": {"type": "string"},
                    "category_tag": {"type": "string"},
                    "context": {"type": "object"},
                    "metadata": {"type": "object"},
                    "dry_run": {
                        "type": "boolean",
                        "default": False,
                        "description": "When true, run the full validate/render pipeline but return the rendered email inline without sending, queuing, or persisting anything. Used by end-to-end tests to mimic the production send path.",
                    },
                },
            },
            "TransactionalSendResponse": {
                "type": "object",
                "properties": {
                    "message": {"type": "object"},
                    "idempotent_replay": {"type": "boolean"},
                    "enqueued": {"type": "boolean"},
                },
            },
            "StructuredMessagePart": {
                "type": "object",
                "required": ["content_type", "content"],
                "properties": {
                    "content_type": {
                        "type": "string",
                        "examples": ["text/calendar; method=REQUEST"],
                    },
                    "content": {"type": "string"},
                    "filename": {"type": "string"},
                    "disposition": {
                        "type": "string",
                        "enum": ["attachment", "inline"],
                        "default": "attachment",
                    },
                },
            },
            "TransactionalTemplateUpsertRequest": {
                "type": "object",
                "required": ["name", "subject"],
                "properties": {
                    "name": {"type": "string"},
                    "description": {"type": "string"},
                    "subject": {"type": "string"},
                    "html_body": {"type": "string"},
                    "text_body": {"type": "string"},
                    "markdown_body": {"type": "string"},
                    "markdown_layout_context": {
                        "type": "boolean",
                        "default": False,
                        "description": "Expose only the approved footer action fields from normal template context to the client layout and matching text part. Published versions snapshot this setting.",
                    },
                    "required_context": {"type": "array", "items": {"type": "object"}},
                    "example_context": {"type": "object"},
                    "default_sender_id": {"type": "string"},
                    "is_active": {"type": "boolean"},
                },
            },
            "TransactionalTemplate": {
                "type": "object",
                "properties": {
                    "key": {"type": "string"},
                    "client": {"type": "string"},
                    "name": {"type": "string"},
                    "description": {"type": "string"},
                    "subject": {"type": "string"},
                    "html_body": {"type": "string"},
                    "text_body": {"type": "string"},
                    "markdown_body": {"type": "string"},
                    "markdown_layout_context": {
                        "type": "boolean",
                        "default": False,
                        "description": "Expose only the approved footer action fields from normal template context to the client layout and matching text part. Published versions snapshot this setting.",
                    },
                    "required_context": {"type": "array", "items": {"type": "object"}},
                    "example_context": {"type": "object"},
                    "default_sender_id": {"type": "string"},
                    "is_transactional": {"type": "boolean"},
                    "is_active": {"type": "boolean"},
                },
            },
            "TransactionalTemplateUpsertResponse": {
                "type": "object",
                "properties": {
                    "template": {"$ref": "#/components/schemas/TransactionalTemplate"},
                    "created": {"type": "boolean"},
                },
            },
            "TransactionalTemplateListResponse": {
                "type": "object",
                "properties": {
                    "templates": {"type": "array", "items": {"$ref": "#/components/schemas/TransactionalTemplate"}},
                },
            },
            "TransactionalMessageStatusResponse": {
                "type": "object",
                "properties": {
                    "message": {"type": "object"},
                    "events": {"type": "array", "items": {"type": "object"}},
                },
            },
            "JobStatus": {"type": "string", "enum": ["queued", "running", "retrying", "succeeded", "failed", "cancelled"]},
            "JobType": {
                "type": "string",
                "enum": ["system.echo", "email.send", "webhook"],
                "description": "Work Relay performs itself. A webhook task names an HTTPS endpoint of the client's own instead.",
            },
            "Task": {
                "type": "object",
                "properties": {
                    "id": {"type": "string", "format": "uuid"},
                    "type": {"$ref": "#/components/schemas/JobType"},
                    "idempotency_key": {"type": "string"},
                    "correlation_id": {"type": "string", "format": "uuid"},
                    "status": {"$ref": "#/components/schemas/JobStatus"},
                    "attempt": {"type": "integer"},
                    "max_attempts": {"type": "integer"},
                    "run_after": {"type": "string", "format": "date-time"},
                    "lease_expires_at": {"type": ["string", "null"], "format": "date-time"},
                    "created_at": {"type": "string", "format": "date-time"},
                    "started_at": {"type": ["string", "null"], "format": "date-time"},
                    "finished_at": {"type": ["string", "null"], "format": "date-time"},
                    "response_status": {"type": ["integer", "null"]},
                    "response_body": {"type": "string"},
                    "result": {"type": ["object", "null"]},
                    "error": {"type": "string"},
                    "schedule_id": {"type": ["string", "null"], "format": "uuid"},
                },
            },
            "TaskListResponse": {
                "type": "object",
                "properties": {
                    "tasks": {"type": "array", "items": {"$ref": "#/components/schemas/Task"}},
                    "next_cursor": {
                        "type": ["string", "null"],
                        "description": "Pass as cursor for the next page. Null on the last page.",
                    },
                },
            },
            "TaskSubmitRequest": {
                "type": "object",
                "required": ["type", "idempotency_key"],
                "properties": {
                    "type": {"$ref": "#/components/schemas/JobType"},
                    "idempotency_key": {"type": "string", "maxLength": 255},
                    "correlation_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Client-minted identifier that survives the API call, the execution, and the callback.",
                    },
                    "params": {"type": "object"},
                    "max_attempts": {"type": "integer", "minimum": 1, "maximum": 10},
                    "url": {"type": "string", "format": "uri", "description": "Webhook task only."},
                    "timeout_seconds": {"type": "number", "description": "Webhook task only. Ceiling 60."},
                },
            },
            "TaskCompleteRequest": {
                "type": "object",
                "properties": {
                    "result": {"type": "object", "description": "Plain data. A model instance is not storable."},
                },
            },
            "TaskFailRequest": {
                "type": "object",
                "properties": {
                    "error": {"type": "string"},
                    "retryable": {
                        "type": "boolean",
                        "description": "Asks Relay to redeliver while attempts remain. Defaults to false, because a receiver that reports a failure has usually already handled the side effect.",
                    },
                },
            },
            "Schedule": {
                "type": "object",
                "properties": {
                    "id": {"type": "string", "format": "uuid"},
                    "name": {"type": "string"},
                    "cron": {"type": "string", "description": "Standard five-field cron expression."},
                    "timezone": {
                        "type": "string",
                        "description": "IANA zone the cron is evaluated in. Offsets are rejected: they stop tracking daylight saving.",
                    },
                    "type": {"$ref": "#/components/schemas/JobType"},
                    "task": {"type": "object"},
                    "max_attempts": {"type": "integer"},
                    "enabled": {"type": "boolean"},
                    "next_run_at": {"type": "string", "format": "date-time"},
                    "last_run_at": {"type": ["string", "null"], "format": "date-time"},
                    "last_success_at": {"type": ["string", "null"], "format": "date-time"},
                    "last_missed_at": {"type": ["string", "null"], "format": "date-time"},
                    "last_job_id": {"type": ["string", "null"], "format": "uuid"},
                },
            },
            "ScheduleListResponse": {
                "type": "object",
                "properties": {
                    "schedules": {"type": "array", "items": {"$ref": "#/components/schemas/Schedule"}},
                },
            },
            "ScheduleUpsertRequest": {
                "type": "object",
                "required": ["name", "cron", "type"],
                "properties": {
                    "name": {"type": "string", "maxLength": 120},
                    "cron": {"type": "string"},
                    "timezone": {"type": "string", "default": "UTC"},
                    "type": {"$ref": "#/components/schemas/JobType"},
                    "params": {"type": "object"},
                    "url": {"type": "string", "format": "uri"},
                    "timeout_seconds": {"type": "number"},
                    "max_attempts": {"type": "integer", "minimum": 1, "maximum": 10},
                    "enabled": {"type": "boolean"},
                },
            },
        },
    },
}
