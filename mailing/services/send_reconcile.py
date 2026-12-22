"""Outcomes the sender could not record: lease expiry, SES-event reconciliation, operator resend.

A recipient is ``SENDING`` while a sender owns it. If the sender never records the SES
result (crash, SIGKILL, deploy), the claim goes stale and the periodic ``expire_stale_claims``
turns it ``UNKNOWN``. ``UNKNOWN`` is never auto-resent: the message may well be delivered.
It leaves that state only by (a) a matching SES event, which finalizes it as SENT, or
(b) an operator explicitly confirming a resend.
"""

import hashlib
import logging
import uuid
from datetime import datetime, timedelta
from time import monotonic, time

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.db.models import Count
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from mailing.models import (
    CampaignRecipient,
    CampaignRecipientStatus,
    EmailEvent,
    EmailEventType,
    TransactionalMessage,
)
from mailing.services.api_errors import ApiValidationError

logger = logging.getLogger(__name__)

# An SES event's mail timestamp is the send time: after the claim, within the lease plus slack.
EVENT_BEFORE_CLAIM_SLACK = timedelta(seconds=120)
EVENT_AFTER_CLAIM_SLACK = timedelta(minutes=5)
MATCHABLE_EVENT_TYPES = ("send", "delivery", "delivery_delay", "bounce", "complaint", "open", "click")
UNKNOWN_LIST_LIMIT = 500
# email_events has no index on metadata->mail_destination_hash, so the periodic
# UNKNOWN match is a time-range scan. Weekly #308 (2026-12-21): 48 UNKNOWN rows
# from 2026-12-01 widened the lookback to 20 days (~4M rows); the scheduler ran
# that seq scan every 15s, saturated Postgres IO/WAL, starved gunicorn threads
# and took relay.datatalks.club/health/ down. SES delivers events within
# minutes, so older UNKNOWN rows are left for the operator resend flow.
UNKNOWN_RECONCILE_MAX_LOOKBACK = timedelta(days=3)

# Independent early-SES sweep: bounded passes outside sender transactions.
# The scheduler runs this every pass regardless of UNKNOWN rows (normal sends
# can strand early SES events with no UNKNOWN and no finalization). Budget
# keeps a 15s scheduler pass safe; the cursor rotates across passes so old
# misses never starve later candidates. When a full cycle finds nothing new
# to reconcile, further passes cool down instead of re-scanning permanent
# misses every 15s (new arrivals grow the backlog and re-arm the sweep).
EARLY_SWEEP_DEFAULT_LIMIT = 500
EARLY_SWEEP_DEFAULT_TIME_BUDGET_SECONDS = 10.0
EARLY_SWEEP_CURSOR_CACHE_KEY = "ses-early-reconcile-cursor"
EARLY_SWEEP_IDLE_CACHE_KEY = "ses-early-reconcile-idle"
EARLY_SWEEP_IDLE_COOLDOWN_SECONDS = 300.0
EARLY_SWEEP_MAX_CYCLES_PER_PASS = 8
# Repairs that missed their refresh (timeout or error) are retried boundedly
# and carried to the next pass; capped so the tail cannot grow the pass.
EARLY_SWEEP_PENDING_CACHE_KEY = "ses-early-reconcile-pending"
EARLY_SWEEP_PENDING_MAX_IDS = 200


class ResendNotConfirmed(ApiValidationError):
    def __init__(self):
        super().__init__({"confirm": "resend of UNKNOWN recipients requires explicit confirmation (confirm=true)"})

    def __str__(self):
        return "resend requires explicit confirm=true"


def recipient_hash(email):
    """What the SES webhook stores instead of the destination address."""
    return hashlib.sha256((email or "").strip().lower().encode("utf-8")).hexdigest()


def expire_stale_claims(*, now=None, lease_seconds=None):
    """SENDING past its lease -> UNKNOWN (loudly). Returns the number of rows moved."""
    from mailing.services.campaign_sender import refresh_campaign_send_counts  # noqa: PLC0415 - import cycle

    now = now or timezone.now()
    lease = int(lease_seconds if lease_seconds is not None else settings.CAMPAIGN_SEND_LEASE_SECONDS)
    stale = CampaignRecipient.objects.filter(
        status=CampaignRecipientStatus.SENDING, claimed_at__lt=now - timedelta(seconds=lease)
    )
    per_campaign = dict(stale.values_list("campaign_id").annotate(n=Count("id")))
    if not per_campaign:
        return 0
    moved = stale.update(
        status=CampaignRecipientStatus.UNKNOWN, last_error="send_outcome_unknown:lease_expired", updated_at=now
    )
    for campaign_id, count in per_campaign.items():
        logger.error(
            "campaign_claims_expired campaign_id=%s rows=%d lease_s=%d: send outcome unknown, "
            "NOT resending; reconcile from SES events or resend from the operator list",
            campaign_id, count, lease,
        )
        refresh_campaign_send_counts(campaign_id)
    return moved


