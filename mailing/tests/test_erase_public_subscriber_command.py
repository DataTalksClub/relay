import json
from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from mailing.models import Audience, Client, Contact, ContactSourceMetadata, OperatorAudit, Organization, Subscription

pytestmark = pytest.mark.django_db


@pytest.fixture
def unslop():
    organization = Organization.objects.create(name="Unslop", slug="unslop")
    audience = Audience.objects.create(organization=organization, name="Unslop", slug="unslop")
    client = Client.objects.create(organization=organization, name="Unslop", slug="unslop")
    return {"audience": audience, "client": client}


def make_subscriber(unslop, email="test@example.com"):
    contact = Contact.objects.create(email=email, normalized_email=email)
    Subscription.objects.create(contact=contact, audience=unslop["audience"], client=unslop["client"], status="pending")
    ContactSourceMetadata.objects.create(
        contact=contact, audience=unslop["audience"], client=unslop["client"], source="website-signup"
    )
    return contact


def run(*args):
    out = StringIO()
    call_command("erase_public_subscriber", "--client", "unslop", "--operator", "ops", *args, stdout=out)
    return json.loads(out.getvalue())


def test_dry_run_changes_nothing(unslop):
    make_subscriber(unslop)

    report = run("--email", "test@example.com", "--dry-run")

    assert report["would_erase"] is True
    assert Subscription.objects.count() == 1
    assert OperatorAudit.objects.filter(action="contact.erase_dry_run").count() == 1


def test_confirm_removes_subscription_and_consent_evidence(unslop):
    contact = make_subscriber(unslop)

    report = run("--email", "Test@Example.com", "--confirm", "--reason", "live check")

    assert report["erased"] is True
    assert Subscription.objects.count() == 0
    assert ContactSourceMetadata.objects.count() == 0
    contact.refresh_from_db()
    assert contact.normalized_email.endswith("@erased.invalid")
    audit = OperatorAudit.objects.get(action="contact.erase")
    assert "test@example.com" not in json.dumps(audit.metadata).lower()


def test_unknown_address_and_client(unslop):
    assert run("--email", "nobody@example.com", "--confirm")["erased"] is False
    with pytest.raises(CommandError):
        call_command("erase_public_subscriber", "--client", "nope", "--email", "a@b.co", "--operator", "x", "--dry-run")
