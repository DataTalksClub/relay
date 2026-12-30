import re
from collections import defaultdict
from dataclasses import dataclass
from email.utils import parseaddr
from urllib.parse import urlparse

from botocore.exceptions import BotoCoreError, ClientError
from django.core.exceptions import ValidationError
from django.core.validators import validate_email, validate_slug
from django.db import transaction
from django.db.models import Count, Max, Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from mailing.dry_run import DryRunSuppressed
from mailing.models import (
    Audience,
    Campaign,
    CampaignRecipient,
    CampaignRecipientStatus,
    CampaignStatus,
    CategoryPreference,
    CmpCallback,
    Contact,
    ContactSourceMetadata,
    ContactTag,
    EmailEvent,
    EmailEventType,
    EmailTemplate,
    EmailValidationStatus,
    RecipientListMember,
    Subscription,
    SubscriptionStatus,
    TransactionalMessage,
    TransactionalMessageStatus,
    normalize_tag_filter,
)
from mailing.models import (
    normalize_category_tag as normalize_campaign_category_tag,
)
from mailing.services.api_errors import ApiValidationError
from mailing.services.campaign_sender import render_campaign_message, send_campaign_test_message
from mailing.services.campaigns import (
    CampaignNotReady,
    CampaignQueueTimeout,
    CampaignRecipientConflict,
    recount_campaign_audience,
    request_campaign_queue,
    retry_campaign_recipient,
)
from mailing.services.categories import TRANSACTIONAL_CATEGORY, category_label, validate_canonical_category
from mailing.services.client_callbacks import SUPPRESSION_REASON_CODES, emit_client_callback
from mailing.services.cmp_callbacks import emit_cmp_contact_event
from mailing.services.contacts import (
    assign_tag,
    is_marketing_email_allowed,
    is_transactional_email_allowed,
    is_verified_for_marketing,
    normalize_email,
    normalize_tag_slug,
    subscribe_contact,
    unsubscribe_contact,
    upsert_contact,
)
from mailing.services.public_urls import UNSUBSCRIBE_TOKEN_PLACEHOLDER
from mailing.services.sending_domains import validate_sender_domains
from mailing.services.task_leases import campaign_dispatch_alerts

CONTACT_PREFERENCE_BATCH_MAX_EMAILS = 100
CONTACT_PREFERENCE_BATCH_MAX_TAGS = 20
CONTACT_PREFERENCE_BATCH_MAX_BODY = 48 * 1024


@dataclass(frozen=True)
class ScopedRequest:
    email: str
    audience: Audience
    client: object


def template_payload(template):
    if hasattr(template, "_latest_version"):
        latest_version = template._latest_version
    else:
        latest_version = template.versions.order_by("-version").values_list("version", flat=True).first()
    return {
        "key": template.key,
        "client": template.client.slug,
        "name": template.name,
        "description": template.description,
        "subject": template.subject,
        "html_body": template.html_body,
        "text_body": template.text_body,
        "markdown_body": template.markdown_body,
        "markdown_layout_context": template.markdown_layout_context,
        "category": template.category,
        "required_context": template.required_context,
        "example_context": template.example_context,
        "default_sender_id": template.default_sender_id,
        "latest_version": latest_version,
        "is_transactional": template.is_transactional,
        "is_active": template.is_active,
        "created_at": isoformat(template.created_at),
        "updated_at": isoformat(template.updated_at),
    }


def sender_policy_payload(client):
    return {
        "client": {
            "organization": client.organization.slug,
            "slug": client.slug,
            "name": client.name,
        },
        "default_sender_id": client.default_sender_id,
        "senders": client.sender_emails or [],
    }


def validate_sender_policy_payload(data):
    errors = {}

    senders = data.get("senders", data.get("sender_emails"))
    if not isinstance(senders, list) or not senders:
        errors["senders"] = "must_be_non_empty_list"
        senders = []

    normalized_senders = []
    seen_sender_ids = set()
    for index, sender in enumerate(senders):
        if not isinstance(sender, dict):
            errors[f"senders.{index}"] = "must_be_object"
            continue

        sender_id = sender.get("id")
        if not isinstance(sender_id, str) or not sender_id.strip():
            errors[f"senders.{index}.id"] = "required"
            continue
        sender_id = sender_id.strip()
        try:
            validate_slug(sender_id)
        except ValidationError:
            errors[f"senders.{index}.id"] = "invalid"
            continue
        if sender_id in seen_sender_ids:
            errors[f"senders.{index}.id"] = "duplicate"
            continue
        seen_sender_ids.add(sender_id)

        sender_email = sender.get("email")
        if not isinstance(sender_email, str) or not sender_email.strip():
            errors[f"senders.{index}.email"] = "required"
            continue
        sender_email = sender_email.strip()
        _, parsed_email = parseaddr(sender_email)
        email_to_validate = parsed_email or sender_email
        try:
            validate_email(email_to_validate)
        except ValidationError:
            errors[f"senders.{index}.email"] = "invalid"
            continue

        normalized_senders.append({"id": sender_id, "email": sender_email})

    default_sender_id = data.get("default_sender_id", "")
    if default_sender_id in (None, "") and normalized_senders:
        default_sender_id = normalized_senders[0]["id"]
    elif not isinstance(default_sender_id, str) or not default_sender_id.strip():
        errors["default_sender_id"] = "required"
    else:
        default_sender_id = default_sender_id.strip()
        try:
            validate_slug(default_sender_id)
        except ValidationError:
            errors["default_sender_id"] = "invalid"

    if (
        isinstance(default_sender_id, str)
        and default_sender_id
        and default_sender_id not in {sender["id"] for sender in normalized_senders}
    ):
        errors["default_sender_id"] = "not_configured"

    if errors:
        raise ApiValidationError(errors)

    return {
        "default_sender_id": default_sender_id,
        "sender_emails": normalized_senders,
    }


def get_client_sender_policy_for_client(authenticated_client):
    return sender_policy_payload(authenticated_client)


def campaign_summary_payload(campaign):
    return {
        "external_key": campaign.external_key,
        "audience": campaign.audience.slug,
        "client": campaign.client.slug,
        "subject": campaign.subject,
        "preview_text": campaign.preview_text,
        "template_key": campaign.template_key,
        "template_version": campaign.template_version,
        "sender_id": campaign.sender_id,
        "unsubscribe_url_template": campaign.unsubscribe_url_template,
        "allow_unverified": campaign.allow_unverified,
        "status": campaign.status,
        "scheduled_at": isoformat(campaign.scheduled_at),
        "sent_at": isoformat(campaign.sent_at),
        "send_halted_at": isoformat(campaign.send_halted_at),
        "send_halt_reason": campaign.send_halt_reason or "",
        "send_halted": bool(campaign.send_halted_at),
        "category_tag": campaign.category_tag,
        "recipient_list_key": campaign.recipient_list_key,
        "include_tags": campaign.include_tags,
        "exclude_tags": campaign.exclude_tags,
        "metadata": campaign.metadata,
        "recipient_count": campaign.recipient_count,
        "sent_count": campaign.sent_count,
        "skipped_count": campaign.skipped_count,
        "pending_count": max(
            (campaign.recipient_count or 0) - (campaign.sent_count or 0) - (campaign.skipped_count or 0),
            0,
        ),
        "delivered_count": campaign.delivered_count,
        "unique_open_count": campaign.unique_open_count,
        "open_count": campaign.open_count,
        "unique_click_count": campaign.unique_click_count,
        "click_count": campaign.click_count,
        "unsubscribe_count": campaign.unsubscribe_count,
        "bounce_count": campaign.bounce_count,
        "complaint_count": campaign.complaint_count,
        "created_at": isoformat(campaign.created_at),
        "updated_at": isoformat(campaign.updated_at),
    }


def campaign_payload(campaign):
    return {
        **campaign_summary_payload(campaign),
        "html_body": campaign.html_body,
        "text_body": campaign.text_body,
        "context": campaign.context,
        "dispatch_alerts": campaign_dispatch_alerts(campaign) if campaign.pk else [],
    }


def validate_campaign_external_key(value):
    if not isinstance(value, str) or not value.strip():
        raise ApiValidationError({"external_key": "required"})
    external_key = value.strip()
    if "/" in external_key or len(external_key) > 180:
        raise ApiValidationError({"external_key": "invalid"})
    return external_key


def validate_campaign_tag_filter(value, field):
    if value in (None, ""):
        return []
    if not isinstance(value, list):
        raise ApiValidationError({field: "must_be_list"})
    return normalize_tag_filter(value)


def _validate_unsubscribe_url_template(value, errors):
    """Sender-owned unsubscribe URL: HTTPS, one ``{token}`` placeholder, no credentials."""
    if value in (None, ""):
        return ""
    if not isinstance(value, str):
        errors["unsubscribe_url_template"] = "must_be_string"
        return ""
    value = value.strip()
    parsed = urlparse(value)
    if len(value) > 500:
        errors["unsubscribe_url_template"] = "too_long"
    elif parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password:
        errors["unsubscribe_url_template"] = "must_be_https_url"
    elif value.count(UNSUBSCRIBE_TOKEN_PLACEHOLDER) != 1:
        errors["unsubscribe_url_template"] = "must_contain_token_placeholder"
    return value


