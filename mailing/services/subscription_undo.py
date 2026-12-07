"""Audited undo for subscriptions created by an import or a client push.

An undo *removes* what the import/push created; it never marks people
unsubscribed (an unsubscribe would leave an opt-out the person never made and
would block a later legitimate subscribe).

Selection is either by tag (the marker an import/push applied, e.g. a unique
backfill tag) or by explicit subscription ids, always inside one
audience/client scope.  Safety rules:

* only ``subscribed``/``pending`` rows are removed; an ``unsubscribed`` row is
  opt-out evidence and is never touched;
* in tag mode only subscriptions created by the tagged push are removed: the
  subscription must not predate its tag assignment by more than
  ``PUSH_WINDOW`` (a push creates both in one transaction).  Older
  subscriptions that the push merely updated are reported as
  ``skipped_preexisting`` and kept -- undo those by id after review;
* ``--created-after`` narrows either mode further;
* a contact row is deleted only when the same push created it and nothing
  else references it (no other subscription, tag, event, list membership,
  campaign recipient, transactional message, ...) and it carries no
  suppression (global unsubscribe, bounce, complaint stay recorded);
* the undo tag is removed from contacts that are kept.

Every run (dry run included) writes one ``OperatorAudit`` row with counts and
subscription ids only -- never addresses.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db import transaction

from mailing.models import (
    Audience,
    Client,
    Contact,
    ContactTag,
    OperatorAudit,
    Subscription,
    SubscriptionStatus,
    Tag,
)
from mailing.services.contacts import normalize_tag_slug

PUSH_WINDOW = timedelta(minutes=5)
UNDO_ACTION = "subscription.undo"
DRY_RUN_ACTION = "subscription.undo_dry_run"
REMOVABLE_STATUSES = {SubscriptionStatus.SUBSCRIBED, SubscriptionStatus.PENDING}


class SubscriptionUndoError(Exception):
    pass


@dataclass
class UndoReport:
    dry_run: bool
    audience: str
    client: str | None
    selector: dict
    matched: int = 0
    subscriptions_deleted: int = 0
    contacts_deleted: int = 0
    contact_tags_removed: int = 0
    skipped_unsubscribed: int = 0
    skipped_preexisting: int = 0
    not_found: int = 0
    subscription_ids: list[int] = field(default_factory=list)
    audit_id: int | None = None

    def as_dict(self):
        prefix = "would_" if self.dry_run else ""
        return {
            "dry_run": self.dry_run,
            "audience": self.audience,
            "client": self.client,
            "selector": self.selector,
            "matched": self.matched,
            f"{prefix}delete_subscriptions": self.subscriptions_deleted,
            f"{prefix}delete_contacts": self.contacts_deleted,
            f"{prefix}remove_contact_tags": self.contact_tags_removed,
            "skipped_unsubscribed": self.skipped_unsubscribed,
            "skipped_preexisting": self.skipped_preexisting,
            "not_found": self.not_found,
            "audit_id": self.audit_id,
        }


def _resolve_scope(audience_slug, client_slug):
    audience = Audience.objects.filter(slug=audience_slug).first()
    if audience is None:
        raise SubscriptionUndoError(f"Unknown audience: {audience_slug}")
    client = None
    if client_slug:
        client = Client.objects.filter(slug=client_slug, organization_id=audience.organization_id).first()
        if client is None:
            raise SubscriptionUndoError(f"Unknown client in audience organization: {client_slug}")
    return audience, client


def _actor(operator):
    return get_user_model().objects.filter(username=operator).first()


def _other_references(contact, *, subscription_id, subscription_created_at, contact_tag_id):
    """True when anything besides the undone subscription/tag points at the contact."""

    for relation in Contact._meta.related_objects:
        if relation.many_to_many:
            continue
        related = relation.related_model._default_manager.filter(**{relation.field.name: contact})
        if relation.related_model is Subscription:
            related = related.exclude(pk=subscription_id)
        elif relation.related_model is ContactTag:
            # Tags applied by the same push go with the contact.
            related = related.exclude(
                created_at__range=(subscription_created_at - PUSH_WINDOW, subscription_created_at + PUSH_WINDOW)
            )
            if contact_tag_id is not None:
                related = related.exclude(pk=contact_tag_id)
        if related.exists():
            return True
    return False


def _suppressed(contact):
    return any([contact.global_unsubscribed_at, contact.hard_bounced_at, contact.complained_at])


def undo_subscriptions(
    *,
    audience_slug,
    client_slug,
    operator,
    tag=None,
    subscription_ids=None,
    created_after=None,
    dry_run=True,
    reason="",
    keep_contacts=False,
):
    if not operator or not operator.strip():
        raise SubscriptionUndoError("--operator is required")
    if bool(tag) == bool(subscription_ids):
        raise SubscriptionUndoError("Select by exactly one of --tag or --subscription-id/--ids-file")
    audience, client = _resolve_scope(audience_slug, client_slug)
    scope = {"audience": audience, "client": client}

    selector = {}
    tag_obj = None
    tag_assignments = {}
    if tag:
        tag_slug = normalize_tag_slug(tag)
        selector["tag"] = tag_slug
        tag_obj = Tag.objects.filter(audience=audience, slug=tag_slug).first()
        if tag_obj is not None:
            tag_assignments = dict(ContactTag.objects.filter(tag=tag_obj).values_list("contact_id", "created_at"))
        candidates = Subscription.objects.filter(contact_id__in=list(tag_assignments), **scope)
    else:
        ids = sorted({int(value) for value in subscription_ids})
        selector["subscription_ids"] = len(ids)
        candidates = Subscription.objects.filter(pk__in=ids, **scope)
    if created_after is not None:
        selector["created_after"] = created_after.isoformat()

    report = UndoReport(
        dry_run=dry_run, audience=audience.slug, client=client.slug if client else None, selector=selector
    )

    with transaction.atomic():
        rows = list(candidates.select_related("contact").select_for_update(of=("self",)).order_by("pk"))
        if not tag:
            report.not_found = len(ids) - len(rows)
        report.matched = len(rows)
        removable = []
        for subscription in rows:
            if subscription.status not in REMOVABLE_STATUSES:
                report.skipped_unsubscribed += 1
                continue
            if created_after is not None and subscription.created_at < created_after:
                report.skipped_preexisting += 1
                continue
            if tag:
                tagged_at = tag_assignments[subscription.contact_id]
                if subscription.created_at < tagged_at - PUSH_WINDOW:
                    report.skipped_preexisting += 1
                    continue
            removable.append(subscription)

        contact_tag_ids = {}
        if tag_obj is not None and removable:
            contact_tag_ids = dict(
                ContactTag.objects.filter(tag=tag_obj, contact_id__in=[s.contact_id for s in removable]).values_list(
                    "contact_id", "pk"
                )
            )

        contacts_to_delete = []
        for subscription in removable:
            contact = subscription.contact
            contact_tag_id = contact_tag_ids.get(contact.pk)
            if (
                not keep_contacts
                and contact.created_at >= subscription.created_at - PUSH_WINDOW
                and not _suppressed(contact)
                and not _other_references(
                    contact,
                    subscription_id=subscription.pk,
                    subscription_created_at=subscription.created_at,
                    contact_tag_id=contact_tag_id,
                )
            ):
                contacts_to_delete.append(contact.pk)
            elif contact_tag_id is not None:
                report.contact_tags_removed += 1

        report.subscription_ids = [s.pk for s in removable]
        report.subscriptions_deleted = len(removable)
        report.contacts_deleted = len(contacts_to_delete)

        if not dry_run and removable:
            kept_tag_ids = [
                pk for contact_id, pk in contact_tag_ids.items() if contact_id not in set(contacts_to_delete)
            ]
            # Lock order contract: child rows first, Contact last.
            Subscription.objects.filter(pk__in=report.subscription_ids).delete()
            ContactTag.objects.filter(pk__in=kept_tag_ids).delete()
            ContactTag.objects.filter(contact_id__in=contacts_to_delete).delete()
            Contact.objects.filter(pk__in=contacts_to_delete).delete()

        audit = OperatorAudit.objects.create(
            actor=_actor(operator),
            action=DRY_RUN_ACTION if dry_run else UNDO_ACTION,
            target_type="audience",
            target_id=audience.pk,
            metadata={
                "operator": operator.strip(),
                "reason": reason,
                "client": report.client,
                **{key: value for key, value in report.as_dict().items() if key not in {"audit_id", "audience"}},
                "subscription_ids": report.subscription_ids,
            },
        )
        report.audit_id = audit.pk
    return report
