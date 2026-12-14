"""Tracking retries apply exactly once per accepted request.

``record_open``/``record_click`` mint one stable identity per accepted request
(``provider_event_id = "trk-<uuid>"``) before enqueue. ``apply_tracking_event``
stores it on the ``EmailEvent`` row, which carries the existing
``unique_nonempty_provider_event_id`` constraint, and returns the committed
row on replay instead of incrementing again. The post-commit engagement
refresh is best-effort: its transient failure is covered by the durable
refresh task instead of replaying the whole increment.

Fault injection here covers the reported double-count path (a transient
failure after the increment/event/callback commit, before the refresh) plus
concurrent duplicates. Distinct requests keep distinct identities.
"""

import threading
from unittest import mock

import pytest
from django.db import DatabaseError, IntegrityError
from django.db import connection as default_connection
from django.test import override_settings
from django.utils import timezone
from django_tasks_db.models import DBTaskResult

from mailing.models import (
    Audience,
    Campaign,
    CampaignRecipient,
    CampaignRecipientStatus,
    Client,
    ClientCallback,
    CmpCallback,
    Contact,
    EmailEvent,
    EmailEventType,
    Organization,
    Subscription,
    SubscriptionStatus,
)
from mailing.services import tracking
from mailing.services.click_security import sign_click_redirect
from mailing.services.tokens import ensure_campaign_recipient_tokens
from mailing.services.tracking import apply_tracking_event, record_click, record_open
from mailing.tests.task_helpers import drain_queue

pytestmark = pytest.mark.django_db


@pytest.fixture
def recipient():
    organization = Organization.objects.create(name="DataTalksClub", slug="datatalksclub")
    audience = Audience.objects.create(organization=organization, name="DataTalksClub", slug="datatalks-club")
    app_client = Client.objects.create(organization=organization, name="Newsletter", slug="newsletter")
    contact = Contact.objects.create(email="reader@example.com", verified_at=timezone.now())
    Subscription.objects.create(contact=contact, audience=audience, status=SubscriptionStatus.SUBSCRIBED)
    campaign = Campaign.objects.create(audience=audience, client=app_client, subject="Weekly")
    return CampaignRecipient.objects.create(
        campaign=campaign,
        contact=contact,
        email=contact.email,
        status=CampaignRecipientStatus.SENT,
        sent_at=timezone.now(),
    )


def _open_payload(recipient_id):
    return {
        "kind": "open",
        "recipient_id": recipient_id,
        "occurred_at": timezone.now().isoformat(),
        "provider_event_id": "trk-test-open-1",
    }


def test_retry_of_same_payload_records_single_event_and_increment(recipient):
    """A delayed retry after a post-commit failure must not double count."""
    first = apply_tracking_event(_open_payload(recipient.pk))
    second = apply_tracking_event(_open_payload(recipient.pk))

    assert second.pk == first.pk
    assert EmailEvent.objects.filter(provider_event_id="trk-test-open-1").count() == 1
    assert EmailEvent.objects.filter(event_type=EmailEventType.OPEN).count() == 1
    recipient.refresh_from_db()
    assert recipient.open_count == 1


def test_post_commit_refresh_failure_does_not_replay(recipient):
    """Transient refresh failure is absorbed; no retry, no second event."""
    real_refresh = tracking.refresh_campaign_engagement_counts_if_due

    def flaky_refresh(campaign_id):
        flaky_refresh.calls += 1
        if flaky_refresh.calls == 1:
            raise DatabaseError("connection refused")
        return real_refresh(campaign_id)

    flaky_refresh.calls = 0
    with mock.patch.object(tracking, "refresh_campaign_engagement_counts_if_due", side_effect=flaky_refresh):
        event = apply_tracking_event(_open_payload(recipient.pk))

    assert event is not None
    assert EmailEvent.objects.filter(event_type=EmailEventType.OPEN).count() == 1
    recipient.refresh_from_db()
    assert recipient.open_count == 1
    # Covered by the durable refresh task instead of a full replay.
    assert DBTaskResult.objects.filter(task_path="mailing.tasks.refresh_campaign_engagement").exists()
    # The retry that the old code would have triggered stays a no-op.
    replay = apply_tracking_event(_open_payload(recipient.pk))
    assert replay.pk == event.pk
    assert EmailEvent.objects.filter(event_type=EmailEventType.OPEN).count() == 1


def test_concurrent_duplicate_that_committed_first_returns_winner(recipient):
    """The loser of a commit race returns the winner: one row, no increment."""
    winner = EmailEvent.objects.create(
        campaign=recipient.campaign,
        campaign_recipient=recipient,
        contact=recipient.contact,
        client=recipient.campaign.client,
        audience=recipient.campaign.audience,
        event_type=EmailEventType.OPEN,
        provider_event_id="trk-test-race-1",
    )
    result = apply_tracking_event(
        {
            "kind": "open",
            "recipient_id": recipient.pk,
            "occurred_at": timezone.now().isoformat(),
            "provider_event_id": "trk-test-race-1",
        }
    )

    assert result.pk == winner.pk
    assert EmailEvent.objects.filter(provider_event_id="trk-test-race-1").count() == 1
    recipient.refresh_from_db()
    assert recipient.open_count == 0


