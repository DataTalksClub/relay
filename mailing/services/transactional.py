from dataclasses import dataclass
from uuid import UUID, uuid4

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import IntegrityError, transaction

from mailing.enqueue import enqueue_transactional_email, enqueue_transactional_email_batch
from mailing.models import (
    Audience,
    CategoryPreference,
    Contact,
    EmailEvent,
    EmailEventType,
    EmailTemplate,
    RecipientList,
    Subscription,
    SubscriptionStatus,
    TransactionalCampaign,
    TransactionalMessage,
    TransactionalMessageStatus,
)
from mailing.queue_contracts import CONTRACT_VERSION, TRANSACTIONAL_EMAIL_CONTRACT, validate_transactional_email_message
from mailing.services.api import (
    ApiValidationError,
    apply_canonical_category_preference,
    category_preference_payload,
    isoformat,
    validate_contact_scope,
)
from mailing.services.categories import (
    TRANSACTIONAL_CATEGORY,
    is_canonical_category,
    subscription_confirm_url,
    validate_canonical_category,
)
from mailing.services.client_callbacks import emit_client_callback
from mailing.services.cmp_callbacks import emit_cmp_contact_event
from mailing.services.contacts import is_transactional_email_allowed, normalize_email, upsert_contact
from mailing.services.delivery_options import HEADER_NAME_RE as HEADER_NAME_RE
from mailing.services.delivery_options import MAX_CUSTOM_HEADERS as MAX_CUSTOM_HEADERS
from mailing.services.delivery_options import MAX_MESSAGE_PART_CONTENT_LENGTH as MAX_MESSAGE_PART_CONTENT_LENGTH
from mailing.services.delivery_options import MAX_MESSAGE_PARTS as MAX_MESSAGE_PARTS
from mailing.services.delivery_options import RESERVED_HEADERS as RESERVED_HEADERS
from mailing.services.delivery_options import delivery_option_metadata, validate_calendar_alternative_option
from mailing.services.delivery_options import parse_content_type as parse_content_type
from mailing.services.delivery_options import validate_headers as validate_headers
from mailing.services.delivery_options import validate_message_parts as validate_message_parts
from mailing.services.delivery_options import validate_optional_email_address as validate_optional_email_address
from mailing.services.delivery_options import validate_optional_email_addresses as validate_optional_email_addresses
from mailing.services.recipient_lists import (
    bulk_upsert_recipient_list_members_for_client,
    reconcile_recipient_list_for_client,
    validate_member_status,
    validate_metadata,
    validate_path_key,
)
from mailing.services.senders import normalize_sender_id, resolve_sender_email
from mailing.services.tokens import (
    issue_subscription_verification_token,
    read_subscription_verification_token,
    subscription_token_issued_at,
)
from mailing.services.transactional_catalog import validate_context_requirements
from mailing.services.transactional_versions import (
    preview_transactional_template,
    publish_transactional_template,
    render_source_message_fields,
    resolve_render_source,
    validate_markdown_layout_context,
    validate_preview_payload,
    validate_template_version_value,
    version_payload,
    versions_payload,
)


class TransactionalSendRejected(Exception):
    def __init__(self, payload, *, status_code=409):
        self.payload = payload
        self.status_code = status_code
        super().__init__("transactional_send_rejected")


@dataclass(frozen=True)
class TransactionalSendResult:
    message: TransactionalMessage
    idempotent_replay: bool
    enqueued: bool


@dataclass(frozen=True)
class RenderedTransactional:
    contact: object
    message: TransactionalMessage
    sender: object
    delivery_decision: dict
    idempotency_key: str


def resolve_transactional_send(data, authenticated_client):
    """Validate a transactional-send request and load its template.

    Shared verbatim by a real send and a ``dry_run`` send.
    """
    payload = validate_transactional_send_payload(data, authenticated_client)
    template = get_transactional_template(authenticated_client, payload["template_key"])
    return payload, template


def render_transactional_send(payload, template, authenticated_client):
    """Resolve the sender, upsert the contact, and render the message.

    Shared verbatim by a real send and a ``dry_run`` send. Returns an UNSAVED,
    fully rendered message plus the delivery decision. The only work special to a
    real send -- persisting the row, recording lifecycle events, and enqueuing
    provider work -- lives in :func:`send_transactional_email_for_client` and is
    skipped for a dry run.
    """
    source = resolve_render_source(template, payload["template_version"])
    validate_context_requirements(source.required_context, payload["context"])
    validate_markdown_layout_context(source, payload["context"])
    sender = resolve_sender_email(
        authenticated_client,
        sender_id_for_payload(payload, template),
    )
    idempotency_key = payload["idempotency_key"] or build_internal_idempotency_key()
    contact, _ = upsert_contact(payload["email"])
    delivery_decision = transactional_delivery_decision(contact, payload)
    message = build_transactional_message(
        client=authenticated_client,
        contact=contact,
        template=template,
        source=source,
        payload=payload,
        sender=sender,
        idempotency_key=idempotency_key,
        status=(
            TransactionalMessageStatus.QUEUED
            if delivery_decision["allowed"]
            else TransactionalMessageStatus.SKIPPED
        ),
        last_error="" if delivery_decision["allowed"] else delivery_decision["reason"],
    )
    return RenderedTransactional(contact, message, sender, delivery_decision, idempotency_key)


