import subprocess
from datetime import UTC, datetime, timedelta
from email import policy
from email.parser import BytesParser
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest
from django.core.management import call_command
from django.http import HttpResponse
from django.test import RequestFactory

from mailing.dry_run import DryRunSuppressed
from mailing.models import (
    Audience,
    Client,
    Contact,
    EmailTemplate,
    Organization,
    TransactionalMessage,
    TransactionalRequestMinute,
)
from mailing.services import transactional_monitor as monitor
from mailing.services.auth import create_client_api_key
from mailing.ses import _Content, _Envelope, _raw_message, _simple_parameters, plain_text_to_html
from mailing.transactional_monitor_middleware import TransactionalMonitorMiddleware

pytestmark = pytest.mark.django_db
real_send_monitor_alert = monitor.send_monitor_alert


@pytest.fixture
def client_record():
    org = Organization.objects.create(name="Test", slug="test")
    return Client.objects.create(organization=org, name="CMP", slug="cmp")


def seed_history(client, last):
    contact = Contact.objects.create(email="test@example.invalid")
    template = EmailTemplate.objects.create(client=client, key="confirmation", name="Confirmation", subject="Test")
    messages = [TransactionalMessage(client=client, contact=contact, email=contact.email,
                                    template=template, template_key=template.key, subject="Test") for _ in range(100)]
    TransactionalMessage.objects.bulk_create(messages)
    TransactionalMessage.objects.filter(client=client).update(created_at=last - timedelta(days=1))
    TransactionalMessage.objects.filter(pk=messages[-1].pk).update(created_at=last)


def seed_expected_hour(client, at, count=3):
    """Record the prior week's same local weekday/hour rate sample."""
    local_hour = at.astimezone(ZoneInfo("Europe/Berlin")).replace(
        minute=0, second=0, microsecond=0) - timedelta(days=7)
    contact = Contact.objects.filter(email="test@example.invalid").first()
    template = EmailTemplate.objects.get(client=client, key="confirmation")
    created = TransactionalMessage.objects.bulk_create([
        TransactionalMessage(
            client=client, contact=contact, email=contact.email, template=template,
            template_key=template.key, subject="Test",
            created_at=local_hour + timedelta(minutes=5),
        ) for index in range(count)
    ])
    TransactionalMessage.objects.filter(pk__in=[message.pk for message in created]).update(
        created_at=local_hour + timedelta(minutes=5))


@pytest.fixture(autouse=True)
def isolate_monitor(monkeypatch, settings):
    monkeypatch.setattr(monitor, "_last_check", None)
    settings.RELAY_TRANSACTIONAL_MONITOR_ENABLED = True
    settings.RELAY_TRANSACTIONAL_MONITOR_CLIENTS = {}
    monkeypatch.setattr(monitor, "send_monitor_alert", Mock())


def test_low_volume_night_silence_does_not_page(client_record):
    last = datetime(2026, 10, 22, 2, 21, 16, tzinfo=UTC)
    seed_history(client_record, last)
    night = datetime(2026, 10, 23, 2, 30, tzinfo=UTC)
    assert monitor.client_alerts(client_record, night) == []
    assert monitor.check_transactional_health(now=night, force=True) == []
    monitor.send_monitor_alert.assert_not_called()


def test_high_volume_same_hour_stop_pages_once_and_resolves(client_record):
    last = datetime(2026, 10, 22, 2, 21, 16, tzinfo=UTC)
    seed_history(client_record, last)
    now = last + timedelta(hours=2)
    seed_expected_hour(client_record, now, count=3)

    first = monitor.check_transactional_health(now=now, force=True)
    assert [item["kind"] for item in first] == ["acceptance_gap"]
    assert first[0]["expected_hour_count"] == 3
    assert first[0]["threshold_minutes"] == 90
    assert monitor.check_transactional_health(now=now + timedelta(minutes=10), force=True) == []
    assert monitor.send_monitor_alert.call_count == 1

    # The first accepted message ends the incident and emits one resolve.
    message = TransactionalMessage.objects.filter(client=client_record).order_by("-created_at").first()
    TransactionalMessage.objects.filter(pk=message.pk).update(created_at=now + timedelta(minutes=11))
    resolved = monitor.check_transactional_health(now=now + timedelta(minutes=12), force=True)
    assert [item["kind"] for item in resolved] == ["acceptance_gap_resolved"]
    assert monitor.send_monitor_alert.call_count == 2
    assert monitor.check_transactional_health(now=now + timedelta(minutes=13), force=True) == []
    assert monitor.send_monitor_alert.call_count == 2