def validate_campaign_payload(data, authenticated_client):
    scope = validate_contact_scope(data, authenticated_client, require_email=False)
    errors = {}

    subject = data.get("subject")
    if not isinstance(subject, str) or not subject.strip():
        errors["subject"] = "required"
        subject = ""
    elif len(subject.strip()) > 255:
        errors["subject"] = "too_long"

    preview_text = data.get("preview_text", "")
    if preview_text in (None, ""):
        preview_text = ""
    elif not isinstance(preview_text, str):
        errors["preview_text"] = "must_be_string"
    elif len(preview_text.strip()) > 255:
        errors["preview_text"] = "too_long"

    html_body = data.get("html_body", "")
    if html_body in (None, ""):
        html_body = ""
    elif not isinstance(html_body, str):
        errors["html_body"] = "must_be_string"

    text_body = data.get("text_body", "")
    if text_body in (None, ""):
        text_body = ""
    elif not isinstance(text_body, str):
        errors["text_body"] = "must_be_string"

    template_key = data.get("template_key", "")
    if template_key in (None, ""):
        template_key = ""
    elif not isinstance(template_key, str):
        errors["template_key"] = "must_be_string"
        template_key = ""
    else:
        template_key = template_key.strip()
        if not template_key:
            errors["template_key"] = "invalid"
        elif len(template_key) > 120:
            errors["template_key"] = "too_long"

    template_version = data.get("template_version")
    if template_version in (None, ""):
        template_version = None
    elif not isinstance(template_version, int) or isinstance(template_version, bool) or template_version <= 0:
        errors["template_version"] = "must_be_positive_int"

    context = data.get("context", {})
    if context in (None, ""):
        context = {}
    elif not isinstance(context, dict):
        errors["context"] = "must_be_object"
        context = {}

    sender_id = data.get("sender_id", "")
    if sender_id in (None, ""):
        sender_id = ""
    elif not isinstance(sender_id, str):
        errors["sender_id"] = "must_be_string"
        sender_id = ""
    else:
        sender_id = sender_id.strip()
        if len(sender_id) > 80:
            errors["sender_id"] = "too_long"

    unsubscribe_url_template = _validate_unsubscribe_url_template(data.get("unsubscribe_url_template"), errors)

    allow_unverified = data.get("allow_unverified", False)
    if not isinstance(allow_unverified, bool):
        errors["allow_unverified"] = "must_be_boolean"
        allow_unverified = False


    if not template_key and not str(html_body).strip() and not str(text_body).strip():
        errors["body"] = "required"

    if template_key:
        from mailing.services.senders import resolve_sender_email  # noqa: PLC0415
        from mailing.services.transactional import get_transactional_template  # noqa: PLC0415
        from mailing.services.transactional_versions import resolve_render_source  # noqa: PLC0415

        try:
            template = get_transactional_template(scope.client, template_key)
            source = resolve_render_source(template, template_version)
            if source.version_number is None:
                errors["template_version"] = "published_version_required"
            else:
                template_version = source.version_number
            sender_id = resolve_sender_email(
                scope.client,
                sender_id or template.default_sender_id,
            ).sender_id
        except ApiValidationError as exc:
            errors.update(exc.errors)

    scheduled_at = data.get("scheduled_at")
    if scheduled_at in (None, ""):
        scheduled_at = None
    elif not isinstance(scheduled_at, str):
        errors["scheduled_at"] = "must_be_string"
    else:
        try:
            scheduled_at = parse_datetime(scheduled_at.strip())
        except ValueError:
            scheduled_at = None
        if scheduled_at is None:
            errors["scheduled_at"] = "invalid"
        elif timezone.is_naive(scheduled_at):
            errors["scheduled_at"] = "timezone_required"

    try:
        include_tags = validate_campaign_tag_filter(data.get("include_tags"), "include_tags")
    except ApiValidationError as exc:
        errors.update(exc.errors)
        include_tags = []
    try:
        exclude_tags = validate_campaign_tag_filter(data.get("exclude_tags"), "exclude_tags")
    except ApiValidationError as exc:
        errors.update(exc.errors)
        exclude_tags = []

    category_tag = data.get("category_tag", "")
    if category_tag in (None, ""):
        category_tag = ""
    elif not isinstance(category_tag, str):
        errors["category_tag"] = "must_be_string"
        category_tag = ""
    else:
        category_tag = normalize_campaign_category_tag(category_tag)
        if not category_tag:
            errors["category_tag"] = "invalid"
        elif len(category_tag) > 80:
            errors["category_tag"] = "too_long"

    metadata = data.get("metadata", {})
    if metadata in (None, ""):
        metadata = {}
    elif not isinstance(metadata, dict):
        errors["metadata"] = "must_be_object"

    recipient_list_key = data.get("recipient_list_key", "")
    if recipient_list_key in (None, ""):
        recipient_list_key = ""
    elif not isinstance(recipient_list_key, str):
        errors["recipient_list_key"] = "must_be_string"
        recipient_list_key = ""
    else:
        recipient_list_key = recipient_list_key.strip()
        if not recipient_list_key:
            errors["recipient_list_key"] = "invalid"
        elif len(recipient_list_key) > 255:
            errors["recipient_list_key"] = "too_long"

    if allow_unverified and not recipient_list_key:
        errors["recipient_list_key"] = "required_when_allowing_unverified"

    if errors:
        raise ApiValidationError(errors)

    return {
        "audience": scope.audience,
        "client": scope.client,
        "subject": subject.strip(),
        "preview_text": preview_text.strip(),
        "html_body": html_body,
        "text_body": text_body,
        "template_key": template_key,
        "template_version": template_version,
        "context": context,
        "sender_id": sender_id,
        "unsubscribe_url_template": unsubscribe_url_template,
        "allow_unverified": allow_unverified,
        "scheduled_at": scheduled_at,
        "category_tag": category_tag,
        "recipient_list_key": recipient_list_key,
        "include_tags": include_tags,
        "exclude_tags": exclude_tags,
        "metadata": metadata,
    }