def send_transactional_email_for_client(data, authenticated_client):
    payload, template = resolve_transactional_send(data, authenticated_client)

    if payload["dry_run"]:
        return dry_run_response(render_transactional_send(payload, template, authenticated_client))

    existing = find_existing_message(authenticated_client, payload["idempotency_key"])
    if existing is not None:
        return response_payload(TransactionalSendResult(existing, idempotent_replay=True, enqueued=False))

    with transaction.atomic():
        rendered = render_transactional_send(payload, template, authenticated_client)
        message = rendered.message
        if rendered.delivery_decision["allowed"]:
            message.save()
            append_transactional_event(message, EmailEventType.QUEUED, {"template_key": template.key})
            queue_payload = build_transactional_queue_payload(message)
            transaction.on_commit(lambda: enqueue_transactional_email(queue_payload))

            return response_payload(TransactionalSendResult(message, idempotent_replay=False, enqueued=True))

        message.save()
        append_transactional_event(message, EmailEventType.SKIPPED, {"reason": message.last_error})

    raise TransactionalSendRejected(
        response_payload(TransactionalSendResult(message, idempotent_replay=False, enqueued=False))
        | {
            "error": {
                "code": "transactional_suppressed",
                "message": "Contact is hard-suppressed for transactional email.",
                "reason": message.last_error,
                "suppressed": True,
            }
        },
        status_code=409,
    )


def dry_run_response(rendered):
    """Build the response for a ``dry_run`` transactional send (e2e mimic of prod).

    A dry run exercises the exact prod send path -- same endpoint, same validate ->
    resolve -> render pipeline -- but stops before persisting a message row,
    recording lifecycle events, or enqueuing provider work, so nothing is sent.

    The response is a strict superset of the real send response: the same
    ``message``/``idempotent_replay``/``enqueued`` shape (with ``id``/``created_at``
    null because nothing is persisted) plus a ``rendered`` block and the delivery
    decision, so a caller can assert the rendered output -- and whether the real
    send would have delivered -- without a second request.
    """
    message = rendered.message
    return response_payload(TransactionalSendResult(message, idempotent_replay=False, enqueued=False)) | {
        "rendered": {
            "subject": message.subject,
            "html_body": message.html_body,
            "text_body": message.text_body,
        },
        "would_deliver": rendered.delivery_decision["allowed"],
        "delivery_decision": rendered.delivery_decision,
    }


def request_category_verification_for_client(data, authenticated_client, *, confirm_base_url=None):
    """Start the double opt-in flow for one canonical category.

    Validates the scope and category, fails closed unless the named
    transactional template exists and is owned by the authenticated client,
    then enqueues a verification message through that template. The message
    context carries a confirm_url built from ``confirm_base_url`` or
    ``SUBSCRIPTION_CONFIRM_BASE_URL`` plus an opaque signed token; the token
    itself is stateless, so no model or migration is involved. The raw token
    is returned only inside the message. Callers must not take
    ``confirm_base_url`` from a request body: it decides where the recipient
    is sent.
    """
    scope = validate_contact_scope(data, authenticated_client)
    category = validate_canonical_category(data.get("category"))
    if category == TRANSACTIONAL_CATEGORY:
        raise ApiValidationError({"category": "transactional_not_allowed"})

    template_key = data.get("template_key")
    if not isinstance(template_key, str) or not template_key.strip():
        raise ApiValidationError({"template_key": "required"})
    template = get_transactional_template(authenticated_client, template_key.strip())

    contact, _ = upsert_contact(scope.email)
    token = issue_subscription_verification_token(
        contact_id=contact.id,
        audience_id=scope.audience.id,
        client_id=scope.client.id,
        category=category,
    )
    send_transactional_email_for_client(
        {
            "email": scope.email,
            "template_key": template.key,
            "context": {
                "confirm_url": subscription_confirm_url(token, base=confirm_base_url),
                "verification_token": token,
                "category": category,
            },
            "audience": scope.audience.slug,
            "client": scope.client.slug,
            # The verification message is transactional and always deliverable.
            "category_tag": TRANSACTIONAL_CATEGORY,
        },
        authenticated_client,
    )
    return {
        "status": "verification_requested",
        "email": normalize_email(scope.email),
        "audience": scope.audience.slug,
        "client": scope.client.slug,
        "category": category,
        "template_key": template.key,
    }


def _reject_stale_subscription_token(contact, audience, client, category, issued_at):
    """Refuse confirmation when a newer suppression already exists.

    Stale tokens replayed after a newer client/audience unsubscribe or a
    disabled category preference are refused. Legacy tokens without an
    issued_at fail closed when any conflicting suppression exists. Audience
    and global opt-outs are never cleared here.
    """
    if contact.global_unsubscribed_at or contact.hard_bounced_at or contact.complained_at:
        raise ApiValidationError({"token": "invalid"})
    preference = CategoryPreference.objects.select_for_update().filter(
        contact=contact, audience=audience, client=client, tag=category,
    ).first()
    if preference is not None and not preference.enabled:
        if issued_at is None or preference.updated_at >= issued_at:
            raise ApiValidationError({"token": "invalid"})
    client_optout = Subscription.objects.select_for_update().filter(
        contact=contact, audience=audience, client=client,
        status=SubscriptionStatus.UNSUBSCRIBED,
    ).first()
    if client_optout is not None and (
        issued_at is None
        or client_optout.unsubscribed_at is None
        or client_optout.unsubscribed_at >= issued_at
    ):
        raise ApiValidationError({"token": "invalid"})
    audience_optout = Subscription.objects.select_for_update().filter(
        contact=contact, audience=audience, client__isnull=True,
        status=SubscriptionStatus.UNSUBSCRIBED,
    ).first()
    if audience_optout is not None and (
        issued_at is None
        or audience_optout.unsubscribed_at is None
        or audience_optout.unsubscribed_at >= issued_at
    ):
        raise ApiValidationError({"token": "invalid"})


