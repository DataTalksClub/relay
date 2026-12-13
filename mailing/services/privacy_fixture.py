"""Fixed, non-deliverable person and a control for the Relay adapter."""

from uuid import uuid4

from django.utils import timezone

from mailing import models as m
from mailing.dmarc_models import DmarcArchive, DmarcAttachment, DmarcRecord, DmarcReport
from mailing.inbound_routing_models import InboundDelivery, InboundDomain, InboundMailbox
from mailing.newsletter_models import NewsletterIssue, NewsletterTestSend

SUBJECT = "relay-privacy-subject@example.test"
CONTROL = "relay-privacy-control@example.test"
RESTRICTED_MARKER = "synthetic restricted fixture payload"


def seed(alias):
    def create(model, **kwargs):
        return model.objects.using(alias).create(**kwargs)

    now = timezone.now()
    org = create(m.Organization, name="Synthetic", slug="synthetic")
    client = create(m.Client, organization=org, name="Synthetic", slug="synthetic")
    audience = create(m.Audience, organization=org, name="Synthetic", slug="synthetic")
    subject = create(m.Contact, email=SUBJECT)
    control = create(m.Contact, email=CONTROL)
    create(m.Subscription, contact=subject, client=client, audience=audience, status="subscribed")
    create(m.Subscription, contact=control, client=client, audience=audience, status="subscribed")
    other_org = create(m.Organization, name="Other synthetic", slug="other-synthetic")
    other_audience = create(m.Audience, organization=other_org, name="Other synthetic", slug="synthetic")
    create(m.Subscription, contact=subject, audience=other_audience, status="pending")
    create(m.CategoryPreference, contact=subject, client=client, audience=audience, tag="fixture")
    tag = create(m.Tag, audience=audience, name="Fixture")
    create(m.ContactTag, contact=subject, tag=tag)
    create(m.ContactSourceMetadata, contact=subject, client=client, audience=audience,
           source="fixture", metadata={"private": RESTRICTED_MARKER})
    recipient_list = create(m.RecipientList, client=client, audience=audience, key="fixture", name="Fixture")
    create(m.RecipientListMember, contact=subject, email=SUBJECT, recipient_list=recipient_list,
           source_object_key="fixture-subject")
    create(m.ContactMonthlyEngagement, contact=subject, client=client, audience=audience, year_month="2026-01", opens=3)
    create(m.ContactEngagementSummary, contact=subject, first_open_at=now)

    # bulk_create avoids InboundDomain.save(), which provisions defaults via the default database.
    domain, = InboundDomain.objects.using(alias).bulk_create(
        [InboundDomain(client=client, name="example.test", from_email="relay@example.test")]
    )
    mailbox = create(InboundMailbox, domain=domain, local_part="fixture", kind="forward", destinations=["destination@example.test"])
    inbound = create(m.InboundMessage, from_header="Fixture <sender@example.test>",
                     cc_header=f"Fixture Subject <{SUBJECT.upper()}>", snippet=RESTRICTED_MARKER)
    create(m.InboundMessage, sender_address=CONTROL, cc_header=f"neighbor-{SUBJECT}")
    archive = create(DmarcArchive, message=inbound, domain=domain, raw_eml=RESTRICTED_MARKER.encode(), retain_until=now)
    attachment = create(DmarcAttachment, archive=archive, filename="fixture.xml", payload=RESTRICTED_MARKER.encode())
    report = create(DmarcReport, attachment=attachment, date_begin=now, date_end=now)
    create(DmarcRecord, report=report, source_ip="192.0.2.1", count=1)
    create(m.BlockedSender, value=SUBJECT, origin_message=inbound)
    template = create(m.EmailTemplate, client=client, key="fixture", name="Fixture")
    message = create(m.TransactionalMessage, client=client, contact=subject, email=SUBJECT, template=template,
                     template_key="fixture", subject="Fixture", text_body=RESTRICTED_MARKER, inbound_source=inbound)
    create(InboundDelivery, message=inbound, mailbox=mailbox, kind="forward", destination=SUBJECT,
           outbound_message=message)
    campaign = create(m.Campaign, client=client, audience=audience, subject="Fixture")
    recipient = create(m.CampaignRecipient, campaign=campaign, contact=subject, email=SUBJECT,
                       tracking_token_hash=RESTRICTED_MARKER)
    event = create(m.EmailEvent, campaign_recipient=recipient, event_type="open", ip="192.0.2.2")
    endpoint = create(m.CallbackEndpoint, client=client, url="https://example.test/fixture",
                      signing_secret=RESTRICTED_MARKER)
    create(m.ClientCallback, client=client, endpoint=endpoint, event_type="queued", event_id=uuid4(),
           transactional_message=message, next_attempt_at=now, body=RESTRICTED_MARKER)
    create(m.CmpCallback, email_event=event, event_id="fixture", event_type="open", next_attempt_at=now)
    create(m.SendFingerprint, client=client, email=SUBJECT, state="reserved", reserved_at=now,
           transactional_message_id=message.pk)
    create(m.SendDedupeOverride, client=client, email=SUBJECT, expires_at=now)
    issue = create(NewsletterIssue, client=client, key="fixture", subject="Fixture")
    create(NewsletterTestSend, issue=issue, email=SUBJECT, via="ses", status="sent")