def list_campaigns_for_client(data, authenticated_client):
    errors = {}

    client_slug = data.get("client")
    if isinstance(client_slug, str) and client_slug.strip() and client_slug.strip() != authenticated_client.slug:
        errors["client"] = "forbidden"

    audience = None
    audience_slug = data.get("audience")
    if isinstance(audience_slug, str) and audience_slug.strip():
        audience = Audience.objects.filter(
            organization=authenticated_client.organization,
            slug=audience_slug.strip(),
        ).first()
        if audience is None:
            errors["audience"] = "not_found"

    status = data.get("status")
    normalized_status = status.strip() if isinstance(status, str) else ""
    if normalized_status and normalized_status not in CampaignStatus.values:
        errors["status"] = "invalid"

    raw_limit = data.get("limit")
    limit = 50
    if raw_limit not in (None, ""):
        try:
            limit = int(raw_limit)
        except (TypeError, ValueError):
            errors["limit"] = "invalid"
        else:
            if not 1 <= limit <= 200:
                errors["limit"] = "invalid"

    raw_offset = data.get("offset")
    offset = 0
    if raw_offset not in (None, ""):
        try:
            offset = int(raw_offset)
        except (TypeError, ValueError):
            errors["offset"] = "invalid"
        else:
            if offset < 0:
                errors["offset"] = "invalid"

    if errors:
        status_code = 403 if "forbidden" in errors.values() else 400
        raise ApiValidationError(errors, status_code=status_code)

    queryset = (
        Campaign.objects.select_related("audience", "client")
        .defer("html_body", "text_body", "context")
        .filter(client=authenticated_client)
    )
    if audience is not None:
        queryset = queryset.filter(audience=audience)
    if normalized_status:
        queryset = queryset.filter(status=normalized_status)

    raw_query = data.get("query") or data.get("q")
    search_term = raw_query.strip() if isinstance(raw_query, str) else ""
    if search_term:
        queryset = queryset.filter(
            Q(external_key__icontains=search_term) | Q(subject__icontains=search_term)
        )

    total = queryset.count()
    items = list(queryset.order_by("-id")[offset : offset + limit])
    return {
        "campaigns": [campaign_summary_payload(campaign) for campaign in items],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


def get_campaign_for_client(external_key, data, authenticated_client):
    campaign = campaign_for_client(external_key, data, authenticated_client)
    return {"campaign": campaign_payload(campaign)}


def campaign_for_client(external_key, data, authenticated_client, *, for_update=False):
    external_key = validate_campaign_external_key(external_key)
    scope = validate_contact_scope(data, authenticated_client, require_email=False)
    queryset = Campaign.objects
    if for_update:
        queryset = queryset.select_for_update()
    campaign = queryset.filter(
        client=scope.client,
        audience=scope.audience,
        external_key=external_key,
    ).first()
    if campaign is None:
        raise ApiValidationError({"external_key": "not_found"}, status_code=404)
    return campaign


@transaction.atomic
def upsert_campaign_for_client(external_key, data, authenticated_client):
    external_key = validate_campaign_external_key(external_key)
    defaults = validate_campaign_payload(data, authenticated_client)
    existing = Campaign.objects.select_for_update().filter(
        client=defaults["client"],
        external_key=external_key,
    ).first()
    if existing is not None and existing.audience_id != defaults["audience"].id:
        raise ApiValidationError({"external_key": "audience_mismatch"}, status_code=409)
    if existing is not None and existing.status != CampaignStatus.DRAFT:
        raise ApiValidationError({"status": "not_editable"}, status_code=409)

    campaign, created = Campaign.objects.update_or_create(
        client=defaults["client"],
        external_key=external_key,
        defaults=defaults,
    )
    return {
        "campaign": campaign_payload(campaign),
        "created": created,
    }


def queue_campaign_for_client(external_key, data, authenticated_client):
    campaign = campaign_for_client(external_key, data, authenticated_client)
    try:
        result = request_campaign_queue(campaign)
    except CampaignNotReady as exc:
        raise ApiValidationError({"campaign": str(exc)}, status_code=409) from exc
    except CampaignQueueTimeout as exc:
        raise ApiValidationError({"campaign": str(exc)}, status_code=504) from exc
    campaign.refresh_from_db()
    return {
        "campaign": campaign_payload(campaign),
        "queued": result.accepted,
        "already_queued": result.already_queued,
        "snapshotting": result.snapshotting,
        "scheduled": result.scheduled,
        "batch_count": result.batch_count,
        "recipient_count": campaign.recipient_count,
        "skipped_count": campaign.skipped_count,
    }


def _normalize_submit_recipients(recipients):
    if not isinstance(recipients, list) or not recipients:
        raise ApiValidationError({"recipients": "required"})
    normalized = []
    for index, raw in enumerate(recipients):
        if isinstance(raw, str):
            email = raw.strip()
            normalized.append({
                "source_object_key": email.lower() or f"recipient-{index}",
                "email": email,
            })
            continue
        if not isinstance(raw, dict):
            raise ApiValidationError({f"recipients.{index}": "must_be_object"})
        member = dict(raw)
        if not member.get("source_object_key"):
            email = str(member.get("email") or "").strip().lower()
            member["source_object_key"] = email or f"recipient-{index}"
        normalized.append(member)
    return normalized


@transaction.atomic
def submit_campaign_for_client(external_key, data, authenticated_client):
    """Submit a campaign and its recipients in one idempotent request."""
    from mailing.services.recipient_lists import reconcile_recipient_list_for_client  # noqa: PLC0415

    external_key = validate_campaign_external_key(external_key)
    scope = validate_contact_scope(data, authenticated_client, require_email=False)

    existing = Campaign.objects.select_for_update().filter(
        client=scope.client,
        audience=scope.audience,
        external_key=external_key,
    ).first()
    if existing is not None and existing.status != CampaignStatus.DRAFT:
        if existing.status in {
            CampaignStatus.SCHEDULED,
            CampaignStatus.QUEUED,
            CampaignStatus.SENDING,
            CampaignStatus.SENT,
        }:
            return {
                "campaign": campaign_payload(existing),
                "created": False,
                "queued": False,
                "already_queued": True,
                "snapshotting": False,
                "scheduled": existing.status == CampaignStatus.SCHEDULED,
                "batch_count": 0,
                "recipient_count": existing.recipient_count,
                "skipped_count": existing.skipped_count,
            }
        raise ApiValidationError({"status": "not_editable"}, status_code=409)

    campaign_data = dict(data)
    raw_recipients = campaign_data.pop("recipients", None)
    if raw_recipients is None:
        raw_recipients = campaign_data.pop("members", None)
    should_queue = campaign_data.pop("queue", True)
    if not isinstance(should_queue, bool):
        raise ApiValidationError({"queue": "must_be_boolean"})

    if raw_recipients is not None:
        members = _normalize_submit_recipients(raw_recipients)
        list_key = str(campaign_data.get("recipient_list_key") or f"campaign-{external_key}").strip()
        reconcile_recipient_list_for_client(
            list_key,
            {
                "audience": scope.audience.slug,
                "client": scope.client.slug,
                "name": str(campaign_data.get("subject") or list_key)[:255],
                "members": members,
                "remove_absent": True,
            },
            authenticated_client,
        )
        campaign_data["recipient_list_key"] = list_key

    upsert_result = upsert_campaign_for_client(external_key, campaign_data, authenticated_client)
    if not should_queue:
        return upsert_result

    queue_result = queue_campaign_for_client(external_key, campaign_data, authenticated_client)
    queue_result["created"] = upsert_result["created"]
    return queue_result


@transaction.atomic
def cancel_campaign_for_client(external_key, data, authenticated_client):
    campaign = campaign_for_client(external_key, data, authenticated_client, for_update=True)
    return cancel_campaign_instance(campaign)


@transaction.atomic
def cancel_campaign_instance(campaign):
    """Cancel by internal identity too, including drafts with no API external key."""
    campaign = Campaign.objects.select_for_update().get(pk=campaign.pk)
    if campaign.status == CampaignStatus.CANCELLED:
        return {"campaign": campaign_payload(campaign), "cancelled": False}
    if campaign.status in {CampaignStatus.DRAFT, CampaignStatus.SCHEDULED}:
        campaign.status = CampaignStatus.CANCELLED
        campaign.save(update_fields=["status", "updated_at"])
        return {"campaign": campaign_payload(campaign), "cancelled": True}
    has_sent_recipients = CampaignRecipient.objects.filter(
        campaign=campaign,
    ).filter(Q(status=CampaignRecipientStatus.SENT) | Q(sent_at__isnull=False)).exists()
    if campaign.status == CampaignStatus.QUEUED and campaign.sent_count == 0 and not has_sent_recipients:
        skipped = CampaignRecipient.objects.filter(
            campaign=campaign,
            status=CampaignRecipientStatus.PENDING,
        ).update(
            status=CampaignRecipientStatus.SKIPPED,
            last_error="campaign_cancelled",
            updated_at=timezone.now(),
        )
        campaign.status = CampaignStatus.CANCELLED
        campaign.skipped_count += skipped
        campaign.recipient_count = max(campaign.recipient_count - skipped, 0)
        campaign.save(update_fields=["status", "skipped_count", "recipient_count", "updated_at"])
        return {"campaign": campaign_payload(campaign), "cancelled": True, "skipped_count": skipped}

    raise ApiValidationError({"status": "not_cancellable"}, status_code=409)


# Pause / resume / stop for SENDING (and QUEUED) campaigns.
#
# The halt flag is set and cleared by a plain UPDATE with no
# SELECT ... FOR UPDATE: senders hold FOR SHARE locks on the campaign row for
# the whole provider call, and the operator action must not queue behind them.
# The sender reads the same flag with a plain SELECT before every SES call, so
# a pause/stop takes effect within one in-flight call.

HALTABLE_STATUSES = {CampaignStatus.QUEUED, CampaignStatus.SENDING}

PAUSE_REASON = "paused"
STOP_REASON = "stopped"


def pause_campaign_for_client(external_key, data, authenticated_client):
    campaign = campaign_for_client(external_key, data, authenticated_client)
    return pause_campaign_instance(campaign)


def pause_campaign_instance(campaign):
    """Halt a queued/sending campaign, resumably. Plain UPDATE, no row lock."""
    now = timezone.now()
    updated = Campaign.objects.filter(
        pk=campaign.pk,
        status__in=HALTABLE_STATUSES,
        send_halted_at__isnull=True,
    ).update(send_halted_at=now, send_halt_reason=PAUSE_REASON, updated_at=now)
    campaign.refresh_from_db()
    return {"campaign": campaign_payload(campaign), "paused": bool(updated)}


def resume_campaign_for_client(external_key, data, authenticated_client):
    campaign = campaign_for_client(external_key, data, authenticated_client)
    return resume_campaign_instance(campaign)


def resume_campaign_instance(campaign):
    """Clear a pause and re-enqueue batches for remaining PENDING recipients."""
    from mailing.services.campaigns import resume_campaign_send  # noqa: PLC0415 - avoids service import cycle

    campaign.refresh_from_db()
    if campaign.send_halted_at is None or campaign.send_halt_reason != PAUSE_REASON:
        raise ApiValidationError({"status": "not_paused"}, status_code=409)
    if campaign.status == CampaignStatus.CANCELLED:
        raise ApiValidationError({"status": "not_paused"}, status_code=409)
    now = timezone.now()
    Campaign.objects.filter(pk=campaign.pk).update(send_halted_at=None, send_halt_reason="", updated_at=now)
    with transaction.atomic():
        payloads, recipient_ids = resume_campaign_send(campaign.pk)
    campaign.refresh_from_db()
    return {
        "campaign": campaign_payload(campaign),
        "resumed": True,
        "batch_count": len(payloads),
        "recipient_count": len(recipient_ids),
    }


def stop_campaign_for_client(external_key, data, authenticated_client):
    campaign = campaign_for_client(external_key, data, authenticated_client)
    return stop_campaign_instance(campaign)


def stop_campaign_instance(campaign):
    """Halt a queued/sending campaign permanently. Sent rows are kept; the
    remaining PENDING recipients are left untouched. Plain UPDATE, no row lock."""
    campaign.refresh_from_db()
    if campaign.status == CampaignStatus.CANCELLED:
        return {"campaign": campaign_payload(campaign), "stopped": False}
    if campaign.status not in HALTABLE_STATUSES:
        raise ApiValidationError({"status": "not_stoppable"}, status_code=409)
    now = timezone.now()
    Campaign.objects.filter(pk=campaign.pk).update(
        status=CampaignStatus.CANCELLED, send_halted_at=now, send_halt_reason=STOP_REASON, updated_at=now
    )
    campaign.refresh_from_db()
    return {"campaign": campaign_payload(campaign), "stopped": True}


def preview_campaign_for_client(external_key, data, authenticated_client):
    campaign = campaign_for_client(external_key, data, authenticated_client)
    return {
        "campaign": campaign_payload(campaign),
        "preview": render_campaign_message(campaign),
    }


def validate_test_recipient_emails(value):
    from mailing.services.test_send_guard import (  # noqa: PLC0415
        ALLOWED_TEST_RECIPIENT_HINT,
        is_allowed_test_recipient,
    )

    if not isinstance(value, list) or not value:
        raise ApiValidationError({"emails": "required"})
    if len(value) > 25:
        raise ApiValidationError({"emails": "too_many"})

    emails = []
    errors = []
    for index, item in enumerate(value):
        if not isinstance(item, str) or not item.strip():
            errors.append({"index": index, "error": "required"})
            continue
        email = item.strip()
        try:
            validate_email(email)
        except ValidationError:
            errors.append({"index": index, "email": email, "error": "invalid"})
            continue
        normalized = normalize_email(email)
        if not is_allowed_test_recipient(normalized):
            errors.append(
                {
                    "index": index,
                    "email": normalized,
                    "error": "not_allowed_test_recipient",
                    "allowed": ALLOWED_TEST_RECIPIENT_HINT,
                }
            )
            continue
        emails.append(normalized)

    if errors:
        raise ApiValidationError({"emails": errors})
    return sorted(set(emails))


def test_send_campaign_for_client(external_key, data, authenticated_client):
    """Send only explicitly supplied test addresses and return final outcomes."""
    from mailing.services.test_send_guard import ensure_test_sendable_campaign  # noqa: PLC0415

    campaign = campaign_for_client(external_key, data, authenticated_client)
    emails = validate_test_recipient_emails(data.get("emails"))
    if len(emails) > 2:
        raise ApiValidationError({"emails": "too_many", "max": 2})
    merge_vars = data.get("merge_vars")
    if merge_vars is not None and not isinstance(merge_vars, dict):
        raise ApiValidationError({"merge_vars": "must_be_object"})
    ensure_test_sendable_campaign(campaign)
    accepted = []
    for index, email in enumerate(emails):
        try:
            if merge_vars is not None:
                message_id = send_campaign_test_message(campaign, email, merge_vars=merge_vars)
            else:
                message_id = send_campaign_test_message(campaign, email)
        except DryRunSuppressed:
            return {"campaign": campaign_payload(campaign), "sent_count": len(accepted),
                    "recipients": accepted, "status": "dry_run_suppressed", "not_attempted": emails[index:]}
        except (BotoCoreError, ClientError):
            # An uncertain provider outcome must never trigger an automatic
            # replay of this address or hide earlier acceptances from callers.
            return {"campaign": campaign_payload(campaign), "sent_count": len(accepted),
                    "recipients": accepted, "status": "unconfirmed", "unconfirmed_email": email,
                    "not_attempted": emails[index + 1:]}
        accepted.append({"email": email, "message_id": message_id})
    return {"campaign": campaign_payload(campaign), "sent_count": len(accepted),
            "recipients": accepted, "status": "provider_accepted"}


def campaign_recipient_payload(recipient):
    context = recipient.context if isinstance(recipient.context, dict) else {}
    return {
        "id": recipient.id,
        "client_recipient_key": str(context.get("client_recipient_key", "")),
        "email": recipient.email,
        "status": recipient.status,
        "skip_reason": recipient.skip_reason,
        "sent_at": isoformat(recipient.sent_at),
        "delivered_at": isoformat(recipient.delivered_at),
        "first_opened_at": isoformat(recipient.first_opened_at),
        "first_clicked_at": isoformat(recipient.first_clicked_at),
        "open_count": recipient.open_count,
        "click_count": recipient.click_count,
        "ses_message_id": recipient.ses_message_id,
        "last_error": recipient.last_error,
        "created_at": isoformat(recipient.created_at),
        "updated_at": isoformat(recipient.updated_at),
    }


def recount_campaign_for_client(external_key, data, authenticated_client):
    """Recount the filtered audience without exposing identities."""
    campaign = campaign_for_client(external_key, data, authenticated_client)
    recount = recount_campaign_audience(campaign)
    campaign.refresh_from_db()
    return {
        "campaign": campaign_payload(campaign),
        "total_candidates": recount.total_candidates,
        "tag_filtered_count": recount.tag_filtered_count,
        "recipient_count": recount.recipient_count,
        "skipped_count": recount.skipped_count,
        "skip_reason_counts": recount.skip_reason_counts,
    }


def validate_campaign_recipient_status_filter(value):
    if value in (None, ""):
        return ""
    if value not in CampaignRecipientStatus.values:
        raise ApiValidationError({"status": "invalid"})
    return value


def campaign_recipients_for_client(external_key, data, authenticated_client):
    """Per-recipient dispositions for one campaign, as AISL's studio shows them."""
    campaign = campaign_for_client(external_key, data, authenticated_client)
    status_filter = validate_campaign_recipient_status_filter(data.get("status"))
    recipients = (
        CampaignRecipient.objects.filter(campaign=campaign)
        .select_related("contact")
        .order_by("contact__normalized_email", "id")
    )
    if status_filter:
        recipients = recipients.filter(status=status_filter)
    status_counts = {
        status: 0 for status in CampaignRecipientStatus.values
    }
    for row in (
        CampaignRecipient.objects.filter(campaign=campaign)
        .values("status")
        .annotate(total=Count("id"))
    ):
        status_counts[row["status"]] = row["total"]
    return {
        "campaign": campaign_payload(campaign),
        "count": recipients.count(),
        "status_counts": {status: count for status, count in status_counts.items() if count},
        "recipients": [campaign_recipient_payload(recipient) for recipient in recipients],
    }


@transaction.atomic
def retry_campaign_recipient_for_client(external_key, recipient_id, data, authenticated_client):
    campaign = campaign_for_client(external_key, data, authenticated_client, for_update=True)
    try:
        result = retry_campaign_recipient(campaign, recipient_id)
    except CampaignRecipientConflict as exc:
        raise ApiValidationError({"recipient": str(exc)}, status_code=409) from exc
    except CampaignRecipient.DoesNotExist as exc:
        raise ApiValidationError({"recipient": "not_found"}, status_code=404) from exc
    campaign.refresh_from_db()
    recipient = CampaignRecipient.objects.get(pk=result.recipient_id)
    return {
        "campaign": campaign_payload(campaign),
        "recipient": campaign_recipient_payload(recipient),
        "retried": result.retried,
    }


@transaction.atomic
def update_client_sender_policy_for_client(data, authenticated_client):
    updates = validate_sender_policy_payload(data)
    validate_sender_domains(authenticated_client, updates["sender_emails"], previous=authenticated_client.sender_emails)
    authenticated_client.default_sender_id = updates["default_sender_id"]
    authenticated_client.sender_emails = updates["sender_emails"]
    authenticated_client.save(update_fields=["default_sender_id", "sender_emails", "updated_at"])
    return sender_policy_payload(authenticated_client)


TRANSACTIONAL_TEMPLATE_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")


def validate_transactional_template_payload(data, template_key):
    errors = {}

    if (
        not isinstance(template_key, str)
        or len(template_key) > 120
        or TRANSACTIONAL_TEMPLATE_KEY_RE.fullmatch(template_key) is None
    ):
        errors["template_key"] = "invalid"

    name = data.get("name")
    if not isinstance(name, str) or not name.strip():
        errors["name"] = "required"

    subject = data.get("subject")
    if not isinstance(subject, str) or not subject.strip():
        errors["subject"] = "required"

    fields = {
        "description": data.get("description", ""),
        "html_body": data.get("html_body", ""),
        "text_body": data.get("text_body", ""),
        "markdown_body": data.get("markdown_body", ""),
    }
    for field_name, value in fields.items():
        if not isinstance(value, str):
            errors[field_name] = "must_be_string"

    category = data.get("category", "")
    if category in (None, ""):
        category = ""
    elif not isinstance(category, str) or not category.strip():
        errors["category"] = "must_be_non_empty_string"
    else:
        category = category.strip()

    required_context = data.get("required_context", [])
    if required_context in (None, ""):
        required_context = []
    elif not isinstance(required_context, list):
        errors["required_context"] = "must_be_list"

    example_context = data.get("example_context", {})
    if example_context in (None, ""):
        example_context = {}
    elif not isinstance(example_context, dict):
        errors["example_context"] = "must_be_object"

    is_active = data.get("is_active", True)
    if not isinstance(is_active, bool):
        errors["is_active"] = "must_be_boolean"

    markdown_layout_context = data.get("markdown_layout_context", False)
    if not isinstance(markdown_layout_context, bool):
        errors["markdown_layout_context"] = "must_be_boolean"
    elif markdown_layout_context and (
        not isinstance(fields["markdown_body"], str)
        or not fields["markdown_body"].strip()
    ):
        errors["markdown_layout_context"] = "requires_markdown_body"

    default_sender_id = data.get("default_sender_id", "")
    if default_sender_id in (None, ""):
        default_sender_id = ""
    elif not isinstance(default_sender_id, str) or not default_sender_id.strip():
        errors["default_sender_id"] = "must_be_non_empty_string"
    else:
        try:
            default_sender_id = default_sender_id.strip()
            validate_slug(default_sender_id)
        except ValidationError:
            errors["default_sender_id"] = "invalid"

    if errors:
        raise ApiValidationError(errors)

    return {
        "name": name.strip(),
        "subject": subject.strip(),
        "description": fields["description"].strip(),
        "html_body": fields["html_body"],
        "text_body": fields["text_body"],
        "markdown_body": fields["markdown_body"],
        "markdown_layout_context": markdown_layout_context,
        "category": category,
        "required_context": required_context,
        "example_context": example_context,
        "default_sender_id": default_sender_id,
        "is_transactional": True,
        "is_active": is_active,
    }


def get_transactional_template_for_client(template_key, authenticated_client):
    template = (
        EmailTemplate.objects.filter(
            client=authenticated_client,
            key=template_key,
            is_transactional=True,
        )
        .annotate(_latest_version=Max("versions__version"))
        .first()
    )
    if template is None:
        raise ApiValidationError({"template_key": "not_found"}, status_code=404)
    template.client = authenticated_client
    return template_payload(template)


def list_transactional_templates_for_client(authenticated_client):
    templates = (
        EmailTemplate.objects.filter(
            client=authenticated_client,
            is_transactional=True,
        )
        .annotate(_latest_version=Max("versions__version"))
        .order_by("key")
    )
    items = []
    for template in templates:
        template.client = authenticated_client
        items.append(template_payload(template))
    return {"templates": items}


@transaction.atomic
def upsert_transactional_template_for_client(template_key, data, authenticated_client):
    defaults = validate_transactional_template_payload(data, template_key)
    configured_sender_ids = {
        sender.get("id")
        for sender in authenticated_client.sender_emails or []
        if isinstance(sender, dict)
    }
    if (
        defaults["default_sender_id"]
        and defaults["default_sender_id"] not in configured_sender_ids
    ):
        raise ApiValidationError({"default_sender_id": "not_configured"})
    template, created = EmailTemplate.objects.update_or_create(
        client=authenticated_client,
        key=template_key,
        defaults=defaults,
    )
    return {
        "template": template_payload(template),
        "created": created,
    }


def validate_contact_scope(data, authenticated_client, *, require_email=True, require_client=True):
    errors = {}

    email = data.get("email")
    if require_email:
        if not isinstance(email, str) or not email.strip():
            errors["email"] = "required"
        else:
            try:
                validate_email(email.strip())
            except ValidationError:
                errors["email"] = "invalid"

    audience_slug = data.get("audience")
    if not isinstance(audience_slug, str) or not audience_slug.strip():
        errors["audience"] = "required"

    client_slug = data.get("client")
    if require_client and (not isinstance(client_slug, str) or not client_slug.strip()):
        errors["client"] = "required"
    elif isinstance(client_slug, str) and client_slug.strip() != authenticated_client.slug:
        errors["client"] = "forbidden"

    audience = None
    if "audience" not in errors:
        audience = Audience.objects.filter(
            organization=authenticated_client.organization,
            slug=audience_slug.strip(),
        ).first()
        if audience is None:
            errors["audience"] = "not_found"

    if errors:
        status_code = 403 if "forbidden" in errors.values() else 400
        raise ApiValidationError(errors, status_code=status_code)

    scoped_email = email.strip() if isinstance(email, str) else ""
    return ScopedRequest(email=scoped_email, audience=audience, client=authenticated_client)


def validate_tags(value):
    if value in (None, ""):
        return []
    if not isinstance(value, list):
        raise ApiValidationError({"tags": "must_be_list"})

    tags = []
    for tag in value:
        if not isinstance(tag, str) or not tag.strip():
            raise ApiValidationError({"tags": "must_be_non_empty_strings"})
        tags.append(tag.strip())
    return tags


def validate_tag_slug(value):
    if not isinstance(value, str) or not value.strip():
        raise ApiValidationError({"tag": "required"})
    tag_slug = normalize_tag_slug(value)
    if not tag_slug:
        raise ApiValidationError({"tag": "invalid"})
    return tag_slug


def validate_status(value, *, default=SubscriptionStatus.PENDING):
    if value in (None, ""):
        return default
    valid_statuses = {choice.value for choice in SubscriptionStatus}
    if value not in valid_statuses:
        raise ApiValidationError({"status": "invalid"})
    return value


def validate_bool(value, field, *, default=None):
    if value is None:
        if default is None:
            raise ApiValidationError({field: "required"})
        return default
    if not isinstance(value, bool):
        raise ApiValidationError({field: "must_be_boolean"})
    return value


def validate_timestamp(value, field, *, default_now=False):
    if value in (None, ""):
        return timezone.now() if default_now else None
    if not isinstance(value, str):
        raise ApiValidationError({field: "must_be_iso_datetime"})
    parsed = parse_datetime(value)
    if parsed is None:
        raise ApiValidationError({field: "must_be_iso_datetime"})
    if timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed, timezone=timezone.get_current_timezone())
    return parsed


