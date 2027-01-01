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


# Exact inter-arrival gaps (minutes, rounded) for client 6 (Hetzner Maintenance)
# prod acceptances 2026-12-24T03:45Z..2026-12-31T02:05Z, read from the prod DB
# on contabo-b: 460 messages in the trailing 7 days at the alert, p98 gap 84.2m,
# routine gaps up to 157.9m. Rounding to minutes shifts the last acceptance
# from 02:05:02Z to 02:01:01Z; the gap at the alert is then 94m instead of 90m.
CLIENT6_GAP_MINUTES_2026_12_24_TO_31 = [
    10, 50, 60, 0, 60, 60, 10, 50, 60, 0, 60, 60, 10, 50, 60, 0, 60, 59, 1, 3, 7, 6, 0, 0, 0, 0, 0, 0,
    0, 0, 5, 0, 0, 0, 6, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 6, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0,
    0, 0, 0, 0, 0, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 11, 0, 0, 0, 0, 0, 0,
    0, 0, 4, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 7, 60, 0, 60, 60, 10, 50, 16, 15, 30, 0, 60, 60, 10, 50,
    60, 0, 45, 0, 2, 9, 4, 54, 5, 5, 5, 55, 51, 0, 4, 5, 1, 0, 59, 60, 10, 50, 55, 5, 60, 56, 4, 6,
    4, 35, 15, 45, 10, 0, 5, 40, 20, 60, 10, 50, 55, 5, 60, 60, 10, 0, 50, 55, 5, 60, 60, 10, 50,
    55, 5, 10, 50, 60, 10, 50, 55, 5, 60, 60, 10, 15, 35, 60, 0, 60, 6, 10, 44, 10, 50, 60, 0, 25,
    35, 60, 15, 45, 60, 5, 60, 60, 10, 25, 30, 50, 15, 56, 4, 11, 49, 0, 60, 45, 15, 60, 60, 0, 60,
    10, 35, 15, 6, 10, 30, 10, 4, 60, 0, 60, 45, 15, 60, 25, 35, 0, 60, 45, 15, 60, 60, 0, 60, 26,
    19, 15, 60, 60, 0, 60, 45, 15, 60, 40, 20, 0, 65, 40, 20, 60, 60, 0, 60, 40, 10, 10, 60, 60, 0,
    60, 40, 20, 60, 60, 0, 5, 30, 5, 20, 10, 5, 25, 20, 25, 5, 30, 50, 5, 5, 0, 60, 40, 20, 60, 60,
    0, 60, 40, 20, 60, 50, 5, 5, 2, 58, 40, 11, 9, 5, 0, 55, 60, 4, 56, 13, 1, 26, 20, 65, 57, 3,
    25, 5, 30, 5, 5, 5, 10, 10, 0, 5, 20, 60, 59, 1, 34, 0, 25, 0, 1, 1, 0, 3, 6, 10, 3, 1, 21, 0,
    2, 15, 1, 1, 2, 1, 1, 12, 0, 15, 0, 3, 11, 6, 3, 3, 2, 0, 3, 1, 3, 1, 4, 0, 8, 4, 0, 0, 1, 2, 7,
    0, 8, 1, 3, 1, 12, 10, 0, 7, 2, 31, 10, 39, 157, 83, 158, 81, 1, 5, 20, 1, 44, 0, 0, 1, 84, 2,
    3, 85, 55, 5, 25, 0, 0, 0, 0, 0, 0, 0, 0, 7, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 60, 93, 41, 10, 40,
    10, 51, 34, 10, 22, 3, 20, 137, 0, 1, 0, 13, 53, 34, 1, 151, 88, 150, 90
]


