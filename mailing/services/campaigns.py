import logging
import re
import uuid
from dataclasses import dataclass

from django.conf import settings
from django.db import DatabaseError, transaction
from django.db.models import (
    Case,
    CharField,
    Count,
    Exists,
    F,
    FilteredRelation,
    JSONField,
    OuterRef,
    Q,
    Subquery,
    Sum,
    Value,
    When,
)
from django.db.models.functions import Coalesce
from django.utils import timezone

import taskdeck
from mailing.enqueue import enqueue_campaign_email
from mailing.models import (
    Campaign,
    CampaignDispatch,
    CampaignDispatchBatch,
    CampaignRecipient,
    CampaignRecipientSkipReason,
    CampaignRecipientStatus,
    CampaignStatus,
    CategoryPreference,
    Contact,
    ContactTag,
    EmailEvent,
    EmailEventType,
    RecipientListMember,
    Subscription,
    SubscriptionStatus,
    normalize_tag_filter,
)
from mailing.queue_contracts import CAMPAIGN_EMAIL_CONTRACT, CONTRACT_VERSION, validate_campaign_email_message
from mailing.services.campaign_composer import composer_send_issues
from mailing.services.campaign_merge import merge_tag_issues, pending_recipient_issues
from mailing.services.campaign_rendering import campaign_unsubscribe_headers
from mailing.services.contacts import NON_DELIVERABLE_EMAIL_VALIDATION_STATUSES
from mailing.services.insert_select import insert_select
from mailing.services.suppression import suppression_skip_reason


@dataclass(frozen=True)
class SnapshotResult:
    campaign_id: int
    created_count: int
    recipient_count: int
    skipped_count: int


@dataclass(frozen=True)
class RecipientPreviewRow:
    email: str
    status: str
    skip_reason: str

    @property
    def status_label(self):
        return "Eligible" if self.status == CampaignRecipientStatus.PENDING else "Excluded"

    @property
    def skip_reason_label(self):
        return CampaignRecipientSkipReason(self.skip_reason).label if self.skip_reason else ""


@dataclass(frozen=True)
class RecipientEstimate:
    total_candidates: int
    tag_filtered_count: int
    recipient_count: int
    skipped_count: int
    skip_reason_counts: dict[str, int]
    preview_rows: list[RecipientPreviewRow]

    @property
    def skip_reason_labels(self):
        return {CampaignRecipientSkipReason(reason).label: count for reason, count in self.skip_reason_counts.items()}


@dataclass(frozen=True)
class QueueCampaignResult:
    campaign_id: int
    queued: bool
    batch_count: int
    recipient_count: int
    skipped_count: int
    scheduled: bool = False
    snapshotting: bool = False


@dataclass(frozen=True)
class QueueRequestResult:
    campaign_id: int
    accepted: bool
    already_queued: bool
    scheduled: bool
    snapshotting: bool
    status: str

    batch_count: int = 0


class CampaignRecipientConflict(Exception):
    """The requested recipient transition is not allowed from its current state."""


@dataclass(frozen=True)
class RecountResult:
    campaign_id: int
    total_candidates: int
    tag_filtered_count: int
    recipient_count: int
    skipped_count: int
    skip_reason_counts: dict[str, int]


@dataclass(frozen=True)
class RetryRecipientResult:
    campaign_id: int
    recipient_id: int
    retried: bool


def recount_campaign_audience(campaign):
    """Count the filtered audience without exposing any identity.

    The parity target is AISL's operator recount: the same queryset the send
    path will snapshot, reduced to numbers only. ``preview_limit=0`` keeps
    preview rows (recipient addresses) out of the result entirely.
    """
    estimate = estimate_campaign_recipients(campaign, preview_limit=0)
    return RecountResult(
        campaign_id=campaign.id,
        total_candidates=estimate.total_candidates,
        tag_filtered_count=estimate.tag_filtered_count,
        recipient_count=estimate.recipient_count,
        skipped_count=estimate.skipped_count,
        skip_reason_counts=estimate.skip_reason_counts,
    )


