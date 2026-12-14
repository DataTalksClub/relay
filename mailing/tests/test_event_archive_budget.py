"""Isolated budget tests for the event archive: parity, strict caps, narrow reads.

Disposable data only (Django test DB + dict-backed FakeS3). No production
archive runs, no activation, no deletes outside the test database.
"""

import hashlib
import io
from datetime import timedelta

import pytest
from botocore.exceptions import ClientError
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from mailing.models import (
    Audience,
    Campaign,
    CampaignStatus,
    Client,
    Contact,
    EmailEvent,
    EmailEventType,
    EmailTemplate,
    Organization,
    TransactionalMessage,
    TransactionalMessageStatus,
)
from mailing.services import event_archive
from mailing.services.event_archive import (
    ARCHIVE_EVENT_COLUMNS,
    encode_archived_row,
    encode_event,
    event_source,
    run_event_archive,
)


class FakeS3:
    """Dict-backed S3 stand-in; keys/values only, no listing, no delete."""

    def __init__(self):
        self.objects = {}
        self.puts = 0
        self.gets = 0

    def put_object(self, *, Bucket, Key, Body, **kwargs):  # noqa: ARG002, N803
        data = Body.read() if hasattr(Body, "read") else bytes(Body)
        self.objects[Key] = data
        self.puts += 1
        return {"ETag": hashlib.sha256(data).hexdigest()}

    def get_object(self, *, Bucket, Key):  # noqa: ARG002, N803
        self.gets += 1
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
    campaign = kwargs.pop("campaign", scope["campaign"])
    client = kwargs.pop("client", scope["client"])
    event = EmailEvent.objects.create(
        campaign=campaign, contact=contact, client=client,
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


def _narrow_row(event):
    return EmailEvent.objects.filter(pk=event.pk).values(*ARCHIVE_EVENT_COLUMNS).get()


def test_encode_archived_row_matches_encode_event(scope):
    template = EmailTemplate.objects.create(
        client=scope["client"], key="password-reset", name="Password reset",
        subject="Reset", is_transactional=True)
    message = TransactionalMessage.objects.create(
        client=scope["client"], contact=scope["contact"], email=scope["contact"].email,
        template=template, template_key=template.key,
        status=TransactionalMessageStatus.SENT, subject="Reset")
    relay_click = make_event(
        scope, EmailEventType.CLICK, 40, transactional_message=message,
        url="https://datatalks.club/blog/ml-zoomcamp.html")
    mailchimp = make_event(scope, EmailEventType.OPEN, 41, contact=None, metadata={
        "provider": "mailchimp", "historical_import": True,
        "mailchimp": {"email_address": "Old@example.com"}})
    bare = make_event(scope, EmailEventType.BOUNCE, 42, contact=None,
                      campaign=None, audience=None, client=None)

    for event in (relay_click, mailchimp, bare):
        event.refresh_from_db()
        source = event_source(event)
        assert encode_archived_row(_narrow_row(event), source) == encode_event(event, source)
    # Click topics survive the narrow path; bare rows encode zeroed FKs.
    assert encode_archived_row(
        _narrow_row(relay_click), "relay")["topic"] == "course-ml"
    assert encode_archived_row(_narrow_row(bare), "relay")["campaign_id"] == 0


def test_archive_dry_run_respects_max_rows(scope, fake_s3, settings):
    settings.RELAY_EVENT_ARCHIVE_MAX_AGE_DAYS = 30
    for _ in range(7):
        make_event(scope, EmailEventType.OPEN, 40)
    event_archive.rollup_finished_engagement_days(max_days=100)

    report = run_event_archive(dry_run=True, max_rows=3)
    assert report["selected_rows"] == 3
    assert sum(group["rows"] for group in report["groups"]) == 3
    assert report["selected_rows"] <= 3
    assert EmailEvent.objects.count() == 7
    assert fake_s3.objects == {}

    assert run_event_archive(dry_run=True, max_rows=0)["selected_rows"] == 0
    full = run_event_archive(dry_run=True, max_rows=100)
    assert full["selected_rows"] == 7


def test_archive_delete_path_respects_max_rows_and_cursor(scope, fake_s3, settings):
    settings.RELAY_EVENT_ARCHIVE_MAX_AGE_DAYS = 30
    for _ in range(7):
        make_event(scope, EmailEventType.OPEN, 40)
    event_archive.rollup_finished_engagement_days(max_days=100)

    first = run_event_archive(run_id="cap1", max_rows=3)
    assert first["deleted_rows"] == 3
    assert first["selected_rows"] == 0  # non-dry runs report via deleted_rows/files
    assert len(first["files"]) >= 1
    assert EmailEvent.objects.count() == 4
    first_keys = {entry["key"] for entry in first["files"]}

    second = run_event_archive(run_id="cap2", max_rows=100)
    assert second["deleted_rows"] == 4
    assert EmailEvent.objects.count() == 0
    second_keys = {entry["key"] for entry in second["files"]}
    assert first_keys.isdisjoint(second_keys)
    assert first["deleted_rows"] + second["deleted_rows"] == 7


def test_archive_fetch_uses_narrow_projection(scope, settings):
    settings.RELAY_EVENT_ARCHIVE_MAX_AGE_DAYS = 30
    make_event(scope, EmailEventType.OPEN, 40)
    event_archive.rollup_finished_engagement_days(max_days=100)
    with CaptureQueriesContext(connection) as captured:
        run_event_archive(dry_run=True, max_rows=10)
    selects = [q["sql"] for q in captured if 'FROM "email_events"' in q["sql"]]
    assert selects, "expected at least one email_events read"
    haystack = " ".join(selects)
    # Only the three related strings may come from joined tables.
    assert "normalized_email" in haystack
    assert "external_key" in haystack
    assert "template_key" in haystack
    # Heavyweight campaign/message/contact bodies must not be selected.
    for heavy in ("html_body", "text_body", "context", "subject", "merge_snapshot"):
        assert heavy not in haystack


def test_archive_cap_preserves_delete_safeguards(scope, fake_s3, settings):
    settings.RELAY_EVENT_ARCHIVE_MAX_AGE_DAYS = 30
    old = make_event(scope, EmailEventType.OPEN, 40)
    make_event(scope, EmailEventType.OPEN, 5)  # recent: never eligible
    # No rollup for the old day: nothing may move even with a large cap.
    waiting = run_event_archive(run_id="guard-unrolled", max_rows=100)
    assert waiting["deleted_rows"] == 0
    assert EmailEvent.objects.filter(pk=old.pk).exists()

    event_archive.rollup_finished_engagement_days(max_days=100)
    capped = run_event_archive(run_id="guard-capped", max_rows=1)
    assert capped["deleted_rows"] == 1
    assert not EmailEvent.objects.filter(pk=old.pk).exists()
    # The recent row survives the capped delete path.
    assert EmailEvent.objects.count() == 1
