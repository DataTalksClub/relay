import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone

from mailing.models import (
    Audience,
    Client,
    Contact,
    ContactTag,
    EmailEvent,
    EmailEventType,
    EmailTemplate,
    OperatorAudit,
    Organization,
    Subscription,
    SubscriptionStatus,
    Tag,
    TransactionalMessage,
    TransactionalMessageStatus,
)
from mailing.services.admin_auth import create_admin_api_key
from mailing.services.auth import create_client_api_key
from mailing.services.email_layouts import ensure_default_layouts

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
    ensure_default_layouts()
    create_client_api_key(client=client, name="Tag welcome test", raw_api_key=API_KEY)
    return client


@pytest.fixture
def audience(organization):
    return Audience.objects.create(organization=organization, name="DataTalksClub", slug="datatalks-club")


@pytest.fixture
def template(api_client_record):
    return EmailTemplate.objects.create(
        client=api_client_record,
        key="course-welcome",
        name="Course welcome",
        subject="Welcome to {{ course_name }}",
        html_body="<p>Welcome to {{ course_name }}</p>",
        text_body="Welcome to {{ course_name }}",
        required_context=[{"name": "course_name", "description": "Course name."}],
    )


def auth_headers(raw_key=API_KEY):
    return {"HTTP_AUTHORIZATION": f"Bearer {raw_key}"}


def post_tag_welcome(django_client, payload, raw_key=API_KEY):
    return django_client.post(
        reverse("mailing:api_tag_welcome_send"),
        data=payload,
        content_type="application/json",
        **auth_headers(raw_key),
    )


def base_payload(audience, api_client_record, **overrides):
    payload = {
        "audience": audience.slug,
        "client": api_client_record.slug,
        "tag": "ml-zoomcamp-2026",
        "template_key": "course-welcome",
        "idempotency_key": "welcome:ml-zoomcamp-2026:001",
        "context": {"course_name": "ML Zoomcamp"},
    }
    payload.update(overrides)
    return payload


def test_tag_welcome_creates_contact_tags_and_queues_message(
    client, audience, api_client_record, template, monkeypatch
):
    enqueued = []
    monkeypatch.setattr(
        "mailing.services.tag_welcome.enqueue_transactional_email_batch",
        lambda *args, **kwargs: enqueued.append((args, kwargs)),
    )

    response = post_tag_welcome(
        client, base_payload(audience, api_client_record, emails=["Learner@Example.COM"])
    )

    assert response.status_code == 202
    body = response.json()
    assert body["tag"] == "ml-zoomcamp-2026"
    assert body["targeted_count"] == 1
    assert body["enqueued_count"] == 1
    assert body["skipped_count"] == 0
    assert body["idempotent_replay_count"] == 0
    assert body["not_tagged_count"] == 0

    contact = Contact.objects.get(normalized_email="learner@example.com")
    assert ContactTag.objects.filter(contact=contact, tag__slug="ml-zoomcamp-2026").exists()
    message = TransactionalMessage.objects.get()
    assert message.email == "learner@example.com"
    assert message.subject == "Welcome to ML Zoomcamp"
    assert message.status == TransactionalMessageStatus.QUEUED
    assert message.idempotency_key == "welcome:ml-zoomcamp-2026:001:contact-%d" % contact.id
    assert message.metadata["tag"] == "ml-zoomcamp-2026"
    assert message.metadata["tag_welcome"] is True
    assert EmailEvent.objects.filter(
        transactional_message=message, event_type=EmailEventType.QUEUED
    ).exists()
    assert enqueued and enqueued[0][0][0] == [message.id]
    assert enqueued[0][1]["template_key"] == "course-welcome"


def test_tag_welcome_replay_is_idempotent(client, audience, api_client_record, template, monkeypatch):
    monkeypatch.setattr("mailing.services.tag_welcome.enqueue_transactional_email_batch", lambda *a, **k: None)

    payload = base_payload(audience, api_client_record, emails=["learner@example.com"])
    assert post_tag_welcome(client, payload).status_code == 202
    response = post_tag_welcome(client, payload)

    assert response.status_code == 202
    body = response.json()
    assert body["idempotent_replay_count"] == 1
    assert body["enqueued_count"] == 0
    assert TransactionalMessage.objects.count() == 1