@transaction.atomic
def retry_campaign_recipient(campaign, recipient_id):
    """Requeue one failed delivery for sending.

    Only ``failed`` recipients are retryable: ``sent`` really went out,
    ``skipped`` was never meant to go out, and provider-level ``bounced`` and
    ``complained`` outcomes must not be mailed again. The campaign must still
    be able to send (anything but draft or cancelled). Like the original
    queueing, the batch is dispatched only after the transaction commits.
    """
    campaign = Campaign.objects.select_for_update(of=("self",)).select_related("audience", "client").get(pk=campaign.pk)
    recipient = (
        CampaignRecipient.objects.select_for_update(of=("self",))
        .select_related("contact")
        .get(pk=recipient_id, campaign=campaign)
    )

    if campaign.status in {CampaignStatus.DRAFT, CampaignStatus.SCHEDULED, CampaignStatus.CANCELLED}:
        raise CampaignRecipientConflict("campaign_cannot_send")

    if recipient.status != CampaignRecipientStatus.FAILED:
        raise CampaignRecipientConflict("recipient_not_failed")

    prior_error = recipient.last_error
    recipient.status = CampaignRecipientStatus.PENDING
    recipient.last_error = f"{prior_error} [retried from failed]".strip()[:2000]
    recipient.save(update_fields=["status", "last_error", "updated_at"])

    if campaign.status in {CampaignStatus.SENT, CampaignStatus.FAILED}:
        campaign.status = CampaignStatus.SENDING
        campaign.save(update_fields=["status", "updated_at"])

    now = timezone.now()
    EmailEvent.objects.create(
        campaign=campaign,
        campaign_recipient=recipient,
        contact=recipient.contact,
        client=campaign.client,
        audience=campaign.audience,
        event_type=EmailEventType.QUEUED,
        metadata={"retry": True},
        created_at=now,
    )

    payload = {
        "contract": CAMPAIGN_EMAIL_CONTRACT,
        "version": CONTRACT_VERSION,
        "campaign_id": campaign.id,
        "batch_id": f"campaign-{campaign.id}-retry-{recipient.id}",
        "campaign_recipient_ids": [recipient.id],
        "idempotency_key": f"campaign-{campaign.id}-retry-{recipient.id}",
    }
    validate_campaign_email_message(payload)
    send_correlation_id = uuid.uuid4()
    taskdeck.enqueue_on_commit(_enqueue_campaign_batch, send_correlation_id, payload)

    return RetryRecipientResult(campaign_id=campaign.id, recipient_id=recipient.id, retried=True)


def _annotate_snapshot_skip(campaign, queryset):
    candidates = queryset.annotate(
        snapshot_audience=FilteredRelation(
            "subscriptions",
            condition=Q(
                subscriptions__audience_id=campaign.audience_id,
                subscriptions__client__isnull=True,
            ),
        ),
        snapshot_client=FilteredRelation(
            "subscriptions",
            condition=Q(
                subscriptions__audience_id=campaign.audience_id,
                subscriptions__client_id=campaign.client_id,
            ),
        ),
    )
    reason = CampaignRecipientSkipReason
    rules = [
        When(hard_bounced_at__isnull=False, then=Value(reason.HARD_BOUNCE)),
        When(complained_at__isnull=False, then=Value(reason.COMPLAINT)),
        When(global_unsubscribed_at__isnull=False, then=Value(reason.GLOBAL_UNSUBSCRIBE)),
        When(email_validation_status__in=NON_DELIVERABLE_EMAIL_VALIDATION_STATUSES, then=Value(reason.INVALID_EMAIL)),
        When(snapshot_audience__status=SubscriptionStatus.UNSUBSCRIBED, then=Value(reason.AUDIENCE_UNSUBSCRIBE)),
        When(snapshot_client__status=SubscriptionStatus.UNSUBSCRIBED, then=Value(reason.CLIENT_UNSUBSCRIBE)),
        When(
            Q(snapshot_client__status__isnull=True) | ~Q(snapshot_client__status=SubscriptionStatus.SUBSCRIBED),
            then=Value(reason.SUPPRESSED),
        ),
    ]
    if not campaign.allow_unverified:
        rules.append(
            When(
                verified_at__isnull=True,
                snapshot_audience__verified_at__isnull=True,
                snapshot_client__verified_at__isnull=True,
                then=Value(reason.UNVERIFIED),
            )
        )
    if campaign.category_tag:
        candidates = candidates.annotate(
            snapshot_category=FilteredRelation(
                "category_preferences",
                condition=Q(
                    category_preferences__audience_id=campaign.audience_id,
                    category_preferences__client_id=campaign.client_id,
                    category_preferences__tag=campaign.category_tag,
                    category_preferences__enabled=False,
                ),
            )
        )
        rules.append(When(snapshot_category__pk__isnull=False, then=Value(reason.CLIENT_UNSUBSCRIBE)))
    return candidates.annotate(snapshot_skip=Case(*rules, default=Value(""), output_field=CharField()))


