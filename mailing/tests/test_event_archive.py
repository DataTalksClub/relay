"""Tests for the scheduler-owned engagement rollup and S3 Parquet event archive."""

import hashlib
import io
import json
from datetime import date, datetime, timedelta

import pytest
from botocore.exceptions import ClientError
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from mailing.audience_ui import scoped_health_summary
from mailing.models import (
    Audience,
    Campaign,
    CampaignLinkStat,
    CampaignStatus,
    Client,
    Contact,
    ContactEngagementSummary,
    ContactMonthlyEngagement,
    EmailEvent,
    EmailEventType,
    EngagementRollupDay,
    OperatorAudit,
    Organization,
    Subscription,
    SubscriptionStatus,
)
from mailing.services import event_archive
from mailing.services.campaign_link_stats import campaign_link_click_stats
from mailing.services.event_archive import (
    backfill_mailchimp_opens,
    bulk_merge_open_extremes,
    encode_event,
    event_source,
    load_manifest,
    manifest_files_for_range,
    pending_rollup_days,
    reconcile_engagement_summaries,
    rehydrate_event_range,
    rollup_engagement_day,
    rollup_finished_engagement_days,
    run_event_archive,
    topic_for_url,
)


class FakeS3:
    """Dict-backed S3 stand-in; keys/values only, no listing, no delete."""

    def __init__(self):
        self.objects = {}

    def put_object(self, *, Bucket, Key, Body, **kwargs):  # noqa: ARG002, N803
        data = Body.read() if hasattr(Body, "read") else bytes(Body)
        self.objects[Key] = data
        return {"ETag": hashlib.sha256(data).hexdigest()}

    def get_object(self, *, Bucket, Key):  # noqa: ARG002, N803
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        return {"Body": io.BytesIO(self.objects[Key])}


@pytest.fixture
def scope(db):
    organization = Organization.objects.create(name="Test", slug="test")
    audience = Audience.objects.create(organization=organization, name="News", slug="news")
    client = Client.objects.create(organization=organization, name="App", slug="app")
    contact = Contact.objects.create(email="Reader@example.com")
    campaign = Campaign.objects.create(client=client, audience=audience, subject="Issue",
                                       status=CampaignStatus.SENT, external_key="weekly-1")
    return {"organization": organization, "audience": audience, "client": client,
            "contact": contact, "campaign": campaign}


def make_event(scope, event_type, days_ago, **kwargs):
    contact = kwargs.pop("contact", scope["contact"])
    audience = kwargs.pop("audience", scope["audience"])
    event = EmailEvent.objects.create(
        campaign=scope["campaign"], contact=contact, client=scope["client"],
        audience=audience, event_type=event_type,
        url=kwargs.pop("url", ""), metadata=kwargs.pop("metadata", {}), **kwargs)
    at = timezone.now() - timedelta(days=days_ago)
    EmailEvent.objects.filter(pk=event.pk).update(created_at=at)
    event.refresh_from_db()
    return event


@pytest.fixture
def fake_s3(monkeypatch):
    fake = FakeS3()
    monkeypatch.setattr(event_archive, "archive_s3_client", lambda **kwargs: fake)
    return fake


def test_topic_for_url():
    assert topic_for_url("https://datatalks.club/blog/data-engineering-10th-anniversary.html") == "articles"
    assert topic_for_url("https://datatalks.club/podcast/episode-99.html") == "podcast"
    assert topic_for_url("https://lu.ma/invite/abc") == "events"
    assert topic_for_url("https://datatalks.club/blog/ml-zoomcamp-2025.html") == "course-ml"
    assert topic_for_url("https://sponsor.example/offer?utm_campaign=sponsored") == "sponsored"
    assert topic_for_url("https://example.com/other") == "other"
    assert topic_for_url("") == "other"


def test_event_source_and_email(scope):
    relay = make_event(scope, EmailEventType.OPEN, 40)
    assert event_source(relay) == "relay"
    mailchimp = make_event(scope, EmailEventType.CLICK, 40, contact=None, metadata={
        "provider": "mailchimp", "historical_import": True,
        "mailchimp": {"email_address": "Old@example.com"}})
    assert event_source(mailchimp) == "mailchimp"
    assert encode_event(mailchimp, "mailchimp")["email_sha256"] == hashlib.sha256(
        b"old@example.com").hexdigest()
    assert encode_event(relay, "relay")["email_sha256"] == hashlib.sha256(
        b"reader@example.com").hexdigest()


