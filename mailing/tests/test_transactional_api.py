import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from importlib import import_module

import pytest
from django.apps import apps
from django.contrib import admin
from django.db import connection, connections, transaction
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from mailing.admin import EmailEventAdmin, EmailTemplateAdmin, TransactionalMessageAdmin
from mailing.models import (
    Audience,
    CategoryPreference,
    Client,
    ClientCallback,
    ClientCallbackStatus,
    CmpCallback,
    CmpCallbackStatus,
    Contact,
    EmailEvent,
    EmailEventType,
    EmailTemplate,
    Organization,
    RecipientList,
    RecipientListMember,
    SendingDomain,
    Subscription,
    SubscriptionStatus,
    TransactionalCampaign,
    TransactionalMessage,
    TransactionalMessageStatus,
)
from mailing.queue_contracts import validate_transactional_email_message
from mailing.services.auth import create_client_api_key
from mailing.services.client_callbacks import process_due_client_callbacks
from mailing.services.cmp_callbacks import process_due_cmp_callbacks
from mailing.services.transactional_markdown import wrap_email_html
from mailing.tests.callback_helpers import create_callback_endpoint, install_fake_opener
from mailing.tests.layout_starters import publish_test_layouts

pytestmark = pytest.mark.django_db(transaction=True)

API_KEY = "test-client-key"


@pytest.fixture
def organization():
    return Organization.objects.create(name="DataTalksClub", slug="datatalksclub")


@pytest.fixture
def api_client_record(organization):
    client = Client.objects.create(
        organization=organization,
        name="DTC Courses",
        slug="dtc-courses",
        default_sender_id="newsletter",
        sender_emails=[{"id": "newsletter", "email": "newsletter@example.com"}],
    )
    publish_test_layouts()
    create_client_api_key(client=client, name="Transactional test", raw_api_key=API_KEY)
    return client


@pytest.fixture
def audience(organization):
    return Audience.objects.create(organization=organization, name="DataTalksClub", slug="datatalks-club")


@pytest.fixture
def other_client(organization):
    client = Client.objects.create(
        organization=organization,
        name="DTC Newsletter",
        slug="dtc-newsletter",
        default_sender_id="newsletter",
        sender_emails=[{"id": "newsletter", "email": "newsletter@example.com"}],
    )
    create_client_api_key(client=client, name="Other test", raw_api_key="other-key")
    return client


@pytest.fixture
def template(api_client_record):
    return EmailTemplate.objects.create(
        client=api_client_record,
        key="email-verification",
        name="Email verification",
        subject="Verify {{ product }}",
        html_body="<p>Verify at {{ verification_url }}</p>",
        text_body="Verify at {{ verification_url }}",
    )


@pytest.fixture
def contact():
    return Contact.objects.create(email="reconcile@example.com")


@pytest.fixture
def other_client_record(organization):
    other = Client.objects.create(organization=organization, name="Other Product", slug="other-product")
    create_client_api_key(client=other, name="Other", raw_api_key="other-client-key")
    return other


def auth_headers(raw_key=API_KEY):
    return {"HTTP_AUTHORIZATION": f"Bearer {raw_key}"}


def post_transactional(django_client, payload, raw_key=API_KEY):
    return django_client.post(
        reverse("mailing:api_transactional_send"),
        data=payload,
        content_type="application/json",
        **auth_headers(raw_key),
    )


class CallbackResponse:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False


def collect_cmp_callbacks(monkeypatch):
    posts = []

    def fake_urlopen(request, *, timeout):
        posts.append(
            {
                "url": request.full_url,
                "json": json.loads(request.data.decode("utf-8")),
                "headers": dict(request.header_items()),
                "timeout": timeout,
            }
        )
        return CallbackResponse()

    monkeypatch.setattr("mailing.services.cmp_callbacks.urlopen", fake_urlopen)
    return posts


def post_recipient_list_transactional(django_client, list_key, payload, raw_key=API_KEY):
    return django_client.post(
        reverse("mailing:api_recipient_list_transactional_send", args=[list_key]),
        data=payload,
        content_type="application/json",
        **auth_headers(raw_key),
    )


def post_transient_recipient_list_transactional(django_client, payload, raw_key=API_KEY):
    return django_client.post(
        reverse("mailing:api_transient_recipient_list_transactional_send"),
        data=payload,
        content_type="application/json",
        **auth_headers(raw_key),
    )


def put_transactional_template(django_client, template_key, payload, raw_key=API_KEY):
    return django_client.put(
        reverse("mailing:api_transactional_template", args=[template_key]),
        data=payload,
        content_type="application/json",
        **auth_headers(raw_key),
    )


def put_client_senders(django_client, payload, raw_key=API_KEY):
    return django_client.put(
        reverse("mailing:api_client_senders"),
        data=payload,
        content_type="application/json",
        **auth_headers(raw_key),
    )


def test_transactional_template_api_upserts_and_returns_client_template(
    client,
    api_client_record,
):
    payload = {
        "name": "Homework Submission Confirmation",
        "description": "Confirm that a homework submission was saved.",
        "subject": "Homework submission received: {{ homework_title }}",
        "html_body": "<p>{{ homework_title }} was saved.</p>",
        "text_body": "{{ homework_title }} was saved.",
        "required_context": [{"name": "homework_title", "description": "Homework title."}],
        "example_context": {"homework_title": "Homework 1"},
        "default_sender_id": "newsletter",
    }

    response = put_transactional_template(
        client,
        "homework-submission-confirmation",
        payload,
    )

    assert response.status_code == 200
    body = response.json()
    assert body["created"] is True
    assert body["template"]["key"] == "homework-submission-confirmation"
    assert body["template"]["client"] == api_client_record.slug
    assert body["template"]["subject"] == "Homework submission received: {{ homework_title }}"
    assert body["template"]["required_context"] == payload["required_context"]
    assert body["template"]["example_context"] == payload["example_context"]
    assert body["template"]["default_sender_id"] == "newsletter"
    assert body["template"]["is_transactional"] is True
    assert body["template"]["is_active"] is True

    template = EmailTemplate.objects.get()
    assert template.client == api_client_record
    assert template.key == "homework-submission-confirmation"
    assert template.default_sender_id == "newsletter"

    get_response = client.get(
        reverse("mailing:api_transactional_template", args=[template.key]),
        **auth_headers(),
    )

    assert get_response.status_code == 200
    assert get_response.json()["key"] == template.key
    assert get_response.json()["name"] == payload["name"]
    assert get_response.json()["default_sender_id"] == "newsletter"


def test_transactional_template_api_updates_existing_template(client, template):
    response = put_transactional_template(
        client,
        template.key,
        {
            "name": "Updated Email Verification",
            "subject": "Updated {{ product }}",
            "html_body": "<p>Updated</p>",
            "text_body": "Updated",
            "required_context": [{"name": "product"}],
            "example_context": {"product": "Datamailer"},
            "is_active": False,
        },
    )

    assert response.status_code == 200
    assert response.json()["created"] is False

    template.refresh_from_db()
    assert template.name == "Updated Email Verification"
    assert template.subject == "Updated {{ product }}"
    assert template.is_active is False


def test_transactional_template_api_rejects_unconfigured_default_sender(
    client,
    template,
):
    response = put_transactional_template(
        client,
        template.key,
        {
            "name": "Updated Email Verification",
            "subject": "Updated {{ product }}",
            "default_sender_id": "courses",
        },
    )

    assert response.status_code == 400
    assert response.json()["error"]["fields"] == {
        "default_sender_id": "not_configured"
    }


def test_transactional_template_api_is_scoped_to_authenticated_client(
    client,
    template,
    other_client,
):
    response = client.get(
        reverse("mailing:api_transactional_template", args=[template.key]),
        **auth_headers("other-key"),
    )

    assert response.status_code == 404
    assert response.json()["error"]["fields"] == {"template_key": "not_found"}

    put_response = put_transactional_template(
        client,
        template.key,
        {
            "name": "Other Client Template",
            "subject": "Other",
            "text_body": "Other",
        },
        raw_key="other-key",
    )

    assert put_response.status_code == 200
    assert put_response.json()["created"] is True
    assert EmailTemplate.objects.filter(key=template.key).count() == 2


def test_transactional_template_api_validates_payload(client, api_client_record):
    response = put_transactional_template(
        client,
        "homework-submission-confirmation",
        {
            "name": "",
            "subject": "",
            "required_context": {},
            "example_context": [],
            "is_active": "yes",
        },
    )

    assert response.status_code == 400
    assert response.json()["error"]["fields"] == {
        "name": "required",
        "subject": "required",
        "required_context": "must_be_list",
        "example_context": "must_be_object",
        "is_active": "must_be_boolean",
    }
    assert EmailTemplate.objects.count() == 0


