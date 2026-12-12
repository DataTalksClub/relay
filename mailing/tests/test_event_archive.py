"""Tests for the scheduler-owned engagement rollup and S3 Parquet event archive."""

import hashlib
import io
import json
from datetime import date, timedelta

import pytest
from botocore.exceptions import ClientError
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
    encode_event,
    event_source,
    manifest_files_for_range,
    pending_rollup_days,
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
    event = EmailEvent.objects.create(
        campaign=scope["campaign"], contact=contact, client=scope["client"],
        audience=scope["audience"], event_type=event_type,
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
