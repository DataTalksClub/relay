"""Focused tests for the campaign-totals coalescer (intake 849bbbea).

Covers only the new behavior in mailing/services/campaign_totals.py:
coalescing, delayed DB-deduplicated trailing tasks, RUNNING-not-suppressing,
convergence with no shared cache, enqueue-failure fallback, advisory lock
wiring, and overlapping tracking + SES writers.
"""

import threading
from datetime import timedelta

import pytest
from django.core.cache import cache
from django.db import DatabaseError, connection, connections
from django.test import override_settings
from django.utils import timezone
from django_tasks_db.models import DBTaskResult

from mailing import tasks
from mailing.models import (
    Audience,
    Campaign,
    CampaignRecipient,
    CampaignRecipientStatus,
    Client,
    Contact,
    Organization,
)
from mailing.services import campaign_totals, ses_webhooks, tracking
from mailing.services.campaign_totals import (
    ENGAGEMENT_KIND,
    PROVIDER_KIND,
    _advisory_lock_id,
    _trailing_lock_id,
    ensure_trailing_refresh,
    refresh_campaign_totals,
    request_totals_refresh,
)
from mailing.tests.task_helpers import drain_queue

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def _cold_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def campaign():
    organization = Organization.objects.create(name="Totals", slug="totals")
    audience = Audience.objects.create(organization=organization, name="T", slug="t")
    app_client = Client.objects.create(organization=organization, name="C", slug="c")
    return Campaign.objects.create(audience=audience, client=app_client, subject="W")


@pytest.fixture
def recipients(campaign):
    now = timezone.now()
    rows = []
    for i in range(10):
        contact = Contact.objects.create(email=f"totals-{i}@example.com", verified_at=now)
        rows.append(
            CampaignRecipient(
                campaign=campaign,
                contact=contact,
                email=contact.email,
                status=CampaignRecipientStatus.SENT,
                sent_at=now,
                ses_message_id=f"ses-totals-{i}",
            )
        )
    return CampaignRecipient.objects.bulk_create(rows)


@pytest.fixture
def scan_counter(monkeypatch):
    counts = {"n": 0}
    real = campaign_totals.refresh_campaign_totals

    def counting(campaign_id):
        counts["n"] += 1
        return real(campaign_id)

    monkeypatch.setattr(campaign_totals, "refresh_campaign_totals", counting)
    return counts


def _prime_cooldown(campaign_id):
    cache.set(campaign_totals.cooldown_key_for_tests(campaign_id), 1, timeout=60)


def _expire_trailings():
    DBTaskResult.objects.filter(
        status="READY",
        task_path__in=["mailing.tasks.refresh_campaign_engagement", "mailing.tasks.refresh_campaign_provider"],
    ).update(run_after=timezone.now() - timedelta(seconds=1))


def _ses_delivery(recipient, event_id):
    return ses_webhooks.process_ses_webhook(
        ses_webhooks.normalize_ses_webhook_worker_payload(
            {
                "Type": "Notification",
                "MessageId": event_id,
                "TopicArn": "arn:aws:sns:us-east-1:123:relay",
                "Message": (
                    '{"eventType":"Delivery","mail":{"messageId":"%s",'
                    '"timestamp":"2026-12-14T00:00:00.000Z"}}' % recipient.ses_message_id
                ),
                "Timestamp": "2026-12-14T00:00:00.000Z",
                "Signature": "datamailer-local-sns-signature",
            }
        )
    )


def test_burst_schedules_one_delayed_trailing_and_converges(campaign, recipients, scan_counter):
    assert request_totals_refresh(campaign.pk, ENGAGEMENT_KIND) is True
    for _ in range(9):
        assert request_totals_refresh(campaign.pk, ENGAGEMENT_KIND) is False
    assert scan_counter["n"] == 1

    trailing = DBTaskResult.objects.filter(
        task_path="mailing.tasks.refresh_campaign_engagement",
        status="READY",
        queue_name="tracking",
        backend_name="default",
    )
    assert trailing.count() == 1
    assert trailing.first().args_kwargs["args"] == [campaign.pk]
    assert trailing.first().run_after > timezone.now()

    _expire_trailings()
    assert drain_queue("tracking") >= 1
    assert scan_counter["n"] == 2
    campaign.refresh_from_db()
    assert (campaign.open_count, campaign.unique_open_count) == (0, 0)


