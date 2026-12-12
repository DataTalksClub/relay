import json

import pytest
from django.core.management import call_command
from django.utils.text import slugify

from mailing.models import (
    Audience,
    Client,
    Contact,
    ContactSourceMetadata,
    ContactTag,
    Organization,
    Subscription,
    SubscriptionStatus,
    Tag,
)
from mailing.services.airtable_sync import (
    AirtableConfig,
    AirtableSyncError,
    fetch_airtable_records,
    sync_airtable_records,
)

pytestmark = pytest.mark.django_db


@pytest.fixture
def organization():
    return Organization.objects.create(name="DataTalksClub", slug="datatalksclub")


@pytest.fixture
def audience(organization):
    return Audience.objects.create(organization=organization, name="Courses", slug="courses")


@pytest.fixture
def client_record(organization):
    return Client.objects.create(organization=organization, name="DTC Courses", slug="dtc-courses")


def record(record_id, **fields):
    return {"id": record_id, "fields": fields}


def sync(records, audience, client_record, **kwargs):
    params = {
        "audience": audience,
        "client": client_record,
        "cohort_tag": "mlops-zoomcamp-2026",
    }
    params.update(kwargs)
    return sync_airtable_records(records, **params)


def test_new_rows_subscribe_with_cohort_tag(audience, client_record):
    report = sync(
        [record("rec1", Email="New@Example.com", Name="New Learner")],
        audience,
        client_record,
        name_field="Name",
    )

    assert report.counts["subscribed"] == 1
    contact = Contact.objects.get(normalized_email="new@example.com")
    subscription = Subscription.objects.get(contact=contact, audience=audience, client=client_record)
    assert subscription.status == SubscriptionStatus.SUBSCRIBED
    assert subscription.verified_at is not None
    assert list(ContactTag.objects.filter(contact=contact).values_list("tag__slug", flat=True)) == [
        "mlops-zoomcamp-2026"
    ]
    evidence = ContactSourceMetadata.objects.get(
        contact=contact, audience=audience, client=client_record, source="airtable-course"
    )
    assert evidence.external_id == "rec1"
    assert evidence.metadata["name"] == "New Learner"
    assert report.row_results[0]["action"] == "subscribed"


def test_rerun_is_idempotent(audience, client_record):
    rows = [record("rec1", Email="repeat@example.com")]
    first = sync(rows, audience, client_record)
    second = sync(rows, audience, client_record)

    assert first.counts["subscribed"] == 1
    assert second.counts["subscribed"] == 0
    assert second.counts["already_subscribed"] == 1
    assert Contact.objects.filter(normalized_email="repeat@example.com").count() == 1
    assert Subscription.objects.filter(contact__normalized_email="repeat@example.com").count() == 1


def test_suppressed_and_unsubscribed_are_never_resubscribed(audience, client_record):
    suppressed = Contact.objects.create(
        email="gone@example.com",
        normalized_email="gone@example.com",
        global_unsubscribed_at="2026-01-01T00:00:00+00:00",
    )
    assert suppressed is not None
    opted_out = Contact.objects.create(email="out@example.com", normalized_email="out@example.com")
    Subscription.objects.create(
        contact=opted_out,
        audience=audience,
        client=client_record,
        status=SubscriptionStatus.UNSUBSCRIBED,
    )

    report = sync(
        [
            record("rec1", Email="gone@example.com"),
            record("rec2", Email="out@example.com"),
        ],
        audience,
        client_record,
    )

    assert report.counts["skipped_suppressed"] == 1
    assert report.counts["skipped_previously_unsubscribed"] == 1
    assert report.counts["subscribed"] == 0
    assert not ContactTag.objects.filter(contact__normalized_email="gone@example.com").exists()
    assert not ContactTag.objects.filter(contact__normalized_email="out@example.com").exists()
    assert Subscription.objects.get(contact=opted_out).status == SubscriptionStatus.UNSUBSCRIBED


def test_invalid_and_duplicate_rows_are_reported(audience, client_record):
    report = sync(
        [
            record("rec1", Email="not-an-email"),
            record("rec2", Name="No Email Here"),
            record("rec3", Email="Dupe@Example.com"),
            record("rec4", Email="dupe@example.com"),
        ],
        audience,
        client_record,
    )

    assert report.counts["invalid_rows"] == 2
    assert report.counts["duplicate_input_rows"] == 1
    assert report.counts["subscribed"] == 1
    assert Contact.objects.filter(normalized_email="dupe@example.com").count() == 1


