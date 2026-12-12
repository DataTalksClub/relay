"""Ownership of the engagement rollup and event archive sweeps.

The scheduler loop is the single owner of both: the daily engagement rollup
folds complete event days into the Postgres summaries, and the daily archive
moves eligible raw events (older than RELAY_EVENT_ARCHIVE_MAX_AGE_DAYS, on a
rolled-up day) to verified S3 Parquet before deleting them. No Coolify
scheduled task and no AWS rule may run either sweep. These tests pin the day
gates, the never-raise contract, the archive enable flag, and the wiring
from ``run_relay_scheduler``.
"""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.utils import timezone

import jobs.services as services
from jobs.services import archive_old_email_events, rollup_engagement_summaries

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def reset_archive_gates():
    """Module-level day gates must not leak between tests in one process."""
    services._ROLLUP_LAST_RUN_DATE = None
    services._ARCHIVE_LAST_RUN_DATE = None
    yield
    services._ROLLUP_LAST_RUN_DATE = None
    services._ARCHIVE_LAST_RUN_DATE = None


@pytest.fixture
def archive_enabled(settings):
    settings.RELAY_EVENT_ARCHIVE_ENABLED = True


def test_rollup_runs_once_per_utc_day():
    with patch("jobs.services.rollup_finished_engagement_days", return_value=(2, 10)) as run:
        assert rollup_engagement_summaries() == (2, 10)
        assert rollup_engagement_summaries() == (0, 0)
    assert run.call_count == 1


def test_rollup_runs_again_on_the_next_utc_day():
    today = timezone.now().date()
    with patch("jobs.services.rollup_finished_engagement_days", return_value=(1, 5)) as run:
        assert rollup_engagement_summaries(today=today) == (1, 5)
        assert rollup_engagement_summaries(today=today) == (0, 0)
        assert rollup_engagement_summaries(today=today + timedelta(days=1)) == (1, 5)
    assert run.call_count == 2


def test_rollup_failure_never_raises_and_stays_gated_that_day():
    with patch("jobs.services.rollup_finished_engagement_days",
               side_effect=RuntimeError("db down")) as run:
        assert rollup_engagement_summaries() == (0, 0)
        assert rollup_engagement_summaries() == (0, 0)
    assert run.call_count == 1


def test_archive_runs_once_per_utc_day(archive_enabled):
    with patch("jobs.services.run_event_archive", return_value={"deleted_rows": 3}) as run:
        assert archive_old_email_events() == {"deleted_rows": 3}
        assert archive_old_email_events() == {"deleted_rows": 0, "skipped": True}
    assert run.call_count == 1


def test_archive_failure_never_raises_and_stays_gated_that_day(archive_enabled):
    with patch("jobs.services.run_event_archive", side_effect=RuntimeError("s3 down")) as run:
        assert archive_old_email_events() == {"deleted_rows": 0, "failed": True}
        assert archive_old_email_events() == {"deleted_rows": 0, "skipped": True}
    assert run.call_count == 1


def test_archive_respects_the_enable_flag(settings):
    settings.RELAY_EVENT_ARCHIVE_ENABLED = False
    with patch("jobs.services.run_event_archive") as run:
        assert archive_old_email_events() == {"deleted_rows": 0, "disabled": True}
    assert run.call_count == 0


def test_scheduler_pass_invokes_rollup_and_archive():
    with patch(
        "jobs.management.commands.run_relay_scheduler.dispatch_due_campaigns", return_value=[]
    ), patch(
        "jobs.management.commands.run_relay_scheduler.run_due_schedules", return_value=[]
    ), patch(
        "jobs.management.commands.run_relay_scheduler.fail_expired_leases", return_value=0
    ), patch(
        "jobs.management.commands.run_relay_scheduler.recover_unenqueued_jobs", return_value=0
    ), patch(
        "jobs.management.commands.run_relay_scheduler.prune_finished_task_results", return_value=1
    ), patch(
        "jobs.management.commands.run_relay_scheduler.rollup_engagement_summaries",
        return_value=(0, 0),
    ) as rolled, patch(
        "jobs.management.commands.run_relay_scheduler.archive_old_email_events",
        return_value={"deleted_rows": 0},
    ) as archived:
        call_command("run_relay_scheduler", once=True, verbosity=0)
    assert rolled.call_count == 1
    assert archived.call_count == 1