def test_running_trailing_does_not_suppress_new_schedule(campaign, recipients, scan_counter):
    _prime_cooldown(campaign.pk)
    assert ensure_trailing_refresh(campaign.pk, ENGAGEMENT_KIND) is True
    first = DBTaskResult.objects.get(
        task_path="mailing.tasks.refresh_campaign_engagement", status="READY"
    )
    # A worker picked the trailing up: its snapshot cannot cover later events.
    DBTaskResult.objects.filter(pk=first.pk).update(status="RUNNING")
    assert ensure_trailing_refresh(campaign.pk, ENGAGEMENT_KIND) is True
    assert (
        DBTaskResult.objects.filter(task_path="mailing.tasks.refresh_campaign_engagement").count() == 2
    )

    DBTaskResult.objects.filter(pk=first.pk).update(status="SUCCESSFUL")
    _expire_trailings()
    drain_queue("tracking")
    campaign.refresh_from_db()
    assert scan_counter["n"] >= 1


@override_settings(SES_WEBHOOKS_SIGNATURE_MODE="mock")
def test_trailing_converges_without_shared_cache(campaign, recipients, scan_counter):
    assert request_totals_refresh(campaign.pk, PROVIDER_KIND) is True
    _ses_delivery(recipients[0], "no-cache-1")
    _prime_cooldown(campaign.pk)
    assert request_totals_refresh(campaign.pk, PROVIDER_KIND) is False
    cache.clear()  # a different process never saw any of these cache keys
    assert (
        DBTaskResult.objects.filter(
            task_path="mailing.tasks.refresh_campaign_provider", status="READY"
        ).count()
        == 1
    )
    _expire_trailings()
    drain_queue("provider-events")
    campaign.refresh_from_db()
    assert campaign.delivered_count == 1


def test_enqueue_failure_falls_back_to_sync_refresh(campaign, recipients, scan_counter, monkeypatch):
    class _BrokenUsing:
        def enqueue(self, *args, **kwargs):
            raise DatabaseError("task store down")

    class _BrokenTask:
        def using(self, **kwargs):
            return _BrokenUsing()

    monkeypatch.setattr(tasks, "refresh_campaign_provider", _BrokenTask())
    assert ensure_trailing_refresh(campaign.pk, PROVIDER_KIND) is True  # fell back, never raised
    assert scan_counter["n"] == 1
    campaign.refresh_from_db()
    assert campaign.delivered_count == 0  # refresh ran; nothing delivered yet


def test_advisory_lock_ids_stable_and_pg_lock_taken(campaign, monkeypatch):
    assert _advisory_lock_id(campaign.pk) == _advisory_lock_id(campaign.pk)
    assert _advisory_lock_id(campaign.pk) != _advisory_lock_id(campaign.pk + 1)
    assert _trailing_lock_id(ENGAGEMENT_KIND, campaign.pk) != _advisory_lock_id(campaign.pk)

    recorded = []

    class _Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params=None):
            recorded.append((sql, params))

    class _PgConnection:
        vendor = "postgresql"

        def cursor(self):
            return _Cursor()

    monkeypatch.setattr(campaign_totals, "connection", _PgConnection())
    refresh_campaign_totals(campaign.pk)
    locks = [params for sql, params in recorded if "pg_advisory_xact_lock" in sql]
    assert locks == [[_advisory_lock_id(campaign.pk)]]


@override_settings(SES_WEBHOOKS_SIGNATURE_MODE="mock")
def test_overlapping_tracking_and_provider_writers_converge(campaign, recipients, scan_counter):
    errors = []

    def worker(offset):
        try:
            for i in range(offset, 10, 2):
                tracking.apply_tracking_event(
                    {"kind": "open", "recipient_id": recipients[i].pk, "occurred_at": timezone.now().isoformat()}
                )
                _ses_delivery(recipients[(i + 1) % 10], f"overlap-{offset}-{i}")
        except Exception as exc:  # noqa: BLE001 - surfaced below
            errors.append(exc)
        finally:
            connections.close_all()

    if connection.vendor != "postgresql":
        # SQLite serializes writers; threads would only add "database is
        # locked" failures (same reason campaign sends run single-threaded on
        # sqlite). Interleave the two writers instead -- the cross-writer
        # snapshot race this covers is identical.
        worker(0)
        worker(1)
    else:
        threads = [threading.Thread(target=worker, args=(offset,)) for offset in (0, 1)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        assert not any(thread.is_alive() for thread in threads)
    assert errors == []

    _expire_trailings()
    drain_queue("tracking")
    drain_queue("provider-events")

    campaign.refresh_from_db()
    assert campaign.unique_open_count == 10
    assert campaign.open_count == 10
    assert campaign.delivered_count == 10
    assert campaign.unique_click_count == 0
    # Two writers, twenty events: a handful of scans, not one per event.
    assert scan_counter["n"] <= 8