def confirm_category_verification_for_client(data, authenticated_client):
    """Confirm a double opt-in token and enable the category preference.

    The token must be validly signed, unexpired, issued for the authenticated
    client, and never for the always-on transactional category. Confirmation
    is idempotent: repeating it returns the same enabled preference state.
    """
    payload = read_subscription_verification_token(data.get("token"))
    if payload is None or payload["client_id"] != authenticated_client.id:
        raise ApiValidationError({"token": "invalid"})
    if payload["category"] == TRANSACTIONAL_CATEGORY or not is_canonical_category(payload["category"]):
        raise ApiValidationError({"token": "invalid"})

    issued_at = subscription_token_issued_at(payload)
    with transaction.atomic():
        contact = Contact.objects.select_for_update().filter(id=payload["contact_id"]).first()
        audience = Audience.objects.filter(id=payload["audience_id"]).first()
        if contact is None or audience is None:
            raise ApiValidationError({"token": "invalid"})
        _reject_stale_subscription_token(
            contact, audience, authenticated_client, payload["category"], issued_at
        )
        preference = apply_canonical_category_preference(
            contact,
            audience,
            authenticated_client,
            payload["category"],
            enabled=True,
            reason="double_opt_in_confirm",
        )
    return {
        "email": contact.normalized_email,
        "audience": audience.slug,
        "client": authenticated_client.slug,
        "category": category_preference_payload(preference, payload["category"]),
    }


def send_transactional_email_to_recipient_list_for_client(list_key, data, authenticated_client):
    payload = validate_recipient_list_send_payload(data, authenticated_client)
    template = get_transactional_template(authenticated_client, payload["template_key"])
    source = resolve_render_source(template)
    sender = resolve_sender_email(
        authenticated_client,
        sender_id_for_payload(payload, template),
    )

    queued_message_ids = []
    skipped = []
    created_count = 0
    enqueued_count = 0
    skipped_count = 0
    idempotent_replay_count = 0
    member_sync_result = None

    with transaction.atomic():
        if payload["members"] is not None:
            member_sync_result = sync_recipient_list_members_for_send(list_key, payload, authenticated_client)

        recipient_list = (
            RecipientList.objects.select_related("client", "audience")
            .filter(
                client=authenticated_client,
                audience=payload["audience"],
                key=list_key,
            )
            .first()
        )
        if recipient_list is None:
            raise ApiValidationError({"list_key": "not_found"}, status_code=404)

        campaign, _ = TransactionalCampaign.objects.get_or_create(
            client=authenticated_client,
            idempotency_key=payload["idempotency_key"],
            defaults={"recipient_list": recipient_list, "template_key": template.key},
        )
        members = list(recipient_list.members.select_related("contact").filter(active=True).order_by("id"))
        member_contexts = [
            (member, recipient_list_member_context(payload["context"], member.metadata)) for member in members
        ]
        for _, context in member_contexts:
            validate_context_requirements(source.required_context, context)

        for member, context in member_contexts:
            idempotency_key = f"{payload['idempotency_key']}:{member.source_object_key}"
            existing = find_existing_message(authenticated_client, idempotency_key)
            if existing is not None:
                if existing.campaign_id is None:
                    existing.campaign = campaign
                    existing.save(update_fields=["campaign"])
                if existing.status == TransactionalMessageStatus.SKIPPED:
                    skipped.append(skipped_recipient_item(existing, member.source_object_key))
                idempotent_replay_count += 1
                continue

            message_payload = {
                "email": member.email,
                "template_key": template.key,
                "idempotency_key": idempotency_key,
                "context": context,
                "metadata": payload["metadata"]
                | {
                    "recipient_list_key": recipient_list.key,
                    "recipient_list_member_id": member.id,
                    "source_object_key": member.source_object_key,
                    "recipient_list_member_metadata": member.metadata,
                    "audience": recipient_list.audience.slug,
                },
                "from_email": payload["from_email"],
                "reply_to": payload["reply_to"],
                "cc": payload["cc"],
                "bcc": payload["bcc"],
                "headers": payload["headers"],
                "message_parts": payload["message_parts"],
            }

            delivery_decision = transactional_delivery_decision(member.contact, payload)
            if delivery_decision["allowed"]:
                message = create_transactional_message(
                    client=authenticated_client,
                    contact=member.contact,
                    template=template,
                    source=source,
                    payload=message_payload,
                    sender=sender,
                    idempotency_key=idempotency_key,
                    status=TransactionalMessageStatus.QUEUED,
                )
                message.campaign = campaign
                message.save(update_fields=["campaign"])
                append_transactional_event(
                    message,
                    EmailEventType.QUEUED,
                    {
                        "template_key": template.key,
                        "recipient_list_key": recipient_list.key,
                    },
                )
                queued_message_ids.append(message.id)
                created_count += 1
                enqueued_count += 1
                continue

            message = create_transactional_message(
                client=authenticated_client,
                contact=member.contact,
                template=template,
                source=source,
                payload=message_payload,
                sender=sender,
                idempotency_key=idempotency_key,
                status=TransactionalMessageStatus.SKIPPED,
                last_error=delivery_decision["reason"],
            )
            message.campaign = campaign
            message.save(update_fields=["campaign"])
            append_transactional_event(
                message,
                EmailEventType.SKIPPED,
                {
                    "reason": message.last_error,
                    "recipient_list_key": recipient_list.key,
                },
            )
            skipped.append(skipped_recipient_item(message, member.source_object_key))
            created_count += 1
            skipped_count += 1

        def enqueue_batch():
            enqueue_transactional_email_batch(
                queued_message_ids,
                list_key=recipient_list.key,
                template_key=template.key,
                client_id=authenticated_client.id,
            )

        if queued_message_ids:
            transaction.on_commit(enqueue_batch)

    response = {
        "campaign_id": campaign.id,
        "recipient_list": {
            "key": recipient_list.key,
            "active_member_count": recipient_list.active_member_count,
        },
        "template_key": template.key,
        "idempotency_key": payload["idempotency_key"],
        "created_count": created_count,
        "enqueued_count": enqueued_count,
        "skipped_count": skipped_count,
        "idempotent_replay_count": idempotent_replay_count,
        "skipped": skipped,
    }
    if member_sync_result is not None:
        response["member_sync"] = member_sync_result
    return response


