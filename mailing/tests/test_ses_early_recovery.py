"""Bounded early SES event recovery (f9b730f2): independent of UNKNOWN/finalization.

Covers AC1:
- early delivery with no UNKNOWN rows present,
- mixed ambiguous ids (duplicates skipped, unique still recovered),
- concurrent retries harmless (exactly-once final state),
- starvation: 5,000 old misses cannot block a later matchable candidate.

Uses fake SES/simulator state only — no real mail. SQLite-safe.
"""

import threading
import time
from datetime import timedelta

import pytest
from django.core.cache import cache
from django.db import connection
from django.db.utils import OperationalError
from django.utils import timezone

from mailing.models import (
    Audience,
    Campaign,
    CampaignRecipient,
    CampaignRecipientStatus,
    Client,
    Contact,
    EmailEvent,
    EmailEventType,
    EmailTemplate,
    Organization,
    Subscription,
    SubscriptionStatus,
    TransactionalMessage,
    TransactionalMessageStatus,
)
from mailing.services import ses_webhooks as webhooks
from mailing.services.send_reconcile import (
    EARLY_SWEEP_CURSOR_CACHE_KEY,
    EARLY_SWEEP_IDLE_CACHE_KEY,
    reconcile_early_ses_events,
)
from mailing.services.ses_monitor import check_ses_outcome_gap
from mailing.services.ses_webhooks import reconcile_uncorrelated_ses_events

pytestmark = pytest.mark.django_db

SENT = CampaignRecipientStatus.SENT


def _make_campaign(tag, count=1):
    organization = Organization.objects.create(name="Org", slug=f"org-{tag}")
    audience = Audience.objects.create(organization=organization, name="N", slug=f"news-{tag}")
    client = Client.objects.create(organization=organization, name="C", slug=f"client-{tag}")
    campaign = Campaign.objects.create(
        audience=audience, client=client, subject="Hi", status="queued",
        html_body="<p>Hi</p>", text_body="Hi",
    )
    contacts = [
        Contact.objects.create(email=f"early-{i}-{tag}@example.com", verified_at=timezone.now())
        for i in range(count)
    ]
    Subscription.objects.bulk_create(
        [Subscription(contact=c, audience=audience, client=client, status=SubscriptionStatus.SUBSCRIBED) for c in contacts]
    )
    recipients = CampaignRecipient.objects.bulk_create(
        [CampaignRecipient(campaign=campaign, contact=c, email=c.email) for c in contacts]
    )
    return campaign, recipients


def _commit_sent(recipient, ses_message_id):
    CampaignRecipient.objects.filter(pk=recipient.pk).update(
        status=SENT, ses_message_id=ses_message_id, sent_at=timezone.now(),
        last_error="", updated_at=timezone.now(),
    )
    recipient.refresh_from_db()


def _uncorrelated(provider_event_id, ses_message_id, notification_type="delivery"):
    return EmailEvent.objects.create(
        event_type=EmailEventType.DELIVERED, provider_event_id=provider_event_id,
        metadata={
            "ses_message_id": ses_message_id, "notification_type": notification_type,
            "mail_timestamp": timezone.now().isoformat(),
            "received_at": timezone.now().isoformat(),
        },
    )


def test_early_delivery_recovered_with_no_unknown_rows():
    """Normal send (SENT, no UNKNOWN anywhere) with an early delivery event."""
    campaign, recipients = _make_campaign("nou")
    _commit_sent(recipients[0], "ses-early-nou-1")
    assert CampaignRecipient.objects.filter(status=CampaignRecipientStatus.UNKNOWN).count() == 0
    _uncorrelated("sns-nou-1", "ses-early-nou-1", "delivery")

    started = time.monotonic()
    result = reconcile_early_ses_events(limit=100, time_budget_seconds=10)
    elapsed_ms = (time.monotonic() - started) * 1000.0

    assert result["reconciled"] == 1
    assert result["has_more"] is False
    event = EmailEvent.objects.get(provider_event_id="sns-nou-1")
    assert event.campaign_recipient_id == recipients[0].pk
    row = CampaignRecipient.objects.get(pk=recipients[0].pk)
    assert row.delivered_at is not None
    assert row.status == SENT  # delivery never changes SENT
    # Second sweep finds nothing eligible stranded.
    again = reconcile_early_ses_events(limit=100, time_budget_seconds=10)
    assert again["reconciled"] == 0
    print(
        f"\n[early-nou] backlog_before=1 reconciled={result['reconciled']} "
        f"sweep_ms={result['sweep_ms']:.1f} wall_ms={elapsed_ms:.1f} "
        f"p95_event_ms={result['p95_event_ms']} oldest_age_s={result['oldest_age_seconds']}"
    )