def test_list_email_values_use_first_entry(audience, client_record):
    report = sync([record("rec1", Email=["list@example.com"])], audience, client_record)

    assert report.counts["subscribed"] == 1
    assert Contact.objects.filter(normalized_email="list@example.com").exists()


def test_dry_run_writes_nothing(audience, client_record):
    report = sync([record("rec1", Email="dry@example.com")], audience, client_record, dry_run=True)

    assert report.dry_run is True
    assert report.row_results[0]["action"] == "would_subscribe"
    assert Contact.objects.count() == 0
    assert Subscription.objects.count() == 0
    assert Tag.objects.count() == 0


def test_cohort_tag_slug_is_required(audience, client_record):
    with pytest.raises(AirtableSyncError):
        sync([record("rec1", Email="x@example.com")], audience, client_record, cohort_tag="   ")


def test_fetch_paginates_with_offset(monkeypatch):
    pages = [
        {"records": [record("rec1", Email="a@example.com")], "offset": "next-page"},
        {"records": [record("rec2", Email="b@example.com")]},
    ]

    class FakeResponse:
        def __init__(self, payload):
            self.payload = payload

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps(self.payload)

    seen_urls = []

    class FakeOpener:
        def open(self, request, timeout=None):
            seen_urls.append(request.full_url)
            assert request.get_header("Authorization") == "Bearer secret-token"
            return FakeResponse(pages[len(seen_urls) - 1])

    monkeypatch.setattr(
        "mailing.services.airtable_sync.urllib.request.build_opener",
        lambda: FakeOpener(),
    )
    monkeypatch.setattr(
        "mailing.services.airtable_sync.json.load",
        lambda response: json.loads(response.read()),
    )

    config = AirtableConfig(api_token="secret-token", base_id="appBASE", table="Registrations", view="Eligible")
    records = fetch_airtable_records(config)

    assert [item["id"] for item in records] == ["rec1", "rec2"]
    assert "offset=next-page" in seen_urls[1]
    assert "view=Eligible" in seen_urls[0]


def test_fetch_wraps_transport_errors(monkeypatch):
    class BrokenOpener:
        def open(self, request, timeout=None):
            raise ConnectionError("boom")

    monkeypatch.setattr(
        "mailing.services.airtable_sync.urllib.request.build_opener",
        lambda: BrokenOpener(),
    )

    with pytest.raises(AirtableSyncError, match="Airtable request failed"):
        fetch_airtable_records(AirtableConfig(api_token="t", base_id="b", table="tbl"))


def test_config_validation_requires_token_base_table():
    with pytest.raises(AirtableSyncError, match="API token"):
        fetch_airtable_records(AirtableConfig(api_token="", base_id="b", table="t"))


def test_command_dry_run_reports_without_writes(capsys, monkeypatch, organization, audience, client_record):
    monkeypatch.setattr(
        "mailing.management.commands.sync_airtable_registrations.fetch_airtable_records",
        lambda config, max_records=0: [record("rec1", Email="cmd@example.com")],
    )
    call_command(
        "sync_airtable_registrations",
        "--organization",
        organization.slug,
        "--audience",
        audience.slug,
        "--client",
        client_record.slug,
        "--cohort-tag",
        "mlops-zoomcamp-2026",
        "--base-id",
        "appBASE",
        "--table",
        "Registrations",
        "--api-token",
        "secret-token",
        "--dry-run",
    )

    report = json.loads(capsys.readouterr().out)
    assert report["dry_run"] is True
    assert report["counts"]["records_seen"] == 1
    assert report["target"]["cohort_tag"] == "mlops-zoomcamp-2026"
    assert "secret-token" not in json.dumps(report)
    assert report["source"]["base_id"] == "appBASE"
    assert Contact.objects.count() == 0


def test_command_rejects_unknown_audience(organization, client_record):
    with pytest.raises(Exception, match="was not found"):
        call_command(
            "sync_airtable_registrations",
            "--organization",
            organization.slug,
            "--audience",
            "missing",
            "--client",
            client_record.slug,
            "--cohort-tag",
            "mlops-zoomcamp-2026",
            "--base-id",
            "appBASE",
            "--table",
            "Registrations",
            "--api-token",
            "secret-token",
        )


def test_cohort_tag_is_slugified_for_lookup(audience, client_record):
    sync([record("rec1", Email="slug@example.com")], audience, client_record, cohort_tag="MLOps Zoomcamp 2026")

    assert Tag.objects.filter(audience=audience, slug=slugify("MLOps Zoomcamp 2026")).exists()
