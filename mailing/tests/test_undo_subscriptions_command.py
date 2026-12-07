import json
from datetime import timedelta
from io import StringIO

import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

from mailing.models import (
    Audience,
    Client,
    Contact,
    ContactTag,
    EmailEvent,
    EmailEventType,
    OperatorAudit,
    Organization,
    Subscription,
    SubscriptionStatus,
)
from mailing.services.contact_import_export import bulk_import_contacts_for_client
from mailing.services.subscription_undo import DRY_RUN_ACTION, UNDO_ACTION

pytestmark = pytest.mark.django_db

TAG = "backfill-2026-12-07"


@pytest.fixture
def scope():
    organization = Organization.objects.create(name="DTC", slug="dtc-org")
    audience = Audience.objects.create(organization=organization, name="DTC", slug="dtc")
    client = Client.objects.create(organization=organization, name="Newsletter", slug="dtc-newsletter")
    other = Client.objects.create(organization=organization, name="Courses", slug="dtc-courses")
    return {"audience": audience, "client": client, "other": other}


def push(scope, emails, tags=(TAG,), status="subscribed"):
    return bulk_import_contacts_for_client(
        {
            "audience": "dtc",
            "client": "dtc-newsletter",
            "contacts": [{"email": email, "status": status, "verified": True, "tags": list(tags)} for email in emails],
        },
        scope["client"],
    )


def run(*args):
    out = StringIO()
    call_command("undo_subscriptions", "--audience", "dtc", "--client", "dtc-newsletter", *args, stdout=out)
    return json.loads(out.getvalue())


def age(subscription, days):
    Subscription.objects.filter(pk=subscription.pk).update(created_at=timezone.now() - timedelta(days=days))


def test_requires_exactly_one_of_dry_run_or_confirm(scope):
    with pytest.raises(CommandError):
        call_command("undo_subscriptions", "--audience", "dtc", "--tag", TAG, "--operator", "ops")
    with pytest.raises(CommandError):
        call_command(
            "undo_subscriptions", "--audience", "dtc", "--tag", TAG, "--operator", "ops", "--dry-run", "--confirm"
        )


def test_requires_one_selector(scope):
    with pytest.raises(CommandError):
        run("--operator", "ops", "--dry-run")
    with pytest.raises(CommandError):
        run("--operator", "ops", "--dry-run", "--tag", TAG, "--subscription-id", "1")


def test_dry_run_by_tag_reports_and_audits_without_writing(scope):
    push(scope, ["a@example.org", "b@example.org"])

    report = run("--tag", TAG, "--operator", "ops", "--dry-run")

    assert report["dry_run"] is True
    assert report["would_delete_subscriptions"] == 2
    assert report["would_delete_contacts"] == 2
    assert Subscription.objects.count() == 2
    assert Contact.objects.count() == 2
    audit = OperatorAudit.objects.get(pk=report["audit_id"])
    assert audit.action == DRY_RUN_ACTION
    assert audit.metadata["operator"] == "ops"
    assert "a@example.org" not in json.dumps(audit.metadata)
    assert "a@example.org" not in json.dumps(report)


def test_confirm_by_tag_deletes_push_created_rows_and_audits(scope):
    operator = get_user_model().objects.create(username="ops")
    push(scope, ["a@example.org", "b@example.org"])
    push(scope, ["keep@example.org"], tags=("other-push",))

    report = run("--tag", TAG, "--operator", "ops", "--reason", "test", "--confirm")

    assert report["delete_subscriptions"] == 2
    assert report["delete_contacts"] == 2
    assert list(Contact.objects.values_list("normalized_email", flat=True)) == ["keep@example.org"]
    assert Subscription.objects.filter(status=SubscriptionStatus.UNSUBSCRIBED).count() == 0
    audit = OperatorAudit.objects.get(pk=report["audit_id"])
    assert audit.action == UNDO_ACTION
    assert audit.actor == operator
    assert len(audit.metadata["subscription_ids"]) == 2