def send_transactional_email_to_transient_recipient_list_for_client(data, authenticated_client):
    payload = validate_transient_recipient_list_send_payload(data, authenticated_client)
    template = get_transactional_template(authenticated_client, payload["template_key"])
    # An explicit template_version pins the batch to exactly that published
    # version (404 when it does not exist); without one, the latest published
    # version renders, as before.
    source = resolve_render_source(template, payload["template_version"])
    sender = resolve_sender_email(
        authenticated_client,
        sender_id_for_payload(payload, template),
    )

    active_members = [member for member in payload["members"] if member["active"]]
    member_contexts = [
        (member, recipient_list_member_context(payload["context"], member["metadata"]))
        for member in active_members
    ]
    for _, context in member_contexts:
        validate_context_requirements(source.required_context, context)

    queued_message_ids = []
    skipped = []
    created_count = 0
    enqueued_count = 0
    skipped_count = 0
    idempotent_replay_count = 0

    with transaction.atomic():
        for member, context in member_contexts:
            idempotency_key = f"{payload['idempotency_key']}:{member['source_object_key']}"
            existing = find_existing_message(authenticated_client, idempotency_key)
            if existing is not None:
                if existing.status == TransactionalMessageStatus.SKIPPED:
                    skipped.append(skipped_recipient_item(existing, member["source_object_key"]))
                idempotent_replay_count += 1
                continue

            # A send only needs the contact's identity and preferences. Updating
            # existing contacts would hold exclusive row locks until the entire
            # batch commits and block concurrent batches with shared recipients.
            contact, _ = Contact.objects.get_or_create(
                normalized_email=normalize_email(member["email"]),
                defaults={"email": member["email"]},
            )
            message_payload = {
                "email": member["email"],
                "template_key": template.key,
                "idempotency_key": idempotency_key,
                "context": context,
                "metadata": payload["metadata"]
                | {
                    "transient_recipient_list_key": payload["list_key"],
                    TRANSIENT_BATCH_KEY: payload["idempotency_key"],
                    "source_object_key": member["source_object_key"],
                    "transient_member_metadata": member["metadata"],
                    "audience": payload["audience"].slug,
                },
                "from_email": payload["from_email"],
                "reply_to": payload["reply_to"],
                "cc": payload["cc"],
                "bcc": payload["bcc"],
                "headers": payload["headers"],
                "message_parts": payload["message_parts"],
            }

            delivery_decision = transactional_delivery_decision(contact, payload)
            if delivery_decision["allowed"]:
                message = create_transactional_message(
                    client=authenticated_client,
                    contact=contact,
                    template=template,
                    source=source,
                    payload=message_payload,
                    sender=sender,
                    idempotency_key=idempotency_key,
                    status=TransactionalMessageStatus.QUEUED,
                )
                append_transactional_event(
                    message,
                    EmailEventType.QUEUED,
                    {
                        "template_key": template.key,
                        "transient_recipient_list_key": payload["list_key"],
                    },
                )
                queued_message_ids.append(message.id)
                created_count += 1
                enqueued_count += 1
                continue

            message = create_transactional_message(
                client=authenticated_client,
                contact=contact,
                template=template,
                source=source,
                payload=message_payload,
                sender=sender,
                idempotency_key=idempotency_key,
                status=TransactionalMessageStatus.SKIPPED,
                last_error=delivery_decision["reason"],
            )
            append_transactional_event(
                message,
                EmailEventType.SKIPPED,
                {
                    "reason": message.last_error,
                    "transient_recipient_list_key": payload["list_key"],
                },
            )
            skipped.append(skipped_recipient_item(message, member["source_object_key"]))
            created_count += 1
            skipped_count += 1

        def enqueue_batch():
            enqueue_transactional_email_batch(
                queued_message_ids,
                list_key=payload["list_key"],
                template_key=template.key,
                client_id=authenticated_client.id,
            )

        if queued_message_ids:
            transaction.on_commit(enqueue_batch)

    return {
        "transient_recipient_list": {
            "key": payload["list_key"],
            "name": payload["list_name"],
            "member_count": len(payload["members"]),
            "active_member_count": len(active_members),
        },
        "template_key": template.key,
        "template_version": source.version_number,
        "idempotency_key": payload["idempotency_key"],
        "created_count": created_count,
        "enqueued_count": enqueued_count,
        "skipped_count": skipped_count,
        "idempotent_replay_count": idempotent_replay_count,
        "skipped": skipped,
    }


#: Message metadata key that binds every message of one transient batch to the
#: batch's base idempotency key, for aggregate readback and cancel.
TRANSIENT_BATCH_KEY = "transient_batch_key"
#: ``last_error`` (and SKIPPED event reason) of a message withdrawn before send.
TRANSIENT_BATCH_CANCELLED = "batch_cancelled"


