from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest

from mailing.models import Client, Contact, EmailTemplate, Organization, TransactionalMessage
from mailing.services import transactional_monitor as monitor
from mailing.tests.test_transactional_monitor import seed_expected_hour, seed_history

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def isolate_monitor(monkeypatch, settings):
    monkeypatch.setattr(monitor, "_last_check", None)
    settings.RELAY_TRANSACTIONAL_MONITOR_ENABLED = True
    settings.RELAY_TRANSACTIONAL_MONITOR_CLIENTS = {}
    monkeypatch.setattr(monitor, "send_monitor_alert", Mock())


@pytest.fixture
def client_record():
    org = Organization.objects.create(name="Test", slug="test-gap")
    return Client.objects.create(organization=org, name="Hetzner Maintenance", slug="hetzner-gap")


def test_sparse_hour_uses_90_minute_floor(client_record):
    # Replay of 2026-12-21T09:00:29Z and 2026-12-22T03:50:17Z client 6 false alerts:
    # expected_hour_count=5..6 previously dropped threshold_minutes to 36m/30m and
    # paged on normal 30-65m hourly-cron gaps.
    last = datetime(2026, 12, 22, 3, 20, 2, tzinfo=UTC)
    seed_history(client_record, last)
    at_30m = last + timedelta(minutes=30, seconds=15)
    seed_expected_hour(client_record, at_30m, count=6)

    assert monitor.client_alerts(client_record, at_30m) == []
    assert monitor.client_alerts(client_record, last + timedelta(minutes=65)) == []

    at_91m = last + timedelta(minutes=91)
    seed_expected_hour(client_record, at_91m, count=6)
    alerts = monitor.client_alerts(client_record, at_91m)
    assert len(alerts) == 1
    assert alerts[0]["kind"] == "acceptance_gap"
    assert alerts[0]["threshold_minutes"] == 90
    assert alerts[0]["gap_minutes"] == 91


def test_moderate_rate_hour_uses_45_minute_floor(client_record):
    # Replay of 2026-12-22T03:35Z client 1 false alert: expected_hour_count=24
    # previously dropped threshold_minutes to 15 and paged on a normal quiet-hour gap.
    last = datetime(2026, 12, 22, 3, 5, 0, tzinfo=UTC)
    seed_history(client_record, last)
    at_15m = last + timedelta(minutes=15, seconds=13)
    seed_expected_hour(client_record, at_15m, count=24)

    assert monitor.client_alerts(client_record, at_15m) == []

    at_46m = last + timedelta(minutes=46)
    alerts = monitor.client_alerts(client_record, at_46m)
    assert len(alerts) == 1
    assert alerts[0]["threshold_minutes"] == 45
    assert TransactionalMessage.objects.filter(client=client_record).count() == 124


def test_high_rate_hour_sixty_messages_uses_15_minute_floor(client_record):
    last = datetime(2026, 12, 21, 8, 15, 0, tzinfo=UTC)
    seed_history(client_record, last)
    at_16m = last + timedelta(minutes=16)
    seed_expected_hour(client_record, at_16m, count=60)

    alerts = monitor.client_alerts(client_record, at_16m)
    assert len(alerts) == 1
    assert alerts[0]["threshold_minutes"] == 15
    assert TransactionalMessage.objects.filter(client=client_record).count() == 160


def test_acceptance_gap_opt_out_keeps_other_checks(client_record, settings):
    # Client 7 (event-driven) 2026-12-22T03:10Z: expected_hour_count=1, gap 1025m.
    last = datetime(2026, 12, 21, 10, 5, 1, tzinfo=UTC)
    seed_history(client_record, last)
    now = last + timedelta(minutes=1025)
    seed_expected_hour(client_record, now, count=1)
    assert monitor.client_alerts(client_record, now)[0]["kind"] == "acceptance_gap"

    settings.RELAY_TRANSACTIONAL_MONITOR_CLIENTS = {str(client_record.pk): {"acceptance_gap": False}}
    assert monitor.client_alerts(client_record, now) == []


