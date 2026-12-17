from io import StringIO
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

from jobs.models import Job, Schedule
from jobs.services import TASK_TYPE_WEBHOOK
from mailing.management.commands.db_preflight import Command as DbPreflightCommand
from mailing.models import Client, EmailLayout, EmailTemplate, Organization
from mailing.services.email_layouts import upsert_layout_for_client

pytestmark = pytest.mark.django_db


def _make_org_and_client(org_slug="datatalksclub", client_slug="dtc-website", **client_kwargs):
    org, _ = Organization.objects.get_or_create(
        slug=org_slug,
        defaults={"name": org_slug},
    )
    client = Client.objects.create(
        organization=org,
        name=client_slug,
        slug=client_slug,
        **client_kwargs,
    )
    return org, client


def _add_markdown_template(client, key="event-registration", is_active=True):
    return EmailTemplate.objects.create(
        client=client,
        key=key,
        name=key,
        subject="Welcome",
        markdown_body="Hello {{ name }}",
        is_active=is_active,
    )


def test_missing_layout_blocks_with_cli_remediation_for_known_and_unknown_clients():
    """A missing row is never created by a deploy check: it fails with the CLI command."""
    _, known = _make_org_and_client()
    _add_markdown_template(known)
    _, unknown = _make_org_and_client(org_slug="custom-org", client_slug="custom-site")
    _add_markdown_template(unknown)

    out = StringIO()
    with pytest.raises(CommandError) as exc:
        call_command("check_client_contracts", stdout=out)
    msg = str(exc.value)
    for label in ("datatalksclub/dtc-website", "custom-org/custom-site"):
        assert label in msg
    assert msg.count("missing email_layout (layout_not_found)") == 2
    assert "relay layout --set-file <layout.html> --brand <brand> --website <url>" in msg
    assert "connection scoped to datatalksclub/dtc-website" in msg
    assert "set_email_layout dtc-website --organization datatalksclub --layout-file <layout.html>" in msg
    assert "set_email_layout custom-site --organization custom-org --layout-file <layout.html>" in msg
    assert not EmailLayout.objects.exists()
    assert "Client contracts OK" not in out.getvalue()

    # Publishing the row through the write path the CLI uses is the whole fix.
    for client in (known, unknown):
        upsert_layout_for_client(client, {"brand_name": "Operator Brand", "layout_html": "{{ body_html }}"})
    out = StringIO()
    call_command("check_client_contracts", stdout=out)
    assert "Client contracts OK: checked=2 (validated, not written)." in out.getvalue()
    assert EmailLayout.objects.filter(brand_name="Operator Brand").count() == 2


@pytest.mark.parametrize("bad_origins", [[], [""], ["http://datatalks.club"]])
def test_webhook_client_with_missing_or_invalid_origins_blocks_deploy(bad_origins):
    _, client = _make_org_and_client(
        relay_webhook_signing_secret="whsec_secret_never_print",
        relay_webhook_allowed_origins=bad_origins,
    )
    EmailLayout.objects.create(
        client=client,
        sender_id="",
        brand_name="DataTalks.Club",
        layout_html="{{ body_html|safe }}",
    )

    with pytest.raises(CommandError) as exc:
        call_command("check_client_contracts")
    msg = str(exc.value)
    assert "datatalksclub/dtc-website" in msg
    assert "relay_webhook_allowed_origins" in msg
    assert "origin_not_configured" in msg
    assert "whsec_secret_never_print" not in msg


def test_webhook_job_history_without_origins_or_secret_blocks_deploy():
    _, client = _make_org_and_client()
    Job.objects.create(
        client=client,
        idempotency_key="job-1",
        task_type=TASK_TYPE_WEBHOOK,
        task={"url": "https://datatalks.club/hook"},
    )

    with pytest.raises(CommandError) as exc:
        call_command("check_client_contracts")
    msg = str(exc.value)
    assert "datatalksclub/dtc-website" in msg
    assert "origin_not_configured" in msg
    assert "webhook_signing_secret_not_configured" in msg


def test_enabled_webhook_schedule_without_origins_blocks_deploy():
    _, client = _make_org_and_client(relay_webhook_signing_secret="whsec_test")
    Schedule.objects.create(
        client=client,
        name="sync",
        cron="0 * * * *",
        task_type=TASK_TYPE_WEBHOOK,
        task={"url": "https://datatalks.club/hook"},
        enabled=True,
        next_run_at=timezone.now(),
    )

    with pytest.raises(CommandError) as exc:
        call_command("check_client_contracts")
    assert "origin_not_configured" in str(exc.value)