def test_undo_is_a_delete_not_an_unsubscribe(scope):
    push(scope, ["a@example.org"])

    run("--tag", TAG, "--operator", "ops", "--confirm")

    assert not Subscription.objects.exists()
    assert not Contact.objects.filter(global_unsubscribed_at__isnull=False).exists()


def test_preexisting_subscription_updated_by_push_is_kept(scope):
    push(scope, ["old@example.org"], tags=(), status="pending")
    age(Subscription.objects.get(), days=3)
    push(scope, ["old@example.org", "new@example.org"])

    report = run("--tag", TAG, "--operator", "ops", "--confirm")

    assert report["delete_subscriptions"] == 1
    assert report["skipped_preexisting"] == 1
    assert report["remove_contact_tags"] == 0
    assert Subscription.objects.get().contact.normalized_email == "old@example.org"


def test_unsubscribed_rows_are_never_touched(scope):
    push(scope, ["gone@example.org"], status="unsubscribed")

    report = run("--tag", TAG, "--operator", "ops", "--confirm")

    assert report["skipped_unsubscribed"] == 1
    assert Subscription.objects.get().status == SubscriptionStatus.UNSUBSCRIBED


def test_contact_with_other_history_is_kept_and_untagged(scope):
    push(scope, ["a@example.org"])
    contact = Contact.objects.get()
    Subscription.objects.create(
        contact=contact, audience=scope["audience"], client=scope["other"], status=SubscriptionStatus.SUBSCRIBED
    )

    report = run("--tag", TAG, "--operator", "ops", "--confirm")

    assert report["delete_subscriptions"] == 1
    assert report["delete_contacts"] == 0
    assert report["remove_contact_tags"] == 1
    assert Contact.objects.filter(pk=contact.pk).exists()
    assert not ContactTag.objects.filter(contact=contact, tag__slug=TAG).exists()
    assert Subscription.objects.get().client == scope["other"]


def test_contact_with_events_or_suppression_is_kept(scope):
    push(scope, ["evt@example.org", "bounced@example.org"])
    evt = Contact.objects.get(normalized_email="evt@example.org")
    EmailEvent.objects.create(
        contact=evt, audience=scope["audience"], client=scope["client"], event_type=EmailEventType.OPEN
    )
    Contact.objects.filter(normalized_email="bounced@example.org").update(hard_bounced_at=timezone.now())

    report = run("--tag", TAG, "--operator", "ops", "--confirm")

    assert report["delete_subscriptions"] == 2
    assert report["delete_contacts"] == 0
    assert Contact.objects.count() == 2


def test_by_id_respects_scope_and_reports_missing(scope):
    push(scope, ["a@example.org", "b@example.org"])
    a, b = Subscription.objects.order_by("contact__normalized_email")
    foreign = Subscription.objects.create(
        contact=a.contact, audience=scope["audience"], client=scope["other"], status=SubscriptionStatus.SUBSCRIBED
    )

    report = run(
        "--subscription-id",
        str(a.pk),
        "--subscription-id",
        str(foreign.pk),
        "--subscription-id",
        "999999",
        "--operator",
        "ops",
        "--confirm",
    )

    assert report["delete_subscriptions"] == 1
    assert report["not_found"] == 2
    assert not Subscription.objects.filter(pk=a.pk).exists()
    assert Subscription.objects.filter(pk__in=[b.pk, foreign.pk]).count() == 2


def test_ids_file_and_created_after(scope, tmp_path):
    push(scope, ["a@example.org", "b@example.org"])
    a, b = Subscription.objects.order_by("contact__normalized_email")
    age(a, days=2)
    ids = tmp_path / "ids.txt"
    ids.write_text(f"{a.pk}\n{b.pk}\n")
    cutoff = (timezone.now() - timedelta(days=1)).isoformat()

    report = run("--ids-file", str(ids), "--created-after", cutoff, "--operator", "ops", "--keep-contacts", "--confirm")

    assert report["delete_subscriptions"] == 1
    assert report["skipped_preexisting"] == 1
    assert report["delete_contacts"] == 0
    assert list(Subscription.objects.values_list("pk", flat=True)) == [a.pk]
    assert Contact.objects.count() == 2
