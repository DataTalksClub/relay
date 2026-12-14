"""Alert when a task lane stops draining: oldest runnable READY task too old.

A stopped or starved worker otherwise shows up only as missing opens/bounces
hours later. Checked from the scheduler loop; one alert per queue per hour.
FAILED deferred unsubscribes are reported too: each one is a recipient's
unsubscribe that has not been applied yet.

Stale RUNNING telemetry (same module, log-only): provider/tracking tasks
whose worker died stay RUNNING forever and are invisible to the READY age
check. The probe reports one aggregate line per lane, split into fresh vs
historic, and never alerts outbound, mutates, or replays.
"""

import logging
from datetime import timedelta

from django.conf import settings
from django.db.models import Count, Max, Min, Q
from django.utils import timezone

from mailing.services.transactional_monitor import send_monitor_alert

logger = logging.getLogger(__name__)

ALERT_COOLDOWN = timedelta(hours=1)
CHECK_INTERVAL = timedelta(seconds=60)
DEFERRED_UNSUBSCRIBE_TASK = "mailing.tasks.apply_deferred_unsubscribe"
# Read-only stale-RUNNING telemetry lanes. Campaign batches are owned by
# task_leases.py (which mutates); these lanes get aggregate visibility only:
# never failed, never replayed, never alerted outbound from here.
# process_ses_webhook_batch shares the provider-events lane with
# process_ses_webhook_event, so both SES worker paths are watched.
STALE_RUNNING_TASK_PATHS = (
    "mailing.tasks.process_ses_webhook_event",
    "mailing.tasks.process_ses_webhook_batch",
    "mailing.tasks.process_tracking_event",
)
STALE_RUNNING_QUEUE_BY_TASK = {
    "mailing.tasks.process_ses_webhook_event": "provider-events",
    "mailing.tasks.process_ses_webhook_batch": "provider-events",
    "mailing.tasks.process_tracking_event": "tracking",
}
_last_alert_at = {}
_last_check = None
_last_stale_running_log = None


def _stale_running_thresholds():
    stale_after = max(60, int(getattr(settings, "RELAY_STALE_RUNNING_TASK_SECONDS", 3600)))
    historic_after = max(
        stale_after, int(getattr(settings, "RELAY_STALE_RUNNING_TASK_HISTORIC_SECONDS", 86400))
    )
    return stale_after, historic_after


def stale_running_task_summary(now=None, stale_after_seconds=None, historic_after_seconds=None):
    """Aggregate stale RUNNING tasks per lane; read-only, a single query.

    A task counts as stale when status is RUNNING, its path is a watched
    lane, and it started longer ago than ``stale_after`` (NULL started_at
    rows have no defined age and are skipped). Stale tasks older than
    ``historic_after`` are reported separately as historic so a fresh
    incident is never hidden behind old rows. Historic is counted in the
    same aggregate (conditional Count), so fresh can never go negative
    between two scans.
    Returns one dict per lane that has at least one stale task.
    """
    from django_tasks_db.models import DBTaskResult  # noqa: PLC0415

    now = now or timezone.now()
    if stale_after_seconds is None or historic_after_seconds is None:
        default_stale, default_historic = _stale_running_thresholds()
        stale_after_seconds = default_stale if stale_after_seconds is None else stale_after_seconds
        historic_after_seconds = default_historic if historic_after_seconds is None else historic_after_seconds
    stale_cutoff = now - timedelta(seconds=stale_after_seconds)
    historic_cutoff = now - timedelta(seconds=historic_after_seconds)
    rows = list(
        DBTaskResult.objects.filter(
            status="RUNNING",
            task_path__in=STALE_RUNNING_TASK_PATHS,
            started_at__lt=stale_cutoff,
        )
        .order_by()
        .values("task_path")
        .annotate(
            stale=Count("id"),
            historic=Count("id", filter=Q(started_at__lt=historic_cutoff)),
            oldest=Min("started_at"),
            newest=Max("started_at"),
        )
    )
    summary = []
    for row in sorted(rows, key=lambda r: r["task_path"]):
        summary.append(
            {
                "kind": "stale_running_tasks",
                "task": row["task_path"],
                "queue": STALE_RUNNING_QUEUE_BY_TASK[row["task_path"]],
                "stale": row["stale"],
                "fresh": row["stale"] - row["historic"],
                "historic": row["historic"],
                "oldest_started_at": row["oldest"].isoformat() if row["oldest"] else None,
                "newest_stale_started_at": row["newest"].isoformat() if row["newest"] else None,
            }
        )
    return summary