def transient_batch_messages(client, batch_key):
    return TransactionalMessage.objects.filter(client=client, **{f"metadata__{TRANSIENT_BATCH_KEY}": batch_key})


def validate_transient_batch_key(value):
    if not isinstance(value, str) or not value.strip():
        raise ApiValidationError({"idempotency_key": "required"})
    if len(value) > 255:
        raise ApiValidationError({"idempotency_key": "invalid"})
    return value.strip()


def transient_batch_readback_for_client(batch_key, authenticated_client):
    """Aggregate status of one transient batch, keyed by its base idempotency key.

    Counts only, no recipient addresses: status, skip reasons, and the template
    key/version every message rendered.
    """
    batch_key = validate_transient_batch_key(batch_key)
    rows = list(
        transient_batch_messages(authenticated_client, batch_key).values_list(
            "status", "last_error", "template_key", "template_version", "created_at", "updated_at"
        )
    )
    if not rows:
        raise ApiValidationError({"idempotency_key": "not_found"}, status_code=404)
    status_counts = {}
    skip_reasons = {}
    for status, last_error, *_ in rows:
        status_counts[status] = status_counts.get(status, 0) + 1
        if status == TransactionalMessageStatus.SKIPPED:
            reason = last_error or "unknown"
            skip_reasons[reason] = skip_reasons.get(reason, 0) + 1
    return {
        "idempotency_key": batch_key,
        "message_count": len(rows),
        "status_counts": status_counts,
        "skip_reasons": skip_reasons,
        "template_keys": sorted({row[2] for row in rows}),
        "template_versions": sorted({row[3] for row in rows if row[3] is not None}),
        "pending_count": status_counts.get(TransactionalMessageStatus.QUEUED, 0)
        + status_counts.get(TransactionalMessageStatus.SENDING, 0),
        "first_created_at": isoformat(min(row[4] for row in rows)),
        "last_updated_at": isoformat(max(row[5] for row in rows)),
    }


def cancel_transient_batch_for_client(batch_key, authenticated_client):
    """Withdraw every not-yet-claimed message of one transient batch.

    Only QUEUED messages are withdrawn: under the same row lock the sender
    takes, each becomes SKIPPED with reason ``batch_cancelled``, which the
    sender acknowledges without sending. A message already claimed (SENDING)
    or finished is left alone and reported. Repeating the cancel is a no-op.
    """
    batch_key = validate_transient_batch_key(batch_key)
    batch = transient_batch_messages(authenticated_client, batch_key)
    if not batch.exists():
        raise ApiValidationError({"idempotency_key": "not_found"}, status_code=404)
    cancelled_count = 0
    with transaction.atomic():
        queued = list(
            batch.select_for_update(of=("self",)).filter(status=TransactionalMessageStatus.QUEUED).order_by("id")
        )
        for message in queued:
            message.status = TransactionalMessageStatus.SKIPPED
            message.last_error = TRANSIENT_BATCH_CANCELLED
            message.save(update_fields=["status", "last_error", "updated_at"])
            append_transactional_event(
                message,
                EmailEventType.SKIPPED,
                {"reason": TRANSIENT_BATCH_CANCELLED, TRANSIENT_BATCH_KEY: batch_key},
            )
            cancelled_count += 1
    readback = transient_batch_readback_for_client(batch_key, authenticated_client)
    return readback | {
        "cancelled_count": cancelled_count,
        "not_cancellable_count": readback["status_counts"].get(TransactionalMessageStatus.SENDING, 0),
    }


def sync_recipient_list_members_for_send(list_key, payload, authenticated_client):
    sync_payload = {
        "audience": payload["audience"].slug,
        "client": payload["client"].slug,
        "members": payload["members"],
    }
    if payload["list"] is not None:
        sync_payload["list"] = payload["list"]
    if payload["member_sync"] == "reconcile":
        sync_payload["remove_absent"] = payload["remove_absent_members"]
        return reconcile_recipient_list_for_client(list_key, sync_payload, authenticated_client)
    return bulk_upsert_recipient_list_members_for_client(list_key, sync_payload, authenticated_client)


def recipient_list_member_context(base_context, member_metadata):
    member = member_metadata if isinstance(member_metadata, dict) else {}
    context = member.copy()
    context.update(base_context)
    context["member"] = member.copy()
    return context


def sender_id_for_payload(payload, template):
    return payload["from_email"] or template.default_sender_id