@transaction.atomic
def snapshot_campaign_recipients(campaign):
    campaign = Campaign.objects.select_for_update(of=("self",)).select_related("audience", "client").get(pk=campaign.pk)
    include_tags = normalize_tag_filter(campaign.include_tags)
    exclude_tags = normalize_tag_filter(campaign.exclude_tags)
    candidates = _annotate_snapshot_skip(
        campaign,
        _candidate_contacts(campaign, include_tags, exclude_tags).filter(
            ~Exists(CampaignRecipient.objects.filter(campaign_id=campaign.pk, contact_id=OuterRef("pk")))
        ),
    )
    if campaign.template_key and campaign.recipient_list_key:
        member_context = (
            RecipientListMember.objects.filter(
                recipient_list__audience=campaign.audience,
                recipient_list__client=campaign.client,
                recipient_list__key=campaign.recipient_list_key,
                contact_id=OuterRef("pk"),
                active=True,
            )
            .order_by()
            .values("metadata__relay_campaign_context")[:1]
        )
        candidates = candidates.annotate(
            recipient_context=Coalesce(
                Subquery(member_context, output_field=JSONField()),
                Value({}, output_field=JSONField()),
            )
        )
    else:
        candidates = candidates.annotate(recipient_context=Value({}, output_field=JSONField()))
    created_count = insert_select(
        CampaignRecipient,
        candidates,
        {
            "campaign_id": campaign.pk,
            "contact_id": F("pk"),
            "email": F("email"),
            "context": F("recipient_context"),
            "skip_reason": F("snapshot_skip"),
            "status": Case(
                When(snapshot_skip="", then=Value(CampaignRecipientStatus.PENDING)),
                default=Value(CampaignRecipientStatus.SKIPPED),
            ),
        },
        conflict_fields=("campaign", "contact"),
    )

    counts = _refresh_campaign_counts(campaign)
    return SnapshotResult(
        campaign_id=campaign.id,
        created_count=created_count,
        recipient_count=counts["recipient_count"],
        skipped_count=counts["skipped_count"],
    )


def estimate_campaign_recipients(campaign, *, preview_limit=25):
    include_tags = normalize_tag_filter(campaign.include_tags)
    exclude_tags = normalize_tag_filter(campaign.exclude_tags)
    candidates = _annotate_snapshot_skip(campaign, _candidate_contacts(campaign, include_tags, exclude_tags))
    grouped = dict(candidates.order_by().values_list("snapshot_skip").annotate(count=Count("pk")))
    candidate_count = sum(grouped.values())
    total_candidates = _base_candidate_contacts(campaign).count() if (include_tags or exclude_tags) else candidate_count
    tag_filtered_count = total_candidates - candidate_count
    recipient_count = grouped.get("", 0)
    skip_reason_counts = {
        reason: grouped[reason] for reason, _label in CampaignRecipientSkipReason.choices if grouped.get(reason)
    }
    skipped_count = candidate_count - recipient_count
    preview_rows = []
    if preview_limit > 0:
        for email, skip_reason in candidates.values_list("email", "snapshot_skip")[:preview_limit]:
            preview_rows.append(
                RecipientPreviewRow(
                    email=email,
                    status=CampaignRecipientStatus.SKIPPED if skip_reason else CampaignRecipientStatus.PENDING,
                    skip_reason=skip_reason,
                )
            )

    return RecipientEstimate(
        total_candidates=total_candidates,
        tag_filtered_count=tag_filtered_count,
        recipient_count=recipient_count,
        skipped_count=skipped_count,
        skip_reason_counts=skip_reason_counts,
        preview_rows=preview_rows,
    )


def _bulk_skip_context(campaign, contact_ids):
    """Fetch per-contact eligibility inputs in bulk (3 queries, not 3N).

    Returns (audience_subs, client_subs, disabled_category_ids) keyed by
    contact id. Keeps estimate/detail pages under 2 s for large audiences.
    """
    contact_ids = list(dict.fromkeys(contact_ids))
    if not contact_ids:
        return ({}, {}, set())
    audience_subs = {
        row["contact_id"]: row
        for row in Subscription.objects.filter(
            contact_id__in=contact_ids, audience=campaign.audience, client__isnull=True
        ).values("contact_id", "status", "verified_at")
    }
    client_subs = {
        row["contact_id"]: row
        for row in Subscription.objects.filter(
            contact_id__in=contact_ids, audience=campaign.audience, client=campaign.client
        ).values("contact_id", "status", "verified_at")
    }
    disabled = set()
    if campaign.category_tag:
        disabled = set(
            CategoryPreference.objects.filter(
                contact_id__in=contact_ids,
                audience=campaign.audience,
                client=campaign.client,
                tag=campaign.category_tag,
                enabled=False,
            ).values_list("contact_id", flat=True)
        )
    return (audience_subs, client_subs, disabled)