def test_overnight_quiet_website_uses_adaptive_p98_gap_floor(client_record):
    # Replay of 2026-12-22T07:00:18Z client 4 (aisl-website) false alert:
    # expected_hour_count=8 on Dec 15 07:00Z, baseline=201, gap=405m since 00:15:16Z,
    # while the trailing 7 days routinely have 6.7-12.6h overnight gaps.
    contact = Contact.objects.create(email="aisl@example.invalid")
    template = EmailTemplate.objects.create(client=client_record, key="signup", name="Signup", subject="Hi")
    now = datetime(2026, 12, 22, 7, 0, 18, tzinfo=UTC)
    timestamps = []
    # Reference hour (Dec 15 07:00Z) had 8 sends.
    ref_start = datetime(2026, 12, 15, 7, 0, 0, tzinfo=UTC)
    timestamps.extend(ref_start + timedelta(minutes=index * 5) for index in range(8))
    # Remaining 6 days: ~28 daytime sends/day (08:00Z-22:00Z) with ~10h overnight gaps,
    # plus a final send at 2026-12-22T00:15:16Z (405m before now).
    for day in range(7):
        day_base = datetime(2026, 12, 15, 10, 0, 0, tzinfo=UTC) + timedelta(days=day)
        count = 20 if day < 6 else 10
        timestamps.extend(day_base + timedelta(minutes=index * 35) for index in range(count))
    timestamps.append(datetime(2026, 12, 22, 0, 15, 16, tzinfo=UTC))

    created = TransactionalMessage.objects.bulk_create([
        TransactionalMessage(
            client=client_record, contact=contact, email=contact.email,
            template=template, template_key=template.key, subject="Hi",
        )
        for _ in timestamps
    ])
    for message, ts in zip(created, timestamps, strict=True):
        TransactionalMessage.objects.filter(pk=message.pk).update(created_at=ts)

    # Normal 405m overnight gap stays silent.
    assert monitor.client_alerts(client_record, now) == []

    # A genuine ~20h outage (past 1.5x p98 overnight gap) still alerts.
    long_outage = datetime(2026, 12, 22, 20, 0, 0, tzinfo=UTC)
    alerts = monitor.client_alerts(client_record, long_outage)
    assert len(alerts) == 1
    assert alerts[0]["kind"] == "acceptance_gap"
    assert alerts[0]["gap_minutes"] == 1184
    assert alerts[0]["threshold_minutes"] > 405


def test_hourly_cron_40m_gap_with_seven_expected_does_not_page(client_record):
    # Replay of 2026-12-22T13:00:24Z client 6 (Hetzner Maintenance) alert:
    # expected_hour_count=7, gap 40m, threshold 26m (the pre-90m-floor ceil(180/7)).
    last = datetime(2026, 12, 22, 12, 20, 2, tzinfo=UTC)
    seed_history(client_record, last)
    now = last + timedelta(minutes=40, seconds=22)
    seed_expected_hour(client_record, now, count=7)

    assert monitor.client_alerts(client_record, now) == []


# Client 4 (aisl-website) prod hourly acceptance counts (UTC "MMDDHH": count),
# 2026-12-15T20:00Z .. 2026-12-22T15:00Z, read from the prod DB on contabo-b.
AISL_HOURLY_2026_12_15_TO_22 = {
    "121520": 1, "121523": 5, "121600": 3, "121601": 2, "121602": 1, "121604": 2,
    "121605": 1, "121607": 3, "121610": 4, "121613": 1, "121614": 1, "121616": 1,
    "121700": 3, "121701": 1, "121705": 2, "121707": 1, "121710": 6, "121711": 29,
    "121712": 3, "121713": 1, "121714": 2, "121715": 3, "121717": 1, "121801": 1,
    "121805": 1, "121806": 2, "121807": 3, "121808": 1, "121811": 1, "121812": 1,
    "121813": 1, "121814": 2, "121815": 5, "121816": 1, "121817": 2, "121818": 3,
    "121819": 2, "121820": 1, "121908": 3, "121909": 1, "121918": 1, "121920": 1,
    "121921": 1, "121923": 1, "122011": 2, "122013": 1, "122018": 4, "122019": 1,
    "122021": 1, "122109": 1, "122114": 3, "122118": 1, "122119": 1, "122121": 2,
    "122200": 1, "122207": 1, "122208": 1, "122215": 1,
}


def test_sparse_evening_180m_gap_with_one_expected_does_not_page(client_record):
    # Replay of 2026-12-22T20:26:37Z client 4 (aisl-website) alert on ad251c9:
    # expected_hour_count=1 (Dec 15 20:00Z), threshold 180m (ceil(180/1)),
    # gap 180m since 17:26:32Z. Trailing 7 days hold routine 7-12h gaps, so the
    # adaptive p98 floor (07f807c) lifts the threshold far above 180m.
    contact = Contact.objects.create(email="aisl@example.invalid")
    template = EmailTemplate.objects.create(client=client_record, key="signup", name="Signup", subject="Hi")
    timestamps = []
    for key, count in AISL_HOURLY_2026_12_15_TO_22.items():
        hour = datetime(2026, int(key[:2]), int(key[2:4]), int(key[4:]), tzinfo=UTC)
        timestamps.extend(hour + timedelta(minutes=index * 60 // count) for index in range(count))
    timestamps += [
        datetime(2026, 12, 22, 17, 26, 12, tzinfo=UTC),
        datetime(2026, 12, 22, 17, 26, 32, tzinfo=UTC),
    ]
    created = TransactionalMessage.objects.bulk_create([
        TransactionalMessage(
            client=client_record, contact=contact, email=contact.email,
            template=template, template_key=template.key, subject="Hi",
        )
        for _ in timestamps
    ])
    for message, ts in zip(created, timestamps, strict=True):
        TransactionalMessage.objects.filter(pk=message.pk).update(created_at=ts)

    now = datetime(2026, 12, 22, 20, 26, 37, tzinfo=UTC)
    assert monitor.client_alerts(client_record, now) == []

    # A day-long silence still pages once past 1.5x the p98 gap.
    alerts = monitor.client_alerts(client_record, datetime(2026, 12, 23, 16, 30, tzinfo=UTC))
    assert len(alerts) == 1
    assert alerts[0]["kind"] == "acceptance_gap"
    assert alerts[0]["threshold_minutes"] > 180