def validate_transactional_send_payload(data, authenticated_client):
    errors = {}

    email = data.get("email")
    if not isinstance(email, str) or not email.strip():
        errors["email"] = "required"
    else:
        try:
            validate_email(email.strip())
        except ValidationError:
            errors["email"] = "invalid"

    template_key = data.get("template_key")
    if not isinstance(template_key, str) or not template_key.strip():
        errors["template_key"] = "required"

    try:
        template_version = validate_template_version_value(data.get("template_version"))
    except ApiValidationError as exc:
        errors.update(exc.errors)

    idempotency_key = data.get("idempotency_key", "")
    if idempotency_key in (None, ""):
        idempotency_key = ""
    elif not isinstance(idempotency_key, str) or not idempotency_key.strip():
        errors["idempotency_key"] = "must_be_non_empty_string"
    else:
        idempotency_key = idempotency_key.strip()

    context = data.get("context", {})
    if context in (None, ""):
        context = {}
    elif not isinstance(context, dict):
        errors["context"] = "must_be_object"

    metadata = data.get("metadata", {})
    if metadata in (None, ""):
        metadata = {}
    elif not isinstance(metadata, dict):
        errors["metadata"] = "must_be_object"

    category_tag = data.get("category_tag", "")
    if category_tag in (None, ""):
        category_tag = ""
    elif not isinstance(category_tag, str) or not category_tag.strip():
        errors["category_tag"] = "must_be_non_empty_string"
    else:
        category_tag = category_tag.strip()

    from_email = ""
    if "from_email" in data and data.get("from_email") not in (None, ""):
        try:
            from_email = normalize_sender_id(data.get("from_email"))
        except ApiValidationError as exc:
            errors.update(exc.errors)

    reply_to = validate_optional_email_address(data, "reply_to", errors)
    cc = validate_optional_email_addresses(data, "cc", errors)
    bcc = validate_optional_email_addresses(data, "bcc", errors)
    headers = validate_headers(data.get("headers"), errors)
    message_parts = validate_message_parts(data.get("message_parts"), errors)
    calendar_alternative = validate_calendar_alternative_option(
        data.get("calendar_alternative"), message_parts, headers, errors
    )

    dry_run = data.get("dry_run", False)
    if dry_run in (None, ""):
        dry_run = False
    elif not isinstance(dry_run, bool):
        errors["dry_run"] = "must_be_boolean"

    if errors:
        raise ApiValidationError(errors)

    scope = None
    if category_tag:
        scope = validate_contact_scope(data, authenticated_client)

    return {
        "email": email.strip(),
        "template_key": template_key.strip(),
        "template_version": template_version,
        "idempotency_key": idempotency_key,
        "context": context,
        "metadata": metadata | ({"category_tag": category_tag} if category_tag else {}),
        "category_tag": category_tag,
        "audience": scope.audience if scope else None,
        "client": scope.client if scope else authenticated_client,
        "from_email": from_email,
        "reply_to": reply_to,
        "cc": cc,
        "bcc": bcc,
        "headers": headers,
        "message_parts": message_parts,
        "calendar_alternative": calendar_alternative,
        "dry_run": dry_run,
    }


def validate_recipient_list_send_payload(data, authenticated_client):
    scope = validate_contact_scope(data, authenticated_client, require_email=False)
    errors = {}

    template_key = data.get("template_key")
    if not isinstance(template_key, str) or not template_key.strip():
        errors["template_key"] = "required"

    idempotency_key = data.get("idempotency_key")
    if not isinstance(idempotency_key, str) or not idempotency_key.strip():
        errors["idempotency_key"] = "required"

    context = data.get("context", {})
    if context in (None, ""):
        context = {}
    elif not isinstance(context, dict):
        errors["context"] = "must_be_object"

    metadata = data.get("metadata", {})
    if metadata in (None, ""):
        metadata = {}
    elif not isinstance(metadata, dict):
        errors["metadata"] = "must_be_object"

    category_tag = data.get("category_tag", "")
    if category_tag in (None, ""):
        category_tag = ""
    elif not isinstance(category_tag, str) or not category_tag.strip():
        errors["category_tag"] = "must_be_non_empty_string"
    else:
        category_tag = category_tag.strip()

    members = data.get("members")
    if members is None:
        members = None
    elif not isinstance(members, list):
        errors["members"] = "must_be_list"

    member_sync = data.get(
        "member_sync",
        "reconcile" if members is not None else "upsert",
    )
    if member_sync not in {"upsert", "reconcile"}:
        errors["member_sync"] = "invalid"

    remove_absent_members = data.get("remove_absent_members", True)
    if not isinstance(remove_absent_members, bool):
        errors["remove_absent_members"] = "must_be_boolean"

    list_data = data.get("list")
    if list_data is None:
        list_data = None
    elif not isinstance(list_data, dict):
        errors["list"] = "must_be_object"

    from_email = ""
    if "from_email" in data and data.get("from_email") not in (None, ""):
        try:
            from_email = normalize_sender_id(data.get("from_email"))
        except ApiValidationError as exc:
            errors.update(exc.errors)

    reply_to = validate_optional_email_address(data, "reply_to", errors)
    cc = validate_optional_email_addresses(data, "cc", errors)
    bcc = validate_optional_email_addresses(data, "bcc", errors)
    headers = validate_headers(data.get("headers"), errors)
    message_parts = validate_message_parts(data.get("message_parts"), errors)

    if errors:
        raise ApiValidationError(errors)

    return {
        "audience": scope.audience,
        "client": scope.client,
        "template_key": template_key.strip(),
        "idempotency_key": idempotency_key.strip(),
        "context": context,
        "metadata": metadata | ({"category_tag": category_tag} if category_tag else {}),
        "category_tag": category_tag,
        "members": members,
        "member_sync": member_sync,
        "remove_absent_members": remove_absent_members,
        "list": list_data,
        "from_email": from_email,
        "reply_to": reply_to,
        "cc": cc,
        "bcc": bcc,
        "headers": headers,
        "message_parts": message_parts,
    }