def test_rollup_day_folds_monthly_summary_and_links(scope):
    day = (timezone.now() - timedelta(days=5)).date()
    make_event(scope, EmailEventType.OPEN, 5)
    make_event(scope, EmailEventType.CLICK, 5, url="https://datatalks.club/blog/ml-zoomcamp.html")
    make_event(scope, EmailEventType.CLICK, 5, url="https://datatalks.club/blog/ml-zoomcamp.html")
    make_event(scope, EmailEventType.SENT, 5)
    result = rollup_engagement_day(day)
    assert result["events"] == 4
    assert EngagementRollupDay.objects.filter(day=day).exists()
    month = ContactMonthlyEngagement.objects.get(contact=scope["contact"])
    assert (month.opens, month.clicks) == (1, 2)
    assert month.audience == scope["audience"] and month.client == scope["client"]
    summary = ContactEngagementSummary.objects.get(contact=scope["contact"])
    assert summary.first_open_at is not None and summary.last_click_at is not None
    assert summary.first_open_at <= summary.last_open_at
    stat = CampaignLinkStat.objects.get(campaign=scope["campaign"],
                                        url="https://datatalks.club/blog/ml-zoomcamp.html")
    assert stat.total_clicks == 2
    assert stat.unique_clickers == 1


def test_rollup_skips_erased_rows(scope):
    make_event(scope, EmailEventType.CLICK, 5, url="https://example.com/x",
               metadata={"erased": True, "source_history_erased": True}, contact=None)
    day = (timezone.now() - timedelta(days=5)).date()
    rollup_engagement_day(day)
    assert not ContactMonthlyEngagement.objects.exists()
    assert not CampaignLinkStat.objects.exists()


def test_rollup_finishes_days_oldest_first_and_gates_daily(scope):
    make_event(scope, EmailEventType.OPEN, 9)
    make_event(scope, EmailEventType.OPEN, 3)
    done, folded = rollup_finished_engagement_days(max_days=1)
    assert (done, folded) == (1, 1)
    assert EngagementRollupDay.objects.count() == 1
    done, folded = rollup_finished_engagement_days(max_days=10)
    assert done >= 1
    assert EngagementRollupDay.objects.count() >= 2


def test_pending_days_skips_today(scope):
    make_event(scope, EmailEventType.OPEN, 0)
    assert pending_rollup_days() == []


def test_archive_dry_run_reports_without_moving(scope, fake_s3, settings):
    settings.RELAY_EVENT_ARCHIVE_MAX_AGE_DAYS = 30
    old = make_event(scope, EmailEventType.OPEN, 40)
    make_event(scope, EmailEventType.OPEN, 5)
    rollup_finished_engagement_days(max_days=100)
    report = run_event_archive(dry_run=True, max_rows=1000)
    assert report["dry_run"] is True
    assert report["selected_rows"] == 1
    assert report["estimated_bytes"] > 0
    assert EmailEvent.objects.filter(pk=old.pk).exists()
    assert fake_s3.objects == {}


def test_archive_round_trip_then_rehydrate(scope, fake_s3, settings):
    settings.RELAY_EVENT_ARCHIVE_MAX_AGE_DAYS = 30
    old_open = make_event(scope, EmailEventType.OPEN, 40)
    old_click = make_event(scope, EmailEventType.CLICK, 41, url="https://datatalks.club/blog/x.html")
    recent = make_event(scope, EmailEventType.OPEN, 5)
    rollup_finished_engagement_days(max_days=100)
    report = run_event_archive(run_id="testrun")
    assert report["deleted_rows"] == 2
    assert len(report["files"]) == 2  # one Parquet file per (source, day)
    assert not EmailEvent.objects.filter(pk__in=[old_open.pk, old_click.pk]).exists()
    assert EmailEvent.objects.filter(pk=recent.pk).exists()
    assert OperatorAudit.objects.filter(action="event.archive").exists()

    manifest = json.loads(fake_s3.objects["relay-event-archive/manifest.json"].decode())
    assert len(manifest["files"]) == 2
    assert {entry["rows"] for entry in manifest["files"]} == {1}

    day_old = old_open.created_at.date()
    rehydrated = rehydrate_event_range(since=day_old - timedelta(days=2),
                                       until=day_old + timedelta(days=2))
    assert rehydrated["inserted"] == 2
    restored = EmailEvent.objects.get(pk=old_click.pk)
    assert restored.url == "https://datatalks.club/blog/x.html"
    assert restored.campaign_id == scope["campaign"].pk
    assert restored.contact_id == scope["contact"].pk
    assert restored.created_at == old_click.created_at
    # Second rehydrate is a no-op (original pks already present).
    again = rehydrate_event_range(since=day_old - timedelta(days=2), until=day_old + timedelta(days=2))
    assert again["inserted"] == 0 and again["skipped_existing"] == 2


