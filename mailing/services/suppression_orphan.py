"""Operator-only erasure of one suppression-only orphan contact.

A global unsubscribe (``POST /api/unsubscribe`` with ``scope: "global"``)
upserts a contact and sets ``global_unsubscribed_at`` without creating any
client or audience relationship. Scoped erasure therefore reports
``erased: false`` for that contact by design: the suppression row is what keeps
Relay from mailing the address again, and ordinary erasure must not weaken it.

When the privacy owner explicitly approves removing such a row, this module
deletes it under narrow guards:

* exact match on the normalized address, plus the contact id from a prior
  dry run (``confirm`` without the matching id is refused);
* the contact carries a suppression mark and has no related row in any table
  that references contacts, and no unlinked row holds the same address;
* exactly one database row (the contact) is deleted, verified inside the
  transaction, and the address is verified absent afterwards;
* every attempt, including refusals and dry runs, writes an operator audit
  entry without the address.

Nothing here creates contacts, subscriptions or any other row except the audit.
"""

from django.db import transaction

from mailing.models import (
    BlockedSender,
    CampaignRecipient,
    Contact,
    OperatorAudit,
    RecipientListMember,
    SendDedupeOverride,
    SendFingerprint,
    Subscription,
    TransactionalMessage,
)
from mailing.newsletter_models import NewsletterTestSend
from mailing.services.contacts import normalize_email

ACTION = "contact.erase_suppression_orphan"
DRY_RUN_ACTION = "contact.erase_suppression_orphan.dry_run"
SUPPRESSION_FIELDS = ("global_unsubscribed_at", "hard_bounced_at", "complained_at")
# Rows that hold the address as text without a contact foreign key. Any match
# means the address is not a pure suppression record.
UNLINKED_ADDRESS_FIELDS = (
    (CampaignRecipient, "email"),
    (TransactionalMessage, "email"),
    (RecipientListMember, "email"),
    (SendFingerprint, "email"),
    (SendDedupeOverride, "email"),
    (NewsletterTestSend, "email"),
    (BlockedSender, "value"),
)
MAX_REASON = 500


class OrphanEraseInvalid(Exception):
    def __init__(self, fields):
        super().__init__("validation_error")
        self.fields = fields


class _DeleteMismatch(Exception):
    pass


def _validate(email, reason, confirm, contact_id):
    errors = {}
    if not isinstance(email, str) or not email.strip():
        errors["email"] = "required"
    else:
        address = email.strip()
        if address.count("@") != 1 or any(ch in address for ch in "%*?,; \t\r\n<>") or len(address) > 320:
            errors["email"] = "must_be_one_exact_address"
    if not isinstance(reason, str) or not reason.strip():
        errors["reason"] = "required"
    elif len(reason) > MAX_REASON:
        errors["reason"] = "too_long"
    elif "email" not in errors and normalize_email(email) in reason.casefold():
        errors["reason"] = "must_not_contain_address"
    if type(confirm) is not bool:
        errors["confirm"] = "must_be_boolean"
    if confirm and (type(contact_id) is not int or contact_id <= 0):
        errors["contact_id"] = "required_with_confirm"
    elif contact_id is not None and (type(contact_id) is not int or contact_id <= 0):
        errors["contact_id"] = "must_be_positive_integer"
    if errors:
        raise OrphanEraseInvalid(errors)


def related_counts(contact, using="default"):
    """Count rows in every table that references this contact."""
    result = {}
    for relation in Contact._meta.related_objects:
        model = relation.related_model
        count = model._base_manager.using(using).filter(**{relation.field.name: contact}).count()
        result[model._meta.label_lower] = count
    return result


def unlinked_address_counts(normalized_email, using="default"):
    result = {}
    for model, field in UNLINKED_ADDRESS_FIELDS:
        label = f"{model._meta.label_lower}.{field}"
        result[label] = model._base_manager.using(using).filter(**{f"{field}__iexact": normalized_email}).count()
    return result