def validate_transient_recipient_list_send_payload(data, authenticated_client):
    payload = validate_recipient_list_send_payload(data, authenticated_client)
    members = data.get("members")
    if not isinstance(members, list) or not members:
        raise ApiValidationError({"members": "required"})

    list_data = payload["list"] or {}
    if not isinstance(list_data, dict):
        raise ApiValidationError({"list": "must_be_object"})
    raw_list_key = list_data.get("key") or data.get("list_key") or payload["idempotency_key"]
    list_key = validate_path_key(raw_list_key, "list.key")
    list_name = list_data.get("name", list_key)
    if not isinstance(list_name, str) or not list_name.strip():
        raise ApiValidationError({"list.name": "required"})

    clean_members = []
    errors = {}
    for index, member in enumerate(members):
        if not isinstance(member, dict):
            errors[f"members.{index}"] = "must_be_object"
            continue

        source_object_key = member.get("source_object_key")
        try:
            source_object_key = validate_path_key(
                source_object_key,
                f"members.{index}.source_object_key",
            )
        except ApiValidationError as exc:
            errors.update(exc.errors)

        email = member.get("email")
        if not isinstance(email, str) or not email.strip():
            errors[f"members.{index}.email"] = "required"
        else:
            try:
                validate_email(email.strip())
            except ValidationError:
                errors[f"members.{index}.email"] = "invalid"

        try:
            active = validate_member_status(member.get("status"))
        except ApiValidationError as exc:
            errors[f"members.{index}.status"] = exc.errors.get("member.status", "invalid")
            active = True

        try:
            metadata = validate_metadata(member.get("metadata"), f"members.{index}.metadata")
        except ApiValidationError as exc:
            errors.update(exc.errors)
            metadata = {}

        if f"members.{index}.source_object_key" in errors or f"members.{index}.email" in errors:
            continue

        clean_members.append(
            {
                "source_object_key": source_object_key,
                "email": email.strip(),
                "active": active,
                "metadata": metadata,
            }
        )

    if errors:
        raise ApiValidationError(errors)

    template_version = data.get("template_version")
    if template_version is not None and (
        isinstance(template_version, bool) or not isinstance(template_version, int) or template_version < 1
    ):
        raise ApiValidationError({"template_version": "invalid"})

    return payload | {
        "members": clean_members,
        "list_key": list_key,
        "list_name": list_name.strip(),
        "template_version": template_version,
    }


def get_transactional_template(client, template_key):
    template = EmailTemplate.objects.filter(
        client=client,
        key=template_key,
        is_transactional=True,
        is_active=True,
    ).first()
    if template is None:
        raise ApiValidationError({"template_key": "not_found"}, status_code=404)
    return template


def publish_transactional_template_for_client(template_key, authenticated_client):
    """Snapshot the current draft of one client template into a new version."""
    template = get_transactional_template(authenticated_client, template_key)
    version = publish_transactional_template(template)
    return {
        "template_key": template.key,
        "latest_version": version.version,
        "version": version_payload(version),
    }


def get_transactional_template_versions_for_client(template_key, authenticated_client):
    template = get_transactional_template(authenticated_client, template_key)
    return versions_payload(template)


def preview_transactional_template_for_client(template_key, data, authenticated_client):
    template = get_transactional_template(authenticated_client, template_key)
    context, version_number, draft = validate_preview_payload(data)
    return preview_transactional_template(
        template, context, version_number, draft=draft
    )


def scoped_test_send_grant(client_id):
    grants = settings.TRANSACTIONAL_TEST_SEND_SCOPED_ALLOWLIST
    grant = grants.get(str(client_id)) if isinstance(grants, dict) else None
    if not isinstance(grant, dict):
        return None

    email = grant.get("email")
    template_key = grant.get("template_key")
    version = grant.get("template_version")
    grant_id = grant.get("grant_id")
    if (
        not isinstance(email, str)
        or not isinstance(template_key, str)
        or not template_key
        or type(version) is not int
        or version < 1
        or not isinstance(grant_id, str)
    ):
        return None
    try:
        validate_email(email.strip())
        grant_id = UUID(grant_id)
    except (ValidationError, ValueError):
        return None
    return normalize_email(email), template_key, version, f"test-send:grant:{grant_id}"


def test_send_transactional_template_for_client(template_key, data, authenticated_client, *, operator=False):
    """Send one version (or the draft) to an allowlisted staff address."""
    template = get_transactional_template(authenticated_client, template_key)

    email = data.get("email")
    if not isinstance(email, str) or not email.strip():
        raise ApiValidationError({"email": "required"})
    email = normalize_email(email.strip())

    allowlist = {normalize_email(item) for item in settings.TRANSACTIONAL_TEST_SEND_ALLOWLIST}
    grant = scoped_test_send_grant(authenticated_client.pk) if operator else None
    scoped = email not in allowlist
    version = data.get("template_version")
    idempotency_key = f"test-send:{uuid4()}"
    if not allowlist and grant is None:
        raise ApiValidationError({"test_send": "allowlist_not_configured"}, status_code=403)
    if scoped:
        if grant is None:
            raise ApiValidationError({"email": "not_in_test_send_allowlist"}, status_code=403)
        allowed_email, allowed_template, allowed_version, idempotency_key = grant
        if email != allowed_email:
            raise ApiValidationError({"email": "not_in_test_send_allowlist"}, status_code=403)
        if template.key != allowed_template or type(version) is not int or version != allowed_version:
            raise ApiValidationError({"test_send": "template_version_not_allowlisted"}, status_code=403)

    context = data.get("context", {})
    if context in (None, ""):
        context = {}
    if not isinstance(context, dict):
        raise ApiValidationError({"context": "must_be_object"})

    payload = {
        "email": email,
        "template_key": template.key,
        "template_version": version,
        "idempotency_key": idempotency_key,
        "context": context,
        "metadata": {"test_send": True},
    }
    try:
        result = send_transactional_email_for_client(payload, authenticated_client)
    except IntegrityError:
        # Concurrent requests can both miss the initial lookup. The message
        # uniqueness constraint allows just one insert and enqueue.
        if not scoped:
            raise
        existing = find_existing_message(authenticated_client, idempotency_key)
        if existing is None:
            raise
        result = response_payload(TransactionalSendResult(existing, idempotent_replay=True, enqueued=False))
    return result | {"test_recipient": email}


