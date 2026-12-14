import logging
import uuid
from datetime import datetime
from datetime import timezone as datetime_timezone
from urllib.parse import urlparse

from django.conf import settings
from django.core.cache import cache
from django.db import DatabaseError, IntegrityError, OperationalError, connection, transaction
from django.db.models import Count, Q, Sum
from django.utils import timezone

from mailing.models import Campaign, CampaignRecipient, CampaignRecipientStatus, EmailEvent, EmailEventType
from mailing.services.click_security import verify_click_redirect
from mailing.services.client_callbacks import emit_client_callback
from mailing.services.cmp_callbacks import emit_cmp_contact_event
from mailing.services.contacts import subscribe_contact, unsubscribe_contact
from mailing.services.db_commit import set_local_async_commit
from mailing.services.tokens import get_recipient_by_unsubscribe_token, token_hash

logger = logging.getLogger(__name__)

TRANSPARENT_GIF = (
    b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!"
    b"\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00"
    b"\x00\x02\x02D\x01\x00;"
)

TRACKING_QUEUE = "tracking"
ENGAGEMENT_COUNTS_REFRESH_INTERVAL_SECONDS = 5
# Unsigned click URLs were generated before signed destinations shipped on
# 2026-11-10. Preserve links sent through that date, based on send time.
LEGACY_UNSIGNED_CLICK_CUTOFF = datetime(2026, 11, 11, tzinfo=datetime_timezone.utc)

# Web side of the recipient-facing paths (/t/o, /t/c, /unsubscribe).
#
# On 2026-11-09 every open and click took Campaign FOR UPDATE and recounted the
# whole campaign inline. Sender threads hold Campaign FOR SHARE across each SES
# call, so during a send these requests queued on one row lock until every
# gunicorn thread was blocked and the proxy answered 503 for all paths. The web
# now does one indexed token lookup plus one task insert; the "tracking" worker
# applies the event with the recipient row lock only and refreshes counters
# debounced after commit. No path here takes the campaign row lock.


def is_allowed_click_destination(destination_url):
    if not destination_url:
        return False
    parsed = urlparse(destination_url)
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _recipient_id_for_tracking_token(raw_token):
    if not raw_token:
        return None
    hashed_token = token_hash(raw_token)
    if hashed_token is None:
        return None
    return CampaignRecipient.objects.filter(tracking_token_hash=hashed_token).values_list("pk", flat=True).first()


def _new_tracking_event_id():
    """Stable per-request identity for one accepted open/click.

    Minted once on the web path before enqueue, carried on the payload, and
    stored as ``EmailEvent.provider_event_id`` (covered by the existing
    ``unique_nonempty_provider_event_id`` constraint). A task retry or a
    concurrent duplicate therefore replays the *same* identity instead of
    minting a second event, while distinct requests keep distinct rows.
    The ``trk-`` prefix namespaces tracking keys inside the provider-event-id
    space SES (``sns-…``), Mailchimp and demo fixtures already share.
    """
    return f"trk-{uuid.uuid4().hex}"


def _enqueue_tracking_event(payload):
    from mailing import tasks  # noqa: PLC0415 - tasks imports services; avoid the cycle

    try:
        tasks.process_tracking_event.enqueue(payload)
    except DatabaseError:
        # The recipient still gets the pixel/redirect; the miss is logged loudly.
        logger.exception(
            "tracking_event_enqueue_failed kind=%s recipient_id=%s", payload["kind"], payload["recipient_id"]
        )
        return False
    return True


def record_open(raw_token, *, ip=None, country=None, city=None):
    """Web path for the open pixel: validate the token, enqueue, return. Never locks."""
    recipient_id = _recipient_id_for_tracking_token(raw_token)
    if recipient_id is None:
        return None
    payload = {
        "kind": "open",
        "recipient_id": recipient_id,
        "occurred_at": timezone.now().isoformat(),
        "provider_event_id": _new_tracking_event_id(),
    }
    if ip:
        payload["ip"] = ip
    if country:
        payload["country"] = country
    if city:
        payload["city"] = city
    _enqueue_tracking_event(payload)
    return recipient_id


UNRECORDED_CLICK = 0  # falsy-safe sentinel: valid signed link, nothing to record (test send)


def record_click(raw_token, destination_url, signature=None, *, ip=None, country=None, city=None):
    """Web path for the click redirect: validate the token, enqueue, return. Never locks."""
    if not is_allowed_click_destination(destination_url):
        return None
    hashed_token = token_hash(raw_token) if raw_token else None
    if hashed_token is None:
        return None
    recipient = CampaignRecipient.objects.filter(tracking_token_hash=hashed_token).only("pk", "sent_at").first()
    if recipient is None:
        # Test sends mint a token with no CampaignRecipient row. A valid HMAC proves we
        # signed this exact (token, url) pair, so redirect without recording a click.
        if signature and verify_click_redirect(raw_token, destination_url, signature):
            return UNRECORDED_CLICK
        return None
    if signature:
        if not verify_click_redirect(raw_token, destination_url, signature):
            return None
    elif recipient.sent_at is None or recipient.sent_at >= LEGACY_UNSIGNED_CLICK_CUTOFF:
        return None
    payload = {
        "kind": "click",
        "recipient_id": recipient.pk,
        "occurred_at": timezone.now().isoformat(),
        "provider_event_id": _new_tracking_event_id(),
        "url": destination_url,
    }
    if ip:
        payload["ip"] = ip
    if country:
        payload["country"] = country
    if city:
        payload["city"] = city
    _enqueue_tracking_event(payload)
    return recipient.pk


