"""AC1/AC2/AC5/AC6 proofs for the campaign send-speed intake (ac25fd92).

Simulator-only: every address here is example.com / simulator.amazonses.com;
nothing touches SES or a real inbox.
"""

import pytest
from django.conf import settings
from django.test import override_settings
from django.utils import timezone

from mailing import ses_rate_limiter as limiter
from mailing.models import (
    Audience,
    Campaign,
    CampaignRecipient,
    Client,
    Contact,
    Organization,
    SesRateLimitBucket,
    Subscription,
    SubscriptionStatus,
)
from mailing.services import campaign_sender as sender
from mailing.services.campaigns import (
    _campaign_email_payloads,
    _prioritize_ids_by_email,
    _prioritize_owner_test_recipients,
)
from mailing.tests.claim_finalize_harness import FaultSes

pytestmark = pytest.mark.django_db


def _make_campaign(emails, *, tag="ac"):
    organization = Organization.objects.create(name="Org", slug=f"org-{tag}")
    audience = Audience.objects.create(organization=organization, name="News", slug=f"news-{tag}")
    client = Client.objects.create(organization=organization, name="Client", slug=f"client-{tag}")
    campaign = Campaign.objects.create(
        audience=audience,
        client=client,
        subject="Hi",
        status="queued",
        html_body="<p>Hi</p>",
        text_body="Hi",
    )
    recipients = []
    for email in emails:
        contact = Contact.objects.create(email=email, verified_at=timezone.now())
        Subscription.objects.create(
            contact=contact,
            audience=audience,
            client=client,
            status=SubscriptionStatus.SUBSCRIBED,
        )
        recipients.append(CampaignRecipient.objects.create(campaign=campaign, contact=contact, email=email))
    return campaign, recipients


def test_single_speed_setting_default_240_and_concurrency_floor():
    assert float(settings.CAMPAIGN_SEND_RATE_PER_SECOND) == 240.0
    assert float(settings.SES_ACCOUNT_MAX_SEND_RATE_PER_SECOND) == 240.0
    # Concurrency derives from the same knob and can never drop below it.
    assert int(settings.CAMPAIGN_SEND_CONCURRENCY) >= 30


@override_settings(CAMPAIGN_SEND_RATE_PER_SECOND=220.0, SES_ACCOUNT_MAX_SEND_RATE_PER_SECOND=220.0)
def test_legacy_ses_max_send_rate_env_is_ignored(monkeypatch):
    monkeypatch.setenv("RELAY_SES_MAX_SEND_RATE", "45")
    config = limiter.limiter_config()
    assert config["base_rate"] == 220.0


def test_batch_payloads_are_disjoint_and_cover_all_ids():
    ids = list(range(1, 1201))
    payloads = _campaign_email_payloads(7, ids, 500)
    assert [len(p["campaign_recipient_ids"]) for p in payloads] == [500, 500, 200]
    flat = [rid for p in payloads for rid in p["campaign_recipient_ids"]]
    assert sorted(flat) == ids
    assert len(set(flat)) == len(flat)


def test_owner_and_simulator_addresses_go_first():
    rows = [
        (3, "user3@example.com"),
        (1, "alexey@datatalks.club"),
        (4, "user4@example.com"),
        (2, "success@simulator.amazonses.com"),
        (5, "alexey.s.grigoriev@gmail.com"),
    ]
    assert _prioritize_owner_test_recipients(rows) == [1, 2, 5, 3, 4]


def test_no_per_batch_full_recount(monkeypatch):
    """The full COUNT(*) recount runs once per send, not once per batch (AC2).

    A partial batch (recipients still PENDING/SENDING) must settle with only
    the cheap incremental bump; the exact recount fires for the batch that
    drains the campaign.
    """
    campaign, recipients = _make_campaign([f"u{i}@example.com" for i in range(5)], tag="ac-norecount")
    calls = []
    real_refresh = sender.refresh_campaign_send_counts
    monkeypatch.setattr(sender, "refresh_campaign_send_counts", lambda *a, **k: (calls.append(a), real_refresh(*a, **k))[1])
    ses = FaultSes(latency=0.0)
    with override_settings(SES_ACCOUNT_MAX_SEND_RATE_PER_SECOND=0, CAMPAIGN_SEND_CONCURRENCY=2):
        partial = sender.send_campaign_batch(
            {
                "campaign_id": campaign.id,
                "batch_id": "campaign-ac-batch-0001",
                "campaign_recipient_ids": [r.id for r in recipients[:3]],
            },
            ses_client=ses,
        )
        assert partial.sent_count == 3
        assert calls == [], "partial batch must not run the full recount"
        rest = sender.send_campaign_batch(
            {
                "campaign_id": campaign.id,
                "batch_id": "campaign-ac-batch-0002",
                "campaign_recipient_ids": [r.id for r in recipients[3:]],
            },
            ses_client=ses,
        )
        assert rest.sent_count == 2
        assert len(calls) == 1, "draining batch settles exact totals once"
    campaign.refresh_from_db()
    assert campaign.sent_count == 5
    assert campaign.status == "sent"


def test_resume_keeps_owner_first():
    campaign, recipients = _make_campaign(
        ["z1@example.com", "alexey@datatalks.club", "z2@example.com"], tag="ac-resume"
    )
    ids = [r.id for r in recipients]
    assert _prioritize_ids_by_email(campaign.id, ids)[0] == recipients[1].id


@pytest.mark.parametrize(("capacity", "ses_rate", "lease_floor"), [(48, 250, 4), (2, 250, 2), (48, 40, 1)])
@override_settings(SES_ACCOUNT_MAX_SEND_RATE_PER_SECOND=240.0)
def test_bulk_refill_waits_for_small_lease(monkeypatch, capacity, ses_rate, lease_floor):
    now = timezone.now()
    monkeypatch.setattr(limiter.timezone, "now", lambda: now)
    monkeypatch.setattr(limiter, "_discover_account_max_rate", lambda: ses_rate)
    config = {**limiter.limiter_config(), "capacity": capacity}
    bucket = SesRateLimitBucket.objects.create(
        key=limiter.bucket_key(),
        tokens=lease_floor - 1,
        last_refill=now,
        base_rate=240,
        capacity=capacity,
    )
    granted, wait = limiter._try_acquire_once(bucket.key, 1, 48, limiter.BULK, config)
    assert granted == 0
    assert wait == pytest.approx(1 / min(240, ses_rate))
    bucket.refresh_from_db()
    assert bucket.tokens == lease_floor - 1
    assert bucket.last_refill == now

    SesRateLimitBucket.objects.filter(pk=bucket.pk).update(tokens=lease_floor)
    assert limiter._try_acquire_once(bucket.key, 1, 48, limiter.BULK, config) == (lease_floor, 0)
    bucket.refresh_from_db()
    assert bucket.tokens == 0