def test_client6_90m_gap_with_two_expected_does_not_page(client_record):
    # Replay of 2026-12-31T03:35:21Z client 6 alert on ad251c9:
    # expected_hour_count=2 (2026-12-24 04:00 Europe/Berlin, sends at
    # 03:45Z/03:55Z), threshold 90m = ceil(180/2), gap 90m since 02:05:02Z.
    # Prod DB at 03:41Z: last acceptance 02:05:02Z `sent`, 0 failed and
    # 0 queued/sending in 7 days, 0 API requests/errors since the last
    # acceptance, and 52 acceptances for other clients in the gap window:
    # the hourly cron caller simply sent nothing. On main the adaptive
    # p98 floor lifts the threshold to 127m (1.5 x 84.2m), so 90m stays silent.
    contact = Contact.objects.create(email="client6@example.invalid")
    template = EmailTemplate.objects.create(client=client_record, key="cli-message", name="CLI", subject="Hi")
    timestamps = [datetime(2026, 12, 24, 3, 45, 1, tzinfo=UTC)]
    for gap_minutes in CLIENT6_GAP_MINUTES_2026_12_24_TO_31:
        timestamps.append(timestamps[-1] + timedelta(minutes=gap_minutes))
    created = TransactionalMessage.objects.bulk_create([
        TransactionalMessage(
            client=client_record, contact=contact, email=contact.email,
            template=template, template_key=template.key, subject="Hi",
        )
        for _ in timestamps
    ])
    for message, ts in zip(created, timestamps, strict=True):
        TransactionalMessage.objects.filter(pk=message.pk).update(created_at=ts)

    now = datetime(2026, 12, 31, 3, 35, 21, tzinfo=UTC)
    assert monitor.client_alerts(client_record, now) == []

    # The full prod gap lasted 155m (next acceptance 04:40:03Z, `sent`):
    # still silent on main, where the 05:00 Berlin hour has
    # expected_hour_count=1 and a 180m threshold.
    assert monitor.client_alerts(client_record, timestamps[-1] + timedelta(minutes=155)) == []

    # A genuine silence past the adaptive floor still pages.
    alerts = monitor.client_alerts(client_record, timestamps[-1] + timedelta(minutes=181))
    assert len(alerts) == 1
    assert alerts[0]["kind"] == "acceptance_gap"
    assert alerts[0]["threshold_minutes"] > 90


# Exact inter-arrival gaps (minutes, rounded) for client 7 (Contabo Monitors)
# prod acceptances 2026-12-24T19:45:23Z..2026-12-31T17:56:02Z, read from the
# prod DB on contabo-b: 231 messages in the trailing 7 days at the alert,
# p98 gap 145.16m, max gap 860.24m.
CLIENT7_GAP_MINUTES_2026_12_24_TO_31 = [
    40, 15, 0, 110, 40, 35, 10, 30, 60, 20, 30, 40, 25, 15, 25, 25, 60, 60, 50, 80, 5, 25, 5, 90,
    10, 85, 30, 70, 25, 90, 30, 50, 25, 40, 5, 105, 30, 45, 30, 145, 10, 65, 10, 25, 35, 40, 60,
    35, 20, 5, 55, 15, 45, 15, 45, 10, 35, 50, 30, 40, 50, 5, 25, 15, 130, 55, 30, 15, 60, 30, 35,
    25, 60, 20, 35, 5, 60, 40, 15, 5, 20, 10, 0, 45, 45, 60, 35, 60, 40, 30, 20, 95, 35, 60, 5,
    30, 10, 30, 20, 25, 20, 25, 20, 90, 25, 20, 5, 106, 50, 40, 10, 5, 10, 46, 10, 40, 15, 20, 5,
    50, 5, 115, 30, 85, 20, 65, 20, 35, 25, 25, 30, 15, 5, 350, 30, 65, 65, 60, 60, 60, 60, 60,
    60, 60, 65, 60, 60, 60, 60, 60, 65, 60, 60, 66, 60, 65, 65, 60, 60, 60, 39, 0, 15, 13, 35, 12,
    14, 3, 7, 37, 4, 8, 118, 30, 65, 60, 60, 60, 65, 65, 60, 65, 65, 60, 10, 184, 0, 0, 10, 0, 67,
    3, 10, 126, 0, 19, 80, 30, 15, 0, 10, 1, 1, 8, 5, 0, 60, 30, 15, 40, 7, 2, 1, 5, 0, 0, 5, 61,
    35, 10, 860, 35, 10, 395, 11, 3, 13, 4, 82, 3,
]