def _skip_reason_bulk(contact, campaign, bulk):
    audience_subs, client_subs, disabled = bulk
    reason = suppression_skip_reason(
        contact,
        audience_subs.get(contact.pk),
        client_subs.get(contact.pk),
    )
    if reason:
        return reason
    if campaign.category_tag and contact.pk in disabled:
        return CampaignRecipientSkipReason.CLIENT_UNSUBSCRIBE
    return ""


def _enqueue_campaign_batch(correlation_id, payload):
    """Enqueue one batch under the send's shared correlation id."""
    with taskdeck.bind_correlation(correlation_id):
        return enqueue_campaign_email(payload)


class CampaignNotReady(ValueError):
    """A draft cannot safely be queued for immediate sending."""


class CampaignQueueTimeout(RuntimeError):
    """Queueing hit the database statement timeout; the transaction rolled back."""


def queue_timeout_message(campaign_id):
    return (
        f"Queueing campaign {campaign_id} exceeded the database statement timeout and was rolled back: "
        "no recipients were queued and no email was sent. The campaign keeps its previous status. "
        "Retry, or schedule it a minute ahead so the scheduler queues it outside the web request."
    )


def campaign_send_issues(campaign):
    issues = list(composer_send_issues(campaign))
    if (
        not settings.DEBUG
        and not getattr(settings, "TESTING", False)
        and not campaign_unsubscribe_headers("configuration-check")
    ):
        issues.append("Set PUBLIC_BASE_URL to HTTPS before sending campaigns.")
    if not campaign.subject.strip():
        issues.append("Add a subject before sending.")
    from mailing.services.test_send_guard import has_meaningful_body  # noqa: PLC0415

    if not campaign.template_key and not has_meaningful_body(campaign.html_body, campaign.text_body):
        issues.append("Add HTML or plain-text email content before sending.")
    if any(
        re.search(r"\*\|[^|]+\|\*", body or "")
        for body in (
            campaign.subject,
            campaign.html_body,
            campaign.text_body,
        )
    ):
        issues.append("Resolve Mailchimp merge tags before sending through Relay.")
    issues.extend(merge_tag_issues(campaign))
    if campaign.scheduled_at and timezone.is_naive(campaign.scheduled_at):
        issues.append("Choose a send time with an explicit timezone.")
    return issues