def test_transactional_send_creates_message_event_and_contract_queue_payload(
    client,
    audience,
    api_client_record,
    template,
    monkeypatch,
):
    enqueued = []
    monkeypatch.setattr("mailing.services.transactional.enqueue_transactional_email", enqueued.append)

    response = post_transactional(
        client,
        {
            "email": " Person@Example.COM ",
            "audience": audience.slug,
            "client": api_client_record.slug,
            "template_key": template.key,
            "idempotency_key": "verify-123",
            "context": {
                "product": "Datamailer",
                "verification_url": "https://example.com/verify/token",
            },
            "category_tag": "course-updates",
            "reply_to": "support@example.com",
            "cc": ["mentor@example.com"],
            "bcc": "audit@example.com",
            "headers": {"X-Calendar-UID": "event-123"},
            "message_parts": [
                {
                    "content_type": "text/calendar; method=REQUEST",
                    "content": "BEGIN:VCALENDAR\nMETHOD:REQUEST\nEND:VCALENDAR",
                    "filename": "invite.ics",
                    "disposition": "attachment",
                }
            ],
            "metadata": {"user_id": "42"},
        },
    )

    message = TransactionalMessage.objects.get()
    contact = Contact.objects.get()
    event = EmailEvent.objects.get()

    assert response.status_code == 202
    assert response.json()["message"]["id"] == message.id
    assert response.json()["message"]["from_email"] == "newsletter"
    assert response.json()["message"]["from_email_address"] == "newsletter@example.com"
    assert response.json()["message"]["reply_to"] == "support@example.com"
    assert response.json()["message"]["cc"] == ["mentor@example.com"]
    assert response.json()["message"]["bcc"] == ["audit@example.com"]
    assert response.json()["message"]["status"] == TransactionalMessageStatus.QUEUED
    assert response.json()["idempotent_replay"] is False
    assert response.json()["enqueued"] is True
    assert contact.normalized_email == "person@example.com"
    assert message.email == "person@example.com"
    assert message.from_email_id == "newsletter"
    assert message.from_email == "newsletter@example.com"
    assert message.template == template
    assert message.template_key == template.key
    assert message.subject == "Verify Datamailer"
    assert message.html_body == wrap_email_html(
        "Verify Datamailer", "<p>Verify at https://example.com/verify/token</p>", client=template.client, sender_id="newsletter"
    )
    assert message.text_body == "Verify at https://example.com/verify/token"
    assert message.context["verification_url"] == "https://example.com/verify/token"
    assert message.metadata == {
        "user_id": "42",
        "category_tag": "course-updates",
        "reply_to": "support@example.com",
        "cc": ["mentor@example.com"],
        "bcc": ["audit@example.com"],
        "headers": {"X-Calendar-UID": "event-123"},
        "message_parts": [
            {
                "content_type": "text/calendar; method=REQUEST",
                "content": "BEGIN:VCALENDAR\nMETHOD:REQUEST\nEND:VCALENDAR",
                "filename": "invite.ics",
                "disposition": "attachment",
            }
        ],
    }
    assert event.event_type == EmailEventType.QUEUED
    assert event.transactional_message == message
    assert len(enqueued) == 1
    assert validate_transactional_email_message(enqueued[0]) == enqueued[0]
    assert enqueued[0]["contract"] == "transactional-email"
    assert enqueued[0]["transactional_message_id"] == message.id
    assert enqueued[0]["metadata"]["reply_to"] == "support@example.com"
    assert enqueued[0]["metadata"]["cc"] == ["mentor@example.com"]
    assert enqueued[0]["metadata"]["bcc"] == ["audit@example.com"]
    assert enqueued[0]["metadata"]["headers"] == {"X-Calendar-UID": "event-123"}
    assert enqueued[0]["metadata"]["message_parts"][0]["filename"] == "invite.ics"
    assert enqueued[0]["client_id"] == template.client_id
    assert enqueued[0]["contact_id"] == contact.id
    assert enqueued[0]["template_id"] == template.id
    assert enqueued[0]["template_key"] == template.key
    assert enqueued[0]["idempotency_key"] == "verify-123"


def test_transactional_send_skips_category_opted_out_contact(
    client,
    audience,
    api_client_record,
    template,
    monkeypatch,
):
    enqueued = []
    monkeypatch.setattr("mailing.services.transactional.enqueue_transactional_email", enqueued.append)
    contact = Contact.objects.create(email="person@example.com")
    CategoryPreference.objects.create(
        contact=contact,
        audience=audience,
        client=api_client_record,
        tag="course-updates",
        label="Course updates",
        enabled=False,
    )

    response = post_transactional(
        client,
        {
            "email": "person@example.com",
            "audience": audience.slug,
            "client": api_client_record.slug,
            "template_key": template.key,
            "idempotency_key": "course-update-123",
            "context": {"product": "Datamailer"},
            "category_tag": "course-updates",
        },
    )

    assert response.status_code == 409
    assert response.json()["error"]["reason"] == "category_unsubscribe"
    message = TransactionalMessage.objects.get()
    assert message.status == TransactionalMessageStatus.SKIPPED
    assert message.last_error == "category_unsubscribe"
    assert enqueued == []


def test_transactional_send_reports_suppressed_for_canonical_category_opt_out(
    client,
    audience,
    api_client_record,
    template,
    monkeypatch,
):
    enqueued = []
    monkeypatch.setattr("mailing.services.transactional.enqueue_transactional_email", enqueued.append)
    contact = Contact.objects.create(email="person@example.com")
    CategoryPreference.objects.create(
        contact=contact,
        audience=audience,
        client=api_client_record,
        tag="events",
        enabled=False,
    )

    response = post_transactional(
        client,
        {
            "email": "person@example.com",
            "audience": audience.slug,
            "client": api_client_record.slug,
            "template_key": template.key,
            "idempotency_key": "event-announcement-123",
            "context": {"product": "Datamailer"},
            "category_tag": "events",
        },
    )

    assert response.status_code == 409
    error = response.json()["error"]
    assert error["reason"] == "category_unsubscribe"
    assert error["suppressed"] is True
    message = TransactionalMessage.objects.get()
    assert message.status == TransactionalMessageStatus.SKIPPED
    assert enqueued == []


def test_transactional_send_with_transactional_category_is_never_suppressed(
    client,
    audience,
    api_client_record,
    template,
    monkeypatch,
):
    enqueued = []
    monkeypatch.setattr("mailing.services.transactional.enqueue_transactional_email", enqueued.append)
    contact = Contact.objects.create(
        email="person@example.com",
        global_unsubscribed_at=timezone.now(),
    )
    CategoryPreference.objects.create(
        contact=contact,
        audience=audience,
        client=api_client_record,
        tag="transactional",
        enabled=False,
    )

    response = post_transactional(
        client,
        {
            "email": "person@example.com",
            "audience": audience.slug,
            "client": api_client_record.slug,
            "template_key": template.key,
            "idempotency_key": "verification-123",
            "context": {"product": "Datamailer"},
            "category_tag": "transactional",
        },
    )

    assert response.status_code == 202
    message = TransactionalMessage.objects.get()
    assert message.status == TransactionalMessageStatus.QUEUED
    assert message.metadata["category_tag"] == "transactional"
    assert len(enqueued) == 1


def post_subscriptions(django_client, url_name, payload, raw_key=API_KEY):
    return django_client.post(
        reverse(url_name),
        data=payload,
        content_type="application/json",
        **auth_headers(raw_key),
    )