def _assess(contact, normalized_email, using):
    suppression = [field for field in SUPPRESSION_FIELDS if getattr(contact, field) is not None]
    related = related_counts(contact, using)
    unlinked = unlinked_address_counts(normalized_email, using)
    if not suppression:
        refusal = "not_suppressed"
    elif any(related.values()):
        refusal = "has_related_rows"
    elif any(unlinked.values()):
        refusal = "address_in_unlinked_rows"
    else:
        refusal = None
    return {
        "suppression": suppression,
        "related": {label: count for label, count in related.items() if count},
        "unlinked": {label: count for label, count in unlinked.items() if count},
        "refusal": refusal,
    }


def erase_suppression_orphan(
    *, email, reason, confirm=False, contact_id=None, actor=None, audit_metadata=None, using="default"
):
    """Preview (``confirm=False``) or delete one suppression-only orphan contact.

    Returns a report without the address. ``report["refusal"]`` is ``None`` on
    success and a stable code otherwise. Raises ``OrphanEraseInvalid`` for a
    malformed request, which is the only outcome that writes no audit entry.
    """
    _validate(email, reason, confirm, contact_id)
    normalized_email = normalize_email(email)
    report = {
        "dry_run": not confirm,
        "eligible": False,
        "erased": False,
        "contact_id": None,
        "rows_deleted": 0,
        "subscriptions_created": 0,
        "refusal": None,
    }
    with transaction.atomic(using=using):
        address_subscriptions = Subscription.objects.using(using).filter(contact__normalized_email=normalized_email)
        subscriptions_before = address_subscriptions.count()
        # Exact match only. The row lock is taken before related rows are
        # counted, so a concurrent writer adding a child row (which needs a key
        # share lock on this contact) waits and then fails its foreign key.
        matches = list(
            Contact.objects.using(using).select_for_update().filter(normalized_email=normalized_email)[:2]
        )
        if len(matches) != 1:
            report["refusal"] = "not_found" if not matches else "ambiguous_match"
        else:
            contact = matches[0]
            report["contact_id"] = contact.pk
            assessment = _assess(contact, normalized_email, using)
            report.update(
                suppression=assessment["suppression"],
                related=assessment["related"],
                unlinked=assessment["unlinked"],
            )
            if assessment["refusal"]:
                report["refusal"] = assessment["refusal"]
            elif contact_id is not None and contact_id != contact.pk:
                report["refusal"] = "contact_mismatch"
            else:
                report["eligible"] = True

        if confirm and report["eligible"]:
            try:
                with transaction.atomic(using=using):
                    deleted, per_model = (
                        Contact.objects.using(using).filter(pk=contact.pk, normalized_email=normalized_email).delete()
                    )
                    if deleted != 1 or per_model != {Contact._meta.label: 1}:
                        raise _DeleteMismatch
                    if Contact.objects.using(using).filter(normalized_email=normalized_email).exists():
                        raise _DeleteMismatch
            except _DeleteMismatch:
                report.update(eligible=False, refusal="delete_count_mismatch")
            else:
                report.update(erased=True, rows_deleted=1, verified_absent=True)

        report["subscriptions_created"] = max(0, address_subscriptions.count() - subscriptions_before)
        if report["subscriptions_created"]:  # pragma: no cover - nothing above writes subscriptions
            raise RuntimeError("suppression orphan erase created a subscription")

        OperatorAudit.objects.using(using).create(
            actor=actor if getattr(actor, "is_authenticated", False) else None,
            action=ACTION if confirm else DRY_RUN_ACTION,
            target_type="contact",
            # Not-found attempts are still audited; 0 is never a contact id.
            target_id=report["contact_id"] or 0,
            metadata={
                **(audit_metadata or {}),
                "reason": reason.strip(),
                "requested_contact_id": contact_id,
                **{key: value for key, value in report.items() if key != "contact_id"},
            },
        )
    return report