def validate_email_validation_status(value):
    if value in (None, ""):
        return EmailValidationStatus.UNKNOWN
    valid_statuses = {choice.value for choice in EmailValidationStatus}
    if value not in valid_statuses:
        raise ApiValidationError({"email_validation.status": "invalid"})
    return value


def validate_reason(value, field):
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ApiValidationError({field: "must_be_string"})
    return value.strip()


def contact_tags_payload(contact, audience):
    return sorted(
        ContactTag.objects.filter(contact=contact, tag__audience=audience).values_list("tag__slug", flat=True)
    )


def subscription_payload(subscription):
    if subscription is None:
        return {
            "subscribed": False,
            "status": None,
            "verified": False,
            "verified_at": None,
            "unsubscribed_at": None,
            "unsubscribe_reason": "",
        }

    return {
        "subscribed": subscription.status == SubscriptionStatus.SUBSCRIBED,
        "status": subscription.status,
        "verified": subscription.verified_at is not None,
        "verified_at": isoformat(subscription.verified_at),
        "unsubscribed_at": isoformat(subscription.unsubscribed_at),
        "unsubscribe_reason": subscription.unsubscribe_reason,
    }


def email_validation_payload(contact):
    if contact is None:
        return {
            "status": "unknown",
            "reason": "",
            "validated_at": None,
        }
    return {
        "status": contact.email_validation_status,
        "reason": contact.email_validation_reason,
        "validated_at": isoformat(contact.email_validated_at),
    }