def queue_campaign(
    campaign,
    *,
    batch_size=None,
    dispatch_due=False,
    now=None,
    expected_revision=None,
    reject_past_schedule=False,
    handoff_large=False,
):
    # Keep batches short so the worker can pick up higher-priority transactional
    # sends between campaign batches. Per-recipient status checks keep each
    # smaller batch idempotent if it is redelivered.
    if batch_size is not None and batch_size <= 0:
        raise ValueError("batch_size must be positive")

    with transaction.atomic():
        locked_campaign = Campaign.objects.select_for_update().get(pk=campaign.pk)
        now = now or timezone.now()
        dispatching = dispatch_due and locked_campaign.status == CampaignStatus.SCHEDULED
        if locked_campaign.status != CampaignStatus.DRAFT and not dispatching:
            return QueueCampaignResult(
                campaign_id=locked_campaign.id,
                queued=False,
                batch_count=0,
                recipient_count=locked_campaign.recipient_count,
                skipped_count=locked_campaign.skipped_count,
                scheduled=locked_campaign.status == CampaignStatus.SCHEDULED,
            )

        if expected_revision is not None and str(expected_revision) != locked_campaign.updated_at.isoformat():
            raise CampaignNotReady(
                "This campaign changed after review. Review the updated message and send time before confirming."
            )
        if (
            reject_past_schedule
            and locked_campaign.status == CampaignStatus.DRAFT
            and locked_campaign.scheduled_at is not None
            and locked_campaign.scheduled_at <= now
        ):
            raise CampaignNotReady(
                "The scheduled time has passed. Choose a future time or explicitly choose Send now before confirming."
            )

        issues = campaign_send_issues(locked_campaign)
        if issues:
            raise CampaignNotReady(" ".join(issues))

        if locked_campaign.scheduled_at and locked_campaign.scheduled_at > now:
            if locked_campaign.status == CampaignStatus.DRAFT:
                locked_campaign.status = CampaignStatus.SCHEDULED
                locked_campaign.save(update_fields=["status", "updated_at"])
                return QueueCampaignResult(locked_campaign.id, True, 0, 0, 0, scheduled=True)
            return QueueCampaignResult(
                locked_campaign.id,
                False,
                0,
                locked_campaign.recipient_count,
                locked_campaign.skipped_count,
                scheduled=True,
            )
        if dispatching and locked_campaign.scheduled_at is None:
            raise CampaignNotReady("The scheduled campaign has no send time.")

        if handoff_large and not dispatching:
            candidates = _base_candidate_contacts(locked_campaign).count()
            if candidates > _sync_queue_max_recipients():
                return _handoff_to_scheduler(locked_campaign, now, candidates)

        snapshot_campaign_recipients(locked_campaign)
        locked_campaign.refresh_from_db()
        pending = list(
            CampaignRecipient.objects.filter(
                campaign=locked_campaign,
                status=CampaignRecipientStatus.PENDING,
            )
            .order_by("id")
            .values_list("id", "contact_id", "email")
        )
        # Every pending recipient must resolve every merge var before anything
        # is queued; raising here rolls the snapshot back with the transaction.
        merge_issues = pending_recipient_issues(locked_campaign, [contact_id for _, contact_id, _ in pending])
        if merge_issues:
            raise CampaignNotReady(" ".join(merge_issues))
        # AC6: owner/test addresses (Alexey + SES simulator probes) go in the
        # first batch(es); everyone else keeps id order. Batches stay disjoint
        # (AC5): this only reorders the id list before the disjoint split.
        recipient_ids = _prioritize_owner_test_recipients([(rid, email) for rid, _, email in pending])
        payloads = _campaign_email_payloads(
            locked_campaign.id,
            recipient_ids,
            campaign_batch_size(len(recipient_ids), batch_size),
        )
        locked_campaign.status = CampaignStatus.SENT if dispatching and not payloads else CampaignStatus.QUEUED
        if dispatching and not payloads:
            locked_campaign.sent_at = now
        locked_campaign.save(update_fields=["status", "sent_at", "updated_at"])
        # Per-recipient QUEUED audit rows are written by each campaign batch
        # (record_batch_queued_events) instead of one INSERT ... SELECT over
        # every recipient here: on 2026-11-23 that statement took 15-36 s for
        # 131k recipients and hit the web statement_timeout (campaign 318).

        # Enqueue only once this transaction commits.
        #
        # Previously this loop ran after the `atomic` block with no on-commit
        # hook. When `queue_campaign` is called inside an outer transaction the
        # block above is only a savepoint, so the batches were dispatched
        # before the outer commit -- a subsequent rollback left a campaign that
        # was never marked QUEUED with its sends already in flight, and a
        # failure part-way through the loop left a QUEUED campaign with only
        # some batches dispatched. Both are unrecoverable once mail leaves.
        #
        # The correlation id must be bound *inside* the deferred callable, not
        # around this loop: on-commit callbacks run after the block exits, by
        # which point a context manager here would already have reset.
        # Outbox: the dispatch intent commits with QUEUED. The on-commit hook is
        # only a fast path; if the process dies between the commit and the
        # enqueue, the scheduler's recover_campaign_dispatches() creates the
        # batch tasks (idempotently, unique per campaign + batch index).
        send_correlation_id = uuid.uuid4()
        if dispatching or payloads:
            dispatch, _ = CampaignDispatch.objects.get_or_create(
                campaign=locked_campaign,
                defaults={"payloads": payloads, "correlation_id": send_correlation_id},
            )
            transaction.on_commit(lambda: _enqueue_scheduled_dispatch(dispatch.pk), robust=True)

    return QueueCampaignResult(
        campaign_id=locked_campaign.id,
        queued=True,
        batch_count=len(payloads),
        recipient_count=locked_campaign.recipient_count,
        skipped_count=locked_campaign.skipped_count,
    )


logger = logging.getLogger(__name__)


def _prioritize_owner_test_recipients(id_email_rows):
    """Owner/test addresses first (AC6): the batch that carries Alexey's own
    mailboxes and the SES simulator probes must leave in the first minutes,
    not after 38k strangers. Preserves id order inside each group; batches
    stay disjoint (AC5) because this only reorders the id list before split.
    """
    from mailing.services.test_send_guard import is_allowed_test_recipient  # noqa: PLC0415 - import cycle

    first, rest = [], []
    for recipient_id, email in id_email_rows:
        (first if is_allowed_test_recipient(email or "") else rest).append(recipient_id)
    return first + rest