@override_settings(SUBSCRIPTION_CONFIRM_BASE_URL="https://site.example/opt-in/confirm")
def test_double_optin_request_and_confirm_enable_category(
    client,
    audience,
    api_client_record,
    template,
    monkeypatch,
):
    enqueued = []
    monkeypatch.setattr("mailing.services.transactional.enqueue_transactional_email", enqueued.append)

    requested = post_subscriptions(
        client,
        "mailing:api_request_verification",
        {
            "email": "person@example.com",
            "audience": audience.slug,
            "client": api_client_record.slug,
            "category": "events",
            "template_key": template.key,
        },
    )

    assert requested.status_code == 200
    assert requested.json() == {
        "status": "verification_requested",
        "email": "person@example.com",
        "audience": audience.slug,
        "client": api_client_record.slug,
        "category": "events",
        "template_key": template.key,
    }
    assert len(enqueued) == 1
    message = TransactionalMessage.objects.get()
    assert message.status == TransactionalMessageStatus.QUEUED
    assert message.template_key == template.key
    assert message.metadata["category_tag"] == "transactional"
    confirm_url = message.context["confirm_url"]
    assert confirm_url.startswith("https://site.example/opt-in/confirm?token=")
    assert "person@example.com" not in confirm_url
    token = message.context["verification_token"]
    assert message.context["category"] == "events"

    confirmed = post_subscriptions(client, "mailing:api_confirm", {"token": token})
    repeated = post_subscriptions(client, "mailing:api_confirm", {"token": token})

    assert confirmed.status_code == 200
    assert confirmed.json() == {
        "email": "person@example.com",
        "audience": audience.slug,
        "client": api_client_record.slug,
        "category": {"tag": "events", "label": "Events", "enabled": True},
    }
    assert repeated.status_code == 200
    assert repeated.json() == confirmed.json()
    assert CategoryPreference.objects.count() == 1
    preference = CategoryPreference.objects.get()
    assert preference.tag == "events"
    assert preference.enabled is True


def test_double_optin_confirm_rejects_expired_token(
    client,
    audience,
    api_client_record,
    template,
    monkeypatch,
):
    enqueued = []
    monkeypatch.setattr("mailing.services.transactional.enqueue_transactional_email", enqueued.append)
    requested = post_subscriptions(
        client,
        "mailing:api_request_verification",
        {
            "email": "person@example.com",
            "audience": audience.slug,
            "client": api_client_record.slug,
            "category": "events",
            "template_key": template.key,
        },
    )
    assert requested.status_code == 200
    token = TransactionalMessage.objects.get().context["verification_token"]

    real_time = time.time
    monkeypatch.setattr("django.core.signing.time.time", lambda: real_time() + 60 * 60 * 48 + 60)
    response = post_subscriptions(client, "mailing:api_confirm", {"token": token})

    assert response.status_code == 400
    assert response.json()["error"]["fields"] == {"token": "invalid"}
    assert CategoryPreference.objects.count() == 0


def test_double_optin_confirm_rejects_tampered_token(
    client,
    audience,
    api_client_record,
    template,
    monkeypatch,
):
    enqueued = []
    monkeypatch.setattr("mailing.services.transactional.enqueue_transactional_email", enqueued.append)
    requested = post_subscriptions(
        client,
        "mailing:api_request_verification",
        {
            "email": "person@example.com",
            "audience": audience.slug,
            "client": api_client_record.slug,
            "category": "courses",
            "template_key": template.key,
        },
    )
    assert requested.status_code == 200
    token = TransactionalMessage.objects.get().context["verification_token"]
    tampered = token[:-1] + ("x" if token[-1] != "x" else "y")

    response = post_subscriptions(client, "mailing:api_confirm", {"token": tampered})

    assert response.status_code == 400
    assert response.json()["error"]["fields"] == {"token": "invalid"}
    assert CategoryPreference.objects.count() == 0


def test_double_optin_confirm_is_scoped_to_issuing_client(
    client,
    audience,
    api_client_record,
    template,
    other_client,
    monkeypatch,
):
    enqueued = []
    monkeypatch.setattr("mailing.services.transactional.enqueue_transactional_email", enqueued.append)
    requested = post_subscriptions(
        client,
        "mailing:api_request_verification",
        {
            "email": "person@example.com",
            "audience": audience.slug,
            "client": api_client_record.slug,
            "category": "events",
            "template_key": template.key,
        },
    )
    assert requested.status_code == 200
    token = TransactionalMessage.objects.get().context["verification_token"]

    response = post_subscriptions(
        client,
        "mailing:api_confirm",
        {"token": token},
        raw_key="other-key",
    )

    assert response.status_code == 400
    assert response.json()["error"]["fields"] == {"token": "invalid"}
    assert CategoryPreference.objects.count() == 0


def test_request_verification_rejects_transactional_unknown_and_unowned_templates(
    client,
    audience,
    api_client_record,
    template,
    other_client,
    monkeypatch,
):
    enqueued = []
    monkeypatch.setattr("mailing.services.transactional.enqueue_transactional_email", enqueued.append)
    EmailTemplate.objects.create(
        client=other_client,
        key="other-client-template",
        name="Other client template",
        subject="Other {{ product }}",
        html_body="<p>{{ product }}</p>",
        text_body="{{ product }}",
    )
    EmailTemplate.objects.create(
        client=api_client_record,
        key="inactive-template",
        name="Inactive template",
        subject="Inactive {{ product }}",
        html_body="<p>{{ product }}</p>",
        text_body="{{ product }}",
        is_active=False,
    )
    base = {
        "email": "person@example.com",
        "audience": audience.slug,
        "client": api_client_record.slug,
    }

    transactional = post_subscriptions(
        client,
        "mailing:api_request_verification",
        base | {"category": "transactional", "template_key": template.key},
    )
    unknown = post_subscriptions(
        client,
        "mailing:api_request_verification",
        base | {"category": "webinars", "template_key": template.key},
    )
    missing_template = post_subscriptions(
        client,
        "mailing:api_request_verification",
        base | {"category": "events"},
    )
    unknown_template = post_subscriptions(
        client,
        "mailing:api_request_verification",
        base | {"category": "events", "template_key": "does-not-exist"},
    )
    foreign_template = post_subscriptions(
        client,
        "mailing:api_request_verification",
        base | {"category": "events", "template_key": "other-client-template"},
    )
    inactive_template = post_subscriptions(
        client,
        "mailing:api_request_verification",
        base | {"category": "events", "template_key": "inactive-template"},
    )

    assert transactional.status_code == 400
    assert transactional.json()["error"]["fields"] == {"category": "transactional_not_allowed"}
    assert unknown.status_code == 400
    assert unknown.json()["error"]["fields"] == {"category": "unknown"}
    assert missing_template.status_code == 400
    assert missing_template.json()["error"]["fields"] == {"template_key": "required"}
    assert unknown_template.status_code == 404
    assert unknown_template.json()["error"]["fields"] == {"template_key": "not_found"}
    assert foreign_template.status_code == 404
    assert foreign_template.json()["error"]["fields"] == {"template_key": "not_found"}
    assert inactive_template.status_code == 404
    assert inactive_template.json()["error"]["fields"] == {"template_key": "not_found"}
    assert enqueued == []
    assert TransactionalMessage.objects.count() == 0
    assert CategoryPreference.objects.count() == 0


def test_request_verification_fails_closed_when_template_context_is_missing(
    client,
    audience,
    api_client_record,
    monkeypatch,
):
    enqueued = []
    monkeypatch.setattr("mailing.services.transactional.enqueue_transactional_email", enqueued.append)
    EmailTemplate.objects.create(
        client=api_client_record,
        key="strict-template",
        name="Strict template",
        subject="Strict {{ product }}",
        html_body="<p>{{ product }}</p>",
        text_body="{{ product }}",
        required_context=["product"],
    )

    response = post_subscriptions(
        client,
        "mailing:api_request_verification",
        {
            "email": "person@example.com",
            "audience": audience.slug,
            "client": api_client_record.slug,
            "category": "newsletter",
            "template_key": "strict-template",
        },
    )

    assert response.status_code == 400
    assert response.json()["error"]["fields"] == {"context.product": "required"}
    assert enqueued == []
    assert TransactionalMessage.objects.count() == 0
    assert CategoryPreference.objects.count() == 0


