"""EmailLayout rows are operator-published; deployment validates and never writes.

Hub intake 40d4eb7b. Until this change ``db_preflight`` ran
``ensure_default_layouts()`` on every deploy, which rewrote each existing
layout row from a packaged default -- including rows published through the
Relay CLI. The row is now the only source of a client's shell: the CLI (the
layout API behind ``relay layout --set-file``) writes it, the application
renders it, and the deploy checks only confirm it exists.
"""

import ast
import json
import os
import re
import subprocess
import sys
from io import StringIO
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from django.conf import settings
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client as DjangoClient
from django.urls import reverse

from mailing.management.commands.db_preflight import Command as DbPreflightCommand
from mailing.management.commands.set_email_layout import Command as SetEmailLayoutCommand
from mailing.models import Client, EmailLayout, EmailTemplate, Organization
from mailing.services.auth import create_client_api_key
from mailing.services.email_layouts import get_layout_for_client, render_with_layout, upsert_layout_for_client
from mailing.tests.layout_starters import DTC_COMMON_LAYOUT_PATH, starter_layouts

REPO = Path(__file__).resolve().parents[2]

pytestmark = pytest.mark.django_db(transaction=True)

# What each brand's operator published. Neither equals any starter, so a
# "refresh" from packaged content would show up as a diff.
DTC_ROW = {
    "brand_name": "DataTalks.Club",
    "website_url": "https://datatalks.club",
    "logo_url": "https://example.com/dtc-wordmark.png",
    "layout_html": "<main data-published=\"dtc\">{{ brand_name }} {{ body_html }}</main>",
}
DTC_SENDER_ROW = {
    "brand_name": "DataTalks.Club Courses",
    "website_url": "https://courses.datatalks.club",
    "logo_url": "https://example.com/courses-wordmark.png",
    "layout_html": "<main data-published=\"dtc-sender\">{{ brand_name }} {{ body_html }}</main>",
}
AISL_ROW = {
    "brand_name": "AI Shipping Labs",
    "website_url": "https://aishippinglabs.com",
    "logo_url": "",
    "layout_html": "<main data-published=\"aisl\">{{ brand_name }} {{ body_html }}</main>",
}
AISL_SENDER_ROW = {
    "brand_name": "AISL Lab",
    "website_url": "https://aishippinglabs.com/lab",
    "logo_url": "https://example.com/lab.png",
    "layout_html": "<main data-published=\"aisl-sender\">{{ brand_name }} {{ body_html }}</main>",
}

SNAPSHOT_FIELDS = (
    "client__slug",
    "sender_id",
    "brand_name",
    "website_url",
    "logo_url",
    "layout_html",
    "created_at",
    "updated_at",
)


def layout_rows():
    return list(EmailLayout.objects.order_by("client__slug", "sender_id").values_list(*SNAPSHOT_FIELDS))


def make_client(org_slug, slug, **client_kwargs):
    org, _ = Organization.objects.get_or_create(slug=org_slug, defaults={"name": org_slug})
    return Client.objects.create(
        organization=org,
        name=slug,
        slug=slug,
        is_active=True,
        default_sender_id="hello",
        sender_emails=[{"id": "hello", "email": f"hello@{slug}.example.com"}],
        relay_webhook_allowed_origins=["https://example.com"],
        relay_webhook_signing_secret="whsec_test",
        **client_kwargs,
    )


def add_markdown_template(client, key="event-registration"):
    return EmailTemplate.objects.create(
        client=client,
        key=key,
        name=key,
        subject="Hello {{ name }}",
        markdown_body="# Hi {{ name }}",
        is_active=True,
    )


def publish(client, payload, sender_id=""):
    """The write path of `relay layout --set-file` (the layout API)."""
    return upsert_layout_for_client(client, {**payload, "sender_id": sender_id})