def _prioritize_ids_by_email(campaign_id, recipient_ids):
    """Resume-path variant: reorder already-known ids so test mail goes first."""
    from mailing.services.test_send_guard import is_allowed_test_recipient  # noqa: PLC0415

    emails = dict(CampaignRecipient.objects.filter(pk__in=list(recipient_ids)).values_list("id", "email"))
    first = [rid for rid in recipient_ids if is_allowed_test_recipient(emails.get(rid, ""))]
    rest = [rid for rid in recipient_ids if rid not in set(first)]
    return first + rest


def request_campaign_queue(campaign, *, expected_revision=None, reject_past_schedule=False, batch_size=None):
    """Queue synchronously, or hand a large send-now audience to the scheduler.

    A statement timeout is re-raised as CampaignQueueTimeout so every caller
    can report a campaign-specific error instead of a generic database one.
    """
    from mailing.middleware import is_database_statement_timeout  # noqa: PLC0415 - middleware imports services

    try:
        result = queue_campaign(
            campaign,
            expected_revision=expected_revision,
            reject_past_schedule=reject_past_schedule,
            batch_size=batch_size,
            handoff_large=True,
        )
    except DatabaseError as exc:
        if is_database_statement_timeout(exc):
            raise CampaignQueueTimeout(queue_timeout_message(campaign.pk)) from exc
        raise
    campaign.refresh_from_db()
    return QueueRequestResult(
        campaign.pk,
        result.queued,
        not result.queued and not result.snapshotting,
        result.scheduled,
        result.snapshotting,
        campaign.status,
        result.batch_count,
    )


def resume_campaign_send(campaign_id, *, batch_size=None):
    """Enqueue batches for the remaining PENDING recipients only.

    Used by resume-after-pause: stale pre-pause batch tasks already queued are
    idempotent (SENT rows are skipped), and this covers PENDING rows no queued
    task will reach. Enqueues only once the surrounding transaction commits.
    Returns (payloads, recipient_ids).
    """
    recipient_ids = list(
        CampaignRecipient.objects.filter(
            campaign_id=campaign_id,
            status=CampaignRecipientStatus.PENDING,
        )
        .order_by("id")
        .values_list("id", flat=True)
    )
    # AC6: resume keeps owner/test first as well.
    recipient_ids = _prioritize_ids_by_email(campaign_id, recipient_ids)
    payloads = _campaign_email_payloads(
        campaign_id,
        recipient_ids,
        campaign_batch_size(len(recipient_ids), batch_size),
    )
    send_correlation_id = uuid.uuid4()
    transaction.on_commit(lambda: _resume_enqueue_batches(send_correlation_id, payloads))
    return payloads, recipient_ids


def _resume_enqueue_batches(correlation_id, payloads):
    for payload in payloads:
        _enqueue_campaign_batch(correlation_id, payload)


def _enqueue_scheduled_dispatch(dispatch_id):
    """Task inserts and the completion marker commit together on the DB backend.

    An external backend may redeliver after an uncertain enqueue; recipient
    row locks and persisted provider IDs keep repeated task execution safe.
    """
    try:
        with transaction.atomic():
            dispatch = (
                CampaignDispatch.objects.select_for_update(of=("self", "campaign"))
                .select_related("campaign")
                .get(pk=dispatch_id)
            )
            if dispatch.enqueued_at is not None:
                return False
            if dispatch.campaign.status != CampaignStatus.CANCELLED:
                done = set(dispatch.campaign.dispatch_batches.values_list("batch_index", flat=True))
                for batch_index, payload in enumerate(dispatch.payloads, start=1):
                    if batch_index in done:
                        continue
                    result = _enqueue_campaign_batch(dispatch.correlation_id, payload)
                    CampaignDispatchBatch.objects.create(
                        campaign=dispatch.campaign,
                        batch_index=batch_index,
                        task_id=result.id,
                    )
            dispatch.enqueued_at = timezone.now()
            dispatch.last_error = ""
            dispatch.save(update_fields=["enqueued_at", "last_error", "updated_at"])
            return True
    except Exception as exc:
        CampaignDispatch.objects.filter(pk=dispatch_id).update(last_error=str(exc)[:2000])
        raise


def recover_campaign_dispatches(*, limit=100):
    recovered = 0
    for dispatch_id in (
        CampaignDispatch.objects.filter(enqueued_at__isnull=True).order_by("id").values_list("id", flat=True)[:limit]
    ):
        try:
            recovered += bool(_enqueue_scheduled_dispatch(dispatch_id))
        except Exception:
            logger.exception("Scheduled campaign dispatch %s could not be enqueued", dispatch_id)
    return recovered