def contact_status_payload(contact, audience, client, *, exists=True, requested_email=""):
    audience_subscription = None
    client_subscription = None
    if contact is not None:
        audience_subscription = Subscription.objects.filter(
            contact=contact,
            audience=audience,
            client__isnull=True,
        ).first()
        client_subscription = Subscription.objects.filter(
            contact=contact,
            audience=audience,
            client=client,
        ).first()

    visible = exists and contact is not None and client_subscription is not None
    if not visible:
        return {
            "contact_id": None,
            "email": normalize_email(requested_email or contact.email if contact else requested_email),
            "exists": False,
            "verified": False,
            "verified_at": None,
            "email_validation": email_validation_payload(None),
            "global_unsubscribed": False,
            "hard_bounced": False,
            "complained": False,
            "audience": {
                "slug": audience.slug,
                **subscription_payload(None),
            },
            "client": {
                "slug": client.slug,
                **subscription_payload(None),
            },
            "can_send_marketing": False,
            "can_send_transactional": False,
        }

    return {
        "contact_id": contact.id,
        "email": contact.normalized_email,
        "exists": True,
        "verified": contact.verified_at is not None,
        "verified_at": isoformat(contact.verified_at),
        "email_validation": email_validation_payload(contact),
        "global_unsubscribed": contact.global_unsubscribed_at is not None,
        "hard_bounced": contact.hard_bounced_at is not None,
        "complained": contact.complained_at is not None,
        "audience": {
            "slug": audience.slug,
            **subscription_payload(audience_subscription),
        },
        "client": {
            "slug": client.slug,
            **subscription_payload(client_subscription),
        },
        "can_send_marketing": is_verified_for_marketing(contact, audience_subscription, client_subscription)
        and is_marketing_email_allowed(contact, audience, client),
        "can_send_transactional": is_transactional_email_allowed(contact),
    }


def contact_payload(contact, audience, client, *, requested_email=""):
    return contact_status_payload(contact, audience, client, requested_email=requested_email) | {
        "tags": contact_tags_payload(contact, audience),
    }


def normalize_category_tag(value, field="tag"):
    if not isinstance(value, str) or not value.strip():
        raise ApiValidationError({field: "required"})
    tag = value.strip()
    try:
        validate_slug(tag)
    except ValidationError as exc:
        raise ApiValidationError({field: "invalid"}) from exc
    return tag


def category_label_for_tag(tag):
    return tag.replace("-", " ").title()


def category_tag_list(value):
    if value in (None, ""):
        return []
    if isinstance(value, str):
        raw_tags = value.split(",")
    elif isinstance(value, list):
        raw_tags = value
    else:
        raise ApiValidationError({"category_tags": "invalid"})
    return [normalize_category_tag(tag, "category_tags") for tag in raw_tags if str(tag).strip()]


def category_preference_payload(preference, tag):
    if preference is None:
        return {
            "tag": tag,
            "label": category_label_for_tag(tag),
            "enabled": True,
        }
    return {
        "tag": preference.tag,
        "label": preference.label or category_label_for_tag(preference.tag),
        "enabled": preference.enabled,
    }


def validate_optional_category(value):
    """Return the canonical category for a request, or None when absent.

    Without ``category`` the subscribe/unsubscribe endpoints keep their
    historical behavior exactly.
    """
    if value in (None, ""):
        return None
    return validate_canonical_category(value)


def apply_canonical_category_preference(contact, audience, client, category, *, enabled, reason):
    """Enable or disable the canonical CategoryPreference tag for one scope.

    The canonical category name is stored as the preference tag, so send-time
    suppression keeps working through the same tag path.
    """
    preference, _ = CategoryPreference.objects.update_or_create(
        contact=contact,
        audience=audience,
        client=client,
        tag=category,
        defaults={
            "label": category_label(category),
            "enabled": enabled,
            "updated_reason": (reason or "")[:255],
        },
    )
    return preference


def preferences_suppression_payload(contact):
    if contact is None:
        return {
            "global_unsubscribed": False,
            "suppressed": False,
            "suppression_reasons": [],
        }
    reasons = []
    if contact.global_unsubscribed_at is not None:
        reasons.append("global_unsubscribed")
    if contact.hard_bounced_at is not None:
        reasons.append("hard_bounce")
    if contact.complained_at is not None:
        reasons.append("complaint")
    return {
        "global_unsubscribed": contact.global_unsubscribed_at is not None,
        "suppressed": bool(reasons),
        "suppression_reasons": reasons,
    }


def contact_preferences_payload(email, scope, contact, preferences, unsubscribed, requested_tags):
    return {
        "email": email,
        "audience": scope.audience.slug,
        "client": scope.client.slug,
        "categories": [
            category_preference_payload(preferences.get(tag), tag)
            for tag in requested_tags or sorted(preferences)
        ],
        **preferences_suppression_payload(contact),
        "audience_unsubscribed": None in unsubscribed,
        "client_unsubscribed": scope.client.id in unsubscribed,
    }


def contact_preferences_for_emails(emails, scope, requested_tags):
    # Global suppression applies even without a subscription in this scope.
    contacts = Contact.objects.only(
        "normalized_email", "global_unsubscribed_at", "hard_bounced_at", "complained_at"
    ).in_bulk(emails, field_name="normalized_email")
    contact_ids = [contact.pk for contact in contacts.values()]
    preferences = CategoryPreference.objects.filter(
        contact_id__in=contact_ids, audience=scope.audience, client=scope.client
    ).order_by()
    if requested_tags:
        preferences = preferences.filter(tag__in=requested_tags)

    preferences_by_contact = defaultdict(dict)
    for preference in preferences:
        preferences_by_contact[preference.contact_id][preference.tag] = preference

    # Audience-wide unsubscribes also apply without a calling-client row.
    unsubscribed_by_contact = defaultdict(set)
    for contact_id, client_id in Subscription.objects.filter(
        Q(client__isnull=True) | Q(client=scope.client),
        contact_id__in=contact_ids,
        audience=scope.audience,
        status=SubscriptionStatus.UNSUBSCRIBED,
    ).order_by().values_list("contact_id", "client_id"):
        unsubscribed_by_contact[contact_id].add(client_id)

    results = []
    for email in emails:
        contact = contacts.get(email)
        contact_id = contact.pk if contact else None
        results.append(contact_preferences_payload(
            email, scope, contact, preferences_by_contact[contact_id],
            unsubscribed_by_contact[contact_id], requested_tags,
        ))
    return results


def get_contact_preferences_for_client(data, authenticated_client):
    scope = validate_contact_scope(data, authenticated_client)
    requested_tags = category_tag_list(data.get("category_tags"))
    return contact_preferences_for_emails([normalize_email(scope.email)], scope, requested_tags)[0]