def run_db_preflight():
    """The deploy driver's command, with the PostgreSQL identity checks stubbed."""
    connection = MagicMock(vendor="postgresql")
    cursor = connection.cursor.return_value.__enter__.return_value
    cursor.fetchone.return_value = ("relay_app", "relay_app", "relay")
    cursor.fetchall.return_value = [("r", "public.clients", "relay_app")]
    out = StringIO()
    with (
        patch("mailing.management.commands.db_preflight.connections", {"default": connection}),
        patch("mailing.management.commands.db_preflight.call_command") as migrate,
        patch("mailing.management.commands.migrate_before_start.call_command", new=migrate),
    ):
        DbPreflightCommand(stdout=out).handle(
            expected_role="relay_app", expected_database="relay", layout_policy="read-only"
        )
    return out.getvalue()


def two_branded_clients_with_sender_overrides():
    dtc = make_client("datatalksclub", "dtc-courses")
    aisl = make_client("aishl", "aisl")
    for client in (dtc, aisl):
        add_markdown_template(client)
    publish(dtc, DTC_ROW)
    publish(dtc, DTC_SENDER_ROW, sender_id="courses")
    publish(aisl, AISL_ROW)
    publish(aisl, AISL_SENDER_ROW, sender_id="lab")
    return dtc, aisl


def test_deploy_checks_never_write_rows_of_two_brands_or_their_sender_overrides():
    """Every deploy-time check leaves every row byte for byte as published."""
    dtc, aisl = two_branded_clients_with_sender_overrides()
    before = layout_rows()
    assert len(before) == 4

    contracts = StringIO()
    call_command("check_client_contracts", stdout=contracts)
    assert "Client contracts OK: checked=2 (validated, not written)." in contracts.getvalue()
    preflight = run_db_preflight()
    assert "layout_policy=read-only (validated, not written)" in preflight
    assert "DB preflight PASS" in preflight
    # The startup gate every container role runs (migrate_before_start).
    call_command("migrate_before_start", verbosity=0)

    assert layout_rows() == before
    # Rendering still reads exactly what was published, per brand and per sender.
    html, layout = render_with_layout(client=dtc, subject="s", body_html="<p>x</p>")
    assert 'data-published="dtc"' in html and "DataTalks.Club" in html and layout.brand_name == "DataTalks.Club"
    html, layout = render_with_layout(client=dtc, subject="s", body_html="<p>x</p>", sender_id="courses")
    assert 'data-published="dtc-sender"' in html and layout.brand_name == "DataTalks.Club Courses"
    html, layout = render_with_layout(client=aisl, subject="s", body_html="<p>x</p>")
    assert 'data-published="aisl"' in html and "AI Shipping Labs" in html
    html, layout = render_with_layout(client=aisl, subject="s", body_html="<p>x</p>", sender_id="lab")
    assert 'data-published="aisl-sender"' in html and layout.brand_name == "AISL Lab"
    # A sender without its own row still renders the client default.
    layout, is_override = get_layout_for_client(aisl, sender_id="hello")
    assert not is_override and layout.brand_name == "AI Shipping Labs"


def test_rows_that_differ_from_the_starters_are_not_refreshed():
    """The old defect: non-DTC rows were rewritten from packaged defaults on deploy."""
    _, aisl = two_branded_clients_with_sender_overrides()
    starter_html = starter_layouts()["aisl"]["layout_html"]
    assert EmailLayout.objects.get(client=aisl, sender_id="").layout_html != starter_html
    before = layout_rows()

    call_command("check_client_contracts", stdout=StringIO())
    run_db_preflight()

    assert layout_rows() == before
    assert EmailLayout.objects.get(client=aisl, sender_id="").layout_html != starter_html


def test_client_without_a_row_gets_none_from_a_deploy_and_is_named_with_the_cli_fix():
    """Known missing config: fail closed and point at the CLI, for a starter slug and an unknown one."""
    known = make_client("datatalksclub", "dtc-website")  # a slug the old code seeded
    unknown = make_client("custom-org", "custom-site")
    for client in (known, unknown):
        add_markdown_template(client)
    before = layout_rows()

    with pytest.raises(CommandError) as exc:
        call_command("check_client_contracts", stdout=StringIO())
    message = str(exc.value)
    assert message.count("missing email_layout (layout_not_found)") == 2
    assert "datatalksclub/dtc-website" in message and "custom-org/custom-site" in message
    assert "relay layout --set-file <layout.html> --brand <brand> --website <url>" in message
    assert "connection scoped to custom-org/custom-site" in message
    with pytest.raises(CommandError, match="layout_not_found"), patch("sys.stderr", new_callable=StringIO):
        run_db_preflight()
    call_command("migrate_before_start", verbosity=0)

    assert layout_rows() == before
    assert not EmailLayout.objects.filter(client__in=[known, unknown]).exists()
    # No fallback shell either: the client cannot render until an operator publishes one.
    from mailing.services.email_layouts import MissingEmailLayout  # noqa: PLC0415

    with pytest.raises(MissingEmailLayout):
        render_with_layout(client=known, subject="s", body_html="<p>x</p>")