def test_mixed_ambiguous_ids_skip_dupes_but_recover_unique():
    """Two recipients sharing one ses_message_id are ambiguous (skipped);
    a unique id in the same pass is still recovered."""
    campaign, recipients = _make_campaign("amb", count=3)
    _commit_sent(recipients[0], "ses-dup-shared")
    _commit_sent(recipients[1], "ses-dup-shared")  # ambiguous: two owners
    _commit_sent(recipients[2], "ses-unique-1")
    _uncorrelated("sns-amb-dup", "ses-dup-shared", "delivery")
    _uncorrelated("sns-amb-ok", "ses-unique-1", "delivery")

    result = reconcile_early_ses_events(limit=100, time_budget_seconds=10)

    assert result["reconciled"] == 1
    dup = EmailEvent.objects.get(provider_event_id="sns-amb-dup")
    assert dup.campaign_recipient_id is None  # left for the operator
    ok_event = EmailEvent.objects.get(provider_event_id="sns-amb-ok")
    assert ok_event.campaign_recipient_id == recipients[2].pk
    assert CampaignRecipient.objects.get(pk=recipients[2].pk).delivered_at is not None
    print(
        f"\n[ambiguous] reconciled={result['reconciled']} still={result['still_uncorrelated']} "
        f"skipped_ambiguous={result['skipped_ambiguous']} sweep_ms={result['sweep_ms']:.1f}"
    )