def dispatch_due_campaigns(*, now=None, limit=100):
    """Called by Relay's existing scheduler; delayed work is never fired early."""
    now = now or timezone.now()
    recover_campaign_dispatches(limit=limit)
    due_ids = list(
        Campaign.objects.filter(status=CampaignStatus.SCHEDULED, scheduled_at__lte=now)
        .order_by("scheduled_at", "id")
        .values_list("id", flat=True)[:limit]
    )
    results = []
    for campaign_id in due_ids:
        try:
            result = queue_campaign(Campaign(pk=campaign_id), dispatch_due=True, now=now)
            if result.queued:
                results.append(result)
        except CampaignNotReady as exc:
            with transaction.atomic():
                failed = Campaign.objects.select_for_update().get(pk=campaign_id)
                if failed.status == CampaignStatus.SCHEDULED:
                    failed.status = CampaignStatus.FAILED
                    failed.metadata = dict(failed.metadata or {}) | {"scheduling_error": str(exc)}
                    failed.save(update_fields=["status", "metadata", "updated_at"])
            logger.exception("Scheduled campaign %s is not ready for dispatch", campaign_id)
    return results


def _candidate_contacts(campaign, include_tags, exclude_tags):
    queryset = _base_candidate_contacts(campaign)

    for tag_slug in include_tags:
        queryset = queryset.filter(
            Exists(
                ContactTag.objects.filter(
                    contact_id=OuterRef("pk"),
                    tag__audience=campaign.audience,
                    tag__slug=tag_slug,
                )
            )
        )

    if exclude_tags:
        queryset = queryset.exclude(
            Exists(
                ContactTag.objects.filter(
                    contact_id=OuterRef("pk"),
                    tag__audience=campaign.audience,
                    tag__slug__in=exclude_tags,
                )
            )
        )

    return queryset


def _base_candidate_contacts(campaign):
    if campaign.recipient_list_key:
        contacts = (
            RecipientListMember.objects.filter(
                recipient_list__audience=campaign.audience,
                recipient_list__client=campaign.client,
                recipient_list__key=campaign.recipient_list_key,
                active=True,
            )
            .order_by()
            .values_list("contact_id", flat=True)
        )
        return Contact.objects.filter(id__in=contacts).order_by("normalized_email", "id")

    contacts = (
        Subscription.objects.filter(audience=campaign.audience)
        .filter(Q(client=campaign.client) | Q(client__isnull=True))
        .order_by()
        .values_list("contact_id", flat=True)
    )
    return Contact.objects.filter(id__in=contacts).order_by("normalized_email", "id")