def test_cli_layout_edit_survives_deploy_validation_and_reads_back(live_server, tmp_path):
    """The supported path end to end: the real `relay layout` CLI, then the deploy check."""
    org = Organization.objects.create(name="DataTalks.Club", slug="datatalksclub")
    client = Client.objects.create(
        organization=org,
        name="DTC",
        slug="dtc-website",
        default_sender_id="hello",
        sender_emails=[{"id": "hello", "email": "hello@example.com"}],
        relay_webhook_allowed_origins=["https://example.com"],
        relay_webhook_signing_secret="whsec_test",
    )
    raw_key = "relay_layout_ownership_test_key_000000000000"
    create_client_api_key(client=client, name="t", raw_api_key=raw_key)
    add_markdown_template(client, "password_reset")
    assert not EmailLayout.objects.exists()

    def relay(*args):
        # The installed CLI is not needed: the packaged entry point is run from the source tree.
        env = {
            key: value for key, value in os.environ.items()
            if key not in {"RELAY_URL", "RELAY_API_KEY", "DATAMAILER_URL", "DATAMAILER_API_KEY", "RELAY_CONFIG"}
        }
        env["DATAMAILER_CONFIG"] = str(tmp_path / "no-config.toml")
        env["PYTHONPATH"] = str(REPO / "cli")
        return subprocess.run(
            [sys.executable, "-m", "datamailer_cli", *args],
            cwd=tmp_path, env=env, capture_output=True, text=True, check=False, timeout=60,
        )

    def cli(*args):
        result = relay(
            "layout", "--url", live_server.url, "--api-key", raw_key, "--json", *args
        )
        assert result.returncode == 0, result.stdout + result.stderr
        return result

    # 1. Publish the starter with the CLI, exactly as the docs describe.
    published = cli(
        "--set-file", str(DTC_COMMON_LAYOUT_PATH),
        "--brand", "DataTalks.Club", "--website", "https://datatalks.club",
    ).stdout
    assert json.loads(published)["layout_html"] == DTC_COMMON_LAYOUT_PATH.read_text(encoding="utf-8").strip()

    # 2. Edit without a release: export, change, set again.
    starter = DTC_COMMON_LAYOUT_PATH.read_text(encoding="utf-8").strip()
    assert "{{ body_html" in starter
    edited_html = (
        '<!-- edited through the CLI, no release -->\n'
        + starter.replace("{{ body_html", "<p>CLI edit</p>{{ body_html", 1)
    )
    edited = tmp_path / "layout.html"
    edited.write_text(edited_html, encoding="utf-8")
    cli(
        "--set-file", str(edited),
        "--brand", "DataTalks.Club", "--website", "https://datatalks.club",
        "--logo", "https://example.com/wordmark.png",
    )
    row = EmailLayout.objects.get(client=client, sender_id="")
    assert row.layout_html == edited_html and row.logo_url == "https://example.com/wordmark.png"
    before = layout_rows()

    # 3. The deploy validation reads the row and leaves it alone.
    assert "DB preflight PASS" in run_db_preflight()
    assert "Client contracts OK: checked=1" in run_db_preflight()
    assert layout_rows() == before

    # 4. Read back and preview show the CLI edit, not the starter.
    read_back = json.loads(cli().stdout)["layouts"][0]
    assert read_back["layout_html"] == edited_html and read_back["logo_url"] == "https://example.com/wordmark.png"
    http = DjangoClient()
    preview = http.post(
        reverse("mailing:api_transactional_template_preview", kwargs={"template_key": "password_reset"}),
        data={"context": {"name": "Ada"}},
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {raw_key}",
    )
    assert preview.status_code == 200, preview.content[:300]
    body = preview.json()["html_body"]
    assert "edited through the CLI, no release" in body and "<p>CLI edit</p>" in body
    assert 'src="https://example.com/wordmark.png"' in body  # the row's logo, as the CLI set it