@override_settings(CMP_WEBHOOK_URL="https://cmp.example.com/api/datamailer/events", CMP_WEBHOOK_TOKEN="secret")
def test_transactional_send_to_recipient_list_creates_per_member_messages(
    client,
    audience,
    api_client_record,
    template,
    monkeypatch,
):
    create_callback_endpoint(api_client_record)
    enqueued = []
    opener = install_fake_opener(monkeypatch)
    posts = collect_cmp_callbacks(monkeypatch)
    monkeypatch.setattr("mailing.services.transactional.enqueue_transactional_email", enqueued.append)
    allowed_contact = Contact.objects.create(email="allowed@example.com")
    suppressed_contact = Contact.objects.create(
        email="suppressed@example.com",
        hard_bounced_at=timezone.now(),
    )
    recipient_list = RecipientList.objects.create(
        client=api_client_record,
        audience=audience,
        key="ml-zoomcamp-2026:@e:@homework:homework-1",
        type="homework_submitters",
        name="Homework 1 submitters",
        member_count=2,
        active_member_count=2,
    )
    RecipientListMember.objects.create(
        recipient_list=recipient_list,
        contact=allowed_contact,
        email=allowed_contact.normalized_email,
        source_object_key="homework-submission:1",
    )
    RecipientListMember.objects.create(
        recipient_list=recipient_list,
        contact=suppressed_contact,
        email=suppressed_contact.normalized_email,
        source_object_key="homework-submission:2",
    )
    CategoryPreference.objects.create(
        contact=allowed_contact,
        audience=audience,
        client=api_client_record,
        tag="submission-results",
        label="Submission results",
        enabled=False,
    )

    payload = {
        "audience": audience.slug,
        "client": api_client_record.slug,
        "template_key": template.key,
        "idempotency_key": "homework-score:homework-1",
        "context": {
            "product": "ML Zoomcamp",
            "verification_url": "https://courses.example.com/scores",
        },
        "category_tag": "submission-results",
        "metadata": {"source": "score-publication"},
    }

    response = post_recipient_list_transactional(client, recipient_list.key, payload)

    assert response.status_code == 202
    body = response.json()
    assert isinstance(body["campaign_id"], int)
    assert body["created_count"] == 2
    assert body["enqueued_count"] == 0
    assert body["skipped_count"] == 2
    assert body["idempotent_replay_count"] == 0
    messages = list(TransactionalMessage.objects.order_by("email"))
    assert [message.email for message in messages] == ["allowed@example.com", "suppressed@example.com"]
    assert messages[0].idempotency_key == "homework-score:homework-1:homework-submission:1"
    assert messages[0].status == TransactionalMessageStatus.SKIPPED
    assert messages[0].metadata["recipient_list_key"] == recipient_list.key
    assert messages[0].metadata["category_tag"] == "submission-results"
    assert messages[0].last_error == "category_unsubscribe"
    assert messages[1].idempotency_key == "homework-score:homework-1:homework-submission:2"
    assert messages[1].status == TransactionalMessageStatus.SKIPPED
    assert messages[1].last_error == "hard_bounce"
    assert len(enqueued) == 0
    assert CmpCallback.objects.filter(status=CmpCallbackStatus.PENDING).count() == 2
    expected_skipped = [
        {
            "message_id": messages[0].id,
            "contact_id": allowed_contact.id,
            "email": "allowed@example.com",
            "source_object_key": "homework-submission:1",
            "reason": "category_unsubscribe",
        },
        {
            "message_id": messages[1].id,
            "contact_id": suppressed_contact.id,
            "email": "suppressed@example.com",
            "source_object_key": "homework-submission:2",
            "reason": "hard_bounce",
        },
    ]
    assert body["skipped"] == expected_skipped

    # An idempotent replay still reports why those members were skipped.
    replay = post_recipient_list_transactional(client, recipient_list.key, payload)
    assert replay.status_code == 202
    replay_body = replay.json()
    assert replay_body["idempotent_replay_count"] == 2
    assert replay_body["skipped"] == expected_skipped
    assert ClientCallback.objects.filter(status=ClientCallbackStatus.PENDING).count() == 2
    process_due_cmp_callbacks()
    process_due_client_callbacks()
    assert len(posts) == 2
    assert len(opener.requests) == 2
    assert {post["json"]["event_type"] for post in posts} == {"transactional.skipped"}
    assert posts[0]["url"] == "https://cmp.example.com/api/datamailer/events"
    assert posts[0]["headers"]["Authorization"] == "Bearer secret"
    assert {post["json"]["audience"] for post in posts} == {audience.slug}
    assert {post["json"]["client"] for post in posts} == {api_client_record.slug}
    reasons_by_email = {post["json"]["email"]: post["json"]["metadata"]["reason"] for post in posts}
    assert reasons_by_email == {
        "allowed@example.com": "category_unsubscribe",
        "suppressed@example.com": "hard_bounce",
    }
    bodies = [json.loads(request["body"].decode("utf-8")) for request in opener.requests]
    assert {body["event_type"] for body in bodies} == {"delivery.suppressed"}
    assert {body["reason_code"] for body in bodies} == {"category_unsubscribe", "hard_bounce"}
    assert {body["template_key"] for body in bodies} == {template.key}
    assert {body["client_reference"] for body in bodies} == {
        messages[0].idempotency_key,
        messages[1].idempotency_key,
    }
    joined = opener.requests[0]["body"].decode("utf-8") + opener.requests[1]["body"].decode("utf-8")
    assert "allowed@example.com" not in joined
    assert "suppressed@example.com" not in joined

    replay = post_recipient_list_transactional(client, recipient_list.key, payload)

    assert replay.status_code == 202
    assert replay.json()["campaign_id"] == body["campaign_id"]
    assert replay.json()["created_count"] == 0
    assert replay.json()["enqueued_count"] == 0
    assert replay.json()["idempotent_replay_count"] == 2
    assert TransactionalMessage.objects.count() == 2
    assert len(enqueued) == 0


def test_recipient_list_send_can_sync_members_and_render_member_context(
    client,
    audience,
    api_client_record,
    monkeypatch,
):
    enqueued = []
    monkeypatch.setattr("mailing.services.transactional.enqueue_transactional_email", enqueued.append)
    # Bulk sends fan out from a parent task rather than enqueuing per recipient
    # here, so the batch is what this endpoint hands off.
    batches = []
    monkeypatch.setattr(
        "mailing.services.transactional.enqueue_transactional_email_batch",
        lambda message_ids, **kwargs: batches.append((list(message_ids), kwargs)),
    )
    score_template = EmailTemplate.objects.create(
        client=api_client_record,
        key="homework-score-notification",
        name="Homework score notification",
        subject="Score: {{ total_score }}",
        html_body="<p>{{ homework_title }}: {{ total_score }}</p><p>{{ member.submission_id }}</p>",
        text_body="{{ homework_title }}: {{ total_score }} / {{ member.submission_id }}",
        required_context=[
            {"name": "homework_title"},
            {"name": "total_score"},
        ],
    )
    old_contact = Contact.objects.create(email="old@example.com")
    recipient_list = RecipientList.objects.create(
        client=api_client_record,
        audience=audience,
        key="ml-zoomcamp-2026:@e:@homework:homework-1",
        type="homework_submitters",
        name="Homework 1 submitters",
        member_count=1,
        active_member_count=1,
    )
    RecipientListMember.objects.create(
        recipient_list=recipient_list,
        contact=old_contact,
        email=old_contact.normalized_email,
        source_object_key="homework-submission:old",
    )

    payload = {
        "audience": audience.slug,
        "client": api_client_record.slug,
        "template_key": score_template.key,
        "idempotency_key": "homework-score:homework-1",
        "context": {
            "homework_title": "Homework 1",
        },
        "metadata": {"source": "score-publication"},
        "list": {
            "type": "homework_submitters",
            "name": "Homework 1 submitters",
            "metadata": {"course_slug": "ml-zoomcamp-2026"},
        },
        "members": [
            {
                "source_object_key": "homework-submission:1",
                "email": "learner@example.com",
                "status": "active",
                "metadata": {
                    "submission_id": 1,
                    "total_score": 9,
                    "course_slug": "ml-zoomcamp-2026",
                    "homework_slug": "homework-1",
                },
            }
        ],
    }

    response = post_recipient_list_transactional(client, recipient_list.key, payload)

    assert response.status_code == 202
    body = response.json()
    assert body["member_sync"]["upsert_count"] == 1
    assert body["member_sync"]["removed_count"] == 1
    assert body["created_count"] == 1
    message = TransactionalMessage.objects.get()
    assert message.email == "learner@example.com"
    assert message.context["total_score"] == 9
    assert message.context["member"]["submission_id"] == 1
    assert message.subject == "Score: 9"
    assert "Homework 1: 9" in message.text_body
    assert message.metadata["recipient_list_member_metadata"]["total_score"] == 9
    assert RecipientListMember.objects.get(source_object_key="homework-submission:old").active is False
    # A scoring send hands off one batch, not one task per submitter -- that is
    # what gives the run a parent to show progress against.
    assert enqueued == []
    assert len(batches) == 1
    message_ids, batch_kwargs = batches[0]
    assert message_ids == [message.id]
    assert batch_kwargs["template_key"] == score_template.key
    assert batch_kwargs["client_id"] == message.client_id


