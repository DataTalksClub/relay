"""Operator controls for one transient transactional batch.

A one-off service batch (one ``transient-recipient-lists/transactional-send``
request) can pin the exact published template version, be read back as
aggregate counts keyed by its base idempotency key, and be withdrawn before
delivery. Delivery is stubbed: nothing here reaches a mail provider.
"""

import pytest
from django.urls import reverse

from mailing.models import EmailEvent, EmailEventType, EmailTemplate, TransactionalMessage, TransactionalMessageStatus
from mailing.services.transactional import build_transactional_queue_payload
from mailing.services.transactional_sender import send_transactional_email_from_queue
from mailing.services.transactional_versions import publish_transactional_template
from mailing.tests import test_transactional_api as transactional_api

# Shared pytest fixtures and helpers of the transactional API tests.
organization = transactional_api.organization
api_client_record = transactional_api.api_client_record
other_client = transactional_api.other_client
audience = transactional_api.audience
auth_headers = transactional_api.auth_headers

BATCH_KEY = "slack-pending-reminder-0123456789abcdef0123456789abcdef"


@pytest.fixture
def batches(monkeypatch):
    handed_off = []
    monkeypatch.setattr(
        "mailing.services.transactional.enqueue_transactional_email_batch",
        lambda message_ids, **kwargs: handed_off.append(list(message_ids)),
    )
    monkeypatch.setattr("mailing.services.transactional.enqueue_transactional_email", handed_off.append)
    return handed_off


@pytest.fixture
def reminder(api_client_record):
    template = EmailTemplate.objects.create(
        client=api_client_record,
        key="slack-pending-reminder",
        name="Reminder",
        subject="How to join the {{ site_name }} Slack (v1)",
        html_body="<p>Open your request: {{ request_url }}</p>",
        text_body="Open your request: {{ request_url }}",
        required_context=[{"name": "request_url"}, {"name": "site_name"}],
    )
    publish_transactional_template(template)
    template.subject = "How to join the {{ site_name }} Slack (v2)"
    template.save(update_fields=["subject", "updated_at"])
    publish_transactional_template(template)
    return template


def batch_payload(audience, client, *, members=3, template_version=1, idempotency_key=BATCH_KEY):
    payload = {
        "audience": audience.slug,
        "client": client.slug,
        "template_key": "slack-pending-reminder",
        "idempotency_key": idempotency_key,
        "list": {"key": idempotency_key, "name": "Slack pending reminder"},
        "context": {"request_url": "https://site.example/community/slack/", "site_name": "Example"},
        "members": [
            {"source_object_key": f"application-{index}", "email": f"applicant{index}@example.com", "status": "active"}
            for index in range(members)
        ],
    }
    if template_version is not None:
        payload["template_version"] = template_version
    return payload


def submit(django_client, payload):
    return django_client.post(
        reverse("mailing:api_transient_recipient_list_transactional_send"),
        data=payload,
        content_type="application/json",
        **auth_headers(),
    )


def readback(django_client, key=BATCH_KEY):
    return django_client.get(reverse("mailing:api_transient_batch", args=[key]), **auth_headers())


def cancel(django_client, key=BATCH_KEY):
    return django_client.post(
        reverse("mailing:api_transient_batch_cancel", args=[key]),
        data={},
        content_type="application/json",
        **auth_headers(),
    )


@pytest.mark.django_db
def test_explicit_version_pins_the_batch_even_when_a_newer_version_is_published(
    client, audience, api_client_record, reminder, batches
):
    response = submit(client, batch_payload(audience, api_client_record, template_version=1))

    assert response.status_code == 202, response.json()
    assert response.json()["template_version"] == 1
    messages = TransactionalMessage.objects.all()
    assert {message.template_version for message in messages} == {1}
    assert {message.subject for message in messages} == {"How to join the Example Slack (v1)"}


@pytest.mark.django_db
def test_unknown_version_rejects_the_whole_batch(client, audience, api_client_record, reminder, batches):
    response = submit(client, batch_payload(audience, api_client_record, template_version=9))

    assert response.status_code == 404
    assert TransactionalMessage.objects.count() == 0
    assert batches == []


