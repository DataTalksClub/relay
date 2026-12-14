"""Isolated tests for stale RUNNING telemetry in queue_monitor.py.

Read-only contract: the probe aggregates and logs, never sends outbound
alerts, never mutates a task row, never replays. Covers the 18:33 UTC
incident shape (14 provider-events + 4 tracking RUNNING tasks from Nov 9-16)
mixed with healthy tasks that must not be flagged.
"""

import time
from datetime import timedelta
from unittest import mock

import pytest
from django.test import override_settings
from django.utils import timezone
from django_tasks_db.models import DBTaskResult

from mailing.services import queue_monitor
from mailing.services.queue_monitor import (
    check_queue_age,
    check_stale_running_tasks,
    stale_running_task_summary,
)

pytestmark = pytest.mark.django_db

PROVIDER_TASK = "mailing.tasks.process_ses_webhook_event"
PROVIDER_BATCH_TASK = "mailing.tasks.process_ses_webhook_batch"
TRACKING_TASK = "mailing.tasks.process_tracking_event"
PROVIDER_QUEUE = "provider-events"
TRACKING_QUEUE = "tracking"


@pytest.fixture(autouse=True)
def reset_probe_state():
    queue_monitor._last_stale_running_log = None
    queue_monitor._last_check = None
    queue_monitor._last_alert_at.clear()
    yield
    queue_monitor._last_stale_running_log = None
    queue_monitor._last_check = None
    queue_monitor._last_alert_at.clear()


def _running(task_path, queue_name, started_at, status="RUNNING"):
    return DBTaskResult.objects.create(
        task_path=task_path,
        queue_name=queue_name,
        backend_name="default",
        status=status,
        args_kwargs={"args": [{}], "kwargs": {}},
        run_after=timezone.now(),
        started_at=started_at,
        exception_class_path="",
        traceback="",
    )


def _november_rows(now):
    """Recreate the 18:33 UTC incident: 14 provider + 4 tracking, Nov 9-16."""
    base = now - timedelta(days=35)  # Nov 9 relative to mid-December
    for i in range(14):
        _running(PROVIDER_TASK, PROVIDER_QUEUE, base + timedelta(days=i % 8, hours=i))
    for i in range(4):
        _running(TRACKING_TASK, TRACKING_QUEUE, base + timedelta(days=i + 2, hours=i))


def test_detects_all_18_stale_fixtures():
    now = timezone.now()
    _november_rows(now)

    summary = stale_running_task_summary(now=now)
    by_task = {entry["task"]: entry for entry in summary}

    assert by_task[PROVIDER_TASK]["stale"] == 14
    assert by_task[TRACKING_TASK]["stale"] == 4
    assert by_task[PROVIDER_TASK]["queue"] == PROVIDER_QUEUE
    assert by_task[TRACKING_TASK]["queue"] == TRACKING_QUEUE
    # All November rows predate the 24h historic cut: fresh lanes stay empty.
    assert by_task[PROVIDER_TASK]["historic"] == 14
    assert by_task[PROVIDER_TASK]["fresh"] == 0
    assert by_task[TRACKING_TASK]["historic"] == 4
    assert by_task[TRACKING_TASK]["fresh"] == 0
    assert sum(e["stale"] for e in summary) == 18


def test_healthy_tasks_not_flagged():
    now = timezone.now()
    # Actively running: started 5 minutes ago, well under the 1h stale bar.
    _running(PROVIDER_TASK, PROVIDER_QUEUE, now - timedelta(minutes=5))
    _running(TRACKING_TASK, TRACKING_QUEUE, now - timedelta(minutes=5))
    # Old but not RUNNING.
    _running(PROVIDER_TASK, PROVIDER_QUEUE, now - timedelta(days=30), status="READY")
    _running(TRACKING_TASK, TRACKING_QUEUE, now - timedelta(days=30), status="SUCCEEDED")
    # RUNNING and old, but owned by the campaign-batch lane (task_leases.py).
    _running(
        "mailing.tasks.send_campaign_email_batch", "campaign", now - timedelta(days=30),
    )
    # RUNNING in a watched lane but never started: age undefined, skipped.
    _running(PROVIDER_TASK, PROVIDER_QUEUE, None)

    assert stale_running_task_summary(now=now) == []


def test_old_and_active_tasks_mixed():
    now = timezone.now()
    _running(PROVIDER_TASK, PROVIDER_QUEUE, now - timedelta(days=30))  # historic
    _running(PROVIDER_TASK, PROVIDER_QUEUE, now - timedelta(hours=2))  # fresh stale
    _running(PROVIDER_TASK, PROVIDER_QUEUE, now - timedelta(minutes=5))  # healthy
    _running(TRACKING_TASK, TRACKING_QUEUE, now - timedelta(hours=3))  # fresh stale

    by_task = {e["task"]: e for e in stale_running_task_summary(now=now)}
    assert by_task[PROVIDER_TASK]["stale"] == 2
    assert by_task[PROVIDER_TASK]["historic"] == 1
    assert by_task[PROVIDER_TASK]["fresh"] == 1
    assert by_task[TRACKING_TASK]["stale"] == 1
    assert by_task[TRACKING_TASK]["historic"] == 0
    assert by_task[TRACKING_TASK]["fresh"] == 1


