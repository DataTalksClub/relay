"""Unexpected batch failures must not orphan PENDING recipients.

Campaign 318 (DTC Weekly #304, ~131k recipients) sat in ``sending`` with 214
recipients queued ~18h after the bulk send: one batch failed and its
unclaimed (PENDING) recipients had no task covering them anymore. Only
``RetryableCampaignSendError`` and ``CampaignSendInterrupted`` were requeued;
any other exception failed the task and stranded the remainder.

Covers:
1. a generic mid-batch error requeues the remaining PENDING recipients with
   backoff (bounded), instead of failing the batch;
2. exhaustion of the attempt budget still fails loudly (no infinite retry);
3. a deterministic payload error (recipient ids that do not belong to the
   campaign) fails fast with no pointless requeue;
4. a transient DB error still fails into the durable db-recovery path instead
   of the bounded requeue.
"""

import pytest
from django.db import OperationalError
from django.test import override_settings
from django.utils import timezone
from django_tasks_db.models import DBTaskResult

from mailing import tasks
from mailing.models import (
    Audience,
    Campaign,
    CampaignRecipient,
    CampaignRecipientStatus,
    CampaignStatus,
    Client,
    Contact,
    Organization,
)
from mailing.services.campaign_sender import CampaignSenderError

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def campaign_setup():
    org = Organization.objects.create(name="BatchError", slug="batcherror")
    audience = Audience.objects.create(organization=org, name="Members", slug="members")
    client = Client.objects.create(organization=org, name="Sender", slug="sender")
    campaign = Campaign.objects.create(
        audience=audience,
        client=client,
        external_key="batch-error-campaign",
        subject="Batch error",
        status=CampaignStatus.SENDING,
        html_body="<p>Hello</p>",
        text_body="Hello",
    )
    recipients = [
        CampaignRecipient.objects.create(
            campaign=campaign,
            contact=Contact.objects.create(email=f"batch-error-{index}@example.com"),
            email=f"batch-error-{index}@example.com",
        )
        for index in range(3)
    ]
    return campaign, recipients


def _payload(campaign, recipients):
    return {
        "contract": "campaign-email",
        "version": 1,
        "campaign_id": campaign.id,
        "batch_id": f"campaign-{campaign.id}-batch-1",
        "campaign_recipient_ids": [recipient.id for recipient in recipients],
    }


@override_settings(DEFAULT_FROM_EMAIL="newsletter@example.com", PUBLIC_BASE_URL="https://mail.example.com")
def test_unexpected_batch_error_requeues_remaining_pending(campaign_setup, settings, monkeypatch):
    settings.RELAY_CAMPAIGN_THROTTLE_MAX_ATTEMPTS = 5
    settings.RELAY_CAMPAIGN_THROTTLE_BASE_SECONDS = 30
    settings.RELAY_CAMPAIGN_THROTTLE_MAX_SECONDS = 900
    campaign, recipients = campaign_setup

    def boom_after_first(payload):
        now = timezone.now()
        CampaignRecipient.objects.filter(pk=payload["campaign_recipient_ids"][0]).update(
            status=CampaignRecipientStatus.SENT,
            sent_at=now,
            ses_message_id="ses-stub-1",
            last_error="",
            updated_at=now,
        )
        raise RuntimeError("connection reset by peer")

    monkeypatch.setattr(tasks, "send_campaign_batch", boom_after_first)
    outcome = tasks.send_campaign_email_batch.call(_payload(campaign, recipients), attempt=1)

    # The batch did not fail: the 2 still-PENDING recipients are requeued.
    assert outcome["deferred"] is True
    assert outcome["remaining"] == 2
    assert outcome["next_attempt"] == 2
    assert outcome["retry_in_seconds"] == 30
    retry = DBTaskResult.objects.filter(task_path="mailing.tasks.send_campaign_email_batch").get()
    assert retry.run_after > timezone.now()
    assert retry.args_kwargs["kwargs"] == {"attempt": 2}
    retry_ids = retry.args_kwargs["args"][0]["campaign_recipient_ids"]
    pending_ids = list(
        CampaignRecipient.objects.filter(campaign=campaign, status=CampaignRecipientStatus.PENDING)
        .order_by("id")
        .values_list("id", flat=True)
    )
    assert sorted(retry_ids) == sorted(pending_ids) == sorted(r.pk for r in recipients[1:])
    assert "error-retry-2" in retry.args_kwargs["args"][0]["batch_id"]