def test_gap_reports_api_attempts_since_last_acceptance(client_record):
    last = datetime(2026, 10, 22, 2, 21, 16, tzinfo=UTC)
    seed_history(client_record, last)
    now = last + timedelta(hours=2)
    seed_expected_hour(client_record, now, count=3)

    # No API calls at all: the caller stopped sending.
    silent = monitor.client_alerts(client_record, now)[0]
    assert (silent["requests_in_gap"], silent["errors_in_gap"]) == (0, 0)

    # Calls before the last acceptance do not count; failing calls after it do.
    TransactionalRequestMinute.objects.create(
        client=client_record, minute=last - timedelta(minutes=5), total=7, errors=0)
    TransactionalRequestMinute.objects.create(
        client=client_record, minute=last + timedelta(minutes=30), total=4, errors=4)
    failing = monitor.client_alerts(client_record, now)[0]
    assert (failing["requests_in_gap"], failing["errors_in_gap"]) == (4, 4)


def test_sparse_same_hour_rate_uses_longer_gap_threshold(client_record):
    last = datetime(2026, 10, 22, 2, 21, 16, tzinfo=UTC)
    seed_history(client_record, last)
    now = last + timedelta(minutes=80)
    seed_expected_hour(client_record, now, count=2)
    assert monitor.client_alerts(client_record, now) == []
    assert monitor.client_alerts(client_record, now + timedelta(minutes=12)) == []
    outage_at = last + timedelta(minutes=181)
    seed_expected_hour(client_record, outage_at, count=2)
    alerts = monitor.client_alerts(client_record, outage_at)
    assert alerts[0]["threshold_minutes"] == 180
    assert alerts[0]["gap_minutes"] > alerts[0]["threshold_minutes"]
    assert monitor.check_transactional_health(now=now, force=True) == []


def test_configurable_quiet_night_and_morning_grace(client_record, settings):
    last = datetime(2026, 10, 22, 20, 0, tzinfo=UTC)
    seed_history(client_record, last)
    settings.RELAY_TRANSACTIONAL_MONITOR_CLIENTS = {str(client_record.pk): {"quiet_hours": [0, 1, 2, 3, 4, 5, 6, 7]}}
    seed_expected_hour(client_record, datetime(2026, 10, 23, 7, 0, tzinfo=UTC), count=3)
    for hour in (0, 4, 6):
        assert monitor.client_alerts(client_record, datetime(2026, 10, 23, hour, 30, tzinfo=UTC)) == []
    assert monitor.client_alerts(client_record, datetime(2026, 10, 23, 7, 0, tzinfo=UTC))


def test_new_client_and_low_baseline_never_page(client_record):
    now = datetime(2026, 10, 24, 12, tzinfo=UTC)
    assert monitor.client_alerts(client_record, now) == []
    seed_history(client_record, now - timedelta(hours=2))
    TransactionalMessage.objects.exclude(pk=TransactionalMessage.objects.first().pk).delete()
    assert monitor.client_alerts(client_record, now) == []


def test_error_threshold_not_silenced_at_night_and_expires(client_record, settings):
    now = datetime(2026, 10, 24, 0, tzinfo=UTC)
    settings.RELAY_TRANSACTIONAL_MONITOR_CLIENTS = {str(client_record.pk): {"quiet_hours": list(range(24))}}
    row = TransactionalRequestMinute.objects.create(
        client=client_record, minute=now, total=10, errors=2, server_errors=2)
    assert monitor.client_alerts(client_record, now)[0]["kind"] == "api_errors"
    row.server_errors = 1
    row.errors = 2
    row.save()
    assert monitor.client_alerts(client_record, now) == []
    row.errors = 10
    row.server_errors = 10
    row.save()
    assert monitor.client_alerts(client_record, now + timedelta(minutes=15)) == []


def test_single_4xx_probe_at_low_volume_does_not_page(client_record):
    # Replay of 2026-10-24 14:18-14:33 UTC for client 2: one 401 auth probe
    # among 5 requests paged before the 4xx/5xx split and must stay silent now.
    now = datetime(2026, 10, 24, 14, 33, tzinfo=UTC)
    TransactionalRequestMinute.objects.create(
        client=client_record, minute=datetime(2026, 10, 24, 14, 21, tzinfo=UTC),
        total=1, errors=0, server_errors=0)
    TransactionalRequestMinute.objects.create(
        client=client_record, minute=datetime(2026, 10, 24, 14, 22, tzinfo=UTC),
        total=3, errors=1, server_errors=0)
    TransactionalRequestMinute.objects.create(
        client=client_record, minute=datetime(2026, 10, 24, 14, 32, tzinfo=UTC),
        total=1, errors=0, server_errors=0)
    assert monitor.client_alerts(client_record, now) == []