def _event_time(value):
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        return parse_datetime(value)
    return None


def reconcile_unknown_from_event(event):
    """Finalize one UNKNOWN recipient as SENT from an SES event; True exactly once.

    ``event``: ``ses_message_id`` and ``recipient`` (address) are required; ``campaign_id``
    and ``mail_timestamp`` narrow the match. Anything ambiguous (several UNKNOWN rows for
    that address, a message id that already belongs to another message) is left alone for
    the operator.
    """
    message_id = event.get("ses_message_id") or ""
    email = (event.get("recipient") or "").strip()
    if not message_id or not email:
        return False
    occurred_at = _event_time(event.get("mail_timestamp"))
    with transaction.atomic():
        candidates = CampaignRecipient.objects.select_for_update(of=("self",)).filter(
            status=CampaignRecipientStatus.UNKNOWN, email__iexact=email
        )
        if event.get("campaign_id"):
            candidates = candidates.filter(campaign_id=event["campaign_id"])
        rows = list(candidates[:3])
        if occurred_at is not None:
            lease = timedelta(seconds=int(settings.CAMPAIGN_SEND_LEASE_SECONDS))
            rows = [
                row for row in rows
                if row.claimed_at is None
                or row.claimed_at - EVENT_BEFORE_CLAIM_SLACK <= occurred_at <= row.claimed_at + lease + EVENT_AFTER_CLAIM_SLACK
            ]
        if len(rows) > 1:
            logger.warning(
                "send_reconcile_ambiguous ses_message_id=%s candidates=%d: left for the operator",
                message_id, len(rows),
            )
            return False
        if not rows:
            return False
        if (CampaignRecipient.objects.filter(ses_message_id=message_id).exists()
                or TransactionalMessage.objects.filter(ses_message_id=message_id).exists()):
            return False
        row = rows[0]
        now = timezone.now()
        updated = CampaignRecipient.objects.filter(pk=row.pk, status=CampaignRecipientStatus.UNKNOWN).update(
            status=CampaignRecipientStatus.SENT, ses_message_id=message_id,
            sent_at=occurred_at or row.claimed_at or now, last_error="", updated_at=now,
        )
        if not updated:
            return False
        EmailEvent.objects.create(
            campaign_id=row.campaign_id, campaign_recipient=row, contact_id=row.contact_id,
            client_id=row.campaign.client_id, audience_id=row.campaign.audience_id,
            event_type=EmailEventType.SENT, metadata={"ses_message_id": message_id, "reconciled_from_unknown": True},
        )
    logger.warning(
        "send_reconciled_unknown campaign_id=%s recipient_id=%s ses_message_id=%s", row.campaign_id, row.pk, message_id,
    )
    return True


def reconcile_unknown_recipients(*, limit=200):
    """Match stored, uncorrelated SES events to UNKNOWN rows (periodic). Returns rows finalized."""
    from mailing.services.campaign_sender import refresh_campaign_send_counts  # noqa: PLC0415 - import cycle
    from mailing.services.ses_webhooks import reconcile_uncorrelated_ses_events  # noqa: PLC0415 - import cycle

    unknown = list(
        CampaignRecipient.objects.filter(
            status=CampaignRecipientStatus.UNKNOWN,
            claimed_at__gte=timezone.now() - UNKNOWN_RECONCILE_MAX_LOOKBACK,
        )
        .order_by("claimed_at").values_list("email", "claimed_at")[:UNKNOWN_LIST_LIMIT]
    )
    if not unknown:
        return 0
    by_hash = {recipient_hash(email): email for email, _ in unknown}
    oldest = min((claimed for _, claimed in unknown if claimed), default=timezone.now())
    events = (
        EmailEvent.objects.filter(
            campaign_recipient__isnull=True, transactional_message__isnull=True,
            created_at__gte=oldest - timedelta(hours=1),
            metadata__mail_destination_hash__in=list(by_hash),
            metadata__notification_type__in=MATCHABLE_EVENT_TYPES,
        ).exclude(provider_event_id="").order_by("id")[:limit]
    )
    finalized = 0
    for event in events:
        meta = event.metadata
        matched = reconcile_unknown_from_event({
            "ses_message_id": meta.get("ses_message_id", ""),
            "recipient": by_hash.get(meta.get("mail_destination_hash", ""), ""),
            "mail_timestamp": meta.get("mail_timestamp"),
        })
        finalized += bool(matched)
    if finalized:
        reconcile_uncorrelated_ses_events()
        for campaign_id in set(
            CampaignRecipient.objects.filter(
                status=CampaignRecipientStatus.SENT, last_error="", updated_at__gte=timezone.now() - timedelta(minutes=5)
            ).values_list("campaign_id", flat=True)
        ):
            refresh_campaign_send_counts(campaign_id)
    return finalized