def test_archive_waits_for_unrolled_days(scope, fake_s3, settings):
    settings.RELAY_EVENT_ARCHIVE_MAX_AGE_DAYS = 30
    old = make_event(scope, EmailEventType.OPEN, 40)
    # No rollup: the day is not in the ledger, so nothing may move.
    report = run_event_archive(run_id="unrolled")
    assert report["selected_rows"] == 0
    assert report["deleted_rows"] == 0
    assert EmailEvent.objects.filter(pk=old.pk).exists()
    assert fake_s3.objects == {}


def test_archive_never_touches_recent_rows(scope, fake_s3, settings):
    settings.RELAY_EVENT_ARCHIVE_MAX_AGE_DAYS = 30
    recent = make_event(scope, EmailEventType.OPEN, 5)
    rollup_finished_engagement_days(max_days=100)
    report = run_event_archive(run_id="recent")
    assert report["selected_rows"] == 0
    assert EmailEvent.objects.filter(pk=recent.pk).exists()


def test_manifest_range_filter():
    manifest = {"version": 1, "files": [
        {"key": "a", "day": "2026-01-01"}, {"key": "b", "day": "2026-01-15"},
        {"key": "c", "day": "2026-02-01"}, {"key": "broken"},
    ]}
    selected = manifest_files_for_range(manifest, date(2026, 1, 10), date(2026, 1, 31))
    assert [entry["key"] for entry in selected] == ["b"]


def test_load_manifest_bootstraps_empty_on_access_denied_missing_key(fake_s3):
    real_get = fake_s3.get_object

    def denied(*args, **kwargs):
        raise ClientError({"Error": {"Code": "AccessDenied"}}, "GetObject")

    fake_s3.get_object = denied
    try:
        assert load_manifest(fake_s3) == {"version": 1, "files": []}
    finally:
        fake_s3.get_object = real_get


@pytest.fixture
def opens_file(tmp_path):
    rows = [
        {"source": "mailchimp", "source_event_id": "mailchimp:open:aaa",
         "campaign_id": "mc-one", "list_id": "list-one", "email_id": "member-one",
         "email_address": "Reader@example.com", "timestamp": "2024-03-05T10:00:00Z",
         "ip": "1.2.3.4", "occurrence": 1},
        {"source": "mailchimp", "source_event_id": "mailchimp:open:bbb",
         "campaign_id": "mc-one", "list_id": "list-one", "email_id": "member-one",
         "email_address": "Reader@example.com", "timestamp": "2024-03-05T11:00:00Z",
         "ip": "", "occurrence": 1},
        {"source": "mailchimp", "source_event_id": "mailchimp:open:ccc",
         "campaign_id": "mc-one", "list_id": "list-one", "email_id": "member-two",
         "email_address": "Ghost@example.com", "timestamp": "2024-03-06T10:00:00Z",
         "ip": "", "occurrence": 1},
        {"source": "mailchimp", "source_event_id": "mailchimp:open:ddd",
         "campaign_id": "mc-unknown", "list_id": "list-one", "email_id": "member-one",
         "email_address": "Reader@example.com", "timestamp": "2024-03-06T10:00:00Z",
         "ip": "", "occurrence": 1},
    ]
    path = tmp_path / "opens.jsonl"
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    return str(path)


@pytest.fixture
def mapped_campaign(scope):
    return Campaign.objects.create(
        client=scope["client"], audience=scope["audience"], status=CampaignStatus.SENT,
        subject="Historical", external_key="mailchimp-us19-mc-one",
        metadata={"historical_import": True, "provider": "mailchimp",
                  "mailchimp": {"campaign_id": "mc-one", "datacenter": "us19",
                                "list_id": "list-one"}})


