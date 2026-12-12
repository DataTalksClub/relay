"""Tag-triggered course welcome sends.

Replaces the retired Mailchimp cohort-tag journeys: when a cohort tag is
added to a contact, one server-side call ensures the tag and queues the
approved course welcome template for every targeted contact. Callers never
loop per-recipient transactional sends, and Mailchimp is not involved.
"""

from __future__ import annotations

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction

from mailing.enqueue import enqueue_transactional_email_batch
from mailing.models import (
    Contact,
    ContactTag,
    EmailEventType,
    Subscription,
    Tag,
    TransactionalMessageStatus,
)
from mailing.services.api import ApiValidationError, validate_contact_scope, validate_tag_slug
from mailing.services.contacts import assign_tag, normalize_email, upsert_contact
from mailing.services.recipient_lists import validate_metadata
from mailing.services.senders import normalize_sender_id, resolve_sender_email
from mailing.services.transactional import (
    append_transactional_event,
    create_transactional_message,
    find_existing_message,
    get_transactional_template,
    skipped_recipient_item,
    transactional_delivery_decision,
)
from mailing.services.transactional_catalog import validate_context_requirements
from mailing.services.transactional_versions import resolve_render_source

MAX_TAG_WELCOME_EMAILS = 100
MAX_TAG_WELCOME_CONTACT_IDS = 1000


def _validate_emails(value):
    if value is None:
        return None
    if not isinstance(value, list) or not value:
        raise ApiValidationError({"emails": "must_be_non_empty_list"})
    if len(value) > MAX_TAG_WELCOME_EMAILS:
        raise ApiValidationError({"emails": f"max_{MAX_TAG_WELCOME_EMAILS}"})
    cleaned = []
    errors = {}
    for index, email in enumerate(value):
        if not isinstance(email, str) or not email.strip():
            errors[f"emails.{index}"] = "required"
            continue
        try:
            validate_email(email.strip())
        except ValidationError:
            errors[f"emails.{index}"] = "invalid"
            continue
        cleaned.append(email.strip())
    if errors:
        raise ApiValidationError(errors)
    seen = set()
    unique = []
    for email in cleaned:
        normalized = normalize_email(email)
        if normalized not in seen:
            seen.add(normalized)
            unique.append(email)
    return unique


def _validate_contact_ids(value):
    if value is None:
        return None
    if not isinstance(value, list) or not value:
        raise ApiValidationError({"contact_ids": "must_be_non_empty_list"})
    if len(value) > MAX_TAG_WELCOME_CONTACT_IDS:
        raise ApiValidationError({"contact_ids": f"max_{MAX_TAG_WELCOME_CONTACT_IDS}"})
    errors = {}
    cleaned = []
    for index, contact_id in enumerate(value):
        if type(contact_id) is not int or contact_id <= 0:
            errors[f"contact_ids.{index}"] = "must_be_positive_int"
        else:
            cleaned.append(contact_id)
    if errors:
        raise ApiValidationError(errors)
    return sorted(set(cleaned))


def validate_tag_welcome_payload(data, authenticated_client):
    if not isinstance(data, dict):
        raise ApiValidationError({"body": "must_be_object"})
    scope = validate_contact_scope(data, authenticated_client, require_email=False)
    errors = {}

    try:
        tag_slug = validate_tag_slug(data.get("tag"))
    except ApiValidationError as exc:
        errors.update(exc.errors)
        tag_slug = ""

    template_key = data.get("template_key")
    if not isinstance(template_key, str) or not template_key.strip():
        errors["template_key"] = "required"
    else:
        template_key = template_key.strip()

    idempotency_key = data.get("idempotency_key")
    if not isinstance(idempotency_key, str) or not idempotency_key.strip():
        errors["idempotency_key"] = "required"
    else:
        idempotency_key = idempotency_key.strip()

    context = data.get("context", {})
    if context in (None, ""):
        context = {}
    elif not isinstance(context, dict):
        errors["context"] = "must_be_object"

    try:
        metadata = validate_metadata(data.get("metadata"), "metadata")
    except ApiValidationError as exc:
        errors.update(exc.errors)
        metadata = {}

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

    add_tag = data.get("add_tag", True)
    if not isinstance(add_tag, bool):
        errors["add_tag"] = "must_be_boolean"

    try:
        emails = _validate_emails(data.get("emails"))
    except ApiValidationError as exc:
        errors.update(exc.errors)
        emails = None

    try:
        contact_ids = _validate_contact_ids(data.get("contact_ids"))
    except ApiValidationError as exc:
        errors.update(exc.errors)
        contact_ids = None

    if errors:
        raise ApiValidationError(errors)

    if emails is not None and contact_ids is not None:
        raise ApiValidationError({"contact_ids": "mutually_exclusive_with_emails"})

    return {
        "audience": scope.audience,
        "client": scope.client,
        "tag": tag_slug,
        "template_key": template_key,
        "idempotency_key": idempotency_key,
        "context": context,
        "metadata": metadata,
        "category_tag": category_tag,
        "from_email": from_email,
        "add_tag": add_tag,
        "emails": emails,
        "contact_ids": contact_ids,
    }


