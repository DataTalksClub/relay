"""Relay's subject selection and field policy for the synthetic privacy adapter."""

import json
from datetime import datetime
from email.utils import getaddresses

from django.core import serializers
from django.core.serializers.json import DjangoJSONEncoder
from django.db.models import Q

from mailing import models as m
from mailing.dmarc_models import DmarcArchive, DmarcAttachment, DmarcRecord, DmarcReport
from mailing.inbound_routing_models import InboundDelivery
from mailing.newsletter_models import NewsletterTestSend
from mailing.services.contacts import normalize_email


class RecordEncoder(DjangoJSONEncoder):
    def default(self, value):
        if isinstance(value, datetime):
            return value.isoformat()
        return super().default(value)


# Dependency order for restoration. Recipient fields are an explicit allowlist.
# Bodies, free-form payloads, capability tokens and third-party data stay out of
# the recipient file. The restricted copy retains complete selected rows.
RECIPIENT_FIELDS = {
    m.Contact: "email verified_at email_validation_status global_unsubscribed_at hard_bounced_at complained_at",
    m.Subscription: "audience client status verified_at unsubscribed_at",
    m.CategoryPreference: "audience client tag label enabled",
    m.ContactTag: "tag",
    m.ContactSourceMetadata: "audience client source",
    m.RecipientListMember: "recipient_list email active removed_at",
    m.ContactMonthlyEngagement: "audience client year_month opens clicks",
    m.ContactEngagementSummary: "first_open_at last_open_at first_click_at last_click_at last_bounce_at "
    "last_complaint_at last_unsubscribe_at",
    m.InboundMessage: "state sender_address recipient_address sent_at size_bytes attachment_count read_at",
    DmarcArchive: "message created_at retain_until",
    DmarcAttachment: "archive",
    DmarcReport: "attachment date_begin date_end",
    DmarcRecord: "report count disposition",
    m.BlockedSender: "scope value origin created_at",
    m.TransactionalMessage: "client campaign email template_key template_version status sent_at delivered_at "
    "first_opened_at first_clicked_at open_count click_count",
    m.CampaignRecipient: "campaign email status skip_reason sent_at delivered_at first_opened_at first_clicked_at "
    "open_count click_count",
    InboundDelivery: "message kind status created_at delivered_at",
    m.EmailEvent: "client audience campaign campaign_recipient transactional_message event_type ip country city created_at",
    m.ClientCallback: "client event_type status attempt_count last_attempt_at delivered_at",
    m.CmpCallback: "client audience event_type status attempt_count last_attempt_at delivered_at",
    m.SendFingerprint: "client email state reserved_at sent_at",
    m.SendDedupeOverride: "client email created_at expires_at uses",
    NewsletterTestSend: "issue block email via status created_at",
}
MODELS = {model._meta.label_lower: model for model in RECIPIENT_FIELDS}

UNRESOLVED = (
    "inbound raw MIME, object versions, derived bodies and attachments in object storage",
    "offloaded event Parquet, manifests and analytics caches",
    "worker queues, provider copies, callback recipients and operational logs",
    "backup retention, restore-time erasure reconciliation and independent erasure ledger",
    "staff accounts and credentials, sender configuration, content and imported or free-form records",
    "recipient field review for opaque metadata, rendered mail and shared correspondence",
)