def test_complete_client_is_allowed_through_without_printing_secret():
    _, client = _make_org_and_client(
        relay_webhook_signing_secret="whsec_do_not_leak",
        relay_webhook_allowed_origins=["https://datatalks.club"],
    )
    _add_markdown_template(client)
    EmailLayout.objects.create(
        client=client,
        sender_id="",
        brand_name="DataTalks.Club",
        layout_html="{{ body_html|safe }}",
    )
    Job.objects.create(
        client=client,
        idempotency_key="job-ok",
        task_type=TASK_TYPE_WEBHOOK,
        task={"url": "https://datatalks.club/hook"},
    )

    out = StringIO()
    call_command("check_client_contracts", stdout=out)
    output = out.getvalue()
    assert "Client contracts OK: checked=1 (validated, not written)." in output
    assert "whsec_do_not_leak" not in output


def test_inactive_or_non_contract_clients_do_not_block_deploy():
    _, inactive = _make_org_and_client(
        org_slug="custom-org",
        client_slug="retired-site",
        is_active=False,
        relay_webhook_signing_secret="whsec_retired",
        relay_webhook_allowed_origins=[],
    )
    _add_markdown_template(inactive)
    _make_org_and_client(org_slug="bench", client_slug="bench-client")

    out = StringIO()
    call_command("check_client_contracts", stdout=out)
    assert "Client contracts OK: checked=1 (validated, not written)." in out.getvalue()


def test_db_preflight_blocks_deploy_on_incomplete_client_and_allows_complete_client():
    _, client = _make_org_and_client(
        relay_webhook_signing_secret="whsec_test",
        relay_webhook_allowed_origins=[],
    )
    _add_markdown_template(client)

    connection = MagicMock(vendor="postgresql")
    cursor = connection.cursor.return_value.__enter__.return_value
    cursor.fetchone.return_value = ("relay_app", "relay_app", "relay")
    cursor.fetchall.return_value = [("r", "public.clients", "relay_app")]

    with (
        patch("mailing.management.commands.db_preflight.connections", {"default": connection}),
        patch("mailing.management.commands.db_preflight.call_command") as migrate,
        patch("mailing.management.commands.migrate_before_start.call_command", new=migrate),
        pytest.raises(CommandError, match="origin_not_configured") as exc,
    ):
        DbPreflightCommand().handle(expected_role="relay_app", expected_database="relay")
    assert "datatalksclub/dtc-website" in str(exc.value)
    assert "Do not replace serving containers." in str(exc.value)

    client.relay_webhook_allowed_origins = ["https://datatalks.club"]
    client.save(update_fields=["relay_webhook_allowed_origins"])

    # The webhook contract is fixed but the layout is still missing: the
    # preflight does not create it, it names the CLI command that publishes one.
    out = StringIO()
    with (
        patch("mailing.management.commands.db_preflight.connections", {"default": connection}),
        patch("mailing.management.commands.db_preflight.call_command") as migrate,
        patch("mailing.management.commands.migrate_before_start.call_command", new=migrate),
        pytest.raises(CommandError, match="layout_not_found") as exc,
    ):
        DbPreflightCommand(stdout=out).handle(expected_role="relay_app", expected_database="relay")
    assert "relay layout --set-file" in str(exc.value)
    assert not EmailLayout.objects.exists()

    # An operator publishes the layout (the write path of `relay layout
    # --set-file`); the same preflight then passes without touching the row.
    upsert_layout_for_client(client, {"brand_name": "Operator Brand", "layout_html": "{{ body_html }}"})
    out = StringIO()
    with (
        patch("mailing.management.commands.db_preflight.connections", {"default": connection}),
        patch("mailing.management.commands.db_preflight.call_command") as migrate,
        patch("mailing.management.commands.migrate_before_start.call_command", new=migrate),
    ):
        DbPreflightCommand(stdout=out).handle(expected_role="relay_app", expected_database="relay")
    assert "Client contracts OK: checked=1 layout_policy=read-only (validated, not written)." in out.getvalue()
    assert "DB preflight PASS" in out.getvalue()
    assert EmailLayout.objects.get(client=client, sender_id="").brand_name == "Operator Brand"