def test_set_email_layout_needs_an_operator_file_and_has_no_packaged_default(org_client, tmp_path):
    client, _ = org_client
    parser = SetEmailLayoutCommand().create_parser("manage.py", "set_email_layout")
    offered = {option for action in parser._actions for option in action.option_strings}
    assert "--use-default" not in offered  # no packaged default can be written any more
    with pytest.raises(CommandError, match=r"required: --layout-file, --brand-name"):
        call_command("set_email_layout", "--client", client.slug)
    with pytest.raises(CommandError, match=r"required: --layout-file"):
        call_command("set_email_layout", "--client", client.slug, "--brand-name", "Brand")

    supplied = tmp_path / "layout.html"
    supplied.write_text("<main>{{ body_html }}</main>\n", encoding="utf-8")
    out = StringIO()
    call_command(
        "set_email_layout", "--client", client.slug, "--layout-file", str(supplied),
        "--brand-name", "Supplied Brand", stdout=out,
    )
    row = EmailLayout.objects.get(client=client, sender_id="")
    assert row.layout_html == "<main>{{ body_html }}</main>" and row.brand_name == "Supplied Brand"
    assert "Created layout for org/client" in out.getvalue()
    # It writes exactly the named row: a sender override is left alone.
    publish(client, AISL_SENDER_ROW, sender_id="lab")
    call_command(
        "set_email_layout", "--client", client.slug, "--layout-file", str(supplied),
        "--brand-name", "Supplied Brand", stdout=StringIO(),
    )
    assert EmailLayout.objects.get(client=client, sender_id="lab").layout_html == AISL_SENDER_ROW["layout_html"]


def test_provision_lead_capture_publishes_only_a_supplied_layout_and_never_overrides(tmp_path):
    Organization.objects.create(name="DataTalks.Club", slug="datatalksclub")
    with pytest.raises(CommandError, match="relay layout --set-file"):
        call_command("provision_lead_capture", stdout=StringIO())
    assert not EmailLayout.objects.exists()

    supplied = tmp_path / "layout.html"
    supplied.write_text("<main>{{ body_html }}</main>", encoding="utf-8")
    args = ["--layout-file", str(supplied), "--brand-name", "Supplied Brand", "--website-url", "https://example.com"]
    call_command("provision_lead_capture", *args, stdout=StringIO())
    client = Client.objects.get(slug=settings.RELAY_LEADS_CLIENT)
    assert EmailLayout.objects.get(client=client, sender_id="").layout_html == "<main>{{ body_html }}</main>"

    publish(client, DTC_SENDER_ROW)
    out = StringIO()
    call_command("provision_lead_capture", *args, stdout=out)
    row = EmailLayout.objects.get(client=client, sender_id="")
    assert row.layout_html == DTC_SENDER_ROW["layout_html"] and "layout=(kept)" in out.getvalue()


RUNTIME_ROOTS = ("mailing", "jobs", "relay", "taskdeck", "config", "scripts")
WRITE_CALLS = {
    "create", "get_or_create", "update_or_create", "bulk_create", "bulk_update", "update", "save", "delete",
}
# The only runtime code allowed to write a layout row: the layout API the CLI
# calls, and the transfer importer reading an operator-supplied archive.
OPERATOR_WRITE_SURFACES = {
    ("mailing/services/email_layouts.py", "upsert_layout_for_client"),
    ("mailing/services/transfer.py", "load"),
}
MODEL = re.compile(r"(?<![A-Za-z_])EmailLayout(?![A-Za-z_])")


def runtime_sources():
    for root in RUNTIME_ROOTS:
        for path in sorted((REPO / root).rglob("*.py")):
            parts = path.relative_to(REPO).parts
            if "tests" in parts or "migrations" in parts:
                continue
            yield path.relative_to(REPO).as_posix(), path.read_text(encoding="utf-8")