def reconcile_early_ses_events(*, limit=EARLY_SWEEP_DEFAULT_LIMIT,
                                time_budget_seconds=EARLY_SWEEP_DEFAULT_TIME_BUDGET_SECONDS,
                                after_id=None, max_cycles=EARLY_SWEEP_MAX_CYCLES_PER_PASS):
    """Independent, fair, bounded early-SES recovery pass (scheduler, never the sender).

    Recovers SES events that arrived before the sender committed
    ``ses_message_id`` — including normal SENT sends with no UNKNOWN row and
    no successful finalization. Runs outside sender transactions: each event
    is correlated under its own row lock, ambiguous ids are skipped, and
    concurrent retries are harmless (second claimer sees the row already
    correlated and does nothing).

    Fairness: ``after_id`` cursor pagination rotates across passes so 5,000
    old unmatchable misses can never starve later candidates; a full cycle
    ends with ``has_more=False`` and zero eligible stranded events.
    Suppression (hard-bounce/complaint marks) and client/CMP callbacks keep
    the webhook path semantics via ``apply_correlated_updates``.

    Every DB wait is bounded on PostgreSQL (transaction-local lock and
    statement timeouts): candidate scan, backlog count, each per-event
    transaction, and each provider-count refresh — the refresh tail also
    stops starting new refreshes once the time budget is depleted.
    A refresh that is skipped or fails is retried within the remaining
    budget and otherwise carried to the next pass via the pending cache.
    That carry-over is best-effort (a cache reset drops it, which only
    defers the repair — counts are a pure function of recipient rows and
    are recomputed by the next refresh).

    Returns a metrics dict: reconciled, candidates, still_uncorrelated,
    errors, passes, sweep_ms, oldest_age_seconds, p95_event_ms, backlog,
    pending_refresh.
    """
    from mailing.services.ses_webhooks import reconcile_uncorrelated_ses_events  # noqa: PLC0415 - import cycle

    def _refresh_bounded(campaign_id):
        """One bounded provider-count refresh; True on success, False retained."""
        from mailing.services.ses_webhooks import (  # noqa: PLC0415 - import cycle
            _apply_reconcile_timeouts,
            refresh_campaign_provider_counts,
        )

        try:
            with transaction.atomic():
                _apply_reconcile_timeouts()
                refresh_campaign_provider_counts(campaign_id)
        except Exception:  # noqa: BLE001 - caller keeps the id in pending
            logger.exception("ses_early_sweep_refresh_failed campaign_id=%s", campaign_id)
            return False
        return True

    def _remaining_budget():
        if time_budget_seconds is None:
            return None
        return time_budget_seconds - (monotonic() - started)

    def _uncorrelated_backlog():
        from mailing.services.ses_webhooks import (  # noqa: PLC0415 - import cycle
            RECONCILE_LOOKBACK_DAYS,
            _apply_reconcile_timeouts,
        )

        try:
            with transaction.atomic():
                _apply_reconcile_timeouts()
                return EmailEvent.objects.filter(
                    campaign_recipient__isnull=True, transactional_message__isnull=True,
                    created_at__gte=timezone.now() - timedelta(days=RECONCILE_LOOKBACK_DAYS),
                ).exclude(provider_event_id="").exclude(metadata__ses_message_id__isnull=True).exclude(
                    metadata__ses_message_id="").count()
        except Exception:  # noqa: BLE001 - metrics only
            return -1

    started = monotonic()
    total = {"reconciled": 0, "candidates": 0, "still_uncorrelated": 0, "errors": 0,
             "skipped_ambiguous": 0, "passes": 0, "oldest_age_seconds": 0.0, "p95_event_ms": 0.0,
             "skipped_idle": False, "pending_refresh": 0}
    pending_ids: set[int] = set()
    # Fresh scheduler cycle only: if the last full cycle reconciled nothing
    # and the backlog has not grown since, cool down instead of re-scanning
    # permanent misses every pass. New arrivals grow the backlog and re-arm.
    if after_id is None:
        backlog_now = _uncorrelated_backlog()
        total["backlog"] = backlog_now
        try:
            idle = cache.get(EARLY_SWEEP_IDLE_CACHE_KEY)
        except Exception:  # noqa: BLE001 - cache loss just runs the sweep
            idle = None
        if (isinstance(idle, dict) and backlog_now >= 0
                and backlog_now <= idle.get("backlog", -1)
                and time() - idle.get("at", 0) < EARLY_SWEEP_IDLE_COOLDOWN_SECONDS):
            total["has_more"] = False
            total["sweep_ms"] = round((monotonic() - started) * 1000.0, 1)
            logger.debug("ses_early_sweep skipped_idle backlog=%s", backlog_now)
            return total
    cursor = after_id
    cursor_created_at = None
    if cursor is None:
        try:
            cached = cache.get(EARLY_SWEEP_CURSOR_CACHE_KEY)
            if isinstance(cached, dict):
                raw_id = cached.get("id")
                cursor = int(raw_id) if raw_id is not None else None
                cursor_created_at = cached.get("created_at")
            elif cached is not None:
                cursor = int(cached)
        except (TypeError, ValueError):
            cursor = None
            cursor_created_at = None
    if after_id is None:
        # Carry-over count repairs first: bounded, within this pass's budget.
        try:
            carried = cache.get(EARLY_SWEEP_PENDING_CACHE_KEY) or []
            pending_ids.update(int(i) for i in carried[:EARLY_SWEEP_PENDING_MAX_IDS])
        except (TypeError, ValueError):
            pass
        except Exception:  # noqa: BLE001 - cache loss just drops the carry-over
            logger.exception("ses_early_sweep_pending_load_failed")
    for pid in sorted(pending_ids):
        remaining = _remaining_budget()
        if remaining is not None and remaining <= 0:
            break
        if _refresh_bounded(pid):
            pending_ids.discard(pid)
        else:
            total["errors"] += 1
    p95_samples: list[float] = []
    has_more = True
    cycles = 0
    while has_more and cycles < max(1, int(max_cycles)):
        remaining = _remaining_budget()
        if remaining is not None and remaining <= 0:
            has_more = True
            break
        cycles += 1
        try:
            result = reconcile_uncorrelated_ses_events(
                limit=limit, after_id=cursor, after_created_at=cursor_created_at,
                time_budget_seconds=remaining,
            )
        except Exception:  # noqa: BLE001 - batch failure keeps the cursor; next pass retries
            logger.exception("ses_early_sweep_batch_failed cursor=%s", cursor)
            total["errors"] += 1
            has_more = True
            break
        total["reconciled"] += result.get("reconciled", 0)
        total["candidates"] += result.get("candidates", 0)
        total["still_uncorrelated"] += result.get("still_uncorrelated", 0)
        total["errors"] += result.get("errors", 0)
        total["skipped_ambiguous"] += result.get("skipped_ambiguous", 0)
        for pid in result.get("pending_refresh") or []:
            try:
                pending_ids.add(int(pid))
            except (TypeError, ValueError):
                continue
        total["oldest_age_seconds"] = max(total["oldest_age_seconds"], result.get("oldest_age_seconds", 0.0))
        if result.get("p95_event_ms"):
            p95_samples.append(result["p95_event_ms"])
        total["passes"] += 1
        cursor = result.get("last_id", cursor)
        cursor_created_at = result.get("last_created_at", cursor_created_at)
        has_more = bool(result.get("has_more"))
        if not result.get("candidates"):
            has_more = False
            break
        if time_budget_seconds is not None and (monotonic() - started) >= time_budget_seconds:
            has_more = True
            break
    total["has_more"] = has_more
    # Persist the rotation cursor only when the caller uses the shared
    # scheduler cursor (explicit after_id callers manage their own).
    if after_id is None:
        try:
            if has_more and cursor is not None:
                cache.set(
                    EARLY_SWEEP_CURSOR_CACHE_KEY,
                    {"id": cursor, "created_at": cursor_created_at},
                    timeout=86400,
                )
            else:
                cache.delete(EARLY_SWEEP_CURSOR_CACHE_KEY)
                if total["reconciled"] == 0 and total["errors"] == 0 and not pending_ids:
                    cache.set(
                        EARLY_SWEEP_IDLE_CACHE_KEY,
                        {"backlog": _uncorrelated_backlog(), "at": time()},
                        timeout=int(EARLY_SWEEP_IDLE_COOLDOWN_SECONDS) + 60,
                    )
                else:
                    cache.delete(EARLY_SWEEP_IDLE_CACHE_KEY)
            if pending_ids:
                cache.set(
                    EARLY_SWEEP_PENDING_CACHE_KEY,
                    sorted(pending_ids)[:EARLY_SWEEP_PENDING_MAX_IDS], timeout=86400,
                )
            else:
                cache.delete(EARLY_SWEEP_PENDING_CACHE_KEY)
        except Exception:  # noqa: BLE001 - cache loss only restarts rotation at 0
            logger.exception("ses_early_sweep_cursor_store_failed")
    total["pending_refresh"] = len(pending_ids)
    total["sweep_ms"] = round((monotonic() - started) * 1000.0, 1)
    if p95_samples:
        total["p95_event_ms"] = max(p95_samples)
    if "backlog" not in total:
        total["backlog"] = _uncorrelated_backlog()
    logger.info(
        "ses_early_sweep reconciled=%d candidates=%d still=%d errors=%d passes=%d sweep_ms=%.1f "
        "oldest_age_s=%.1f p95_event_ms=%.2f backlog=%s pending_refresh=%d has_more=%s",
        total["reconciled"], total["candidates"], total["still_uncorrelated"], total["errors"],
        total["passes"], total["sweep_ms"], total["oldest_age_seconds"], total["p95_event_ms"],
        total["backlog"], total["pending_refresh"], has_more,
    )
    return total


