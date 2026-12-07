from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from mailing.models import Client, Organization

pytestmark = pytest.mark.django_db


def test_set_client_webhook_contract_sets_normalized_origins_and_preserves_secret():
    org = Organization.objects.create(name="DataTalks.Club", slug="datatalksclub")
    client = Client.objects.create(
        organization=org,
        name="DataTalks.Club Website",
        slug="dtc-website",
        relay_webhook_signing_secret="whsec_existing_do_not_print",
    )
    out = StringIO()
    call_command(
        "set_client_webhook_contract",
        "dtc-website",
        "--organization",
        "datatalksclub",
        "--origin",
        "HTTPS://DataTalks.Club/",
        "--origin",
        "https://datatalks.club",
        stdout=out,
    )
    client.refresh_from_db()
    assert client.relay_webhook_allowed_origins == ["https://datatalks.club"]
    assert client.relay_webhook_signing_secret == "whsec_existing_do_not_print"
    assert "whsec_existing_do_not_print" not in out.getvalue()
    assert "origins=https://datatalks.club" in out.getvalue()
    assert "signing_secret=configured" in out.getvalue()


def test_set_client_webhook_contract_updates_signing_secret_from_env_without_printing(monkeypatch):
    org = Organization.objects.create(name="DataTalks.Club", slug="datatalksclub")
    client = Client.objects.create(
        organization=org,
        name="DTC Courses",
        slug="dtc-courses",
    )
    monkeypatch.setenv("TEST_WEBHOOK_SECRET", "whsec_super_secret_value")
    out = StringIO()
    call_command(
        "set_client_webhook_contract",
        "dtc-courses",
        "--organization",
        "datatalksclub",
        "--origin",
        "https://dev.datatalks.club",
        "--signing-secret-env",
        "TEST_WEBHOOK_SECRET",
        stdout=out,
    )
    client.refresh_from_db()
    assert client.relay_webhook_allowed_origins == ["https://dev.datatalks.club"]
    assert client.relay_webhook_signing_secret == "whsec_super_secret_value"
    assert "whsec_super_secret_value" not in out.getvalue()
    assert "signing_secret=configured" in out.getvalue()


def test_set_client_webhook_contract_rejects_empty_origins_and_invalid_origins():
    org = Organization.objects.create(name="DataTalks.Club", slug="datatalksclub")
    Client.objects.create(organization=org, name="DTC Website", slug="dtc-website")

    with pytest.raises(CommandError, match="origin_not_configured"):
        call_command("set_client_webhook_contract", "dtc-website", "--organization", "datatalksclub")

    with pytest.raises(CommandError, match="Invalid webhook origin"):
        call_command(
            "set_client_webhook_contract",
            "dtc-website",
            "--organization",
            "datatalksclub",
            "--origin",
            "http://datatalks.club",
        )

    with pytest.raises(CommandError, match="Invalid webhook origin"):
        call_command(
            "set_client_webhook_contract",
            "dtc-website",
            "--organization",
            "datatalksclub",
            "--origin",
            "https://datatalks.club/internal/jobs/run",
        )


def test_set_client_webhook_contract_check_fails_loudly_when_empty_or_missing():
    org = Organization.objects.create(name="DataTalks.Club", slug="datatalksclub")
    client = Client.objects.create(organization=org, name="DTC Website", slug="dtc-website")

    with pytest.raises(CommandError, match="origin_not_configured"):
        call_command(
            "set_client_webhook_contract",
            "dtc-website",
            "--organization",
            "datatalksclub",
            "--check",
        )

    client.relay_webhook_allowed_origins = ["https://other.example"]
    client.save(update_fields=["relay_webhook_allowed_origins"])
    with pytest.raises(CommandError, match="origin_not_configured"):
        call_command(
            "set_client_webhook_contract",
            "dtc-website",
            "--organization",
            "datatalksclub",
            "--origin",
            "https://datatalks.club",
            "--check",
        )

    client.relay_webhook_allowed_origins = ["https://datatalks.club"]
    client.save(update_fields=["relay_webhook_allowed_origins"])
    out = StringIO()
    call_command(
        "set_client_webhook_contract",
        "dtc-website",
        "--organization",
        "datatalksclub",
        "--origin",
        "https://datatalks.club",
        "--check",
        stdout=out,
    )
    assert "Webhook contract OK" in out.getvalue()


def test_set_client_webhook_contract_rejects_blank_origin_and_check_fails_when_secret_only():
    org = Organization.objects.create(name="DataTalks.Club", slug="datatalksclub")
    Client.objects.create(
        organization=org,
        name="DTC Website",
        slug="dtc-website",
        relay_webhook_signing_secret="whsec_configured_but_no_origins",
    )

    with pytest.raises(CommandError, match="Invalid webhook origin"):
        call_command(
            "set_client_webhook_contract",
            "dtc-website",
            "--organization",
            "datatalksclub",
            "--origin",
            "   ",
        )

    with pytest.raises(CommandError, match="origin_not_configured"):
        call_command(
            "set_client_webhook_contract",
            "dtc-website",
            "--organization",
            "datatalksclub",
            "--check",
        )
