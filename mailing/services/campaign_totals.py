"""Bounded per-campaign totals refresh, shared by the tracking and SES paths.

Problem (intake 849bbbea): ``tracking.refresh_campaign_engagement_counts_if_due``
and ``ses_webhooks.refresh_campaign_provider_counts_if_due`` each scanned every
recipient of a campaign whenever no READY task existed on their queue -- even
for a single sparse event on a 167k-recipient campaign -- while a READY backlog
for a *different* campaign suppressed the last refresh of *this* campaign, so
totals could go stale with no wakeup left. Both writers also overwrote the
shared open/click/unique columns from independently timed snapshots.

Design (cross-process safe, no shared cache):
- Cooldown is a best-effort per-process cache key: at most one immediate scan
  per dirty campaign per interval per worker. Workers share nothing but the
  DB, so the cooldown may let two workers scan once each -- extra scans only,
  never stale totals.
- Convergence never depends on the cache. A coalesced event ensures a durable
  trailing refresh task, delayed past the cooldown and deduplicated by
  querying pending READY rows in the DB (same queue, same task, same
  campaign -- a shape that hits the queue-first partial READY index instead
  of scanning the task backlog). A RUNNING task already took its snapshot and
  cannot cover a later event, so only READY suppresses a new schedule. A
  trailing task consumed by another worker cannot suppress a later event: the
  next coalesced event finds no READY row and schedules a fresh one, and an
  event past the cooldown refreshes immediately.
- The check-and-enqueue runs inside one transaction under a per-campaign
  trailing advisory lock (Postgres), so two workers racing on the same
  coalesced event still schedule only one trailing task. If the enqueue
  fails, the fallback refreshes synchronously (best effort) so totals still
  converge; if that fails too, the next coalesced event retries.
- The unified scan (one aggregate + one UPDATE for every recipient-derived
  counter) runs under a per-campaign Postgres advisory transaction lock, so
  overlapping writers serialize: a newer snapshot can no longer be
  overwritten by an older one. The UPDATE holds only the brief row lock of
  the statement itself (compatible with the FOR SHARE locks senders hold),
  never SELECT FOR UPDATE, so the send path is never blocked. Non-Postgres
  backends (sqlite in tests) skip the advisory locks; the single UPDATE stays
  atomic.
- Trailing task bodies refresh unconditionally: they carry no cache state, so
  any worker in any process can consume them.

Public surface used by the two refresh call sites:
``request_totals_refresh(campaign_id, kind)`` (True when it refreshed
synchronously, False when coalesced with a trailing task ensured),
``refresh_campaign_totals(campaign_id)`` (unconditional serialized scan,
returns the full counts dict), ``ensure_trailing_refresh`` (never raises).
Kinds: ``ENGAGEMENT_KIND`` (trailing on the ``tracking`` queue) and
``PROVIDER_KIND`` (trailing on the ``provider-events`` queue, via
``mailing.tasks.refresh_campaign_provider``).
"""

import hashlib
import logging
from datetime import timedelta

from django.core.cache import cache
from django.db import DatabaseError, connection, transaction
from django.db.models import Count, Q, Sum
from django.utils import timezone
from django_tasks_db.models import DBTaskResult

from mailing.models import Campaign, CampaignRecipient, CampaignRecipientStatus

logger = logging.getLogger(__name__)

# One immediate scan per dirty campaign per interval per worker, shared by both
# writers so a mixed tracking + SES burst still costs a single scan per
# interval per worker.
TOTALS_REFRESH_COOLDOWN_SECONDS = 5

ENGAGEMENT_KIND = "engagement"
PROVIDER_KIND = "provider"

# kind -> (mailing.tasks attribute, queue name). The trailing tasks live in
# mailing.tasks next to the existing refresh task; they call back into the
# unconditional serialized refresh below.
_TRAILING_TASK_BY_KIND = {
    ENGAGEMENT_KIND: ("refresh_campaign_engagement", "tracking"),
    PROVIDER_KIND: ("refresh_campaign_provider", "provider-events"),
}


def _campaign_pk(campaign):
    return getattr(campaign, "pk", campaign)


def _cooldown_key(campaign_id):
    return f"campaign-totals-cooldown:{campaign_id}"


def cooldown_key_for_tests(campaign_id):
    """Cache key holding the per-process scan cooldown. Test hook only."""
    return _cooldown_key(_campaign_pk(campaign_id))


def _advisory_lock_id(campaign_id):
    # Signed 64-bit, matching the ses-unsupported-event pattern: transaction
    # scope releases it on commit/rollback with no extra bookkeeping.
    return int.from_bytes(hashlib.sha256(f"campaign-totals:{campaign_id}".encode()).digest()[:8], signed=True)