@override_settings(DEFAULT_FROM_EMAIL="newsletter@example.com", PUBLIC_BASE_URL="https://mail.example.com")
def test_unexpected_batch_error_exhaustion_fails_loudly(campaign_setup, settings, monkeypatch):
    settings.RELAY_CAMPAIGN_THROTTLE_MAX_ATTEMPTS = 1
    campaign, recipients = campaign_setup
    monkeypatch.setattr(
        tasks,
        "send_campaign_batch",
        lambda payload: (_ for _ in ()).throw(RuntimeError("statement timeout")),
    )
    with pytest.raises(RuntimeError, match="statement timeout"):
        tasks.send_campaign_email_batch.call(_payload(campaign, recipients), attempt=1)
    assert not DBTaskResult.objects.filter(task_path="mailing.tasks.send_campaign_email_batch").exists()


@override_settings(DEFAULT_FROM_EMAIL="newsletter@example.com", PUBLIC_BASE_URL="https://mail.example.com")
def test_invalid_recipient_ids_fail_fast_without_requeue(campaign_setup, settings, monkeypatch):
    settings.RELAY_CAMPAIGN_THROTTLE_MAX_ATTEMPTS = 5
    campaign, recipients = campaign_setup
    monkeypatch.setattr(
        tasks,
        "send_campaign_batch",
        lambda payload: (_ for _ in ()).throw(
            CampaignSenderError("invalid campaign recipient ids: missing=[999999], wrong_campaign=[]")
        ),
    )
    with pytest.raises(CampaignSenderError, match="invalid campaign recipient ids"):
        tasks.send_campaign_email_batch.call(_payload(campaign, recipients), attempt=1)
    # Replaying the identical corrupt payload could never succeed: no retry task.
    assert not DBTaskResult.objects.filter(task_path="mailing.tasks.send_campaign_email_batch").exists()
    assert CampaignRecipient.objects.filter(campaign=campaign, status=CampaignRecipientStatus.PENDING).count() == 3


@override_settings(DEFAULT_FROM_EMAIL="newsletter@example.com", PUBLIC_BASE_URL="https://mail.example.com")
def test_transient_db_error_fails_into_durable_recovery(campaign_setup, settings, monkeypatch):
    """Transient DB errors (connection slots, statement timeouts) must NOT be
    swallowed by the bounded requeue: every production batch is
    db_recovery-opted-in, and recover_campaign_db_batches retries those
    unbounded with a receipt. A bounded requeue here would strand the batch
    in a long outage."""
    settings.RELAY_CAMPAIGN_THROTTLE_MAX_ATTEMPTS = 5
    campaign, recipients = campaign_setup
    monkeypatch.setattr(
        tasks,
        "send_campaign_batch",
        lambda payload: (_ for _ in ()).throw(
            OperationalError("FATAL: remaining connection slots are reserved for roles with the SUPERUSER attribute")
        ),
    )
    with pytest.raises(OperationalError, match="remaining connection slots"):
        tasks.send_campaign_email_batch.call(_payload(campaign, recipients), attempt=1)
    assert not DBTaskResult.objects.filter(task_path="mailing.tasks.send_campaign_email_batch").exists()
    assert CampaignRecipient.objects.filter(campaign=campaign, status=CampaignRecipientStatus.PENDING).count() == 3