def test_transient_recipient_list_send_renders_members_without_persisting_list(
    client,
    audience,
    api_client_record,
    monkeypatch,
):
    enqueued = []
    monkeypatch.setattr("mailing.services.transactional.enqueue_transactional_email", enqueued.append)
    # Bulk sends fan out from a parent task rather than enqueuing per recipient
    # here, so the batch is what this endpoint hands off.
    batches = []
    monkeypatch.setattr(
        "mailing.services.transactional.enqueue_transactional_email_batch",
        lambda message_ids, **kwargs: batches.append((list(message_ids), kwargs)),
    )
    reminder_template = EmailTemplate.objects.create(
        client=api_client_record,
        key="deadline-reminder",
        name="Deadline reminder",
        subject="{{ item_title }} due {{ deadline_at }}",
        html_body="<p>{{ item_title }} for {{ member.user_id }}</p>",
        text_body="{{ item_title }} / {{ deadline_at }} / {{ member.source_object_key }}",
        required_context=[
            {"name": "item_title"},
            {"name": "deadline_at"},
        ],
    )
    opted_out_contact = Contact.objects.create(email="opted-out@example.com")
    CategoryPreference.objects.create(
        contact=opted_out_contact,
        audience=audience,
        client=api_client_record,
        tag="deadline-reminders",
        label="Deadline reminders",
        enabled=False,
    )

    payload = {
        "audience": audience.slug,
        "client": api_client_record.slug,
        "template_key": reminder_template.key,
        "idempotency_key": "deadline-reminder:homework:1:24h",
        "category_tag": "deadline-reminders",
        "context": {
            "item_title": "Homework 1",
            "deadline_at": "Thursday, 18 June 2026, 01:00 Europe/Berlin",
        },
        "metadata": {
            "source": "course-management-platform",
            "event": "deadline_reminder",
        },
        "list": {
            "key": "deadline-reminders:homework:ml-zoomcamp-2026:homework-1:24h",
            "name": "Homework 1 24h deadline reminders",
            "metadata": {"deadline_kind": "homework"},
        },
        "members": [
            {
                "source_object_key": "enrollment:1",
                "email": "learner@example.com",
                "status": "active",
                "metadata": {
                    "user_id": 1,
                    "source_object_key": "enrollment:1",
                    "deadline_at": "Thursday, 18 June 2026, 01:00 Europe/Berlin",
                },
            },
            {
                "source_object_key": "enrollment:2",
                "email": "opted-out@example.com",
                "status": "active",
                "metadata": {
                    "user_id": 2,
                    "source_object_key": "enrollment:2",
                    "deadline_at": "Thursday, 18 June 2026, 01:00 Europe/Berlin",
                },
            },
        ],
    }

    response = post_transient_recipient_list_transactional(client, payload)

    assert response.status_code == 202
    body = response.json()
    assert body["transient_recipient_list"] == {
        "key": "deadline-reminders:homework:ml-zoomcamp-2026:homework-1:24h",
        "name": "Homework 1 24h deadline reminders",
        "member_count": 2,
        "active_member_count": 2,
    }
    assert body["created_count"] == 2
    assert body["enqueued_count"] == 1
    assert body["skipped_count"] == 1
    assert RecipientList.objects.count() == 0
    assert RecipientListMember.objects.count() == 0

    messages = list(TransactionalMessage.objects.order_by("email"))
    assert [message.email for message in messages] == ["learner@example.com", "opted-out@example.com"]
    assert messages[0].status == TransactionalMessageStatus.QUEUED
    assert messages[0].subject == "Homework 1 due Thursday, 18 June 2026, 01:00 Europe/Berlin"
    assert messages[0].context["member"]["user_id"] == 1
    assert messages[0].metadata["transient_recipient_list_key"] == payload["list"]["key"]
    assert messages[0].metadata["transient_member_metadata"]["user_id"] == 1
    assert messages[0].metadata["category_tag"] == "deadline-reminders"
    assert messages[1].status == TransactionalMessageStatus.SKIPPED
    assert messages[1].last_error == "category_unsubscribe"
    assert body["skipped"] == [
        {
            "message_id": messages[1].id,
            "contact_id": messages[1].contact_id,
            "email": "opted-out@example.com",
            "source_object_key": "enrollment:2",
            "reason": "category_unsubscribe",
        }
    ]
    # One batch, carrying only the queued message -- the skipped one must not
    # be handed to the sender.
    assert enqueued == []
    assert len(batches) == 1
    assert batches[0][0] == [messages[0].id]


def test_transient_send_does_not_wait_for_existing_contact_write(
    client, audience, api_client_record, template, contact, monkeypatch
):
    if connection.vendor != "postgresql":
        pytest.skip("requires PostgreSQL row locks")

    batches = []
    monkeypatch.setattr(
        "mailing.services.transactional.enqueue_transactional_email_batch",
        lambda message_ids, **kwargs: batches.append(message_ids),
    )
    payload = {
        "audience": audience.slug,
        "client": api_client_record.slug,
        "template_key": template.key,
        "idempotency_key": "deadline-reminder:homework:1:24h",
        "members": [{"source_object_key": "learner:1", "email": contact.email.upper()}],
    }

    def submit():
        try:
            with connection.cursor() as cursor:
                cursor.execute("SET lock_timeout = '500ms'")
            return post_transient_recipient_list_transactional(client, payload)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as executor, transaction.atomic():
        # A non-key update allows foreign-key references but blocks the
        # SELECT FOR UPDATE issued by Contact.update_or_create().
        Contact.objects.select_for_update(no_key=True).get(pk=contact.pk)
        response = executor.submit(submit).result(timeout=10)

    assert response.status_code == 202
    message = TransactionalMessage.objects.get()
    assert message.contact_id == contact.pk
    assert batches == [[message.pk]]
    contact.refresh_from_db()
    assert contact.email == "reconcile@example.com"


def test_transactional_send_uses_client_default_sender(client, api_client_record, template, monkeypatch):
    api_client_record.default_sender_id = "courses"
    api_client_record.sender_emails = [
        {"id": "courses", "email": "courses@dtcdev.click"},
        {"id": "no-reply", "email": "no-reply@dtcdev.click"},
    ]
    api_client_record.save(update_fields=["default_sender_id", "sender_emails", "updated_at"])
    enqueued = []
    monkeypatch.setattr("mailing.services.transactional.enqueue_transactional_email", enqueued.append)

    response = post_transactional(
        client,
        {
            "email": "person@example.com",
            "template_key": template.key,
            "context": {"product": "Datamailer"},
        },
    )

    assert response.status_code == 202
    message = TransactionalMessage.objects.get()
    assert message.from_email_id == "courses"
    assert message.from_email == "courses@dtcdev.click"
    assert response.json()["message"]["from_email"] == "courses"
    assert response.json()["message"]["from_email_address"] == "courses@dtcdev.click"
    assert len(enqueued) == 1


def test_transactional_send_uses_template_default_sender(
    client,
    api_client_record,
    template,
    monkeypatch,
):
    api_client_record.default_sender_id = "newsletter"
    api_client_record.sender_emails = [
        {"id": "newsletter", "email": "newsletter@example.com"},
        {"id": "courses", "email": "courses@dtcdev.click"},
    ]
    api_client_record.save(update_fields=["default_sender_id", "sender_emails", "updated_at"])
    template.default_sender_id = "courses"
    template.save(update_fields=["default_sender_id", "updated_at"])
    enqueued = []
    monkeypatch.setattr("mailing.services.transactional.enqueue_transactional_email", enqueued.append)

    response = post_transactional(
        client,
        {
            "email": "person@example.com",
            "template_key": template.key,
            "context": {"product": "Datamailer"},
        },
    )

    assert response.status_code == 202
    message = TransactionalMessage.objects.get()
    assert message.from_email_id == "courses"
    assert message.from_email == "courses@dtcdev.click"
    assert response.json()["message"]["from_email"] == "courses"
    assert response.json()["message"]["from_email_address"] == "courses@dtcdev.click"
    assert len(enqueued) == 1


def test_transactional_send_uses_configured_display_sender(client, api_client_record, template, monkeypatch):
    api_client_record.default_sender_id = "courses"
    api_client_record.sender_emails = [
        {
            "id": "courses",
            "email": "DataTalks.Club Courses <courses@dtcdev.click>",
        },
    ]
    api_client_record.save(update_fields=["default_sender_id", "sender_emails", "updated_at"])
    monkeypatch.setattr("mailing.services.transactional.enqueue_transactional_email", lambda payload: None)

    response = post_transactional(
        client,
        {
            "email": "person@example.com",
            "template_key": template.key,
            "context": {"product": "Datamailer"},
        },
    )

    assert response.status_code == 202
    message = TransactionalMessage.objects.get()
    assert message.from_email_id == "courses"
    assert message.from_email == "DataTalks.Club Courses <courses@dtcdev.click>"
    assert response.json()["message"]["from_email"] == "courses"
    assert response.json()["message"]["from_email_address"] == "DataTalks.Club Courses <courses@dtcdev.click>"