def get_contact_preferences_batch_for_client(data, authenticated_client):
    scope = validate_contact_scope(data, authenticated_client, require_email=False)
    raw_emails = data.get("emails")
    if not isinstance(raw_emails, list) or not 1 <= len(raw_emails) <= CONTACT_PREFERENCE_BATCH_MAX_EMAILS:
        raise ApiValidationError({"emails": "must_contain_1_to_100_addresses"})
    raw_tags = data.get("category_tags", ["newsletter"])
    if (
        not isinstance(raw_tags, list)
        or not 1 <= len(raw_tags) <= CONTACT_PREFERENCE_BATCH_MAX_TAGS
        or any(not isinstance(tag, str) or not 1 <= len(tag.strip()) <= 80 for tag in raw_tags)
    ):
        raise ApiValidationError({"category_tags": "must_contain_1_to_20_tags_of_at_most_80_characters"})
    requested_tags = category_tag_list(raw_tags)

    emails = []
    for index, email in enumerate(raw_emails):
        try:
            if not isinstance(email, str):
                raise ValidationError("Invalid address")
            validate_email(email.strip())
        except ValidationError as exc:
            raise ApiValidationError({f"emails.{index}": "invalid"}) from exc
        emails.append(normalize_email(email))

    return {"results": contact_preferences_for_emails(emails, scope, requested_tags)}


def validate_category_preference_input(data):
    categories = data.get("categories")
    if not isinstance(categories, list):
        raise ApiValidationError({"categories": "must_be_list"})
    parsed = []
    for index, item in enumerate(categories):
        if not isinstance(item, dict):
            raise ApiValidationError({f"categories.{index}": "must_be_object"})
        tag = normalize_category_tag(item.get("tag"), f"categories.{index}.tag")
        enabled = item.get("enabled")
        if not isinstance(enabled, bool):
            raise ApiValidationError({f"categories.{index}.enabled": "must_be_boolean"})
        label = item.get("label", "")
        if label is None:
            label = ""
        if not isinstance(label, str):
            raise ApiValidationError({f"categories.{index}.label": "must_be_string"})
        parsed.append(
            {
                "tag": tag,
                "enabled": enabled,
                "label": label.strip(),
            }
        )
    return parsed


@transaction.atomic
def update_contact_preferences_for_client(data, authenticated_client):
    scope = validate_contact_scope(data, authenticated_client)
    categories = validate_category_preference_input(data)
    contact, _ = upsert_contact(scope.email)
    suppression = preferences_suppression_payload(contact)
    if suppression["suppressed"] and any(category["enabled"] for category in categories):
        raise ApiValidationError(
            {"categories": "suppressed_contact_cannot_be_enabled"},
            status_code=409,
        )

    for category in categories:
        CategoryPreference.objects.update_or_create(
            contact=contact,
            audience=scope.audience,
            client=scope.client,
            tag=category["tag"],
            defaults={
                "label": category["label"],
                "enabled": category["enabled"],
                "updated_reason": data.get("reason", "") if isinstance(data.get("reason", ""), str) else "",
            },
        )
    return get_contact_preferences_for_client(
        {
            "email": scope.email,
            "audience": scope.audience.slug,
            "client": scope.client.slug,
            "category_tags": [category["tag"] for category in categories],
        },
        authenticated_client,
    )


def apply_validation_input(contact, data):
    validation = data.get("email_validation")
    if validation in (None, ""):
        return []
    if not isinstance(validation, dict):
        raise ApiValidationError({"email_validation": "must_be_object"})

    status = validate_email_validation_status(validation.get("status"))
    reason = validate_reason(validation.get("reason"), "email_validation.reason")
    if "validated_at" in validation:
        validated_at = validate_timestamp(validation.get("validated_at"), "email_validation.validated_at")
    elif status == EmailValidationStatus.UNKNOWN:
        validated_at = None
    elif contact.email_validation_status == status and contact.email_validation_reason == reason:
        validated_at = contact.email_validated_at or timezone.now()
    else:
        validated_at = timezone.now()

    updates = []
    for field, value in {
        "email_validation_status": status,
        "email_validation_reason": reason,
        "email_validated_at": validated_at,
    }.items():
        if getattr(contact, field) != value:
            setattr(contact, field, value)
            updates.append(field)
    return updates


def apply_suppression_input(contact, data, *, allow_clear=False):
    suppression = data.get("suppression")
    if suppression in (None, ""):
        return []
    if not isinstance(suppression, dict):
        raise ApiValidationError({"suppression": "must_be_object"})

    now = timezone.now()
    updates = []
    for payload_key, field_name in {
        "global_unsubscribed": "global_unsubscribed_at",
        "hard_bounced": "hard_bounced_at",
        "complained": "complained_at",
    }.items():
        if payload_key not in suppression:
            continue
        is_enabled = validate_bool(suppression.get(payload_key), f"suppression.{payload_key}")
        if not is_enabled and not allow_clear:
            continue
        value = now if is_enabled else None
        if is_enabled != (getattr(contact, field_name) is not None):
            setattr(contact, field_name, value)
            updates.append(field_name)
    return updates


@transaction.atomic
def upsert_contact_for_client(data, authenticated_client):
    scope = validate_contact_scope(data, authenticated_client)
    tags = validate_tags(data.get("tags"))
    raw_status = data.get("status")
    status = None if raw_status in (None, "") else validate_status(raw_status)
    verified = data.get("verified", False)
    if not isinstance(verified, bool):
        raise ApiValidationError({"verified": "must_be_boolean"})

    contact, _ = upsert_contact(scope.email)
    contact_updates = apply_validation_input(contact, data)
    contact_updates.extend(apply_suppression_input(contact, data, allow_clear=False))
    if contact_updates:
        contact_updates.append("updated_at")
        contact.save(update_fields=sorted(set(contact_updates)))

    # upsert_contact locks the contact for this transaction. Never infer
    # subscription intent from a verification update or a list upload.
    if status is not None:
        now = timezone.now()
        subscription, created = Subscription.objects.select_for_update().get_or_create(
            contact=contact,
            audience=scope.audience,
            client=scope.client,
            defaults={
                "status": status,
                "verified_at": now if verified and status == SubscriptionStatus.SUBSCRIBED else None,
                "unsubscribed_at": now if status == SubscriptionStatus.UNSUBSCRIBED else None,
            },
        )
        if not created and subscription.status != SubscriptionStatus.UNSUBSCRIBED:
            if status == SubscriptionStatus.UNSUBSCRIBED:
                subscription.status = status
                subscription.unsubscribed_at = now
                subscription.save(update_fields=["status", "unsubscribed_at", "updated_at"])
    if verified and status in (None, SubscriptionStatus.SUBSCRIBED):
        # Verification may enrich an existing active membership only.
        now = timezone.now()
        Subscription.objects.filter(
            contact=contact, audience=scope.audience, client=scope.client,
            status=SubscriptionStatus.SUBSCRIBED, verified_at__isnull=True,
        ).update(verified_at=now, updated_at=now)

    for tag_name in tags:
        assign_tag(contact, scope.audience, tag_name)

    return contact_payload(contact, scope.audience, scope.client, requested_email=scope.email)


def get_contact_status_for_client(data, authenticated_client):
    scope = validate_contact_scope(data, authenticated_client)
    contact = Contact.objects.filter(normalized_email=normalize_email(scope.email)).first()
    return contact_status_payload(contact, scope.audience, scope.client, requested_email=scope.email)


def contact_has_scoped_relationship(contact, scope):
    return (
        Subscription.objects.filter(contact=contact, audience=scope.audience, client=scope.client).exists()
        or CategoryPreference.objects.filter(contact=contact, audience=scope.audience, client=scope.client).exists()
        or ContactSourceMetadata.objects.filter(contact=contact, audience=scope.audience, client=scope.client).exists()
        or RecipientListMember.objects.filter(
            contact=contact,
            recipient_list__audience=scope.audience,
            recipient_list__client=scope.client,
        ).exists()
        or CampaignRecipient.objects.filter(
            contact=contact,
            campaign__audience=scope.audience,
            campaign__client=scope.client,
        ).exists()
        or TransactionalMessage.objects.filter(contact=contact, client=scope.client).exists()
        or EmailEvent.objects.filter(contact=contact, audience=scope.audience, client=scope.client).exists()
        or CmpCallback.objects.filter(contact=contact, audience=scope.audience, client=scope.client).exists()
    )


def empty_erasure_counts():
    return {
        "subscriptions_deleted": 0,
        "category_preferences_deleted": 0,
        "contact_tags_deleted": 0,
        "source_metadata_deleted": 0,
        "recipient_list_members_deleted": 0,
        "transactional_messages_anonymized": 0,
        "campaign_recipients_anonymized": 0,
        "email_events_anonymized": 0,
        "cmp_callbacks_anonymized": 0,
    }


def delete_count(result):
    deleted_count, _ = result
    return deleted_count


def _lock_contact_children_for_erase(contact):
    """Take the child row locks an erase will update, before the Contact lock.

    Lock order contract for contact rows: child rows first, Contact last.
    Every other writer already follows it -- SES webhook correlation locks
    the ``TransactionalMessage``/``CampaignRecipient`` row and only later
    updates the contact (hard bounce/complaint), the transactional sender
    locks the message row and its committed ``EmailEvent`` insert takes
    ``FOR KEY SHARE`` on the contact, tracking locks Campaign then recipient.
    Erasing parent-first held ``FOR UPDATE`` on the contact and waited for a
    child row while the provider-events worker held that child row and
    waited on the contact -- the 2026-10-27 provider-events-worker deadlock.

    Within each table the rows are locked in id order (matching the bulk
    transactional retry), ``EmailEvent`` before the message tables so a
    webhook redelivery holding the ``provider_event_id`` dedup lock cannot
    close a cycle, and ``FOR NO KEY UPDATE`` because erasure only touches
    non-key columns.
    """
    for model in (EmailEvent, TransactionalMessage, CampaignRecipient):
        list(
            model.objects.select_for_update(no_key=True, of=("self",))
            .filter(contact=contact)
            .order_by("id")
            .values_list("pk", flat=True)
        )