def unknown_recipients(campaign_id, *, limit=UNKNOWN_LIST_LIMIT):
    rows = CampaignRecipient.objects.filter(campaign_id=campaign_id, status=CampaignRecipientStatus.UNKNOWN)
    return {
        "campaign_id": campaign_id,
        "count": rows.count(),
        "recipients": [
            {"id": r.id, "email": r.email, "claimed_at": r.claimed_at.isoformat() if r.claimed_at else None,
             "last_error": r.last_error}
            for r in rows.order_by("claimed_at", "id")[:limit]
        ],
    }


def unknown_count(campaign_id):
    return CampaignRecipient.objects.filter(campaign_id=campaign_id, status=CampaignRecipientStatus.UNKNOWN).count()


def resend_unknown(campaign_id, recipient_ids, *, confirm, actor):
    """Operator action: UNKNOWN -> PENDING and enqueue. Requires ``confirm is True``.

    This can deliver a second copy to someone who already got the first; that is why it is
    explicit, logged, and per selected row. The tokens are re-minted at the next claim, so
    links in a first copy that did arrive stop working.
    """
    if confirm is not True:
        raise ResendNotConfirmed()
    if not actor:
        raise ApiValidationError({"actor": "resend requires an identified operator"})
    ids = sorted({int(i) for i in recipient_ids})
    if not ids:
        raise ApiValidationError({"recipient_ids": "select at least one UNKNOWN recipient"})
    from mailing.enqueue import enqueue_campaign_email  # noqa: PLC0415 - import cycle

    now = timezone.now()
    with transaction.atomic():
        rows = list(
            CampaignRecipient.objects.select_for_update(of=("self",)).select_related("campaign").filter(
                campaign_id=campaign_id, pk__in=ids, status=CampaignRecipientStatus.UNKNOWN
            )
        )
        if not rows:
            return 0
        row_ids = [row.pk for row in rows]
        CampaignRecipient.objects.filter(pk__in=row_ids).update(
            status=CampaignRecipientStatus.PENDING, claimed_at=None, claim_owner="",
            tracking_token_hash=None, unsubscribe_token_hash=None, last_error="operator_resend_unknown", updated_at=now,
        )
        EmailEvent.objects.bulk_create([
            EmailEvent(
                campaign_id=campaign_id, campaign_recipient=row, contact_id=row.contact_id,
                client_id=row.campaign.client_id, audience_id=row.campaign.audience_id,
                event_type=EmailEventType.QUEUED,
                metadata={"action": "operator_resend_unknown", "actor": str(actor)[:255]},
            )
            for row in rows
        ])
        batch_id = f"campaign-{campaign_id}-resend-{uuid.uuid4().hex[:8]}"
        payload = {
            "contract": "campaign-email", "version": 1, "campaign_id": campaign_id, "batch_id": batch_id,
            "idempotency_key": batch_id, "campaign_recipient_ids": row_ids,
        }
        transaction.on_commit(lambda: enqueue_campaign_email(payload))
    logger.warning(
        "campaign_unknown_resend campaign_id=%s actor=%s recipients=%d batch_id=%s",
        campaign_id, actor, len(row_ids), batch_id,
    )
    return len(row_ids)