def test_tag_welcome_bulk_cohort_without_recipient_list(
    client, audience, api_client_record, template, monkeypatch
):
    monkeypatch.setattr("mailing.services.tag_welcome.enqueue_transactional_email_batch", lambda *a, **k: None)
    tag = Tag.objects.create(audience=audience, name="ML Zoomcamp 2026", slug="ml-zoomcamp-2026")
    tagged = []
    for email in ("one@example.com", "two@example.com"):
        contact = Contact.objects.create(email=email)
        ContactTag.objects.create(contact=contact, tag=tag)
        tagged.append(contact)

    response = post_tag_welcome(client, base_payload(audience, api_client_record))

    assert response.status_code == 202
    body = response.json()
    assert body["targeted_count"] == 2
    assert body["enqueued_count"] == 2
    assert {message.email for message in TransactionalMessage.objects.all()} == {
        "one@example.com",
        "two@example.com",
    }


def test_tag_welcome_no_add_tag_reports_not_tagged(client, audience, api_client_record, template, monkeypatch):
    monkeypatch.setattr("mailing.services.tag_welcome.enqueue_transactional_email_batch", lambda *a, **k: None)
    contact = Contact.objects.create(email="learner@example.com")
    Subscription.objects.create(
        contact=contact, audience=audience, client=api_client_record, status=SubscriptionStatus.SUBSCRIBED
    )

    response = post_tag_welcome(
        client,
        base_payload(audience, api_client_record, contact_ids=[contact.id], add_tag=False),
    )

    assert response.status_code == 202
    body = response.json()
    assert body["targeted_count"] == 0
    assert body["not_tagged_count"] == 1
    assert body["not_tagged"][0]["contact_id"] == contact.id
    assert TransactionalMessage.objects.count() == 0


def test_tag_welcome_contact_ids_add_tag_by_default(client, audience, api_client_record, template, monkeypatch):
    monkeypatch.setattr("mailing.services.tag_welcome.enqueue_transactional_email_batch", lambda *a, **k: None)
    contact = Contact.objects.create(email="learner@example.com")
    Subscription.objects.create(
        contact=contact, audience=audience, client=api_client_record, status=SubscriptionStatus.SUBSCRIBED
    )

    response = post_tag_welcome(
        client, base_payload(audience, api_client_record, contact_ids=[contact.id])
    )

    assert response.status_code == 202
    assert response.json()["enqueued_count"] == 1
    assert ContactTag.objects.filter(contact=contact, tag__slug="ml-zoomcamp-2026").exists()


def test_tag_welcome_requires_inactive_template_rejected(client, audience, api_client_record, template):
    template.is_active = False
    template.save(update_fields=["is_active", "updated_at"])

    response = post_tag_welcome(
        client, base_payload(audience, api_client_record, emails=["learner@example.com"])
    )

    assert response.status_code == 404
    assert response.json()["error"]["fields"] == {"template_key": "not_found"}
    assert TransactionalMessage.objects.count() == 0


def test_tag_welcome_suppressed_contact_is_skipped(client, audience, api_client_record, template, monkeypatch):
    monkeypatch.setattr("mailing.services.tag_welcome.enqueue_transactional_email_batch", lambda *a, **k: None)
    contact = Contact.objects.create(email="learner@example.com", hard_bounced_at=timezone.now())

    response = post_tag_welcome(
        client, base_payload(audience, api_client_record, emails=["learner@example.com"])
    )

    assert response.status_code == 202
    body = response.json()
    assert body["skipped_count"] == 1
    assert body["enqueued_count"] == 0
    assert body["skipped"][0]["reason"] == "hard_bounce"
    assert ContactTag.objects.filter(contact=contact, tag__slug="ml-zoomcamp-2026").exists()