def campaign_batch_size(recipient_count, batch_size=None):
    """Recipients per batch task; an explicit ``batch_size`` always wins.

    Each batch task runs on one campaign-worker, so a small campaign split by
    the full CAMPAIGN_EMAIL_BATCH_SIZE leaves most workers idle (1,416
    recipients at 500 per batch = 3 tasks for 6 workers, measured ~22/s each on
    campaign 321). Split into at least CAMPAIGN_MIN_BATCH_TASKS tasks, never
    smaller than CAMPAIGN_MIN_BATCH_SIZE, never larger than the configured size.
    """
    if batch_size:
        return batch_size
    configured = max(1, int(getattr(settings, "CAMPAIGN_EMAIL_BATCH_SIZE", 100) or 100))
    tasks = int(getattr(settings, "CAMPAIGN_MIN_BATCH_TASKS", 1) or 1)
    if tasks <= 1 or recipient_count <= 0:
        return configured
    floor = max(1, int(getattr(settings, "CAMPAIGN_MIN_BATCH_SIZE", 1) or 1))
    return min(configured, max(floor, -(-recipient_count // tasks)))


def _campaign_email_payloads(campaign_id, recipient_ids, batch_size):
    payloads = []
    for batch_index, offset in enumerate(range(0, len(recipient_ids), batch_size), start=1):
        batch_id = f"campaign-{campaign_id}-batch-{batch_index:04d}"
        payload = {
            "contract": CAMPAIGN_EMAIL_CONTRACT,
            "version": CONTRACT_VERSION,
            "campaign_id": campaign_id,
            "batch_id": batch_id,
            "campaign_recipient_ids": recipient_ids[offset : offset + batch_size],
            "idempotency_key": batch_id,
        }
        validate_campaign_email_message(payload)
        payloads.append(payload)
    return payloads


def record_batch_queued_events(campaign, recipient_ids, batch_id=""):
    """Write the QUEUED audit row for each recipient in one batch, once.

    Runs in the campaign worker at the start of a batch, so a large send no
    longer writes every audit row inside the web request's transaction.
    Recipients that already have a QUEUED event (an earlier delivery of this
    batch, a retry, or a campaign queued before this change) are skipped.
    """
    if not recipient_ids:
        return 0
    already = EmailEvent.objects.filter(
        campaign_recipient_id=OuterRef("pk"),
        event_type=EmailEventType.QUEUED,
    )
    return insert_select(
        EmailEvent,
        CampaignRecipient.objects.filter(
            pk__in=list(recipient_ids),
            campaign_id=campaign.pk,
            status=CampaignRecipientStatus.PENDING,
        ).filter(~Exists(already)),
        {
            "campaign_id": campaign.pk,
            "campaign_recipient_id": F("pk"),
            "contact_id": F("contact_id"),
            "client_id": campaign.client_id,
            "audience_id": campaign.audience_id,
            "event_type": EmailEventType.QUEUED,
            "metadata": {"batch_id": batch_id} if batch_id else {},
        },
    )


def _sync_queue_max_recipients():
    return int(getattr(settings, "CAMPAIGN_SYNC_QUEUE_MAX_RECIPIENTS", 10000))


def _handoff_to_scheduler(locked_campaign, now, candidates):
    """Queue a large send-now campaign from the scheduler instead of this request.

    Snapshotting a six-figure audience can take longer than the web statement
    timeout (15 s) and the CLI's 30 s request timeout. The scheduler already
    queues due SCHEDULED campaigns with the same queue_campaign code and no
    web statement timeout, so mark the campaign due now and return at once.
    """
    locked_campaign.status = CampaignStatus.SCHEDULED
    locked_campaign.scheduled_at = now
    locked_campaign.metadata = dict(locked_campaign.metadata or {}) | {
        "queue_handoff": {"requested_at": now.isoformat(), "candidate_count": candidates},
    }
    locked_campaign.save(update_fields=["status", "scheduled_at", "metadata", "updated_at"])
    logger.info(
        "campaign_queue_handoff campaign_id=%s candidates=%s threshold=%s",
        locked_campaign.pk,
        candidates,
        _sync_queue_max_recipients(),
    )
    return QueueCampaignResult(locked_campaign.id, True, 0, 0, 0, scheduled=False, snapshotting=True)


def _recipient_status(contact, campaign):
    if _skip_reason(contact, campaign):
        return CampaignRecipientStatus.SKIPPED
    return CampaignRecipientStatus.PENDING


def _skip_reason(contact, campaign):
    audience_subscription = _subscription_for(contact, campaign, client=None)
    client_subscription = _subscription_for(contact, campaign, client=campaign.client)
    reason = suppression_skip_reason(contact, audience_subscription, client_subscription)
    if reason:
        return reason
    if _has_disabled_category_preference(contact, campaign):
        return CampaignRecipientSkipReason.CLIENT_UNSUBSCRIBE
    return ""


def _subscription_for(contact, campaign, client):
    return Subscription.objects.filter(
        contact=contact,
        audience=campaign.audience,
        client=client,
    ).first()


def _has_disabled_category_preference(contact, campaign):
    if not campaign.category_tag:
        return False
    return CategoryPreference.objects.filter(
        contact=contact,
        audience=campaign.audience,
        client=campaign.client,
        tag=campaign.category_tag,
        enabled=False,
    ).exists()


def _refresh_campaign_counts(campaign):
    aggregate = CampaignRecipient.objects.filter(campaign=campaign).aggregate(
        recipient_count=Count("pk", filter=~Q(status=CampaignRecipientStatus.SKIPPED)),
        skipped_count=Count("pk", filter=Q(status=CampaignRecipientStatus.SKIPPED)),
        sent_count=Count("pk", filter=Q(sent_at__isnull=False)),
        delivered_count=Count("pk", filter=Q(delivered_at__isnull=False)),
        unique_open_count=Count("pk", filter=Q(first_opened_at__isnull=False)),
        unique_click_count=Count("pk", filter=Q(first_clicked_at__isnull=False)),
        open_count=Sum("open_count"),
        click_count=Sum("click_count"),
    )
    for field, value in aggregate.items():
        setattr(campaign, field, value or 0)
    campaign.save(
        update_fields=[
            "recipient_count",
            "skipped_count",
            "sent_count",
            "delivered_count",
            "unique_open_count",
            "unique_click_count",
            "open_count",
            "click_count",
            "include_tags",
            "exclude_tags",
            "updated_at",
        ]
    )
    return {"recipient_count": campaign.recipient_count, "skipped_count": campaign.skipped_count}