def refresh_campaign_totals(campaign_id):
    """Serialized single scan + single UPDATE for every recipient-derived counter.

    Idempotent: counters are a pure function of recipient rows, and the
    per-campaign advisory lock (Postgres) serializes overlapping refreshers so
    a stale snapshot cannot overwrite a newer one. The UPDATE holds only the
    brief row lock of the statement itself (compatible with the FOR SHARE
    locks senders hold), never SELECT FOR UPDATE, so the send path is never
    blocked.
    """
    campaign_id = _campaign_pk(campaign_id)
    with transaction.atomic():
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_xact_lock(%s)", [_advisory_lock_id(campaign_id)])
        totals = CampaignRecipient.objects.filter(campaign_id=campaign_id).aggregate(
            delivered=Count("pk", filter=Q(delivered_at__isnull=False)),
            bounced=Count("pk", filter=Q(status=CampaignRecipientStatus.BOUNCED)),
            complained=Count("pk", filter=Q(status=CampaignRecipientStatus.COMPLAINED)),
            unique_open_count=Count("pk", filter=Q(first_opened_at__isnull=False)),
            open_count=Sum("open_count"),
            unique_click_count=Count("pk", filter=Q(first_clicked_at__isnull=False)),
            click_count=Sum("click_count"),
            unsubscribe_count=Count("pk", filter=Q(status=CampaignRecipientStatus.UNSUBSCRIBED)),
        )
        counts = {
            "delivered_count": totals["delivered"],
            "bounce_count": totals["bounced"],
            "complaint_count": totals["complained"],
            "unique_open_count": totals["unique_open_count"],
            "open_count": totals["open_count"] or 0,
            "unique_click_count": totals["unique_click_count"],
            "click_count": totals["click_count"] or 0,
            "unsubscribe_count": totals["unsubscribe_count"],
        }
        Campaign.objects.filter(pk=campaign_id).update(**counts, updated_at=timezone.now())
    return counts


def _trailing_lock_id(kind, campaign_id):
    # Signed 64-bit, matching the ses-unsupported-event pattern: transaction
    # scope releases it on commit/rollback with no extra bookkeeping. Separate
    # from the scan lock: this serializes schedule decisions, that one
    # serializes the aggregate+update itself.
    return int.from_bytes(
        hashlib.sha256(f"campaign-totals-trailing:{kind}:{campaign_id}".encode()).digest()[:8], signed=True
    )


def _trailing_task_ready(campaign_id, kind):
    """True when a trailing refresh for this campaign is already READY.

    A RUNNING task already took its snapshot and cannot cover a later event,
    so only READY suppresses a new schedule. DB-backed (queue + backend +
    task + args, matching the queue-first partial READY index), so workers
    sharing nothing but the database still usually schedule just one trailing
    task per campaign per kind.
    """
    task_attr, queue_name = _TRAILING_TASK_BY_KIND[kind]
    return (
        DBTaskResult.objects.filter(
            status="READY",
            queue_name=queue_name,
            backend_name="default",
            task_path=f"mailing.tasks.{task_attr}",
            args_kwargs__args__0=campaign_id,
        )
        .order_by()
        .exists()
    )


def request_totals_refresh(campaign_id, kind):
    """Refresh now if the per-process cooldown expired, else coalesce durably.

    Returns True when it scanned synchronously. Returns False when the event
    was coalesced: a durable trailing refresh task is ensured (deduplicated in
    the DB), which converges the totals once the queue drains -- including the
    last event of a burst, which the old global-READY check could drop when an
    unrelated campaign kept the queue non-empty.
    """
    if kind not in _TRAILING_TASK_BY_KIND:
        raise ValueError(f"unknown totals refresh kind {kind!r}")
    campaign_id = _campaign_pk(campaign_id)
    due = cache.add(_cooldown_key(campaign_id), 1, timeout=TOTALS_REFRESH_COOLDOWN_SECONDS)
    if due:
        refresh_campaign_totals(campaign_id)
        return True
    ensure_trailing_refresh(campaign_id, kind)
    return False


def ensure_trailing_refresh(campaign_id, kind):
    """Ensure one pending trailing refresh per campaign per kind. Never raises.

    The check-and-enqueue runs in one transaction under a per-campaign
    trailing advisory lock (Postgres), so two workers racing on the same
    coalesced event still schedule a single task. The task is delayed past
    the cooldown, so it lands after the burst it converges. If the enqueue
    fails, the fallback refreshes synchronously (best effort); if that fails
    too, the next coalesced event retries. The triggering event is already
    committed either way -- it is never failed for a refresh problem.
    Returns True when this call scheduled the task or fell back to a sync
    refresh.
    """
    if kind not in _TRAILING_TASK_BY_KIND:
        raise ValueError(f"unknown totals refresh kind {kind!r}")
    campaign_id = _campaign_pk(campaign_id)
    task_attr, queue_name = _TRAILING_TASK_BY_KIND[kind]
    try:
        with transaction.atomic():
            if connection.vendor == "postgresql":
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_advisory_xact_lock(%s)", [_trailing_lock_id(kind, campaign_id)])
            if _trailing_task_ready(campaign_id, kind):
                return False
            from mailing import tasks  # noqa: PLC0415 - services import tasks lazily to avoid the cycle

            run_after = timezone.now() + timedelta(seconds=TOTALS_REFRESH_COOLDOWN_SECONDS)
            getattr(tasks, task_attr).using(run_after=run_after).enqueue(campaign_id)
    except DatabaseError:
        logger.exception(
            "totals_trailing_enqueue_failed kind=%s campaign_id=%s queue=%s", kind, campaign_id, queue_name
        )
        try:
            refresh_campaign_totals(campaign_id)
        except DatabaseError:
            logger.exception(
                "totals_trailing_fallback_failed kind=%s campaign_id=%s", kind, campaign_id
            )
            return False
        return True
    return True