def _names_in(node):
    return {child.id for child in ast.walk(node) if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store)}


def _bound_expressions(function):
    """(names a statement binds, the expression it binds them from) for every binding statement."""
    for node in ast.walk(function):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                yield _names_in(target), node.value
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)) and node.value is not None:
            yield _names_in(node.target), node.value
        elif isinstance(node, ast.With):
            for item in node.items:
                if item.optional_vars is not None:
                    yield _names_in(item.optional_vars), item.context_expr
        elif isinstance(node, ast.comprehension):
            yield _names_in(node.target), node.iter


def _model_names(function):
    """``EmailLayout`` plus every local name bound from an expression on the model."""
    names = {"EmailLayout"}
    while True:
        bound = set(names)
        for bound_names, expression in _bound_expressions(function):
            if any(re.search(rf"(?<![A-Za-z_.]){re.escape(name)}(?![A-Za-z_])", ast.unparse(expression)) for name in names):
                bound |= bound_names
        if bound == names:
            return names
        names = bound


def _writes_layout_rows(function):
    """True when a function calls a write method on the model, its manager, a queryset or a row of it."""
    names = _model_names(function)
    for call in ast.walk(function):
        if not isinstance(call, ast.Call):
            continue
        if isinstance(call.func, ast.Name) and call.func.id in names:  # EmailLayout(...)
            return True
        if not isinstance(call.func, ast.Attribute):
            continue
        receiver = ast.unparse(call.func.value)
        on_model = any(re.search(rf"(?<![A-Za-z_.]){re.escape(name)}(?![A-Za-z_])", receiver) for name in names)
        if on_model and call.func.attr in WRITE_CALLS:
            return True
        if call.func.attr == "_stamp" and call.args and ast.unparse(call.args[0]) in names:
            return True  # transfer.py stamps created_at/updated_at with raw SQL
    return False


def test_no_runtime_code_writes_a_layout_row_outside_the_operator_surfaces():
    offenders, found = [], set()
    for name, source in runtime_sources():
        for node in ast.walk(ast.parse(source, filename=name)):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) or not MODEL.search(ast.unparse(node)):
                continue
            surface = (name, node.name)
            if surface in OPERATOR_WRITE_SURFACES:
                found.add(surface)
            elif _writes_layout_rows(node):
                offenders.append(f"{surface[0]}::{surface[1]}")
    assert offenders == [], offenders
    assert found == OPERATOR_WRITE_SURFACES  # the allowlist does not go stale


def test_runtime_code_ships_no_layout_content_or_seeding_entry_point():
    for name, source in runtime_sources():
        tree = ast.parse(source, filename=name)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and (node.module or "").endswith("layout_starters"):
                raise AssertionError(f"{name} imports the test-only starter layouts")
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in {
                "ensure_default_layouts", "default_layouts", "remediate_and_check_client_contracts",
            }:
                raise AssertionError(f"{name} still defines {node.name}")
    # Not even a string constant in the service module holds markup (docstrings excluded).
    tree = ast.parse((REPO / "mailing/services/email_layouts.py").read_text(encoding="utf-8"))
    docstrings = {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        and node.body and isinstance(node.body[0], ast.Expr) and isinstance(node.body[0].value, ast.Constant)
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
            for packaged in ("<!DOCTYPE", "<html", "<style", "</header>", "<body"):
                assert packaged not in node.value, (packaged, node.value[:60])


def test_only_the_layout_migration_mentions_the_model_and_it_seeds_nothing():
    mentions = [
        path.name for path in (REPO / "mailing/migrations").glob("*.py") if "EmailLayout" in path.read_text(encoding="utf-8")
    ]
    assert mentions == ["0037_email_layout.py"]
    assert "RunPython" not in (REPO / "mailing/migrations/0037_email_layout.py").read_text(encoding="utf-8")


@pytest.fixture
def org_client():
    org = Organization.objects.create(name="Org", slug="org")
    client = Client.objects.create(organization=org, name="Client", slug="client")
    return client, org