def _resolve_targets(payload):
    """Return (contacts, not_tagged) for the validated payload, ensuring tags."""
    audience = payload["audience"]
    client = payload["client"]
    tag, _ = Tag.objects.get_or_create(
        audience=audience,
        slug=payload["tag"],
        defaults={"name": payload["tag"]},
    )

    if payload["contact_ids"] is not None:
        contacts = list(Contact.objects.filter(id__in=payload["contact_ids"]).order_by("id"))
        found_ids = {contact.id for contact in contacts}
        missing = [cid for cid in payload["contact_ids"] if cid not in found_ids]
        visible_ids = set(
            Subscription.objects.filter(
                contact_id__in=found_ids,
                audience=audience,
                client=client,
            ).values_list("contact_id", flat=True)
        )
        hidden = sorted(found_ids - visible_ids)
        if missing or hidden:
            raise ApiValidationError({"contact_ids": "not_found"}, status_code=404)
    elif payload["emails"] is not None:
        contacts = []
        for email in payload["emails"]:
            contact, _ = upsert_contact(email)
            contacts.append(contact)
        contacts.sort(key=lambda contact: contact.id)
    else:
        contacts = list(
            Contact.objects.filter(contact_tags__tag=tag).order_by("id").distinct()
        )

    tagged_ids = set(
        ContactTag.objects.filter(
            contact__in=contacts,
            tag=tag,
        ).values_list("contact_id", flat=True)
    )
    if payload["add_tag"]:
        for contact in contacts:
            if contact.id not in tagged_ids:
                assign_tag(contact, audience, tag.name, slug=tag.slug)
                tagged_ids.add(contact.id)
        return contacts, [], tag

    not_tagged = [
        {"contact_id": contact.id, "email": contact.email, "reason": "tag_not_present"}
        for contact in contacts
        if contact.id not in tagged_ids
    ]
    return [contact for contact in contacts if contact.id in tagged_ids], not_tagged, tag


@transaction.atomic
def send_tag_welcome_for_client(data, authenticated_client):
    """Ensure the cohort tag and queue the welcome template server-side.

    One call fans out to every targeted contact: the caller never loops
    per-recipient transactional sends. Repeating the call with the same base
    idempotency key replays without duplicating per-contact messages.
    """
    payload = validate_tag_welcome_payload(data, authenticated_client)
    template = get_transactional_template(authenticated_client, payload["template_key"])
    source = resolve_render_source(template)
    sender = resolve_sender_email(
        authenticated_client,
        payload["from_email"] or template.default_sender_id,
    )
    validate_context_requirements(source.required_context, payload["context"])

    contacts, not_tagged, tag = _resolve_targets(payload)

    queued_message_ids = []
    skipped = []
    created_count = 0
    enqueued_count = 0
    skipped_count = 0
    idempotent_replay_count = 0

    decision_payload = {
        "category_tag": payload["category_tag"],
        "audience": payload["audience"],
        "client": payload["client"],
    }
    for contact in contacts:
        idempotency_key = f"{payload['idempotency_key']}:contact-{contact.id}"
        existing = find_existing_message(authenticated_client, idempotency_key)
        if existing is not None:
            idempotent_replay_count += 1
            if existing.status == TransactionalMessageStatus.SKIPPED:
                skipped.append(skipped_recipient_item(existing, f"contact-{contact.id}"))
            continue

        message_payload = {
            "email": contact.email,
            "template_key": template.key,
            "idempotency_key": idempotency_key,
            "context": dict(payload["context"]),
            "metadata": payload["metadata"]
            | {
                "tag": tag.slug,
                "audience": payload["audience"].slug,
                "tag_welcome": True,
            },
        }
        delivery_decision = transactional_delivery_decision(contact, decision_payload)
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
                {"template_key": template.key, "tag": tag.slug},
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
            {"reason": message.last_error, "tag": tag.slug},
        )
        skipped.append(skipped_recipient_item(message, f"contact-{contact.id}"))
        created_count += 1
        skipped_count += 1

    def enqueue_batch():
        enqueue_transactional_email_batch(
            queued_message_ids,
            list_key=f"tag:{tag.slug}",
            template_key=template.key,
            client_id=authenticated_client.id,
        )

    if queued_message_ids:
        transaction.on_commit(enqueue_batch)

    return {
        "tag": tag.slug,
        "audience": payload["audience"].slug,
        "client": payload["client"].slug,
        "template_key": template.key,
        "idempotency_key": payload["idempotency_key"],
        "targeted_count": len(contacts),
        "created_count": created_count,
        "enqueued_count": enqueued_count,
        "skipped_count": skipped_count,
        "idempotent_replay_count": idempotent_replay_count,
        "not_tagged_count": len(not_tagged),
        "not_tagged": not_tagged,
        "skipped": skipped,
    }