def test_link_stats_union_prefers_live_without_summary(scope):
    make_event(scope, EmailEventType.CLICK, 5, url="https://example.com/fresh")
    stats = campaign_link_click_stats(scope["campaign"])
    assert [(row["url"], row["total_clicks"]) for row in stats] == [("https://example.com/fresh", 1)]

    CampaignLinkStat.objects.create(campaign=scope["campaign"], url="https://example.com/old",
                                    total_clicks=7, unique_clickers=3)
    CampaignLinkStat.objects.create(campaign=scope["campaign"], url="https://example.com/fresh",
                                    total_clicks=10, unique_clickers=4)
    stats = {row["url"]: row for row in campaign_link_click_stats(scope["campaign"])}
    assert stats["https://example.com/old"]["total_clicks"] == 7
    assert stats["https://example.com/fresh"]["total_clicks"] == 11
    assert stats["https://example.com/fresh"]["unique_clickers"] == 5


def test_health_summary_uses_monthly_engagement(scope):
    Subscription.objects.create(contact=scope["contact"], audience=scope["audience"],
                                client=scope["client"], status=SubscriptionStatus.SUBSCRIBED)
    ContactMonthlyEngagement.objects.create(
        contact=scope["contact"], audience=scope["audience"], client=scope["client"],
        year_month="2026-01", opens=2, clicks=1)
    stats = {stat.key: stat.value for stat in scoped_health_summary(scope["audience"], scope["client"])}
    assert stats["members"] == 1
    assert stats["opened"] == 1
    assert stats["clicked"] == 1


def test_backfill_opens_uploads_and_folds(scope, mapped_campaign, opens_file, fake_s3):
    report = backfill_mailchimp_opens(opens_path=opens_file, run_id="backfill1")
    assert report["dry_run"] is False
    assert report["rows_seen"] == 4
    assert report["uploaded_rows"] == 4
    assert report["contacts_matched"] == 2
    assert report["contacts_unlinked"] == 2  # unknown contact + unmapped campaign
    assert report["campaigns_unmapped"] == 1
    assert report["files"] == 2  # one Parquet part per day
    manifest = json.loads(fake_s3.objects["relay-event-archive/manifest.json"].decode())
    assert len(manifest["files"]) == 2
    assert {entry["source"] for entry in manifest["files"]} == {"mailchimp"}
    month = ContactMonthlyEngagement.objects.get(contact=scope["contact"])
    assert (month.opens, month.clicks) == (2, 0)
    assert month.audience == scope["audience"] and month.client == scope["client"]
    summary = ContactEngagementSummary.objects.get(contact=scope["contact"])
    assert summary.first_open_at is not None and summary.last_open_at is not None
    # Unlinked contact + unmapped campaign rows are Parquet-only.
    assert not ContactEngagementSummary.objects.filter(
        contact__normalized_email="ghost@example.com").exists()


def test_backfill_opens_dry_run_reports_without_writing(scope, mapped_campaign, opens_file, fake_s3):
    report = backfill_mailchimp_opens(opens_path=opens_file, dry_run=True)
    assert report["dry_run"] is True
    assert report["rows_seen"] == 4
    assert fake_s3.objects == {}
    assert not ContactMonthlyEngagement.objects.exists()


def test_upload_parquet_groups_keys_unique_across_calls(scope, fake_s3):
    # Repeated uploads under one run_id (backfill flushes, archive chunks)
    # must not reuse keys: same key + PutObject overwrites the earlier S3
    # object while the manifest keeps both entries (silent archive loss).
    event = make_event(scope, EmailEventType.OPEN, days_ago=40)
    day = event.created_at.date()
    encoded = encode_event(event, "relay")
    manifest = {"version": 1, "files": []}
    up1, _, nxt = event_archive.upload_parquet_groups(
        fake_s3, manifest, {("relay", day): [encoded]}, "run1")
    up2, _, nxt2 = event_archive.upload_parquet_groups(
        fake_s3, manifest, {("relay", day): [encoded]}, "run1", part_start=nxt)
    assert up1[0]["key"] != up2[0]["key"]
    assert (nxt, nxt2) == (1, 2)
    assert len(manifest["files"]) == 2
    assert len(fake_s3.objects) == 2  # second call did not overwrite the first