@pytest.mark.django_db
@pytest.mark.parametrize("bad", [0, -1, "1", True, 1.5])
def test_invalid_version_is_rejected(client, audience, api_client_record, reminder, batches, bad):
    response = submit(client, batch_payload(audience, api_client_record, template_version=bad))

    assert response.status_code == 400
    assert response.json()["error"]["fields"] == {"template_version": "invalid"}
    assert TransactionalMessage.objects.count() == 0


@pytest.mark.django_db
def test_without_a_version_the_latest_published_version_renders(client, audience, api_client_record, reminder, batches):
    response = submit(client, batch_payload(audience, api_client_record, template_version=None))

    assert response.json()["template_version"] == 2


@pytest.mark.django_db
def test_replaying_the_same_batch_creates_and_hands_off_nothing_new(
    client, audience, api_client_record, reminder, batches, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=True):
        first = submit(client, batch_payload(audience, api_client_record)).json()
    with django_capture_on_commit_callbacks(execute=True):
        replay = submit(client, batch_payload(audience, api_client_record)).json()

    assert (first["created_count"], first["enqueued_count"], first["idempotent_replay_count"]) == (3, 3, 0)
    assert (replay["created_count"], replay["enqueued_count"], replay["idempotent_replay_count"]) == (0, 0, 3)
    assert TransactionalMessage.objects.count() == 3
    assert batches == [list(TransactionalMessage.objects.order_by("id").values_list("id", flat=True))]


@pytest.mark.django_db
def test_readback_reports_aggregate_counts_for_the_batch_only(client, audience, api_client_record, reminder, batches):
    submit(client, batch_payload(audience, api_client_record))
    submit(client, batch_payload(audience, api_client_record, members=2, idempotency_key="another-batch"))
    message = TransactionalMessage.objects.filter(idempotency_key=f"{BATCH_KEY}:application-0").get()
    message.status = TransactionalMessageStatus.SENT
    message.save(update_fields=["status"])

    response = readback(client)

    assert response.status_code == 200
    body = response.json()
    assert body["idempotency_key"] == BATCH_KEY
    assert body["message_count"] == 3
    assert body["status_counts"] == {"queued": 2, "sent": 1}
    assert body["pending_count"] == 2
    assert body["template_keys"] == ["slack-pending-reminder"]
    assert body["template_versions"] == [1]
    assert "applicant" not in response.content.decode()


@pytest.mark.django_db
def test_readback_and_cancel_are_scoped_to_the_calling_client(
    client, audience, api_client_record, other_client, reminder, batches
):
    submit(client, batch_payload(audience, api_client_record))
    TransactionalMessage.objects.update(client=other_client)

    assert readback(client).status_code == 404
    assert cancel(client).status_code == 404
    assert set(TransactionalMessage.objects.values_list("status", flat=True)) == {"queued"}


@pytest.mark.django_db
def test_cancel_withdraws_unclaimed_messages_and_the_sender_never_sends_them(
    client, audience, api_client_record, reminder, batches
):
    submit(client, batch_payload(audience, api_client_record))
    claimed = TransactionalMessage.objects.get(idempotency_key=f"{BATCH_KEY}:application-2")
    claimed.status = TransactionalMessageStatus.SENDING
    claimed.save(update_fields=["status"])

    response = cancel(client)

    assert response.status_code == 200
    body = response.json()
    assert body["cancelled_count"] == 2
    assert body["not_cancellable_count"] == 1
    assert body["status_counts"] == {"skipped": 2, "sending": 1}
    assert body["skip_reasons"] == {"batch_cancelled": 2}
    assert EmailEvent.objects.filter(event_type=EmailEventType.SKIPPED).count() == 2

    class NoProvider:
        def __getattr__(self, name):
            raise AssertionError(f"provider called: {name}")

    withdrawn = TransactionalMessage.objects.get(idempotency_key=f"{BATCH_KEY}:application-0")
    result = send_transactional_email_from_queue(build_transactional_queue_payload(withdrawn), client=NoProvider())
    assert result.status == TransactionalMessageStatus.SKIPPED

    again = cancel(client).json()
    assert again["cancelled_count"] == 0
    assert again["status_counts"] == {"skipped": 2, "sending": 1}


@pytest.mark.django_db
def test_unknown_batch_is_not_found(client, api_client_record):
    assert readback(client, "no-such-batch").status_code == 404
    assert cancel(client, "no-such-batch").status_code == 404