def test_single_500_pages_at_low_volume(client_record):
    now = datetime(2026, 10, 24, 12, tzinfo=UTC)
    TransactionalRequestMinute.objects.create(
        client=client_record, minute=now, total=5, errors=1, server_errors=1)
    alerts = monitor.client_alerts(client_record, now)
    assert alerts[0]["kind"] == "api_errors"
    assert alerts[0]["server_errors"] == 1


def test_4xx_flood_at_volume_pages(client_record):
    now = datetime(2026, 10, 24, 12, tzinfo=UTC)
    TransactionalRequestMinute.objects.create(
        client=client_record, minute=now, total=20, errors=5, server_errors=0)
    assert monitor.client_alerts(client_record, now)[0]["kind"] == "api_errors"


@pytest.mark.parametrize("errors,expected", [(3, False), (4, True)])
def test_mixed_4xx_and_5xx_use_combined_error_threshold(client_record, errors, expected):
    now = datetime(2026, 10, 24, 12, tzinfo=UTC)
    TransactionalRequestMinute.objects.create(
        client=client_record, minute=now, total=20, errors=errors, server_errors=2)
    alerts = monitor.client_alerts(client_record, now)
    assert bool(alerts) is expected
    if expected:
        assert alerts[0]["kind"] == "api_errors"
        assert alerts[0]["error_percent"] == 20


def test_full_4xx_at_low_volume_does_not_page(client_record):
    # Even 100% 4xx stays silent below the flood volume: a total stoppage with
    # zero acceptances is covered by the acceptance-gap check instead.
    now = datetime(2026, 10, 24, 12, tzinfo=UTC)
    TransactionalRequestMinute.objects.create(
        client=client_record, minute=now, total=10, errors=10, server_errors=0)
    assert monitor.client_alerts(client_record, now) == []


def test_persisted_repeat_limit_and_delivery_failure_retry(client_record):
    now = datetime(2026, 10, 24, 12, tzinfo=UTC)
    seed_history(client_record, now - timedelta(hours=2))
    seed_expected_hour(client_record, now, count=3)
    monitor.send_monitor_alert.side_effect = RuntimeError("secret must not be logged")
    monitor.check_transactional_health(now=now, force=True)
    monitor.send_monitor_alert.side_effect = None
    monitor.check_transactional_health(now=now + timedelta(minutes=1), force=True)
    monitor.check_transactional_health(now=now + timedelta(minutes=2), force=True)
    message = TransactionalMessage.objects.filter(client=client_record).order_by("-created_at").first()
    TransactionalMessage.objects.filter(pk=message.pk).update(created_at=now + timedelta(minutes=3))
    monitor.check_transactional_health(now=now + timedelta(minutes=4), force=True)
    assert monitor.send_monitor_alert.call_count == 3


@pytest.mark.parametrize("status", [200, 400, 401, 403, 404, 429, 500, 503])
def test_api_metrics_include_auth_failures_without_storing_token(client_record, status):
    key, raw = create_client_api_key(client=client_record, name="test")
    request = RequestFactory().post("/api/transactional/send", HTTP_AUTHORIZATION=f"Bearer {raw}")
    response = TransactionalMonitorMiddleware(lambda request: HttpResponse(status=status))(request)
    assert response.status_code == status
    metric = TransactionalRequestMinute.objects.get(client=client_record)
    assert (metric.total, metric.errors) == (1, int(status >= 400))
    assert metric.server_errors == int(status >= 500)
    assert metric.missing_template == 0
    assert raw not in str(metric.__dict__)