def test_batch_ses_task_shares_provider_lane():
    """The bulk SES worker path is watched under the same provider lane."""
    now = timezone.now()
    for i in range(3):
        _running(PROVIDER_BATCH_TASK, PROVIDER_QUEUE, now - timedelta(days=30, hours=i))

    by_task = {e["task"]: e for e in stale_running_task_summary(now=now)}
    assert by_task[PROVIDER_BATCH_TASK]["stale"] == 3
    assert by_task[PROVIDER_BATCH_TASK]["queue"] == PROVIDER_QUEUE
    assert by_task[PROVIDER_BATCH_TASK]["historic"] == 3


def test_probe_never_mutates_or_alerts():
    now = timezone.now()
    _november_rows(now)
    before = sorted(DBTaskResult.objects.values_list("id", "status", "started_at"))

    with mock.patch.object(queue_monitor, "send_monitor_alert") as send:
        summary = check_stale_running_tasks(now=now, force=True)
        # The scheduler path piggybacks the probe: still no outbound alert,
        # and the stale probe never joins the returned alert payloads.
        sent = check_queue_age(now=now, force=True)

    assert sum(e["stale"] for e in summary) == 18
    assert all(e["kind"] == "stale_running_tasks" for e in summary)
    assert all(payload["kind"] != "stale_running_tasks" for payload in sent)
    for call in send.call_args_list:
        assert call.args[0]["kind"] != "stale_running_tasks"
    after = sorted(DBTaskResult.objects.values_list("id", "status", "started_at"))
    assert after == before  # no status flips, no deletions, no replays


def test_summary_is_a_single_query(django_assert_num_queries):
    now = timezone.now()
    _november_rows(now)
    with django_assert_num_queries(1):
        summary = stale_running_task_summary(now=now)
    assert sum(e["stale"] for e in summary) == 18


def test_probe_frequency_is_bounded():
    now = timezone.now()
    _november_rows(now)

    first = check_stale_running_tasks(now=now, force=True)
    assert sum(e["stale"] for e in first) == 18
    # Within the 15-minute log cooldown the probe stays silent and query-free.
    with mock.patch.object(
        queue_monitor, "stale_running_task_summary", side_effect=AssertionError("must not query")
    ):
        assert check_stale_running_tasks(now=now + timedelta(minutes=5)) == []
    # force=True bypasses the cooldown for on-demand diagnostics.
    assert sum(e["stale"] for e in check_stale_running_tasks(now=now, force=True)) == 18


def test_probe_p95_is_measured_and_bounded():
    # Representative task-result table: the 18 stale rows plus a few
    # thousand healthy rows (recent runs, ready backlog, finished rows).
    now = timezone.now()
    _november_rows(now)
    for i in range(1000):  # healthy noise
        _running(PROVIDER_TASK, PROVIDER_QUEUE, now - timedelta(minutes=i % 30))
        _running(TRACKING_TASK, TRACKING_QUEUE, now - timedelta(minutes=i % 30), status="READY")

    durations = []
    for _ in range(50):
        start = time.perf_counter()
        summary = stale_running_task_summary(now=now)
        durations.append(time.perf_counter() - start)
    assert sum(e["stale"] for e in summary) == 18

    durations.sort()
    p50 = durations[len(durations) // 2]
    p95 = durations[int(len(durations) * 0.95) - 1]
    print(f"\nstale_running probe over {DBTaskResult.objects.count()} rows: p50={p50*1000:.2f}ms p95={p95*1000:.2f}ms")
    # One aggregate over eligible tasks. The SQLite
    # budget is generous; production Postgres carries the same shape.
    assert p95 < 1.0


@override_settings(RELAY_STALE_RUNNING_TASK_SECONDS=600, RELAY_STALE_RUNNING_TASK_HISTORIC_SECONDS=3600)
def test_thresholds_follow_settings():
    now = timezone.now()
    _running(PROVIDER_TASK, PROVIDER_QUEUE, now - timedelta(minutes=30))  # stale under 10m bar
    _running(TRACKING_TASK, TRACKING_QUEUE, now - timedelta(minutes=30))

    by_task = {e["task"]: e for e in stale_running_task_summary(now=now)}
    assert by_task[PROVIDER_TASK]["stale"] == 1
    assert by_task[PROVIDER_TASK]["historic"] == 0  # 30m < 1h historic cut
    assert by_task[PROVIDER_TASK]["fresh"] == 1