def select_subject(email, alias):
    def rows(model, criteria):
        return model.objects.using(alias).filter(criteria).order_by("pk")

    contacts = rows(m.Contact, Q(normalized_email=email))
    contact = Q(contact__in=contacts.order_by())
    address = Q(email__iexact=email)
    messages = rows(m.TransactionalMessage, contact | address)
    recipients = rows(m.CampaignRecipient, contact | address)
    events = rows(
        m.EmailEvent,
        contact | Q(transactional_message__in=messages.order_by()) | Q(campaign_recipient__in=recipients.order_by()),
    )

    inbound_ids = [
        pk
        for pk, sender, envelope, recipient, *headers in m.InboundMessage.objects.using(alias)
        .filter(
            Q(sender_address__iexact=email) | Q(recipient__iexact=email) | Q(recipient_address__iexact=email)
            | Q(from_header__icontains=email) | Q(to_header__icontains=email) | Q(cc_header__icontains=email)
        )
        .values_list("pk", "sender_address", "recipient", "recipient_address", "from_header", "to_header", "cc_header")
        if email in {normalize_email(value) for value in (sender, envelope, recipient)}
        or any(normalize_email(address) == email for header in headers if header
               for _, address in getaddresses([header]))
    ]
    inbound = rows(m.InboundMessage, Q(pk__in=inbound_ids))
    archives = rows(DmarcArchive, Q(message__in=inbound.order_by()))
    attachments = rows(DmarcAttachment, Q(archive__in=archives.order_by()))
    reports = rows(DmarcReport, Q(attachment__in=attachments.order_by()))
    return {
        m.Contact: contacts,
        m.Subscription: rows(m.Subscription, contact),
        m.CategoryPreference: rows(m.CategoryPreference, contact),
        m.ContactTag: rows(m.ContactTag, contact),
        m.ContactSourceMetadata: rows(m.ContactSourceMetadata, contact),
        m.RecipientListMember: rows(m.RecipientListMember, contact | address),
        m.ContactMonthlyEngagement: rows(m.ContactMonthlyEngagement, contact),
        m.ContactEngagementSummary: rows(m.ContactEngagementSummary, contact),
        m.InboundMessage: inbound,
        DmarcArchive: archives,
        DmarcAttachment: attachments,
        DmarcReport: reports,
        DmarcRecord: rows(DmarcRecord, Q(report__in=reports.order_by())),
        m.BlockedSender: rows(m.BlockedSender, Q(scope=m.BlockedSender.Scope.ADDRESS, value__iexact=email)),
        m.TransactionalMessage: messages,
        m.CampaignRecipient: recipients,
        InboundDelivery: rows(
            InboundDelivery,
            Q(message__in=inbound.order_by()) | Q(outbound_message__in=messages.order_by())
            | Q(recipient__iexact=email) | Q(destination__iexact=email),
        ),
        m.EmailEvent: events,
        m.ClientCallback: rows(
            m.ClientCallback,
            Q(email_event__in=events.order_by()) | Q(transactional_message__in=messages.order_by())
            | Q(campaign_recipient__in=recipients.order_by()),
        ),
        m.CmpCallback: rows(m.CmpCallback, contact | Q(email_event__in=events.order_by())),
        m.SendFingerprint: rows(
            m.SendFingerprint,
            address | Q(transactional_message_id__in=messages.order_by().values("pk"))
            | Q(campaign_recipient_id__in=recipients.order_by().values("pk")),
        ),
        m.SendDedupeOverride: rows(m.SendDedupeOverride, address),
        NewsletterTestSend: rows(NewsletterTestSend, address),
    }


def snapshot(selection):
    return {
        model._meta.label_lower: json.loads(serializers.serialize("json", selection[model], cls=RecordEncoder))
        for model in RECIPIENT_FIELDS
    }


def recipient_export(records):
    return {
        model._meta.label_lower: [
            {name: row["fields"][name] for name in fields.split()}
            for row in records[model._meta.label_lower]
        ]
        for model, fields in RECIPIENT_FIELDS.items()
    }


def counts(records):
    return {label: len(rows) for label, rows in records.items()}


def delete_records(records, alias):
    for label, model in reversed(MODELS.items()):
        pks = [row["pk"] for row in records[label]]
        if not pks:
            continue
        deleted, by_model = model.objects.using(alias).filter(pk__in=pks).delete()
        if deleted != len(pks) or by_model != {model._meta.label: len(pks)}:
            raise ValueError("unexpected_deletion")


def restore_records(records, alias):
    for label, model in MODELS.items():
        pks = [row["pk"] for row in records[label]]
        if model.objects.using(alias).filter(pk__in=pks).exists():
            raise ValueError("restore_collision")
        for record in serializers.deserialize("json", json.dumps(records[label]), using=alias):
            # force_insert avoids Django's raw save overwriting an existing row.
            record.object.save_base(using=alias, raw=True, force_insert=True)