def test_rehydrate_restores_event_id_zero_rows(scope, mapped_campaign, opens_file, fake_s3):
    backfill_mailchimp_opens(opens_path=opens_file, run_id="backfill1")
    report = rehydrate_event_range(since=date(2024, 3, 1), until=date(2024, 3, 31))
    assert report["inserted"] == 4
    restored = EmailEvent.objects.get(provider_event_id="mailchimp:open:aaa")
    assert restored.contact == scope["contact"]
    assert restored.campaign == mapped_campaign
    assert restored.client == scope["client"]
    # Second rehydrate skips everything (pks for relay rows, source ids for backfill rows).
    again = rehydrate_event_range(since=date(2024, 3, 1), until=date(2024, 3, 31))
    assert again["inserted"] == 0 and again["skipped_existing"] == 4


def test_monthly_rollup_accumulates_across_sources(scope):
    day = (timezone.now() - timedelta(days=40)).date()
    ContactMonthlyEngagement.objects.create(
        contact=scope["contact"], audience=scope["audience"], client=scope["client"],
        year_month=day.strftime("%Y-%m"), opens=5, clicks=0)
    make_event(scope, EmailEventType.OPEN, 40)
    rollup_engagement_day(day)
    month = ContactMonthlyEngagement.objects.get(contact=scope["contact"])
    assert (month.opens, month.clicks) == (6, 0)


def test_rollup_skips_audienceless_rows_in_monthly_but_keeps_extremes(scope):
    transactional = make_event(scope, EmailEventType.OPEN, 40, audience=None)
    assert transactional.audience_id is None
    day = transactional.created_at.date()
    result = rollup_engagement_day(day)
    assert result["events"] >= 1
    assert not ContactMonthlyEngagement.objects.exists()
    summary = ContactEngagementSummary.objects.get(contact=scope["contact"])
    assert summary.first_open_at is not None and summary.last_open_at is not None


def test_bulk_merge_open_extremes_bumps_updated_at(scope):
    stale = timezone.now() - timedelta(days=90)
    summary = ContactEngagementSummary.objects.create(
        contact=scope["contact"], first_open_at=stale, last_open_at=stale)
    ContactEngagementSummary.objects.filter(pk=summary.pk).update(updated_at=stale)
    summary.refresh_from_db()
    assert summary.updated_at <= stale + timedelta(seconds=5)

    widened_first = stale - timedelta(days=1)
    bulk_merge_open_extremes({scope["contact"].id: {
        "first_open_at": widened_first, "last_open_at": summary.last_open_at}})
    summary.refresh_from_db()
    assert summary.first_open_at == widened_first
    # updated_at must move (Django bulk_update skips auto_now unless listed).
    assert summary.updated_at > stale + timedelta(seconds=5)

    # A merge that changes nothing leaves updated_at alone.
    before = summary.updated_at
    bulk_merge_open_extremes({scope["contact"].id: {
        "first_open_at": widened_first, "last_open_at": summary.last_open_at}})
    summary.refresh_from_db()
    assert summary.updated_at == before


def test_bulk_merge_open_extremes_chunks_large_batches(scope, db):
    now = timezone.now()
    ids = []
    for index in range(1200):
        contact = Contact.objects.create(email=f"bulk{index}@example.com")
        ids.append(contact.id)
    ContactEngagementSummary.objects.bulk_create([
        ContactEngagementSummary(contact_id=contact_id, first_open_at=now, last_open_at=now)
        for contact_id in ids])
    with CaptureQueriesContext(connection) as captured:
        bulk_merge_open_extremes({
            contact_id: {"first_open_at": now - timedelta(days=1), "last_open_at": now}
            for contact_id in ids})
    update_queries = [query for query in captured
                      if query["sql"].strip().upper().startswith("UPDATE")]
    # batch_size=500 over 1200 changed rows -> 3 UPDATE statements, not one giant CASE.
    assert len(update_queries) == 3
    assert ContactEngagementSummary.objects.filter(
        first_open_at__lt=now, contact_id__in=ids).count() == 1200


def test_rollup_finished_engagement_days_pulses_heartbeat_per_day(scope):
    now = timezone.now()
    day_one = (now - timedelta(days=3)).date()
    day_two = (now - timedelta(days=2)).date()
    for day in (day_one, day_two):
        ts = timezone.make_aware(datetime.combine(day, datetime.min.time())) + timedelta(hours=12)
        ev = EmailEvent.objects.create(
            contact=scope["contact"],
            client=scope["client"],
            audience=scope["audience"],
            campaign=scope["campaign"],
            event_type=EmailEventType.OPEN,
        )
        EmailEvent.objects.filter(pk=ev.pk).update(created_at=ts)

    pulses = []
    days_done, events_folded = event_archive.rollup_finished_engagement_days(
        today=now.date(),
        heartbeat=lambda: pulses.append(1),
    )

    assert days_done == 3
    assert events_folded == 2
    assert len(pulses) == 3
    monthly = ContactMonthlyEngagement.objects.get(
        contact=scope["contact"],
        audience=scope["audience"],
        client=scope["client"],
        year_month=f"{day_one.year:04d}-{day_one.month:02d}",
    )
    expected = 2 if day_one.month == day_two.month else 1
    assert monthly.opens == expected