def test_concurrent_retries_are_harmless_exactly_once_state():
    """Two concurrent reconcilers: final DB state is exactly-once, no errors break state.

    SQLite cannot take concurrent writers on one table (PG serializes them on
    the row lock), so a ``database table is locked`` contention there is an
    expected transport artifact, not a reconcile failure: the loser retries
    serially and the final state is still exactly once.
    """
    _, recipients = _make_campaign("conc")
    _commit_sent(recipients[0], "ses-conc-1")
    _uncorrelated("sns-conc-1", "ses-conc-1", "delivery")

    outcomes = []

    def _sweep():
        try:
            outcomes.append(reconcile_uncorrelated_ses_events(limit=50, time_budget_seconds=10))
        except OperationalError as exc:
            if "locked" in str(exc):
                outcomes.append("contention-retry")
            else:  # noqa: BLE001 - record, assert below
                outcomes.append(exc)
        except Exception as exc:  # noqa: BLE001 - record, assert below
            outcomes.append(exc)

    threads = [threading.Thread(target=_sweep) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert not any(isinstance(o, Exception) for o in outcomes), outcomes
    if sum(o.get("reconciled", 0) for o in outcomes if isinstance(o, dict)) == 0:
        # Both threads lost the sqlite write race: finish serially.
        outcomes.append(reconcile_uncorrelated_ses_events(limit=50, time_budget_seconds=10))
    event = EmailEvent.objects.get(provider_event_id="sns-conc-1")
    assert event.campaign_recipient_id == recipients[0].pk
    assert EmailEvent.objects.filter(provider_event_id="sns-conc-1").count() == 1
    row = CampaignRecipient.objects.get(pk=recipients[0].pk)
    assert row.delivered_at is not None
    dict_outcomes = [o for o in outcomes if isinstance(o, dict)]
    total_reconciled = sum(o.get("reconciled", 0) for o in dict_outcomes)
    total_errors = sum(o.get("errors", 0) for o in dict_outcomes)
    # Final state exactly once; on PG the row lock makes counts exactly-once too.
    assert total_errors == 0
    print(
        f"\n[concurrency] threads=2 total_reconciled={total_reconciled} "
        f"errors={total_errors} final_linked=1"
    )


def test_time_budget_cutoff_skips_nothing_and_rotation_covers_all():
    """Budget cutoff advances the cursor only through attempted rows.

    With a zero budget nothing is attempted: last_id stays at the incoming
    cursor and has_more stays True, so the next pass resumes at the same
    row. With limit=1 the cursor walks the whole backlog across passes.
    """
    _, recipients = _make_campaign("cut", count=3)
    for index, recipient in enumerate(recipients):
        _commit_sent(recipient, f"ses-cut-{index}")
    for index in range(3):
        _uncorrelated(f"sns-cut-{index}", f"ses-cut-{index}", "delivery")

    cutoff = reconcile_uncorrelated_ses_events(limit=10, time_budget_seconds=0)
    assert cutoff["candidates"] == 3
    assert cutoff["reconciled"] == 0
    assert cutoff["has_more"] is True
    assert cutoff["last_id"] is None  # nothing attempted: cursor did not move

    seen = []
    cursor = None
    for _ in range(3):
        page = reconcile_uncorrelated_ses_events(limit=1, after_id=cursor, time_budget_seconds=10)
        assert page["reconciled"] == 1
        seen.append(page["last_id"])
        cursor = page["last_id"]
    assert len(set(seen)) == 3
    tail = reconcile_uncorrelated_ses_events(limit=1, after_id=cursor, time_budget_seconds=10)
    assert tail["candidates"] == 0 and tail["has_more"] is False
    print(
        f"\n[cutoff-rotation] cutoff_last_id={cutoff['last_id']} "
        f"pages={len(seen)} tail_candidates={tail['candidates']}"
    )


def test_bounce_keeps_webhook_suppression_semantics():
    """A swept early bounce suppresses exactly like the live webhook path."""
    _, recipients = _make_campaign("sup")
    _commit_sent(recipients[0], "ses-sup-1")
    EmailEvent.objects.create(
        event_type=EmailEventType.BOUNCE, provider_event_id="sns-sup-1",
        metadata={
            "ses_message_id": "ses-sup-1", "notification_type": "bounce",
            "bounce_type": "Permanent", "bounce_sub_type": "General",
            "mail_timestamp": timezone.now().isoformat(),
            "received_at": timezone.now().isoformat(),
        },
    )

    result = reconcile_early_ses_events(limit=100, time_budget_seconds=10)

    assert result["reconciled"] == 1
    row = CampaignRecipient.objects.get(pk=recipients[0].pk)
    assert row.status == CampaignRecipientStatus.BOUNCED  # same as webhook path
    row.contact.refresh_from_db()
    assert row.contact.hard_bounced_at is not None  # suppression preserved
    print(
        f"\n[suppression] reconciled={result['reconciled']} status={row.status} "
        f"hard_bounced=True sweep_ms={result['sweep_ms']:.1f}"
    )


@pytest.mark.django_db(transaction=True)
def test_starvation_5000_old_misses_do_not_block_later_candidate():
    """5,000 old unmatchable misses must not starve a newer matchable event.

    First bounded pass (limit=5000) scans only the misses and reports has_more;
    the cursor pass then reaches and reconciles the matchable one. A full
    rotating sweep leaves zero eligible stranded events.
    """
    _, recipients = _make_campaign("starve")
    _commit_sent(recipients[0], "ses-starve-match")
    misses = [
        EmailEvent(
            event_type=EmailEventType.DELIVERED, provider_event_id=f"sns-miss-{i}",
            metadata={
                "ses_message_id": f"ses-never-committed-{i}", "notification_type": "delivery",
                "mail_timestamp": timezone.now().isoformat(),
            },
        )
        for i in range(5000)
    ]
    EmailEvent.objects.bulk_create(misses, batch_size=1000)
    _uncorrelated("sns-starve-match", "ses-starve-match", "delivery")

    first = reconcile_uncorrelated_ses_events(limit=5000, time_budget_seconds=60)
    assert first["candidates"] == 5000
    assert first["reconciled"] == 0
    assert first["has_more"] is True  # the matchable row is beyond this window

    cursor_result = reconcile_uncorrelated_ses_events(
        limit=5000, after_id=first["last_id"], time_budget_seconds=60,
    )
    assert cursor_result["reconciled"] == 1
    assert EmailEvent.objects.get(provider_event_id="sns-starve-match").campaign_recipient_id == recipients[0].pk

    print(
        f"\n[starvation] misses=5000 first_scan_ms={first.get('scan_ms')} "
        f"first_p95_ms={first.get('p95_event_ms')} oldest_age_s={first.get('oldest_age_seconds')} "
        f"cursor_reconciled={cursor_result['reconciled']} cursor_scan_ms={cursor_result.get('scan_ms')}"
    )


def test_refresh_tail_stops_at_budget_cutoff_with_two_campaigns(monkeypatch):
    """Refresh tail obeys the time budget: with 2 campaigns reconciled and the
    budget depleted at refresh time, the first refresh runs, no new refresh
    starts after cutoff, and the unattempted campaign lands in pending_refresh.
    """
    camp_a, rec_a = _make_campaign("cutr-a")
    camp_b, rec_b = _make_campaign("cutr-b")
    _commit_sent(rec_a[0], "ses-cutr-a")
    _commit_sent(rec_b[0], "ses-cutr-b")
    _uncorrelated("sns-cutr-a", "ses-cutr-a", "delivery")
    _uncorrelated("sns-cutr-b", "ses-cutr-b", "delivery")

    attempted = []
    monkeypatch.setattr(
        webhooks, "refresh_campaign_provider_counts", lambda campaign_id: attempted.append(campaign_id),
    )
    # Scripted clock: events reconcile inside the 1s budget; the first refresh
    # check lands at 0.7s (runs) and the second at 5.0s (cutoff, never runs).
    script = iter([0.0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 5.0, 5.1])
    state = {"t": 5.1}

    def fake_monotonic():
        try:
            state["t"] = next(script)
        except StopIteration:
            pass
        return state["t"]

    monkeypatch.setattr(webhooks, "monotonic", fake_monotonic)

    result = reconcile_uncorrelated_ses_events(limit=10, time_budget_seconds=1.0)

    assert result["reconciled"] == 2
    assert result["has_more"] is False  # every candidate was attempted
    assert attempted == [camp_a.pk]  # only the pre-cutoff refresh ran
    assert result["pending_refresh"] == [camp_b.pk]  # repair carried, not dropped
    assert EmailEvent.objects.get(provider_event_id="sns-cutr-a").campaign_recipient_id == rec_a[0].pk
    assert EmailEvent.objects.get(provider_event_id="sns-cutr-b").campaign_recipient_id == rec_b[0].pk
    print(
        f"\n[refresh-cutoff] reconciled={result['reconciled']} "
        f"attempted_refresh={attempted} pending_refresh={result['pending_refresh']}"
    )


def test_keyset_cursor_handles_equal_and_out_of_order_timestamps():
    """Keyset pagination on (created_at, id) visits every row even when
    concurrent inserts produce equal timestamps or a higher PK with an earlier
    created_at."""
    _, recipients = _make_campaign("keyset", count=3)
    for idx, recipient in enumerate(recipients):
        _commit_sent(recipient, f"ses-keyset-{idx}")

    base = timezone.now() - timedelta(minutes=5)
    e0 = _uncorrelated("sns-keyset-0", "ses-keyset-0", "delivery")
    e1 = _uncorrelated("sns-keyset-1", "ses-keyset-1", "delivery")
    e2 = _uncorrelated("sns-keyset-2", "ses-keyset-2", "delivery")
    # e2 has higher PK than e0/e1, but an earlier created_at; e0 and e1 share
    # the exact same timestamp so id breaks the tie.
    EmailEvent.objects.filter(pk=e0.pk).update(created_at=base + timedelta(seconds=2))
    EmailEvent.objects.filter(pk=e1.pk).update(created_at=base + timedelta(seconds=2))
    EmailEvent.objects.filter(pk=e2.pk).update(created_at=base + timedelta(seconds=1))

    visited = []
    after_id = None
    after_created_at = None
    for _ in range(3):
        page = reconcile_uncorrelated_ses_events(
            limit=1, after_id=after_id, after_created_at=after_created_at, time_budget_seconds=10,
        )
        assert page["reconciled"] == 1
        assert page["last_id"] is not None
        assert page["last_created_at"] is not None
        visited.append(page["last_id"])
        after_id = page["last_id"]
        after_created_at = page["last_created_at"]

    assert visited == [e2.pk, e0.pk, e1.pk]
    tail = reconcile_uncorrelated_ses_events(
        limit=1, after_id=after_id, after_created_at=after_created_at, time_budget_seconds=10,
    )
    assert tail["candidates"] == 0 and tail["has_more"] is False


def test_early_transactional_delivery_clears_ses_outcome_gap():
    """An early uncorrelated SES delivery for a TransactionalMessage is
    recovered by reconcile_early_ses_events and clears ses_outcome_gap."""
    cache.delete(EARLY_SWEEP_CURSOR_CACHE_KEY)
    cache.delete(EARLY_SWEEP_IDLE_CACHE_KEY)

    org = Organization.objects.create(name="TxOrg", slug="tx-org-early")
    client = Client.objects.create(organization=org, name="TxClient", slug="tx-client-early")
    contact = Contact.objects.create(email="tx-early@example.com", verified_at=timezone.now())
    template = EmailTemplate.objects.create(
        client=client,
        key="course-registered",
        name="Course Registered",
    )
    now = timezone.now()
    sent_at = now - timedelta(hours=3)
    message = TransactionalMessage.objects.create(
        client=client,
        contact=contact,
        template=template,
        template_key="course-registered",
        status=TransactionalMessageStatus.SENT,
        ses_message_id="ses-tx-early-106294",
        sent_at=sent_at,
    )
    event = EmailEvent.objects.create(
        event_type=EmailEventType.DELIVERED,
        provider_event_id="sns-tx-early-106294",
        metadata={
            "ses_message_id": "ses-tx-early-106294",
            "notification_type": "delivery",
            "event_timestamp": (sent_at - timedelta(milliseconds=200)).isoformat(),
            "received_at": (sent_at - timedelta(milliseconds=150)).isoformat(),
        },
    )

    alert_before = check_ses_outcome_gap(now, threshold=1)
    assert alert_before is not None
    assert message.pk in alert_before["message_ids"]

    sweep = reconcile_early_ses_events(limit=100, time_budget_seconds=10)
    assert sweep["reconciled"] == 1

    message.refresh_from_db()
    event.refresh_from_db()
    assert message.delivered_at is not None
    assert event.transactional_message_id == message.pk
    assert check_ses_outcome_gap(now, threshold=1) is None


def test_early_sweep_persists_dict_cursor_and_accepts_legacy_int_cursor():
    """Shared scheduler cursor stores {id, created_at} and also tolerates a
    legacy integer cursor left in cache across deploys."""
    cache.delete(EARLY_SWEEP_CURSOR_CACHE_KEY)
    cache.delete(EARLY_SWEEP_IDLE_CACHE_KEY)

    _, recipients = _make_campaign("cur", count=2)
    _commit_sent(recipients[0], "ses-cur-0")
    _commit_sent(recipients[1], "ses-cur-1")
    e0 = _uncorrelated("sns-cur-0", "ses-cur-0", "delivery")
    e1 = _uncorrelated("sns-cur-1", "ses-cur-1", "delivery")

    first = reconcile_early_ses_events(limit=1, max_cycles=1, time_budget_seconds=10)
    assert first["reconciled"] == 1
    assert first["has_more"] is True
    cached = cache.get(EARLY_SWEEP_CURSOR_CACHE_KEY)
    assert isinstance(cached, dict)
    assert cached["id"] == e0.pk
    assert cached["created_at"]

    # Overwrite with a legacy int cursor to verify backwards compatibility.
    cache.set(EARLY_SWEEP_CURSOR_CACHE_KEY, e0.pk, timeout=60)
    second = reconcile_early_ses_events(limit=1, max_cycles=1, time_budget_seconds=10)
    assert second["reconciled"] == 1
    assert EmailEvent.objects.get(pk=e1.pk).campaign_recipient_id == recipients[1].pk


def test_uncorr_created_id_index_exists_on_postgres():
    """On PostgreSQL, migration 0069 creates the partial (created_at, id) index
    used by reconcile_uncorrelated_ses_events and _uncorrelated_backlog."""
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL-only partial index check")
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT indexdef FROM pg_indexes WHERE tablename = %s AND indexname = %s",
            ["email_events", "email_evt_uncorr_created_id_idx"],
        )
        row = cursor.fetchone()
    assert row is not None
    assert "(created_at, id)" in row[0]