def test_client_sender_api_gets_and_updates_authenticated_client(client, api_client_record, template, monkeypatch):
    SendingDomain.objects.create(name="dtcdev.click", organization=api_client_record.organization,
        role_arn="arn:aws:iam::817685572750:role/test", region="us-east-1", configuration_set="test")
    monkeypatch.setattr("mailing.services.sending_domains.refresh", lambda row: {
        "route_status": "available", "verified": True, "dkim_status": "SUCCESS"})
    get_response = client.get(reverse("mailing:api_client_senders"), **auth_headers())

    assert get_response.status_code == 200
    assert get_response.json()["client"]["slug"] == "dtc-courses"
    assert get_response.json()["default_sender_id"] == "newsletter"
    assert get_response.json()["senders"] == [{"id": "newsletter", "email": "newsletter@example.com"}]

    update_response = put_client_senders(
        client,
        {
            "default_sender_id": "courses",
            "senders": [
                {
                    "id": "courses",
                    "email": "DataTalks.Club Courses <courses@dtcdev.click>",
                }
            ],
        },
    )

    assert update_response.status_code == 200
    assert update_response.json()["default_sender_id"] == "courses"
    assert update_response.json()["senders"] == [
        {
            "id": "courses",
            "email": "DataTalks.Club Courses <courses@dtcdev.click>",
        }
    ]
    api_client_record.refresh_from_db()
    assert api_client_record.default_sender_id == "courses"
    assert api_client_record.sender_emails == [
        {
            "id": "courses",
            "email": "DataTalks.Club Courses <courses@dtcdev.click>",
        }
    ]

    monkeypatch.setattr("mailing.services.transactional.enqueue_transactional_email", lambda payload: None)
    send_response = post_transactional(
        client,
        {
            "email": "person@example.com",
            "template_key": template.key,
            "context": {"product": "Datamailer"},
        },
    )

    assert send_response.status_code == 202
    assert send_response.json()["message"]["from_email"] == "courses"
    assert send_response.json()["message"]["from_email_address"] == "DataTalks.Club Courses <courses@dtcdev.click>"


def test_client_sender_api_validates_default_sender(client, api_client_record):
    response = put_client_senders(
        client,
        {
            "default_sender_id": "courses",
            "senders": [{"id": "newsletter", "email": "newsletter@example.com"}],
        },
    )

    assert response.status_code == 400
    assert response.json()["error"]["fields"] == {"default_sender_id": "not_configured"}


def test_transactional_send_accepts_allowed_payload_sender(client, api_client_record, template, monkeypatch):
    api_client_record.default_sender_id = "courses"
    api_client_record.sender_emails = [
        {"id": "courses", "email": "courses@dtcdev.click"},
        {"id": "no-reply", "email": "no-reply@dtcdev.click"},
    ]
    api_client_record.save(update_fields=["default_sender_id", "sender_emails", "updated_at"])
    monkeypatch.setattr("mailing.services.transactional.enqueue_transactional_email", lambda payload: None)

    response = post_transactional(
        client,
        {
            "email": "person@example.com",
            "from_email": "no-reply",
            "template_key": template.key,
            "context": {"product": "Datamailer"},
        },
    )

    assert response.status_code == 202
    message = TransactionalMessage.objects.get()
    assert message.from_email_id == "no-reply"
    assert message.from_email == "no-reply@dtcdev.click"
    assert response.json()["message"]["from_email"] == "no-reply"
    assert response.json()["message"]["from_email_address"] == "no-reply@dtcdev.click"


def test_transactional_send_rejects_unconfigured_payload_sender(client, api_client_record, template, monkeypatch):
    api_client_record.default_sender_id = "courses"
    api_client_record.sender_emails = [{"id": "courses", "email": "courses@dtcdev.click"}]
    api_client_record.save(update_fields=["default_sender_id", "sender_emails", "updated_at"])
    enqueued = []
    monkeypatch.setattr("mailing.services.transactional.enqueue_transactional_email", enqueued.append)

    response = post_transactional(
        client,
        {
            "email": "person@example.com",
            "from_email": "other",
            "template_key": template.key,
            "context": {"product": "Datamailer"},
        },
    )

    assert response.status_code == 400
    assert response.json()["error"]["fields"] == {"from_email": "not_configured"}
    assert TransactionalMessage.objects.count() == 0
    assert enqueued == []


def test_transactional_send_rejects_raw_payload_sender_email(client, api_client_record, template, monkeypatch):
    enqueued = []
    monkeypatch.setattr("mailing.services.transactional.enqueue_transactional_email", enqueued.append)

    response = post_transactional(
        client,
        {
            "email": "person@example.com",
            "from_email": "courses@dtcdev.click",
            "template_key": template.key,
            "context": {"product": "Datamailer"},
        },
    )

    assert response.status_code == 400
    assert response.json()["error"]["fields"] == {"from_email": "invalid"}
    assert TransactionalMessage.objects.count() == 0
    assert enqueued == []


def test_transactional_send_rejects_when_client_has_no_sender_config(client, api_client_record, template, monkeypatch):
    api_client_record.default_sender_id = ""
    api_client_record.sender_emails = []
    api_client_record.save(update_fields=["default_sender_id", "sender_emails", "updated_at"])
    enqueued = []
    monkeypatch.setattr("mailing.services.transactional.enqueue_transactional_email", enqueued.append)

    response = post_transactional(
        client,
        {
            "email": "person@example.com",
            "template_key": template.key,
            "context": {"product": "Datamailer"},
        },
    )

    assert response.status_code == 400
    assert response.json()["error"]["fields"] == {"from_email": "not_configured"}
    assert TransactionalMessage.objects.count() == 0
    assert enqueued == []