@pytest.mark.parametrize("missing", ["key", "inactive", "version", "lookup"])
def test_template_missing_404_counts_error_and_reports_own_class(client, client_record, missing):
    _, raw = create_client_api_key(client=client_record, name="reminders")
    key = "registration-confirmation-reminder-1"
    if missing in {"inactive", "version"}:
        EmailTemplate.objects.create(
            client=client_record, key=key, name="Reminder", subject="Confirm",
            is_active=missing != "inactive",
        )
    headers = {"HTTP_AUTHORIZATION": f"Bearer {raw}"}
    payload = {"email": "test@example.invalid", "template_key": key}
    if missing == "version":
        payload["template_version"] = 1
    if missing == "lookup":
        response = client.get(f"/api/transactional/templates/{key}", **headers)
    else:
        response = client.post("/api/transactional/send", payload, content_type="application/json", **headers)
    field = "template_version" if missing == "version" else "template_key"
    assert response.status_code == 404
    assert response.json() == {"error": {"code": "validation_error", "fields": {field: "not_found"}}}
    metric = TransactionalRequestMinute.objects.get(client=client_record)
    assert (metric.total, metric.errors, metric.server_errors) == (1, 1, 0)
    assert metric.missing_template == 1
    assert not TransactionalMessage.objects.exists()
    # One lost email is below the api_errors flood volume but still reports.
    alerts = monitor.client_alerts(client_record, datetime.now(UTC))
    assert [alert["kind"] for alert in alerts] == ["missing_template"]
    assert alerts[0]["missing_template"] == 1


def test_missing_template_flood_still_raises_client_alerts(client, client_record):
    _, raw = create_client_api_key(client=client_record, name="reminders")
    headers = {"HTTP_AUTHORIZATION": f"Bearer {raw}"}
    for _ in range(20):
        response = client.post(
            "/api/transactional/send",
            {"email": "test@example.invalid", "template_key": "registration-confirmation-reminder-2"},
            content_type="application/json", **headers,
        )
        assert response.status_code == 404
    alerts = monitor.client_alerts(client_record, datetime.now(UTC))
    assert [alert["kind"] for alert in alerts] == ["api_errors", "missing_template"]
    assert alerts[0]["requests"] == 20
    assert alerts[0]["errors"] == 20
    assert alerts[1]["missing_template"] == 20
    # Non-template 404s count as errors without joining the missing-template class.
    for _ in range(5):
        response = client.get("/api/transactional/messages/999999", **headers)
        assert response.status_code == 404
    alert, missing = monitor.client_alerts(client_record, datetime.now(UTC))
    assert (alert["requests"], alert["errors"], alert["server_errors"]) == (25, 25, 0)
    assert alert["error_percent"] == 100.0
    assert missing["missing_template"] == 20


def test_campaign_get_404_existence_checks_do_not_page_api_errors(client, client_record):
    # Replay of 2026-12-21T08:18Z-08:32Z on client 8 (dtc-newsletter):
    # 5 GET /api/campaigns/<external_key> 404 probes plus GET /api/campaigns
    # alongside 16 valid client requests must not page transactional api_errors,
    # while real campaign action/link 404s and scope validation 400/403s still count.
    audience = Audience.objects.create(organization=client_record.organization, name="DTC", slug="dtc")
    _, raw = create_client_api_key(client=client_record, name="dtc-newsletter")
    headers = {"HTTP_AUTHORIZATION": f"Bearer {raw}"}
    scope = {"client": client_record.slug, "audience": audience.slug}

    for index in range(5):
        probe = client.get(f"/api/campaigns/weekly-307-probe-{index}", scope, **headers)
        assert probe.status_code == 404
        assert probe.json() == {"error": {"code": "validation_error", "fields": {"external_key": "not_found"}}}

    listing = client.get("/api/campaigns", scope, **headers)
    assert listing.status_code == 200
    assert listing.json()["campaigns"] == []

    for _ in range(16):
        ok = client.get("/api/campaigns", **headers)
        assert ok.status_code == 200

    metric = TransactionalRequestMinute.objects.get(client=client_record)
    assert (metric.total, metric.errors, metric.server_errors, metric.missing_template) == (22, 0, 0, 0)
    assert monitor.client_alerts(client_record, datetime.now(UTC)) == []

    # Action/link 404s and bad scope requests on /api/campaigns/<key> still count as errors.
    bad_scope = client.get("/api/campaigns/weekly-307", {"client": client_record.slug, "audience": "missing"}, **headers)
    assert bad_scope.status_code == 400
    missing_links = client.get("/api/campaigns/weekly-307/links", **headers)
    assert missing_links.status_code == 404
    missing_queue = client.post("/api/campaigns/weekly-307/queue", scope, content_type="application/json", **headers)
    assert missing_queue.status_code == 404

    metric.refresh_from_db()
    assert (metric.total, metric.errors, metric.server_errors) == (25, 3, 0)