@transaction.atomic
def erase_contact_for_client(data, authenticated_client):
    scope = validate_contact_scope(data, authenticated_client)
    normalized_email = normalize_email(scope.email)
    # Located without a lock: the row locks are taken child-first below, in
    # the order every other contact writer uses (see
    # _lock_contact_children_for_erase).
    contact = Contact.objects.filter(normalized_email=normalized_email).first()
    if contact is None:
        return {
            "email": normalized_email,
            "erased": False,
            "contact_id": None,
            "counts": empty_erasure_counts(),
        }

    if not contact_has_scoped_relationship(contact, scope):
        return {
            "email": normalized_email,
            "erased": False,
            "contact_id": None,
            "counts": empty_erasure_counts(),
        }

    _lock_contact_children_for_erase(contact)

    # The parent lock comes last. normalized_email only changes when a
    # concurrent erase wins the race, in which case the contact is already
    # anonymous and there is nothing left to erase.
    contact = Contact.objects.select_for_update().filter(
        pk=contact.pk, normalized_email=normalized_email
    ).first()
    if contact is None:
        return {
            "email": normalized_email,
            "erased": False,
            "contact_id": None,
            "counts": empty_erasure_counts(),
        }

    now = timezone.now()
    erased_email = f"erased-contact-{contact.id}@erased.invalid"
    counts = empty_erasure_counts()

    counts["subscriptions_deleted"] = delete_count(Subscription.objects.filter(contact=contact).delete())
    counts["category_preferences_deleted"] = delete_count(CategoryPreference.objects.filter(contact=contact).delete())
    counts["contact_tags_deleted"] = delete_count(ContactTag.objects.filter(contact=contact).delete())
    counts["source_metadata_deleted"] = delete_count(ContactSourceMetadata.objects.filter(contact=contact).delete())
    counts["recipient_list_members_deleted"] = delete_count(RecipientListMember.objects.filter(contact=contact).delete())
    counts["transactional_messages_anonymized"] = TransactionalMessage.objects.filter(contact=contact).update(
        email=erased_email,
        context={},
        metadata={"erased": True},
        updated_at=now,
    )
    counts["campaign_recipients_anonymized"] = CampaignRecipient.objects.filter(contact=contact).update(
        email=erased_email,
        updated_at=now,
    )
    counts["email_events_anonymized"] = EmailEvent.objects.filter(contact=contact).update(
        metadata={"erased": True},
    )
    counts["cmp_callbacks_anonymized"] = CmpCallback.objects.filter(contact=contact).update(
        payload={"erased": True},
        updated_at=now,
    )

    contact.email = erased_email
    contact.normalized_email = erased_email
    contact.verified_at = None
    contact.email_validation_status = EmailValidationStatus.UNKNOWN
    contact.email_validation_reason = ""
    contact.email_validated_at = None
    contact.global_unsubscribed_at = None
    contact.hard_bounced_at = None
    contact.complained_at = None
    contact.save(
        update_fields=[
            "email",
            "normalized_email",
            "verified_at",
            "email_validation_status",
            "email_validation_reason",
            "email_validated_at",
            "global_unsubscribed_at",
            "hard_bounced_at",
            "complained_at",
            "updated_at",
        ]
    )

    return {
        "email": normalized_email,
        "erased": True,
        "contact_id": contact.id,
        "counts": counts,
    }


@transaction.atomic
def subscribe_for_client(data, authenticated_client):
    scope = validate_contact_scope(data, authenticated_client)
    tags = validate_tags(data.get("tags"))
    category = validate_optional_category(data.get("category"))
    contact, _ = upsert_contact(scope.email)
    was_unsubscribed = Subscription.objects.select_for_update().filter(
        contact=contact, audience=scope.audience, client=scope.client,
        status=SubscriptionStatus.UNSUBSCRIBED,
    ).exists()
    subscribe_contact(contact, scope.audience, scope.client)
    if was_unsubscribed:
        event = EmailEvent.objects.create(
            contact=contact, client=scope.client, audience=scope.audience,
            event_type=EmailEventType.SUBSCRIBE, metadata={"source": "api"},
        )
        emit_cmp_contact_event(event)
        emit_client_callback(event)

    if category is not None:
        apply_canonical_category_preference(
            contact,
            scope.audience,
            scope.client,
            category,
            enabled=True,
            reason="subscribe",
        )

    for tag_name in tags:
        assign_tag(contact, scope.audience, tag_name)

    return contact_payload(contact, scope.audience, scope.client, requested_email=scope.email)


@transaction.atomic
def unsubscribe_for_client(data, authenticated_client):
    scope_name = data.get("scope")
    if scope_name not in {"client", "audience", "global"}:
        raise ApiValidationError({"scope": "invalid"})

    scope = validate_contact_scope(data, authenticated_client)
    reason = data.get("reason", "")
    if reason is not None and not isinstance(reason, str):
        raise ApiValidationError({"reason": "must_be_string"})
    category = validate_optional_category(data.get("category"))
    if category == TRANSACTIONAL_CATEGORY:
        raise ApiValidationError({"category": "transactional_cannot_be_disabled"})

    contact, _ = upsert_contact(scope.email)
    reason = reason or ""

    if scope_name == "global":
        contact.global_unsubscribed_at = contact.global_unsubscribed_at or timezone.now()
        contact.save(update_fields=["global_unsubscribed_at", "updated_at"])
    elif scope_name == "audience":
        unsubscribe_contact(contact, scope.audience, reason=reason)
    else:
        unsubscribe_contact(contact, scope.audience, scope.client, reason=reason)

    if category is not None:
        apply_canonical_category_preference(
            contact,
            scope.audience,
            scope.client,
            category,
            enabled=False,
            reason=reason or "unsubscribe",
        )

    return contact_status_payload(contact, scope.audience, scope.client, requested_email=scope.email) | {
        "scope": scope_name
    }


def validate_existing_contact_scope(contact_id, data, authenticated_client):
    scope = validate_contact_scope(data, authenticated_client, require_email=False)
    contact = Contact.objects.filter(id=contact_id).first()
    if contact is None:
        raise ApiValidationError({"contact_id": "not_found"}, status_code=404)

    has_client_subscription = Subscription.objects.filter(
        contact=contact,
        audience=scope.audience,
        client=scope.client,
    ).exists()
    if not has_client_subscription:
        raise ApiValidationError({"contact_id": "not_found"}, status_code=404)
    return contact, scope


@transaction.atomic
def replace_contact_tags_for_client(contact_id, data, authenticated_client):
    contact, scope = validate_existing_contact_scope(contact_id, data, authenticated_client)
    tag_names = validate_tags(data.get("tags"))
    desired_slugs = {normalize_tag_slug(tag_name) for tag_name in tag_names}
    desired_slugs.discard("")

    existing = ContactTag.objects.filter(contact=contact, tag__audience=scope.audience)
    existing.exclude(tag__slug__in=desired_slugs).delete()
    for tag_name in tag_names:
        assign_tag(contact, scope.audience, tag_name)

    return contact_payload(contact, scope.audience, scope.client, requested_email=contact.email)


@transaction.atomic
def add_contact_tag_for_client(contact_id, tag_slug, data, authenticated_client):
    contact, scope = validate_existing_contact_scope(contact_id, data, authenticated_client)
    tag_slug = validate_tag_slug(tag_slug)
    assign_tag(contact, scope.audience, tag_slug, slug=tag_slug)
    return contact_payload(contact, scope.audience, scope.client, requested_email=contact.email)


@transaction.atomic
def remove_contact_tag_for_client(contact_id, tag_slug, data, authenticated_client):
    contact, scope = validate_existing_contact_scope(contact_id, data, authenticated_client)
    tag_slug = validate_tag_slug(tag_slug)
    ContactTag.objects.filter(contact=contact, tag__audience=scope.audience, tag__slug=tag_slug).delete()
    return contact_payload(contact, scope.audience, scope.client, requested_email=contact.email)


@transaction.atomic
def update_contact_verification_for_client(contact_id, data, authenticated_client):
    contact, scope = validate_existing_contact_scope(contact_id, data, authenticated_client)
    verified = validate_bool(data.get("verified"), "verified")
    if verified and "verified_at" in data:
        verified_at = validate_timestamp(data.get("verified_at"), "verified_at", default_now=True)
    elif verified:
        verified_at = contact.verified_at or timezone.now()
    else:
        verified_at = None

    if contact.verified_at != verified_at:
        contact.verified_at = verified_at
        contact.save(update_fields=["verified_at", "updated_at"])

    subscription = Subscription.objects.get(contact=contact, audience=scope.audience, client=scope.client)
    subscription_verified_at = (
        verified_at if not verified or subscription.verified_at is None else subscription.verified_at
    )
    if subscription.verified_at != subscription_verified_at:
        Subscription.objects.filter(pk=subscription.pk).update(
            verified_at=subscription_verified_at,
            updated_at=timezone.now(),
        )
    return contact_payload(contact, scope.audience, scope.client, requested_email=contact.email)


@transaction.atomic
def update_contact_validation_for_client(contact_id, data, authenticated_client):
    contact, scope = validate_existing_contact_scope(contact_id, data, authenticated_client)
    status = validate_email_validation_status(data.get("status"))
    reason = validate_reason(data.get("reason"), "reason")
    if "validated_at" in data:
        validated_at = validate_timestamp(data.get("validated_at"), "validated_at")
    elif status == EmailValidationStatus.UNKNOWN:
        validated_at = None
    elif contact.email_validation_status == status and contact.email_validation_reason == reason:
        validated_at = contact.email_validated_at or timezone.now()
    else:
        validated_at = timezone.now()

    contact.email_validation_status = status
    contact.email_validation_reason = reason
    contact.email_validated_at = validated_at
    contact.save(
        update_fields=[
            "email_validation_status",
            "email_validation_reason",
            "email_validated_at",
            "updated_at",
        ]
    )
    return contact_payload(contact, scope.audience, scope.client, requested_email=contact.email)