def test_transactional_message_status_returns_message_and_events(
    client,
    template,
    monkeypatch,
):
    enqueued = []
    monkeypatch.setattr("mailing.services.transactional.enqueue_transactional_email", enqueued.append)
    send_response = post_transactional(
        client,
        {
            "email": "person@example.com",
            "template_key": template.key,
            "idempotency_key": "verify-123",
            "context": {"product": "Datamailer"},
        },
    )

    message_id = send_response.json()["message"]["id"]
    response = client.get(
        reverse("mailing:api_transactional_message_status", args=[message_id]),
        **auth_headers(),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["message"]["id"] == message_id
    assert body["message"]["email"] == "person@example.com"
    assert body["message"]["from_email"] == "newsletter"
    assert body["message"]["from_email_address"] == "newsletter@example.com"
    assert body["message"]["status"] == TransactionalMessageStatus.QUEUED
    assert body["message"]["template_key"] == template.key
    assert body["message"]["idempotency_key"] == "verify-123"
    assert body["message"]["contact_id"] == Contact.objects.get().id
    assert body["events"][0]["event_type"] == EmailEventType.QUEUED
    assert body["events"][0]["transactional_message_id"] == message_id


def test_transactional_message_status_is_scoped_to_authenticated_client(
    client,
    template,
    other_client,
    monkeypatch,
):
    enqueued = []
    monkeypatch.setattr("mailing.services.transactional.enqueue_transactional_email", enqueued.append)
    send_response = post_transactional(
        client,
        {
            "email": "person@example.com",
            "template_key": template.key,
            "context": {"product": "Datamailer"},
        },
    )

    response = client.get(
        reverse(
            "mailing:api_transactional_message_status",
            args=[send_response.json()["message"]["id"]],
        ),
        **auth_headers("other-key"),
    )

    assert response.status_code == 404
    assert response.json()["error"]["fields"] == {"message_id": "not_found"}


def test_transactional_idempotency_reuses_existing_message_without_enqueue(client, template, monkeypatch):
    enqueued = []
    monkeypatch.setattr("mailing.services.transactional.enqueue_transactional_email", enqueued.append)
    payload = {
        "email": "person@example.com",
        "template_key": template.key,
        "idempotency_key": "same-request",
        "context": {"product": "Datamailer"},
    }

    first = post_transactional(client, payload)
    second = post_transactional(client, payload | {"metadata": {"ignored": True}})

    assert first.status_code == 202
    assert second.status_code == 202
    assert second.json()["message"]["id"] == first.json()["message"]["id"]
    assert second.json()["message"]["from_email"] == first.json()["message"]["from_email"]
    assert second.json()["idempotent_replay"] is True
    assert second.json()["enqueued"] is False
    assert TransactionalMessage.objects.count() == 1
    assert EmailEvent.objects.count() == 1
    assert len(enqueued) == 1


def test_transactional_required_context_rejects_before_mutation_or_enqueue(client, api_client_record, monkeypatch):
    enqueued = []
    monkeypatch.setattr("mailing.services.transactional.enqueue_transactional_email", enqueued.append)
    template = EmailTemplate.objects.create(
        client=api_client_record,
        key="password-reset",
        name="Password Reset",
        subject="Reset",
        text_body="Reset at {{ reset_url }}",
        required_context=[{"name": "reset_url", "description": "Client-generated reset URL."}],
        example_context={"reset_url": "https://client.example/reset/placeholder"},
    )

    response = post_transactional(
        client,
        {
            "email": "person@example.com",
            "template_key": template.key,
            "idempotency_key": "missing-context",
            "context": {},
        },
    )

    assert response.status_code == 400
    assert response.json()["error"]["fields"] == {"context.reset_url": "required"}
    assert Contact.objects.count() == 0
    assert TransactionalMessage.objects.count() == 0
    assert EmailEvent.objects.count() == 0
    assert enqueued == []


def test_transactional_idempotent_replay_does_not_revalidate_required_context(client, api_client_record, monkeypatch):
    enqueued = []
    monkeypatch.setattr("mailing.services.transactional.enqueue_transactional_email", enqueued.append)
    template = EmailTemplate.objects.create(
        client=api_client_record,
        key="email-verification",
        name="Email verification",
        subject="Verify",
        required_context=["verification_url"],
    )
    payload = {
        "email": "person@example.com",
        "template_key": template.key,
        "idempotency_key": "verify-replay",
        "context": {"verification_url": "https://client.example/verify/placeholder"},
    }

    first = post_transactional(client, payload)
    second = post_transactional(client, payload | {"context": {}})

    assert first.status_code == 202
    assert second.status_code == 202
    assert second.json()["idempotent_replay"] is True
    assert TransactionalMessage.objects.count() == 1
    assert len(enqueued) == 1


def test_transactional_send_does_not_require_verified_or_marketing_subscribed_contact(
    client,
    audience,
    template,
    monkeypatch,
):
    enqueued = []
    monkeypatch.setattr("mailing.services.transactional.enqueue_transactional_email", enqueued.append)
    contact = Contact.objects.create(email="person@example.com", global_unsubscribed_at=timezone.now())
    Subscription.objects.create(
        contact=contact,
        audience=audience,
        client=template.client,
        status=SubscriptionStatus.UNSUBSCRIBED,
    )

    response = post_transactional(
        client,
        {
            "email": "person@example.com",
            "template_key": template.key,
            "context": {"product": "Datamailer"},
        },
    )

    assert response.status_code == 202
    assert TransactionalMessage.objects.get().status == TransactionalMessageStatus.QUEUED
    assert len(enqueued) == 1


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("hard_bounced_at", timezone.now(), "hard_bounce"),
        ("complained_at", timezone.now(), "complaint"),
    ],
)
def test_hard_suppressed_transactional_send_creates_skipped_audit_without_enqueue(
    client,
    template,
    monkeypatch,
    field,
    value,
    reason,
):
    enqueued = []
    monkeypatch.setattr("mailing.services.transactional.enqueue_transactional_email", enqueued.append)
    Contact.objects.create(email="person@example.com", **{field: value})

    response = post_transactional(
        client,
        {
            "email": "person@example.com",
            "template_key": template.key,
            "idempotency_key": f"suppressed-{reason}",
        },
    )

    message = TransactionalMessage.objects.get()
    event = EmailEvent.objects.get()
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "transactional_suppressed"
    assert response.json()["error"]["reason"] == reason
    assert message.status == TransactionalMessageStatus.SKIPPED
    assert message.last_error == reason
    assert event.event_type == EmailEventType.SKIPPED
    assert event.metadata == {"reason": reason}
    assert enqueued == []


def test_transactional_template_key_is_scoped_to_authenticated_client(
    client,
    other_client,
    api_client_record,
    monkeypatch,
):
    enqueued = []
    monkeypatch.setattr("mailing.services.transactional.enqueue_transactional_email", enqueued.append)
    EmailTemplate.objects.create(
        client=other_client,
        key="password-reset",
        name="Other client reset",
        subject="Reset",
    )
    own_template = EmailTemplate.objects.create(
        client=api_client_record,
        key="password-reset",
        name="Own reset",
        subject="Reset {{ product }}",
    )

    response = post_transactional(
        client,
        {
            "email": "person@example.com",
            "template_key": "password-reset",
            "idempotency_key": "reset-1",
            "context": {"product": "Datamailer"},
        },
    )

    assert response.status_code == 202
    message = TransactionalMessage.objects.get()
    assert message.template == own_template
    assert message.client == api_client_record
    assert enqueued[0]["template_id"] == own_template.id


def test_missing_or_campaign_only_template_returns_clear_404_without_mutation(
    client,
    api_client_record,
    monkeypatch,
):
    enqueued = []
    monkeypatch.setattr("mailing.services.transactional.enqueue_transactional_email", enqueued.append)
    EmailTemplate.objects.create(
        client=api_client_record,
        key="campaign-layout",
        name="Campaign layout",
        subject="News",
        is_transactional=False,
    )

    response = post_transactional(
        client,
        {
            "email": "person@example.com",
            "template_key": "campaign-layout",
        },
    )

    assert response.status_code == 404
    assert response.json()["error"]["fields"] == {"template_key": "not_found"}
    assert Contact.objects.count() == 0
    assert TransactionalMessage.objects.count() == 0
    assert EmailEvent.objects.count() == 0
    assert enqueued == []


def test_inactive_transactional_template_returns_clear_404_without_mutation(
    client,
    api_client_record,
    monkeypatch,
):
    enqueued = []
    monkeypatch.setattr("mailing.services.transactional.enqueue_transactional_email", enqueued.append)
    EmailTemplate.objects.create(
        client=api_client_record,
        key="inactive",
        name="Inactive",
        subject="Inactive",
        is_active=False,
    )

    response = post_transactional(
        client,
        {
            "email": "person@example.com",
            "template_key": "inactive",
        },
    )

    assert response.status_code == 404
    assert response.json()["error"]["fields"] == {"template_key": "not_found"}
    assert Contact.objects.count() == 0
    assert TransactionalMessage.objects.count() == 0
    assert EmailEvent.objects.count() == 0
    assert enqueued == []


@pytest.mark.parametrize(
    ("payload", "field"),
    [
        ({"template_key": "email-verification"}, "email"),
        ({"email": "not-email", "template_key": "email-verification"}, "email"),
        ({"email": "person@example.com"}, "template_key"),
        ({"email": "person@example.com", "template_key": "email-verification", "context": []}, "context"),
        ({"email": "person@example.com", "template_key": "email-verification", "metadata": []}, "metadata"),
        ({"email": "person@example.com", "template_key": "email-verification", "reply_to": "not-email"}, "reply_to"),
        ({"email": "person@example.com", "template_key": "email-verification", "cc": ["not-email"]}, "cc.0"),
        ({"email": "person@example.com", "template_key": "email-verification", "bcc": {"email": "x@y.z"}}, "bcc"),
        ({"email": "person@example.com", "template_key": "email-verification", "headers": []}, "headers"),
        (
            {
                "email": "person@example.com",
                "template_key": "email-verification",
                "headers": {"Subject": "override"},
            },
            "headers.Subject",
        ),
        (
            {
                "email": "person@example.com",
                "template_key": "email-verification",
                "message_parts": [{"content_type": "application/pdf", "content": "..."}],
            },
            "message_parts.0.content_type",
        ),
        (
            {"email": "person@example.com", "template_key": "email-verification", "idempotency_key": []},
            "idempotency_key",
        ),
    ],
)
def test_transactional_validation_errors_do_not_mutate(client, template, payload, field, monkeypatch):
    enqueued = []
    monkeypatch.setattr("mailing.services.transactional.enqueue_transactional_email", enqueued.append)

    response = post_transactional(client, payload)

    assert response.status_code == 400
    assert field in response.json()["error"]["fields"]
    assert Contact.objects.count() == 0
    assert TransactionalMessage.objects.count() == 0
    assert EmailEvent.objects.count() == 0
    assert enqueued == []