def test_test_command_has_fixed_recipient(monkeypatch, settings):
    # Exercise the actual sender independently of the fixture's mock.
    monkeypatch.setattr(monitor, "send_monitor_alert", real_send_monitor_alert)
    sender = Mock()
    monkeypatch.setattr(monitor, "send_email", sender)
    monkeypatch.setattr(monitor, "ses_client_for_source", Mock())
    settings.RELAY_TRANSACTIONAL_MONITOR_TO = "unwanted@example.invalid"
    call_command("check_transactional_health", test_alert=True)
    assert sender.call_args.kwargs["to_email"] == "dev@dtcdev.click"


def test_ops_transport_uses_existing_config_and_fixed_test_recipient(monkeypatch, settings):
    settings.RELAY_TRANSACTIONAL_MONITOR_MSMTP_CONFIG = "/run/relay-ops-msmtprc"
    settings.RELAY_TRANSACTIONAL_MONITOR_TO = "unwanted@example.invalid"
    monkeypatch.delenv("RELAY_DRY_RUN", raising=False)
    transport = Mock()
    monkeypatch.setattr(monitor.subprocess, "run", transport)
    message_id = real_send_monitor_alert({"kind": "forced_test"}, test=True)
    command = transport.call_args.args[0]
    assert command == ["/usr/bin/msmtp", "--file=/run/relay-ops-msmtprc",
                       "--from=" + settings.RELAY_TRANSACTIONAL_MONITOR_FROM,
                       "--timeout=15", "--", "dev@dtcdev.click"]
    assert b"To: dev@dtcdev.click" in transport.call_args.kwargs["input"]
    assert b"multipart/alternative" in transport.call_args.kwargs["input"]
    assert b"text/html" in transport.call_args.kwargs["input"]
    assert b"unwanted@example.invalid" not in transport.call_args.kwargs["input"]
    assert transport.call_args.kwargs["timeout"] == 20
    assert message_id.endswith("@relay.datatalks.club>")


def test_ses_plain_text_only_auto_converts_to_html():
    text = "Hello <team> & friends\nLine two\n\nCheck https://relay.datatalks.club/health?a=1&b=2."
    rendered = plain_text_to_html(text)
    assert rendered == (
        "<p>Hello &lt;team&gt; &amp; friends<br>Line two</p>\n"
        '<p>Check <a href="https://relay.datatalks.club/health?a=1&amp;b=2">'
        "https://relay.datatalks.club/health?a=1&amp;b=2</a>.</p>"
    )
    envelope = _Envelope("alerts@dtcdev.click", "dev@dtcdev.click", "", None, None, None)
    content = _Content("Subject", "", text, None, None, None)
    simple = _simple_parameters(envelope, content)
    assert simple["Message"]["Body"]["Text"]["Data"] == text
    assert simple["Message"]["Body"]["Html"]["Data"] == rendered
    parsed = BytesParser(policy=policy.default).parsebytes(_raw_message(envelope, content).as_bytes())
    assert parsed.get_content_type() == "multipart/alternative"
    assert parsed.get_body(preferencelist=("plain",)).get_content().strip() == text
    assert parsed.get_body(preferencelist=("html",)).get_content().strip() == rendered
    # Existing HTML passes through unchanged.
    existing = _Content("Subject", "<div>Custom</div>", text, None, None, None)
    assert _simple_parameters(envelope, existing)["Message"]["Body"]["Html"]["Data"] == "<div>Custom</div>"


def test_ops_transport_obeys_enforced_dry_run(monkeypatch, settings):
    settings.RELAY_TRANSACTIONAL_MONITOR_MSMTP_CONFIG = "/run/relay-ops-msmtprc"
    monkeypatch.setenv("RELAY_DRY_RUN", "1")
    transport = Mock()
    monkeypatch.setattr(monitor.subprocess, "run", transport)
    with pytest.raises(DryRunSuppressed):
        real_send_monitor_alert({"kind": "forced_test"}, test=True)
    transport.assert_not_called()


def test_ops_transport_sanitizes_failure_diagnostics(monkeypatch, settings):
    settings.RELAY_TRANSACTIONAL_MONITOR_MSMTP_CONFIG = "/run/relay-ops-msmtprc"
    monkeypatch.delenv("RELAY_DRY_RUN", raising=False)
    failure = subprocess.CalledProcessError(1, ["msmtp"], stderr=b"private diagnostic")
    monkeypatch.setattr(monitor.subprocess, "run", Mock(side_effect=failure))
    with pytest.raises(RuntimeError, match="^ops_alert_transport_failed$"):
        real_send_monitor_alert({"kind": "forced_test"}, test=True)