def check_stale_running_tasks(*, now=None, force=False):
    """Log one aggregate line per stale lane; never alerts, never mutates."""
    now = now or timezone.now()
    cooldown = timedelta(
        seconds=max(60, int(getattr(settings, "RELAY_STALE_RUNNING_TASK_LOG_COOLDOWN_SECONDS", 900)))
    )
    global _last_stale_running_log
    if not force and _last_stale_running_log and now - _last_stale_running_log < cooldown:
        return []
    try:
        summary = stale_running_task_summary(now=now)
    except Exception:  # noqa: BLE001 - telemetry must not stop the scheduler
        logger.error("relay_stale_running_probe_failed", exc_info=True)
        return []
    _last_stale_running_log = now
    for entry in summary:
        logger.warning("relay_stale_running_tasks %s", entry)
    return summary


def queue_age_alerts(now):
    from django_tasks_db.models import DBTaskResult  # noqa: PLC0415

    alerts = []
    for queue_name, max_age_seconds in settings.RELAY_QUEUE_AGE_ALERT_SECONDS.items():
        if max_age_seconds <= 0:
            continue
        stats = (
            DBTaskResult.objects.ready()
            .filter(queue_name=queue_name)
            .aggregate(oldest=Min("enqueued_at"), ready=Count("id"))
        )
        if stats["oldest"] is None:
            continue
        age = (now - stats["oldest"]).total_seconds()
        if age >= max_age_seconds:
            alerts.append(
                {
                    "kind": "queue_age",
                    "queue": queue_name,
                    "oldest_ready_age_seconds": int(age),
                    "ready": stats["ready"],
                    "threshold_seconds": max_age_seconds,
                }
            )
    failed_unsubscribes = DBTaskResult.objects.filter(task_path=DEFERRED_UNSUBSCRIBE_TASK, status="FAILED").count()
    if failed_unsubscribes:
        alerts.append({"kind": "deferred_unsubscribe_failed", "queue": "tracking", "failed": failed_unsubscribes})
    return alerts


def check_queue_age(*, now=None, force=False):
    global _last_check
    now = now or timezone.now()
    if not force and _last_check and now - _last_check < CHECK_INTERVAL:
        return []
    _last_check = now
    sent = []
    try:
        for payload in queue_age_alerts(now):
            key = (payload["kind"], payload["queue"])
            logger.error("relay_queue_alert %s", payload)
            last = _last_alert_at.get(key)
            if last and now - last < ALERT_COOLDOWN:
                continue
            try:
                send_monitor_alert(payload)
            except Exception as exc:  # noqa: BLE001 - monitoring must not stop the scheduler
                logger.error("relay_queue_alert_delivery_failed kind=%s error_type=%s", key, type(exc).__name__)
            else:
                _last_alert_at[key] = now
                sent.append(payload)
    except Exception as exc:  # noqa: BLE001
        logger.error("relay_queue_monitor_failed error_type=%s", type(exc).__name__)
    # Stale-RUNNING telemetry piggybacks on the same scheduler pass and
    # throttle, but it is log-only: it never joins `sent`, never pages, and
    # never touches a task row. Kept separate from check_stale_running_tasks
    # cooldown so a quiet READY lane still surfaces stuck RUNNING lanes.
    try:
        check_stale_running_tasks(now=now, force=force)
    except Exception:  # noqa: BLE001 - telemetry must not stop the scheduler
        logger.error("relay_stale_running_probe_failed", exc_info=True)
    return sent