def test_transactional_models_are_available_in_admin():
    assert isinstance(admin.site._registry[EmailTemplate], EmailTemplateAdmin)
    assert isinstance(admin.site._registry[TransactionalMessage], TransactionalMessageAdmin)
    assert isinstance(admin.site._registry[EmailEvent], EmailEventAdmin)


# --- Reconciliation: GET /api/transactional/messages?since= ------------------


def get_reconciliation(django_client, since, raw_key=API_KEY):
    return django_client.get(
        reverse("mailing:api_transactional_messages_reconcile"),
        data={"since": since} if since is not None else {},
        **auth_headers(raw_key),
    )


def seed_reconciliation_message(client_record, contact, template, *, key, status, **fields):
    return TransactionalMessage.objects.create(
        client=client_record,
        contact=contact,
        email=contact.email,
        template=template,
        template_key=template.key,
        idempotency_key=key,
        status=status,
        **fields,
    )


def test_reconciliation_requires_auth(client):
    response = client.get(reverse("mailing:api_transactional_messages_reconcile"), data={"since": "2026-01-01T00:00:00+00:00"})
    assert response.status_code == 401


def test_reconciliation_requires_since(api_client_record, client):
    response = get_reconciliation(client, None)
    assert response.status_code == 400
    assert response.json()["error"]["fields"] == {"since": "required"}


def test_reconciliation_rejects_unparseable_since(api_client_record, client):
    response = get_reconciliation(client, "not-a-date")
    assert response.status_code == 400
    assert response.json()["error"]["fields"] == {"since": "must_be_iso_datetime"}


def test_reconciliation_reports_only_this_clients_recent_messages(
    api_client_record,
    other_client_record,
    client,
    contact,
    template,
):
    now = timezone.now()
    # updated_at is an auto_now field: backdate through a queryset update.
    bounced = seed_reconciliation_message(
        api_client_record,
        contact,
        template,
        key="reconcile-bounced",
        status=TransactionalMessageStatus.BOUNCED,
    )
    TransactionalMessage.objects.filter(pk=bounced.pk).update(updated_at=now - timedelta(minutes=3))
    old_message = seed_reconciliation_message(
        api_client_record,
        contact,
        template,
        key="reconcile-old",
        status=TransactionalMessageStatus.SENT,
    )
    TransactionalMessage.objects.filter(pk=old_message.pk).update(updated_at=now - timedelta(days=2))
    seed_reconciliation_message(
        api_client_record,
        contact,
        template,
        key="",
        status=TransactionalMessageStatus.SENT,
    )
    seed_reconciliation_message(
        other_client_record,
        contact,
        template,
        key="reconcile-other-client",
        status=TransactionalMessageStatus.SENT,
    )

    response = get_reconciliation(client, (now - timedelta(hours=1)).isoformat())

    assert response.status_code == 200
    rows = response.json()["messages"]
    assert [row["id"] for row in rows] == [str(bounced.pk)]
    assert rows[0]["client_reference"] == "reconcile-bounced"
    assert rows[0]["status"] == "bounced"
    assert rows[0]["template_key"] == template.key
    assert rows[0]["template_version"] == 1
    assert rows[0]["reason_code"] == "hard_bounce"
    assert parse_datetime(rows[0]["updated_at"]) is not None


def test_reconciliation_maps_statuses_for_the_package_vocabulary(
    api_client_record,
    client,
    contact,
    template,
):
    now = timezone.now()
    cases = {
        "reconcile-queued": (TransactionalMessageStatus.QUEUED, "queued", ""),
        "reconcile-sending": (TransactionalMessageStatus.SENDING, "retrying", ""),
        "reconcile-sent": (TransactionalMessageStatus.SENT, "sent", ""),
        "reconcile-delivered": (TransactionalMessageStatus.SENT, "delivered", ""),
        "reconcile-skipped": (TransactionalMessageStatus.SKIPPED, "suppressed", "category_unsubscribe"),
        "reconcile-skipped-raw": (TransactionalMessageStatus.SKIPPED, "suppressed", "suppressed"),
        "reconcile-failed": (TransactionalMessageStatus.FAILED, "failed", "send_failed"),
        "reconcile-complained": (TransactionalMessageStatus.COMPLAINED, "complained", "complaint"),
        "reconcile-soft": (TransactionalMessageStatus.SENT, "sent", "soft_bounce"),
    }
    for index, (key, (status, _, _)) in enumerate(cases.items()):
        fields = {}
        if key == "reconcile-delivered":
            fields["delivered_at"] = now
        if key == "reconcile-skipped":
            fields["metadata"] = {"reason": "category_unsubscribe"}
        if key == "reconcile-skipped-raw":
            fields["metadata"] = {"reason": "some raw provider note"}
        if key == "reconcile-soft":
            fields["last_error"] = "soft_bounce"
        seed_reconciliation_message(
            api_client_record,
            contact,
            template,
            key=key,
            status=status,
            updated_at=now - timedelta(minutes=index + 1),
            **fields,
        )

    response = get_reconciliation(client, (now - timedelta(hours=1)).isoformat())

    assert response.status_code == 200
    rows = {row["client_reference"]: row for row in response.json()["messages"]}
    assert set(rows) == set(cases)
    for key, (_, expected_status, expected_reason) in cases.items():
        assert rows[key]["status"] == expected_status, key
        assert rows[key]["reason_code"] == expected_reason, key


def test_transactional_campaign_details_counts_and_access(client, audience, api_client_record, template, django_user_model):
    recipient_list = RecipientList.objects.create(client=api_client_record, audience=audience, key="scores", name="Homework scores")
    campaign = TransactionalCampaign.objects.create(client=api_client_record, recipient_list=recipient_list, template_key=template.key, idempotency_key="homework:3")
    contact = Contact.objects.create(email="test@example.com")
    for status in TransactionalMessageStatus.values:
        TransactionalMessage.objects.create(
            client=api_client_record, contact=contact, template=template,
            template_key=template.key, email=contact.email, campaign=campaign,
            status=status, delivered_at=timezone.now() if status == "sent" else None,
        )
    # Unrelated mail must not inflate this campaign's counts.
    TransactionalMessage.objects.create(client=api_client_record, contact=contact, template=template, template_key=template.key, email=contact.email)
    url = reverse("mailing:transactional_campaign_detail", args=[campaign.pk])
    lookup = reverse("mailing:transactional_campaign_lookup")
    assert client.get(url).status_code == 302
    assert client.get(lookup).status_code == 302
    user = django_user_model.objects.create_user(username="reader", password="test")
    client.force_login(user)
    assert client.get(url).status_code == 302
    user.is_staff = True
    user.save()
    response = client.get(url)
    assert response.status_code == 200
    assert response.context["counts"]["total"] == len(TransactionalMessageStatus.values)
    assert response.context["counts"]["delivered"] == 1
    for status in TransactionalMessageStatus.values:
        assert response.context["counts"][status] == 1
    assert b"Bounced" in response.content
    assert b"Queued" in response.content
    assert b"Failed" in response.content
    assert client.get(lookup, {"client": api_client_record.slug, "idempotency_key": "homework:3"}).url == url
    waiting = client.get(lookup, {"client": "another-client", "idempotency_key": "homework:3"})
    assert b"Waiting for CMP" in waiting.content
    assert client.post(url).status_code == 405


def test_historical_list_sends_are_backfilled_exactly(audience, api_client_record, template):
    recipient_list = RecipientList.objects.create(client=api_client_record, audience=audience, key="scores", name="Scores")
    contact = Contact.objects.create(email="test@example.com")
    messages = []
    for key, source in [("homework:3", "submission:1"), ("homework:3", "submission:2"), ("homework:30", "submission:3")]:
        messages.append(TransactionalMessage.objects.create(
            client=api_client_record, contact=contact, email=contact.email,
            template=template, template_key=template.key, status="sent",
            idempotency_key=f"{key}:{source}",
            metadata={"recipient_list_key": recipient_list.key, "source_object_key": source},
        ))
    migration = import_module("mailing.migrations.0032_backfill_transactional_campaigns")
    migration.backfill(apps, None)
    migration.backfill(apps, None)
    for message in messages:
        message.refresh_from_db()
    assert messages[0].campaign_id == messages[1].campaign_id
    assert messages[0].campaign_id != messages[2].campaign_id
    assert messages[0].campaign.idempotency_key == "homework:3"
    assert TransactionalCampaign.objects.count() == 2