def test_unique_violation_without_winner_still_raises(recipient):
    """Only a genuine duplicate is absorbed; other constraint errors raise."""
    payload = _open_payload(recipient.pk)
    with mock.patch.object(
        EmailEvent.objects, "create", side_effect=IntegrityError("duplicate key value violates unique constraint")
    ):
        with pytest.raises(IntegrityError):
            apply_tracking_event(payload)


@override_settings(CMP_WEBHOOK_URL="https://cmp.example.com/api/datamailer/events", CMP_WEBHOOK_TOKEN="secret")
def test_single_callback_effect_per_accepted_request(recipient, monkeypatch):
    """One CMP outbox row per accepted request, even across retries."""
    monkeypatch.setattr(
        "mailing.services.cmp_callbacks.transaction.on_commit",
        lambda callback: callback(),
    )
    first = apply_tracking_event(_open_payload(recipient.pk))
    second = apply_tracking_event(_open_payload(recipient.pk))

    assert second.pk == first.pk
    assert CmpCallback.objects.filter(email_event=first).count() == 1
    # Campaign-scoped engagement stays on the CMP channel.
    assert ClientCallback.objects.count() == 0


def test_distinct_requests_keep_distinct_rows(recipient):
    """Two accepted opens are two rows and two increments."""
    token = ensure_campaign_recipient_tokens(recipient).tracking_token
    assert record_open(token) == recipient.pk
    assert record_open(token) == recipient.pk

    queued = list(DBTaskResult.objects.filter(task_path="mailing.tasks.process_tracking_event").order_by("id"))
    assert len(queued) == 2
    keys = [DBTaskResult.objects.get(pk=row.pk).args_kwargs["args"][0]["provider_event_id"] for row in queued]
    assert len(set(keys)) == 2
    assert all(key.startswith("trk-") for key in keys)

    assert drain_queue("tracking") == 2
    assert EmailEvent.objects.filter(event_type=EmailEventType.OPEN).count() == 2
    recipient.refresh_from_db()
    assert recipient.open_count == 2


def test_click_identity_flows_to_event_row(recipient):
    """Click payloads carry the identity through to the stored event."""
    token = ensure_campaign_recipient_tokens(recipient).tracking_token
    destination = "https://example.com/a"
    assert record_click(token, destination, sign_click_redirect(token, destination)) == recipient.pk

    row = DBTaskResult.objects.get(task_path="mailing.tasks.process_tracking_event")
    key = row.args_kwargs["args"][0]["provider_event_id"]
    assert key.startswith("trk-")

    assert drain_queue("tracking") == 1
    event = EmailEvent.objects.get(event_type=EmailEventType.CLICK)
    assert event.provider_event_id == key


def test_legacy_payload_without_identity_still_applies(recipient):
    """Jobs queued before the identity existed keep working (no replay key)."""
    event = apply_tracking_event(
        {"kind": "open", "recipient_id": recipient.pk, "occurred_at": timezone.now().isoformat()}
    )
    assert event is not None
    assert event.provider_event_id == ""
    recipient.refresh_from_db()
    assert recipient.open_count == 1


@pytest.mark.django_db(transaction=True)
@override_settings(CMP_WEBHOOK_URL="https://cmp.example.com/api/datamailer/events", CMP_WEBHOOK_TOKEN="secret")
def test_concurrent_duplicates_on_postgres_apply_once(monkeypatch, recipient):
    """Genuine two-thread race: separate connections, one row/effect.

    Runs only on PostgreSQL (SQLite in-memory gives each thread its own
    database). Both threads cross a barrier into ``apply_tracking_event``
    with the same payload; the recipient row lock serializes them and the
    loser returns the winner. Asserts one event, one increment and one CMP
    callback effect across both results.
    """
    if default_connection.vendor != "postgresql":
        pytest.skip("genuine race needs PostgreSQL row locking")

    recipient_id = recipient.pk
    monkeypatch.setattr(
        "mailing.services.cmp_callbacks.transaction.on_commit",
        lambda callback: callback(),
    )

    payload = {
        "kind": "open",
        "recipient_id": recipient_id,
        "occurred_at": timezone.now().isoformat(),
        "provider_event_id": "trk-test-pg-race-1",
    }
    barrier = threading.Barrier(2)
    results, errors = [], []

    def worker():
        try:
            barrier.wait(timeout=30)
            results.append(apply_tracking_event(dict(payload)))
        except Exception as exc:  # noqa: BLE001 - surfaced below
            errors.append(exc)
        finally:
            # Release this thread's connection so test-DB teardown can drop it.
            default_connection.close()

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert not any(thread.is_alive() for thread in threads)
    assert not errors
    assert len(results) == 2
    assert results[0] is not None and results[1] is not None
    assert results[0].pk == results[1].pk
    assert EmailEvent.objects.filter(provider_event_id="trk-test-pg-race-1").count() == 1
    assert EmailEvent.objects.filter(event_type=EmailEventType.OPEN).count() == 1
    assert CampaignRecipient.objects.get(pk=recipient_id).open_count == 1
    assert CmpCallback.objects.filter(email_event_id=results[0].pk).count() == 1