@transaction.atomic
def update_contact_suppression_for_client(contact_id, data, authenticated_client):
    contact, scope = validate_existing_contact_scope(contact_id, data, authenticated_client)
    updates = apply_suppression_input(contact, {"suppression": data}, allow_clear=True)
    reason = validate_reason(data.get("reason"), "reason")
    if updates:
        contact.save(update_fields=sorted(set(updates + ["updated_at"])))
        event_map = {
            "global_unsubscribed_at": EmailEventType.UNSUBSCRIBE,
            "hard_bounced_at": EmailEventType.BOUNCE,
            "complained_at": EmailEventType.COMPLAINT,
        }
        for field in updates:
            if getattr(contact, field) is not None:
                event = EmailEvent.objects.create(
                    contact=contact,
                    client=scope.client,
                    audience=scope.audience,
                    event_type=event_map[field],
                    metadata={"source": "api", "reason": reason},
                )
                emit_cmp_contact_event(event)
                emit_client_callback(event)
            elif field == "global_unsubscribed_at":
                event = EmailEvent.objects.create(
                    contact=contact,
                    client=scope.client,
                    audience=scope.audience,
                    event_type=EmailEventType.SUBSCRIBE,
                    metadata={"source": "api", "reason": reason},
                )
                emit_cmp_contact_event(event)
                emit_client_callback(event)
    return contact_payload(contact, scope.audience, scope.client, requested_email=contact.email)


def validate_history_limit(value):
    if value in (None, ""):
        return 50
    try:
        limit = int(value)
    except (TypeError, ValueError) as exc:
        raise ApiValidationError({"limit": "must_be_integer"}) from exc
    if limit < 1 or limit > 100:
        raise ApiValidationError({"limit": "must_be_between_1_and_100"})
    return limit


def validate_cursor(value):
    if value in (None, ""):
        return None
    try:
        cursor = int(value)
    except (TypeError, ValueError) as exc:
        raise ApiValidationError({"cursor": "must_be_integer"}) from exc
    if cursor < 1:
        raise ApiValidationError({"cursor": "must_be_positive"})
    return cursor


def safe_metadata(metadata):
    if not isinstance(metadata, dict):
        return {}
    allowed = {"reason", "error", "scope", "ses_message_id", "bounce_type", "complaint_feedback_type", "source"}
    return {key: value for key, value in metadata.items() if key in allowed and value not in (None, "", [], {})}


def campaign_history_item(recipient):
    return {
        "type": "campaign_recipient",
        "id": recipient.id,
        "created_at": isoformat(recipient.created_at),
        "campaign": {
            "id": recipient.campaign_id,
            "subject": recipient.campaign.subject,
            "audience": recipient.campaign.audience.slug,
            "client": recipient.campaign.client.slug,
        },
        "email": recipient.email,
        "status": recipient.status,
        "skip_reason": recipient.skip_reason,
        "sent_at": isoformat(recipient.sent_at),
        "delivered_at": isoformat(recipient.delivered_at),
        "first_opened_at": isoformat(recipient.first_opened_at),
        "first_clicked_at": isoformat(recipient.first_clicked_at),
        "open_count": recipient.open_count,
        "click_count": recipient.click_count,
        "last_error": recipient.last_error,
    }


def transactional_history_item(message):
    return {
        "type": "transactional_message",
        "id": message.id,
        "created_at": isoformat(message.created_at),
        "client": message.client.slug,
        "email": message.email,
        "from_email": message.from_email_id,
        "from_email_address": message.from_email,
        "template_key": message.template_key,
        "status": message.status,
        "subject": message.subject,
        "sent_at": isoformat(message.sent_at),
        "delivered_at": isoformat(message.delivered_at),
        "first_opened_at": isoformat(message.first_opened_at),
        "first_clicked_at": isoformat(message.first_clicked_at),
        "open_count": message.open_count,
        "click_count": message.click_count,
        "last_error": message.last_error,
    }


def transactional_message_status_item(message):
    return transactional_history_item(message) | {
        "contact_id": message.contact_id,
        "idempotency_key": message.idempotency_key,
        "ses_message_id": message.ses_message_id,
        "updated_at": isoformat(message.updated_at),
    }


def event_history_item(event):
    return {
        "type": "email_event",
        "id": event.id,
        "created_at": isoformat(event.created_at),
        "event_type": event.event_type,
        "client": event.client.slug if event.client_id else None,
        "audience": event.audience.slug if event.audience_id else None,
        "campaign_id": event.campaign_id,
        "campaign_recipient_id": event.campaign_recipient_id,
        "transactional_message_id": event.transactional_message_id,
        "metadata": safe_metadata(event.metadata),
    }


def get_transactional_message_status_for_client(message_id, authenticated_client):
    message = (
        TransactionalMessage.objects.select_related("client", "contact")
        .filter(id=message_id, client=authenticated_client)
        .first()
    )
    if message is None:
        raise ApiValidationError({"message_id": "not_found"}, status_code=404)

    event_items = [
        event_history_item(event)
        for event in EmailEvent.objects.filter(transactional_message=message)
        .filter(Q(client=authenticated_client) | Q(client__isnull=True))
        .select_related("client", "audience")
        .order_by("-id")
    ]

    return {
        "message": transactional_message_status_item(message),
        "events": event_items,
    }


RECONCILIATION_MESSAGE_LIMIT = 1000

# TransactionalMessage.status mapped onto the reconciliation vocabulary the
# client packages understand. "sending" is in flight, so it is reported as
# "retrying"; a sent message that already has a delivery timestamp is
# reported as "delivered".
RECONCILIATION_STATUS_BY_MESSAGE_STATUS = {
    TransactionalMessageStatus.QUEUED: "queued",
    TransactionalMessageStatus.SENDING: "retrying",
    TransactionalMessageStatus.SENT: "sent",
    TransactionalMessageStatus.FAILED: "failed",
    TransactionalMessageStatus.SKIPPED: "suppressed",
    TransactionalMessageStatus.BOUNCED: "bounced",
    TransactionalMessageStatus.COMPLAINED: "complained",
    TransactionalMessageStatus.DUPLICATE_BLOCKED: "suppressed",
}


def validate_reconciliation_since(value):
    if not isinstance(value, str) or not value.strip():
        raise ApiValidationError({"since": "required"})
    parsed = parse_datetime(value.strip())
    if parsed is None:
        raise ApiValidationError({"since": "must_be_iso_datetime"})
    if timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed, timezone=timezone.get_current_timezone())
    return parsed


def reconciliation_reason_code(message):
    """A safe, pattern-checked reason code; never raw provider diagnostics."""
    metadata = message.metadata or {}
    if message.status == TransactionalMessageStatus.SKIPPED:
        reason = str(metadata.get("reason", ""))
        return reason if reason in SUPPRESSION_REASON_CODES else "suppressed"
    if message.status == TransactionalMessageStatus.DUPLICATE_BLOCKED:
        return "duplicate_blocked"
    if message.status == TransactionalMessageStatus.BOUNCED:
        return "hard_bounce"
    if message.status == TransactionalMessageStatus.COMPLAINED:
        return "complaint"
    if message.status == TransactionalMessageStatus.FAILED:
        return "send_failed"
    if message.status == TransactionalMessageStatus.SENT and (message.last_error or "") == "soft_bounce":
        return "soft_bounce"
    return ""


def reconciliation_message_item(message):
    status = RECONCILIATION_STATUS_BY_MESSAGE_STATUS[message.status]
    if message.status == TransactionalMessageStatus.SENT and message.delivered_at:
        status = "delivered"
    # Real template versions exist since R1.3; messages sent before a version
    # was recorded report 1, matching the send contract's fallback.
    return {
        "id": str(message.id),
        "client_reference": message.idempotency_key,
        "status": status,
        "template_key": message.template_key,
        "template_version": message.template_version if message.template_version is not None else 1,
        "reason_code": reconciliation_reason_code(message),
        "updated_at": isoformat(message.updated_at),
    }


def get_transactional_messages_since_for_client(raw_since, authenticated_client):
    since = validate_reconciliation_since(raw_since)
    messages = (
        TransactionalMessage.objects.filter(
            client=authenticated_client,
            idempotency_key__gt="",
            updated_at__gte=since,
        )
        .order_by("updated_at", "id")[:RECONCILIATION_MESSAGE_LIMIT]
    )
    return {"messages": [reconciliation_message_item(message) for message in messages]}


def get_contact_history_for_client(contact_id, data, authenticated_client):
    contact, scope = validate_existing_contact_scope(contact_id, data, authenticated_client)
    limit = validate_history_limit(data.get("limit"))
    cursor = validate_cursor(data.get("cursor"))

    campaign_items = [
        campaign_history_item(recipient)
        for recipient in CampaignRecipient.objects.filter(
            contact=contact,
            campaign__audience=scope.audience,
            campaign__client=scope.client,
        )
        .select_related("campaign", "campaign__audience", "campaign__client")
        .order_by("-created_at", "-id")[:limit]
    ]
    transactional_items = [
        transactional_history_item(message)
        for message in TransactionalMessage.objects.filter(contact=contact, client=scope.client)
        .select_related("client")
        .order_by("-created_at", "-id")[:limit]
    ]
    event_queryset = EmailEvent.objects.filter(contact=contact).filter(
        (Q(client=scope.client) | Q(client__isnull=True)) & (Q(audience=scope.audience) | Q(audience__isnull=True))
    )
    if cursor is not None:
        event_queryset = event_queryset.filter(id__lt=cursor)
    event_items = [
        event_history_item(event)
        for event in event_queryset.select_related("client", "audience").order_by("-id")[: limit + 1]
    ]
    next_cursor = None
    if len(event_items) > limit:
        next_cursor = event_items[limit - 1]["id"]
        event_items = event_items[:limit]

    return {
        "contact_id": contact.id,
        "email": contact.normalized_email,
        "audience": scope.audience.slug,
        "client": scope.client.slug,
        "campaign_recipients": campaign_items,
        "transactional_messages": transactional_items,
        "events": event_items,
        "next_cursor": str(next_cursor) if next_cursor else None,
    }


def isoformat(value):
    if value is None:
        return None
    return value.isoformat().replace("+00:00", "Z")