def test_tag_welcome_rejects_cross_client_contact_ids(
    client, audience, api_client_record, template, organization
):
    other = Client.objects.create(organization=organization, name="Other", slug="other")
    contact = Contact.objects.create(email="learner@example.com")

    response = post_tag_welcome(
        client, base_payload(audience, api_client_record, contact_ids=[contact.id])
    )

    assert response.status_code == 404
    assert other.slug == "other"
    assert TransactionalMessage.objects.count() == 0


def test_tag_welcome_requires_idempotency_key(client, audience, api_client_record, template):
    payload = base_payload(audience, api_client_record, emails=["learner@example.com"])
    del payload["idempotency_key"]

    response = post_tag_welcome(client, payload)

    assert response.status_code == 400
    assert response.json()["error"]["fields"] == {"idempotency_key": "required"}


def test_tag_welcome_requires_context(client, audience, api_client_record, template):
    payload = base_payload(audience, api_client_record, emails=["learner@example.com"], context={})

    response = post_tag_welcome(client, payload)

    assert response.status_code == 400
    assert response.json()["error"]["fields"] == {"context.course_name": "required"}
    assert TransactionalMessage.objects.count() == 0


def test_tag_welcome_admin_scoped_route(client, audience, api_client_record, template, monkeypatch):
    monkeypatch.setattr("mailing.services.tag_welcome.enqueue_transactional_email_batch", lambda *a, **k: None)
    user = get_user_model().objects.create_user("admin-api", is_staff=True)
    _, token = create_admin_api_key(user=user, name="automation")

    response = client.post(
        f"/api/admin/clients/{api_client_record.id}/contacts/tag-welcome-send",
        data=base_payload(audience, api_client_record, emails=["learner@example.com"]),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    assert response.status_code == 202
    assert response.json()["enqueued_count"] == 1
    assert Contact.objects.filter(normalized_email="learner@example.com").exists()


def test_send_tag_welcome_command_dry_run_changes_nothing(
    client, audience, api_client_record, template, monkeypatch, capsys
):
    monkeypatch.setattr("mailing.services.tag_welcome.enqueue_transactional_email_batch", lambda *a, **k: None)
    Contact.objects.create(email="learner@example.com")

    call_command(
        "send_tag_welcome",
        "--client",
        api_client_record.slug,
        "--audience",
        audience.slug,
        "--tag",
        "ml-zoomcamp-2026",
        "--template-key",
        "course-welcome",
        "--idempotency-key",
        "welcome:cmd:001",
        "--emails",
        "learner@example.com",
        "--context",
        '{"course_name": "ML Zoomcamp"}',
        "--operator",
        "intake-test",
        "--dry-run",
    )

    out = capsys.readouterr().out
    assert "dry-run" in out
    assert "targets=1" in out
    assert TransactionalMessage.objects.count() == 0
    assert ContactTag.objects.count() == 0
    assert OperatorAudit.objects.filter(action="contact.tag_welcome_send_dry_run").count() == 1


def test_send_tag_welcome_command_confirm_sends(client, audience, api_client_record, template, monkeypatch, capsys):
    monkeypatch.setattr("mailing.services.tag_welcome.enqueue_transactional_email_batch", lambda *a, **k: None)

    call_command(
        "send_tag_welcome",
        "--client",
        api_client_record.slug,
        "--audience",
        audience.slug,
        "--tag",
        "ml-zoomcamp-2026",
        "--template-key",
        "course-welcome",
        "--idempotency-key",
        "welcome:cmd:002",
        "--emails",
        "learner@example.com",
        "--context",
        '{"course_name": "ML Zoomcamp"}',
        "--operator",
        "intake-test",
        "--confirm",
    )

    out = capsys.readouterr().out
    assert "enqueued=1" in out
    assert TransactionalMessage.objects.count() == 1
    assert ContactTag.objects.filter(tag__slug="ml-zoomcamp-2026").count() == 1
    assert OperatorAudit.objects.filter(action="contact.tag_welcome_send").count() == 1