def find_existing_message(client, idempotency_key):
    if not idempotency_key:
        return None
    return (
        TransactionalMessage.objects.select_related("client", "contact", "template")
        .filter(client=client, idempotency_key=idempotency_key)
        .first()
    )


def build_internal_idempotency_key():
    return f"transactional-message:{uuid4().hex}"


def transactional_delivery_decision(contact, payload):
    if not is_transactional_email_allowed(contact):
        return {"allowed": False, "reason": suppression_reason(contact)}

    category_tag = payload.get("category_tag", "")
    audience = payload.get("audience")
    client = payload.get("client")
    if not category_tag:
        return {"allowed": True, "reason": ""}

    if category_tag == TRANSACTIONAL_CATEGORY:
        # The canonical transactional category is always on: a send tagged
        # with it is never suppressed by the category check.
        return {"allowed": True, "reason": ""}

    if contact.global_unsubscribed_at is not None:
        return {"allowed": False, "reason": "global_unsubscribe"}

    if audience is None or client is None:
        return {"allowed": False, "reason": "missing_category_scope"}

    preference = CategoryPreference.objects.filter(
        contact=contact,
        audience=audience,
        client=client,
        tag=category_tag,
    ).first()
    if preference is not None and not preference.enabled:
        return {"allowed": False, "reason": "category_unsubscribe"}
    return {"allowed": True, "reason": ""}


def revalidate_rendered_calendar_alternative(payload, rendered):
    """Revalidate the calendar profile against the actually rendered bodies.

    The profile is checked with the same validator and error codes as request
    validation, so an unrenderable final artifact fails here — inside the
    caller's atomic block, before any message row, contact upsert, lifecycle
    event, or queue payload exists. Rendered template fields are str
    subclasses (SafeString); str() returns them unchanged, but the MIME
    validator type-checks external input with exact str, so normalize with a
    content-preserving full slice.
    """
    calendar_errors = {}
    validate_calendar_alternative_option(
        payload.get("calendar_alternative"),
        payload.get("message_parts") or [],
        payload.get("headers") or {},
        calendar_errors,
        text_body=rendered["text_body"][:],
        html_body=rendered["html_body"][:],
    )
    if calendar_errors:
        raise ApiValidationError(calendar_errors)


def build_transactional_message(*, client, contact, template, source, payload, sender, idempotency_key, status, last_error=""):
    """Build a fully rendered TransactionalMessage WITHOUT saving it.

    Shared verbatim by a real send and a dry-run send: both render the same
    subject/html/text from the same render source (a published version, or the
    draft for templates never published) and context. Only the real send
    persists the result (see :func:`create_transactional_message`).
    """
    context = payload["context"]
    metadata = delivery_option_metadata(payload)
    rendered = render_source_message_fields(source, context, sender_id=sender.sender_id if sender else "")
    revalidate_rendered_calendar_alternative(payload, rendered)
    return TransactionalMessage(
        client=client,
        contact=contact,
        email=normalize_email(payload["email"]),
        from_email_id=sender.sender_id,
        from_email=sender.email,
        template=template,
        template_key=template.key,
        template_version=source.version_number,
        status=status,
        idempotency_key=idempotency_key,
        subject=rendered["subject"],
        html_body=rendered["html_body"],
        text_body=rendered["text_body"],
        context=context,
        metadata=metadata,
        last_error=last_error,
    )


def create_transactional_message(**kwargs):
    message = build_transactional_message(**kwargs)
    message.save()
    return message


def append_transactional_event(message, event_type, metadata):
    event = EmailEvent.objects.create(
        transactional_message=message,
        contact=message.contact,
        client=message.client,
        event_type=event_type,
        metadata=metadata,
    )
    emit_cmp_contact_event(event)
    emit_client_callback(event)
    return event


def build_transactional_queue_payload(message):
    payload = {
        "contract": TRANSACTIONAL_EMAIL_CONTRACT,
        "version": CONTRACT_VERSION,
        "transactional_message_id": message.id,
        "client_id": message.client_id,
        "contact_id": message.contact_id,
        "template_id": message.template_id,
        "template_key": message.template_key,
        "idempotency_key": message.idempotency_key,
        "metadata": message.metadata,
    }
    if message.template_version is not None:
        payload["template_version"] = message.template_version
    return validate_transactional_email_message(payload)


def skipped_recipient_item(message, source_object_key):
    """Per-member skip detail for recipient-list send responses."""
    return {
        "message_id": message.id,
        "contact_id": message.contact_id,
        "email": message.email,
        "source_object_key": source_object_key,
        "reason": message.last_error,
    }


def suppression_reason(contact):
    if contact.hard_bounced_at is not None:
        return "hard_bounce"
    if contact.complained_at is not None:
        return "complaint"
    return "suppressed"


def response_payload(result):
    message = result.message
    return {
        "message": {
            "id": message.id,
            "email": message.email,
            "from_email": message.from_email_id,
            "from_email_address": message.from_email,
            "reply_to": message.metadata.get("reply_to", ""),
            "cc": message.metadata.get("cc", []),
            "bcc": message.metadata.get("bcc", []),
            "status": message.status,
            "template_key": message.template_key,
            "idempotency_key": message.idempotency_key,
            "created_at": isoformat(message.created_at),
        },
        "idempotent_replay": result.idempotent_replay,
        "enqueued": result.enqueued,
    }