def test_client7_60m_gap_with_three_expected_does_not_page(client_record):
    # Replay of 2026-12-31T18:56:10Z client 7 (Contabo Monitors) alert on ad251c9:
    # expected_hour_count=3 (2026-12-24 19:00 Europe/Berlin: 18:05Z, 18:25Z, 18:30Z),
    # threshold 60m = ceil(180/3), gap 60m since 17:56:02Z.
    # Prod DB at 18:57Z: 231/231 sent in trailing 7d, 0 failed/queued/sending,
    # 0 API requests/errors since 17:56Z, 51 other-client acceptances in the gap,
    # and ALL_OK in /var/log/coolify-healthcheck.log. On main the 90m sparse floor
    # (6ca397a) and 218m adaptive p98 floor (07f807c, 1.5 x 145.16m) both keep
    # this 60m quiet period silent.
    contact = Contact.objects.create(email="client7@example.invalid")
    template = EmailTemplate.objects.create(client=client_record, key="cli-message", name="CLI", subject="Hi")
    timestamps = [
        datetime(2026, 12, 24, 18, 5, 19, tzinfo=UTC),
        datetime(2026, 12, 24, 18, 25, 33, tzinfo=UTC),
        datetime(2026, 12, 24, 18, 30, 34, tzinfo=UTC),
        datetime(2026, 12, 24, 19, 45, 23, tzinfo=UTC),
    ]
    for gap_minutes in CLIENT7_GAP_MINUTES_2026_12_24_TO_31:
        timestamps.append(timestamps[-1] + timedelta(minutes=gap_minutes))
    created = TransactionalMessage.objects.bulk_create([
        TransactionalMessage(
            client=client_record, contact=contact, email=contact.email,
            template=template, template_key=template.key, subject="Hi",
        )
        for _ in timestamps
    ])
    for message, ts in zip(created, timestamps, strict=True):
        TransactionalMessage.objects.filter(pk=message.pk).update(created_at=ts)

    now = datetime(2026, 12, 31, 18, 56, 10, tzinfo=UTC)
    assert monitor.client_alerts(client_record, now) == []

    # A genuine silence past the 218m adaptive p98 floor in an active reference
    # hour (2026-12-24 22:30Z -> 2026-12-31 22:35Z) still pages.
    later = datetime(2026, 12, 31, 22, 35, 0, tzinfo=UTC)
    alerts = monitor.client_alerts(client_record, later)
    assert len(alerts) == 1
    assert alerts[0]["kind"] == "acceptance_gap"
    assert alerts[0]["threshold_minutes"] >= 218


@pytest.mark.parametrize(("expected", "gap", "threshold"), [
    (1, 105, None), (2, 105, None), (2, 120, None), (2, 181, 180), (3, 105, 90),
])
def test_sparse_hour_floor_tolerates_quiet_window_but_pages_outage(client_record, expected, gap, threshold):
    # Shape of the 2027-01-01T16:00:22Z client 6 alert: baseline 340, expected 2,
    # gap 105m, with a dense history so the adaptive p98 floor does not help.
    alert_at = datetime(2027, 1, 1, 16, 0, 22, tzinfo=UTC)
    last = alert_at - timedelta(minutes=105)
    now = last + timedelta(minutes=gap)
    reference = now.replace(minute=30, second=0, microsecond=0) - timedelta(days=7)
    timestamps = [reference] * expected + [last - timedelta(days=1)] * (339 - expected) + [last]
    contact = Contact.objects.create(email="sparse@example.invalid")
    template = EmailTemplate.objects.create(client=client_record, key="cli-message", name="CLI", subject="Hi")
    created = TransactionalMessage.objects.bulk_create([
        TransactionalMessage(
            client=client_record, contact=contact, email=contact.email,
            template=template, template_key=template.key, subject="Hi",
        )
        for _ in timestamps
    ])
    for message, ts in zip(created, timestamps, strict=True):
        TransactionalMessage.objects.filter(pk=message.pk).update(created_at=ts)

    alerts = monitor.client_alerts(client_record, now)

    if threshold is None:
        assert alerts == []
    else:
        assert [alert["kind"] for alert in alerts] == ["acceptance_gap"]
        assert alerts[0]["threshold_minutes"] == threshold
        assert alerts[0]["expected_hour_count"] == expected
        assert alerts[0]["baseline_count"] == 340
        assert alerts[0]["gap_minutes"] == gap