def test_reconcile_sets_absolute_values_idempotently(scope, mapped_campaign, opens_file):
    # Simulate partial/corrupt state: wrong values plus an unrelated row.
    ContactMonthlyEngagement.objects.create(
        contact=scope["contact"], audience=scope["audience"], client=scope["client"],
        year_month="2024-03", opens=999, clicks=888)
    report = reconcile_engagement_summaries(opens_paths=[opens_file])
    assert report["dry_run"] is False
    month = ContactMonthlyEngagement.objects.get(
        contact=scope["contact"], audience=scope["audience"], client=scope["client"],
        year_month="2024-03")
    # 2 attributed w1 opens in 2024-03, no clicks, no PG events that month.
    assert (month.opens, month.clicks) == (2, 0)
    summary = ContactEngagementSummary.objects.get(contact=scope["contact"])
    assert summary.first_open_at is not None and summary.last_open_at is not None
    # Second run: everything already exact.
    again = reconcile_engagement_summaries(opens_paths=[opens_file])
    assert again["monthly_updated"] == 0 and again["monthly_created"] == 0
    assert again["extremes_updated"] == 0 and again["extremes_created"] == 0


def test_reconcile_dry_run_diffs_without_writing(scope, mapped_campaign, opens_file, fake_s3):
    report = reconcile_engagement_summaries(opens_paths=[opens_file], dry_run=True)
    assert report["dry_run"] is True
    assert report["monthly_created"] > 0
    assert not ContactMonthlyEngagement.objects.exists()
    assert not ContactEngagementSummary.objects.exists()
    assert fake_s3.objects == {}


def test_rollup_engagement_day_pulses_heartbeat_outside_atomic_during_scan(scope, monkeypatch):
    day = (timezone.now() - timedelta(days=2)).date()
    ts = timezone.make_aware(datetime.combine(day, datetime.min.time())) + timedelta(hours=12)
    for _ in range(5):
        ev = EmailEvent.objects.create(
            contact=scope["contact"],
            client=scope["client"],
            audience=scope["audience"],
            campaign=scope["campaign"],
            event_type=EmailEventType.OPEN,
        )
        EmailEvent.objects.filter(pk=ev.pk).update(created_at=ts)

    monkeypatch.setattr(event_archive, "ROLLUP_HEARTBEAT_EVERY_ROWS", 2)
    outer_depth = len(connection.atomic_blocks)
    depths = []
    result = rollup_engagement_day(
        day, heartbeat=lambda: depths.append(len(connection.atomic_blocks)),
    )

    assert result["events"] == 5
    assert depths == [outer_depth, outer_depth]


def test_pg_bulk_update_helpers_chunk_unnest_queries(monkeypatch):
    executed = []

    class FakeCursor:
        def execute(self, sql, params):
            executed.append((sql, params))

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(event_archive.connection, "cursor", lambda: FakeCursor())

    monthly = [
        ContactMonthlyEngagement(id=i, contact_id=i, audience_id=1, client_id=1,
                                 year_month="2026-12", opens=i, clicks=i * 2)
        for i in range(1, 4)
    ]
    event_archive._pg_bulk_update_monthly(monthly, batch_size=2)
    assert len(executed) == 2
    assert "unnest(" in executed[0][0]
    assert executed[0][1] == [[1, 2], [1, 2], [2, 4]]
    assert executed[1][1] == [[3], [3], [6]]

    executed.clear()
    now = timezone.now()
    extremes = [
        ContactEngagementSummary(contact_id=i, first_open_at=now, updated_at=now)
        for i in range(10, 13)
    ]
    event_archive._pg_bulk_update_extremes(extremes, batch_size=2)
    assert len(executed) == 2
    assert "WHERE t.contact_id = v.contact_id" in executed[0][0]
    assert executed[0][1][0] == [10, 11]
    assert executed[1][1][0] == [12]