def apply_tracking_event(payload):
    """Worker side: persist one open/click. Recipient row lock only, counters after commit.

    Idempotent per accepted request: the payload's ``provider_event_id``
    (minted once in ``record_open``/``record_click``) is stored on the
    ``EmailEvent`` row, which carries a unique constraint on nonempty values.
    A retry or concurrent duplicate therefore returns the already-committed
    event with no second increment and no second callback. Payloads queued
    before the identity existed take the legacy path (no replay key).
    The post-commit engagement refresh is best-effort: a transient failure
    there is covered by the durable refresh task instead of failing this
    task and replaying the whole increment.
    """
    kind = payload["kind"]
    if kind not in {"open", "click"}:
        raise ValueError(f"unknown tracking event kind {kind!r}")
    occurred_at = datetime.fromisoformat(payload["occurred_at"])
    ip = payload.get("ip") or None
    country = payload.get("country") or None
    city = payload.get("city") or None
    event_key = payload.get("provider_event_id") or ""
    try:
        with transaction.atomic():
            # Tracking events run as DB tasks whose later completion commit is synchronous
            # (see mailing.services.db_commit), so this one may skip the commit fsync.
            set_local_async_commit()
            recipient = (
                CampaignRecipient.objects.select_for_update(of=("self",))
                .select_related("campaign", "campaign__client", "campaign__audience", "contact")
                .filter(pk=payload["recipient_id"])
                .first()
            )
            if recipient is None:
                return None
            if event_key:
                existing = EmailEvent.objects.filter(provider_event_id=event_key).first()
                if existing is not None:
                    return existing
            if kind == "open":
                update_fields = ["open_count", "updated_at"]
                recipient.open_count += 1
                if recipient.first_opened_at is None:
                    recipient.first_opened_at = occurred_at
                    update_fields.append("first_opened_at")
                recipient.save(update_fields=update_fields)
                event = _create_campaign_event(
                    recipient, EmailEventType.OPEN, ip=ip, country=country, city=city, provider_event_id=event_key
                )
            else:
                update_fields = ["click_count", "updated_at"]
                recipient.click_count += 1
                if recipient.first_clicked_at is None:
                    recipient.first_clicked_at = occurred_at
                    update_fields.append("first_clicked_at")
                recipient.save(update_fields=update_fields)
                event = _create_campaign_event(
                    recipient,
                    EmailEventType.CLICK,
                    url=payload.get("url", ""),
                    ip=ip,
                    country=country,
                    city=city,
                    provider_event_id=event_key,
                )
            emit_cmp_contact_event(event)
            emit_client_callback(event)
    except IntegrityError:
        # Lost a commit race with a concurrent duplicate carrying the same
        # identity: our increment rolled back with the transaction, so return
        # the winner instead of recording a second event. Anything else that
        # violates a constraint re-raises below when no such winner exists.
        if not event_key:
            raise
        winner = EmailEvent.objects.filter(provider_event_id=event_key).first()
        if winner is None:
            raise
        return winner
    _refresh_engagement_best_effort(recipient.campaign_id)
    return event


def _refresh_engagement_best_effort(campaign_id):
    """Refresh engagement counters without failing the tracking event.

    Counters are a pure function of recipient rows, so a skipped refresh
    loses nothing: the drain-time refresh and the durable task converge them.
    A transient failure here used to fail the whole tracking task, whose
    delayed retry then replayed the increment and callbacks a second time.
    """
    from django.db import InterfaceError  # noqa: PLC0415 - keep module import light

    try:
        refresh_campaign_engagement_counts_if_due(campaign_id)
    except (DatabaseError, InterfaceError):
        logger.warning("tracking_refresh_deferred campaign_id=%s reason=transient_refresh_failed", campaign_id)
        _enqueue_engagement_refresh(campaign_id)


class UnsubscribeOutcome:
    APPLIED = "applied"
    DEFERRED = "deferred"


def apply_unsubscribe(raw_token):
    """Unsubscribe the contact from the single audience (list) the email was sent to.

    Durable and bounded: the suppression is written synchronously with the
    recipient row lock only and a short lock_timeout. If that lock cannot be
    had in time (e.g. a sender is mid-SES-call for this exact recipient), the
    unsubscribe is enqueued as a durable task instead of making the recipient
    wait, and the error is logged. Returns (recipient, outcome) or (None, None).
    """
    recipient = get_recipient_by_unsubscribe_token(raw_token)
    if recipient is None:
        return None, None
    occurred_at = timezone.now()
    try:
        apply_unsubscribe_for_recipient(
            recipient.pk, occurred_at, lock_timeout_ms=settings.RELAY_UNSUBSCRIBE_LOCK_TIMEOUT_MS
        )
    except OperationalError:
        logger.exception("unsubscribe_deferred recipient_id=%s reason=sync_write_failed", recipient.pk)
        from mailing import tasks  # noqa: PLC0415 - tasks imports services; avoid the cycle

        # If this enqueue also fails the exception propagates: the view shows an
        # error and nothing pretends the unsubscribe was recorded.
        tasks.apply_deferred_unsubscribe.enqueue({"recipient_id": recipient.pk, "occurred_at": occurred_at.isoformat()})
        return recipient, UnsubscribeOutcome.DEFERRED
    return recipient, UnsubscribeOutcome.APPLIED


def apply_unsubscribe_for_recipient(recipient_id, occurred_at, *, lock_timeout_ms=None):
    with transaction.atomic():
        if lock_timeout_ms and connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute("SELECT set_config('lock_timeout', %s, true)", [f"{int(lock_timeout_ms)}ms"])
        recipient = (
            CampaignRecipient.objects.select_for_update(of=("self",))
            .select_related("campaign", "campaign__client", "campaign__audience", "contact")
            .filter(pk=recipient_id)
            .first()
        )
        if recipient is None:
            return None
        campaign = recipient.campaign

        unsubscribe_contact(
            recipient.contact, campaign.audience, reason="public_unsubscribe", unsubscribed_at=occurred_at
        )

        if recipient.status != CampaignRecipientStatus.UNSUBSCRIBED:
            recipient.status = CampaignRecipientStatus.UNSUBSCRIBED
            recipient.save(update_fields=["status", "updated_at"])

        event = _create_campaign_event(
            recipient,
            EmailEventType.UNSUBSCRIBE,
            metadata={"scope": "audience"},
        )
        emit_cmp_contact_event(event)
        emit_client_callback(event)
        transaction.on_commit(lambda: _enqueue_engagement_refresh(campaign.pk))
    return recipient


def _enqueue_engagement_refresh(campaign_id):
    from mailing import tasks  # noqa: PLC0415 - tasks imports services; avoid the cycle

    try:
        tasks.refresh_campaign_engagement.enqueue(campaign_id)
    except DatabaseError:
        logger.exception("engagement_refresh_enqueue_failed campaign_id=%s", campaign_id)


def refresh_campaign_engagement_counts_if_due(campaign_id):
    """Refresh at most once per interval per process, plus once the tracking queue drains.

    Same contract as refresh_campaign_provider_counts_if_due: counters are a
    pure function of recipient rows, so skipped refreshes lose nothing and the
    event that finds no tracking task READY makes the totals exact.
    """
    from django_tasks_db.models import DBTaskResult  # noqa: PLC0415

    due = cache.add(f"campaign-engagement-counts:{campaign_id}", 1, timeout=ENGAGEMENT_COUNTS_REFRESH_INTERVAL_SECONDS)
    if not due and DBTaskResult.objects.filter(queue_name=TRACKING_QUEUE, status="READY").exists():
        return False
    refresh_campaign_engagement_counts(campaign_id)
    return True


@transaction.atomic
def apply_resubscribe(raw_token):
    """Undo a public unsubscribe for the same single audience (list)."""
    recipient = get_recipient_by_unsubscribe_token(raw_token)
    if recipient is None:
        return None
    campaign = recipient.campaign
    subscribe_contact(recipient.contact, campaign.audience)
    event = _create_campaign_event(recipient, EmailEventType.SUBSCRIBE, metadata={"scope": "audience"})
    emit_cmp_contact_event(event)
    return recipient


def refresh_campaign_engagement_counts(campaign):
    # One pass over the campaign's recipients, written with a single UPDATE so
    # the campaign row is locked only for that statement.
    campaign_id = getattr(campaign, "pk", campaign)
    totals = CampaignRecipient.objects.filter(campaign_id=campaign_id).aggregate(
        open_count=Sum("open_count"),
        click_count=Sum("click_count"),
        unique_open_count=Count("pk", filter=Q(first_opened_at__isnull=False)),
        unique_click_count=Count("pk", filter=Q(first_clicked_at__isnull=False)),
        unsubscribe_count=Count("pk", filter=Q(status=CampaignRecipientStatus.UNSUBSCRIBED)),
    )
    counts = {
        "unique_open_count": totals["unique_open_count"],
        "open_count": totals["open_count"] or 0,
        "unique_click_count": totals["unique_click_count"],
        "click_count": totals["click_count"] or 0,
        "unsubscribe_count": totals["unsubscribe_count"],
    }
    Campaign.objects.filter(pk=campaign_id).update(**counts, updated_at=timezone.now())
    return counts


def _create_campaign_event(
    recipient, event_type, *, url="", metadata=None, ip=None, country=None, city=None, provider_event_id=""
):
    return EmailEvent.objects.create(
        campaign=recipient.campaign,
        campaign_recipient=recipient,
        contact=recipient.contact,
        client=recipient.campaign.client,
        audience=recipient.campaign.audience,
        event_type=event_type,
        provider_event_id=provider_event_id,
        url=url,
        ip=ip,
        country=country,
        city=city,
        metadata=metadata or {},
    )
