"""Per-client email layouts: each site owns its shell; missing layout fails loudly."""

from io import StringIO
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import call_command
from django.urls import reverse

from mailing.models import Client, EmailLayout, EmailTemplate, EmailTemplateVersion, Organization
from mailing.services.api_errors import ApiValidationError
from mailing.services.auth import create_client_api_key
from mailing.services.email_layouts import (
    DTC_COMMON_LAYOUT_CLIENTS,
    DTC_LEGACY_LAYOUT_CLIENTS,
    MissingEmailLayout,
    get_layout_for_client,
    render_with_layout,
)
from mailing.services.transactional_markdown import wrap_email_html
from mailing.services.transactional_versions import (
    draft_render_source,
    preview_transactional_template,
    render_source_message_fields,
)
from mailing.tests.layout_starters import publish_test_layouts, starter_layouts

pytestmark = pytest.mark.django_db(transaction=True)


def run_db_preflight():
    """The deploy driver's command, with the PostgreSQL identity checks stubbed."""
    from mailing.management.commands.db_preflight import Command as DbPreflightCommand  # noqa: PLC0415

    connection = MagicMock(vendor="postgresql")
    cursor = connection.cursor.return_value.__enter__.return_value
    cursor.fetchone.return_value = ("relay_app", "relay_app", "relay")
    cursor.fetchall.return_value = [("r", "public.clients", "relay_app")]
    with (
        patch("mailing.management.commands.db_preflight.connections", {"default": connection}),
        patch("mailing.management.commands.db_preflight.call_command") as migrate,
        patch("mailing.management.commands.migrate_before_start.call_command", new=migrate),
    ):
        DbPreflightCommand(stdout=StringIO()).handle(
            expected_role="relay_app", expected_database="relay", layout_policy="read-only"
        )


@pytest.fixture
def org():
    return Organization.objects.create(name="Test Org", slug="test-org")


def make_client(org, slug, name, raw_key=None):
    import secrets  # noqa: PLC0415

    raw_key = raw_key or f"relay_{secrets.token_hex(6)}_{secrets.token_hex(8)}"
    client = Client.objects.create(
        organization=org,
        name=name,
        slug=slug,
        default_sender_id="hello",
        sender_emails=[{"id": "hello", "email": f"hello@{slug}.example.com"}],
    )
    create_client_api_key(client=client, name="t", raw_api_key=raw_key)
    return client, raw_key


def test_each_client_gets_own_layout_no_cross_leak(org):
    aisl, _ = make_client(org, "aisl-test-a", "AISL")
    agl, _ = make_client(org, "aisl-test-b", "AGL")
    specs = starter_layouts()
    for client, spec_key in ((aisl, "aisl"), (agl, "agent-git-lab")):
        spec = specs[spec_key]
        EmailLayout.objects.create(
            client=client,
            sender_id="",
            brand_name=spec["brand_name"],
            website_url=spec["website_url"],
            layout_html=spec["layout_html"],
        )
    html_a, layout_a = render_with_layout(client=aisl, subject="Hi", body_html="<p>body</p>")
    html_b, layout_b = render_with_layout(client=agl, subject="Hi", body_html="<p>body</p>")
    assert "AI Shipping Labs" in html_a
    assert "Agent Git Lab" not in html_a
    assert "Agent Git Lab" in html_b
    assert "AI Shipping Labs" not in html_b
    assert "Relay" not in html_a and "Relay" not in html_b
    assert layout_a.brand_name != layout_b.brand_name


@pytest.mark.parametrize(
    ("client_slug", "template_key", "version", "verify_url", "has_button"),
    [
        ("aisl-website", "campaign-broadcast", 3, "https://example.com/verify?t=test&source=mail", True),
        ("aisl-website", "campaign-broadcast", 3, "", False),
        ("aisl-website", "campaign-broadcast", 2, "https://example.com/verify", False),
        ("aisl-website", "another-template", 3, "https://example.com/verify", False),
        ("another-client", "campaign-broadcast", 3, "https://example.com/verify", False),
    ],
)
def test_asl_campaign_confirmation_layout(org, client_slug, template_key, version, verify_url, has_button):
    client, _ = make_client(org, client_slug, "AI Shipping Labs")
    spec = starter_layouts()["aisl"]
    EmailLayout.objects.create(
        client=client, brand_name=spec["brand_name"], layout_html=spec["layout_html"]
    )
    template = EmailTemplate.objects.create(client=client, key=template_key, name="Campaign")
    EmailTemplateVersion.objects.create(
        template=template, version=version, subject="{{ subject }}",
        markdown_body="{{ body_markdown }}", markdown_layout_context=True,
    )
    context = {
        "subject": "Confirm your email",
        "body_markdown": "Please confirm with the button below.",
        "verify_email_url": verify_url,
        "footer_note": "Sample footer",
        "unsubscribe_url": "https://example.com/unsubscribe",
    }

    fields = preview_transactional_template(template, context, version)
    html = fields["html_body"]
    legacy_copy = "Your email is not verified on our platform."
    assert "<p>Sample footer</p>" in html
    assert '<a href="https://example.com/unsubscribe">Unsubscribe</a> from all emails' in html
    if has_button:
        escaped_url = verify_url.replace("&", "&amp;")
        button_start = html.index('<table role="presentation"')
        button_label = html.index("Confirm my email")
        assert html.index("Please confirm with the button below.") < button_start < button_label
        assert f'<a href="{escaped_url}"' in html[button_start:button_label]
        assert button_label < html.index("Or open this link:") < html.index('<div class="email-footer">')
        assert f'Or open this link: <a href="{escaped_url}" style="color:#666666;">{escaped_url}</a>' in html
        assert html.count(f'href="{escaped_url}"') == 2
        assert legacy_copy not in html
        assert legacy_copy not in fields["text_body"]
        assert f"Confirm my email: {verify_url}" in fields["text_body"]
    else:
        assert "Confirm my email" not in html
        assert "Or open this link:" not in html
        assert (legacy_copy in html) == bool(verify_url)
        if verify_url:
            assert f'<a href="{verify_url}">click here</a>' in html


def test_missing_layout_fails_loudly_never_falls_back(org):
    """A client without a layout errors instead of wrapping in a default shell."""
    client, _ = make_client(org, "no-layout-client", "No Layout")
    with pytest.raises(MissingEmailLayout):
        render_with_layout(client=client, subject="Hi", body_html="<p>body</p>")
    with pytest.raises(MissingEmailLayout):
        wrap_email_html("Hi", "<p>body</p>", client=client)
    # The loud error is an API validation error so preview/send answer 4xx, not 500.
    with pytest.raises(ApiValidationError) as exc_info:
        render_with_layout(client=client, subject="Hi", body_html="<p>body</p>")
    assert exc_info.value.errors == {"layout": "not_found"}


def test_missing_layout_preview_and_send_error(org):
    """Preview and send of a markdown template with no layout error, not fallback."""
    from django.test import Client as DjangoClient  # noqa: PLC0415

    client, raw_key = make_client(org, "preview-no-layout", "No Layout")
    template = EmailTemplate.objects.create(
        client=client,
        key="password_reset",
        name="PR",
        subject="Reset {{ name }}",
        markdown_body="# Hi {{ name }}\n\nReset: {{ reset_url }}",
    )
    http = DjangoClient()
    auth = {"HTTP_AUTHORIZATION": f"Bearer {raw_key}"}
    preview = http.post(
        reverse("mailing:api_transactional_template_preview", kwargs={"template_key": template.key}),
        data={"context": {"name": "Ada", "reset_url": "https://x.example/r"}},
        content_type="application/json",
        **auth,
    )
    assert preview.status_code == 400, preview.content[:300]
    assert preview.json()["error"]["fields"] == {"layout": "not_found"}
    send = http.post(
        reverse("mailing:api_transactional_send"),
        data={
            "email": "ada@example.com",
            "template_key": template.key,
            "context": {"name": "Ada", "reset_url": "https://x.example/r"},
        },
        content_type="application/json",
        **auth,
    )
    assert send.status_code == 400, send.content[:300]
    assert send.json()["error"]["fields"] == {"layout": "not_found"}


def test_wrap_email_html_without_client_fails_loudly(org):
    client, _ = make_client(org, "wrap-client", "Wrap")
    spec = starter_layouts()["pocketshell"]
    EmailLayout.objects.create(
        client=client,
        sender_id="",
        brand_name=spec["brand_name"],
        website_url=spec["website_url"],
        layout_html=spec["layout_html"],
    )
    html = wrap_email_html("Subj", "<p>x</p>", client=client)
    assert "PocketShell" in html
    assert "Relay" not in html
    # Legacy call without a client must fail, not render a generic shell.
    with pytest.raises(MissingEmailLayout):
        wrap_email_html("Subj", "<p>x</p>")


def test_markdown_template_renders_inside_own_client_layout(org):
    aisl, _ = make_client(org, "md-aisl", "AISL")
    spec = starter_layouts()["aisl"]
    EmailLayout.objects.create(
        client=aisl,
        sender_id="",
        brand_name=spec["brand_name"],
        website_url=spec["website_url"],
        layout_html=spec["layout_html"],
    )
    template = EmailTemplate.objects.create(
        client=aisl,
        key="password_reset",
        name="PR",
        subject="Reset {{ name }}",
        markdown_body="# Hi {{ name }}\n\nReset: {{ reset_url }}",
    )
    source = draft_render_source(template)
    fields = render_source_message_fields(source, {"name": "Ada", "reset_url": "https://x.example/r"})
    assert "AI Shipping Labs" in fields["html_body"]
    assert "Relay" not in fields["html_body"]
    assert "AI Shipping Labs" in fields["html_body"].replace("&copy;", "©")


def test_per_sender_override_beats_default(org):
    client, _ = make_client(org, "sender-ovr", "OVR")
    specs = starter_layouts()
    EmailLayout.objects.create(
        client=client,
        sender_id="",
        brand_name=specs["dtc-courses"]["brand_name"],
        website_url=specs["dtc-courses"]["website_url"],
        layout_html=specs["dtc-courses"]["layout_html"],
    )
    EmailLayout.objects.create(
        client=client,
        sender_id="hello",
        brand_name="Sender Brand",
        website_url="https://example.com",
        layout_html=specs["dtc-courses"]["layout_html"].replace("DataTalks.Club", "Sender Brand"),
    )
    layout, is_override = get_layout_for_client(client, sender_id="hello")
    assert is_override and layout.brand_name == "Sender Brand"
    default, is_default_override = get_layout_for_client(client)
    assert not is_default_override and default.brand_name == "DataTalks.Club"


def test_layout_api_rejects_relay_text(org):
    from mailing.services.api_errors import ApiValidationError  # noqa: PLC0415
    from mailing.services.email_layouts import validate_layout_payload  # noqa: PLC0415

    spec = starter_layouts()["aisl"]
    with pytest.raises(ApiValidationError):
        validate_layout_payload({"brand_name": "Relay", "layout_html": spec["layout_html"]})
    with pytest.raises(ApiValidationError):
        validate_layout_payload({"brand_name": "Good", "layout_html": "<p>Relay header {{ body_html }}</p>"})


def test_publishing_the_starters_gives_each_brand_its_own_shell(org):
    """The starters are content an operator publishes, one `relay layout --set-file` per client."""
    aisl, _ = make_client(org, "aisl", "AISL Prod")
    agl, _ = make_client(org, "agent-git-lab", "AGL")
    ps, _ = make_client(org, "pocketshell", "PS")
    dtc, _ = make_client(org, "dtc-website", "DTC Website")
    untouched, _ = make_client(org, "unlisted-client", "Unlisted")
    assert publish_test_layouts() == 4
    brands = {}
    shells = {}
    for client in (aisl, agl, ps, dtc):
        layout, _ = get_layout_for_client(client)
        assert layout is not None
        assert "Relay" not in layout.layout_html
        assert "Relay" not in layout.brand_name
        brands[client.slug] = layout.brand_name
        shells[client.slug] = layout.layout_html
    assert shells["aisl"] != shells["agent-git-lab"] != shells["pocketshell"]
    assert brands["aisl"] == "AI Shipping Labs"
    assert brands["agent-git-lab"] == "Agent Git Lab"
    assert brands["pocketshell"] == "PocketShell"
    # The dtc-website row carries the approved common DataTalks.Club design
    # (Hub intake 30ddc8fa); the ported pre-Relay shell serves the clients
    # kept off that design on purpose.
    assert brands["dtc-website"] == "DataTalks.Club"
    assert shells["dtc-website"] == starter_layouts()["dtc-website"]["layout_html"]
    assert "logo_main_on_white@3x.png" in shells["dtc-website"]
    # A client with no published row has none: nothing is implied by its slug.
    assert get_layout_for_client(untouched) == (None, False)


@pytest.mark.parametrize("slug", sorted(DTC_COMMON_LAYOUT_CLIENTS))
def test_deploy_checks_preserve_cli_layout_edits(org, client, slug):
    """Hub intake 40d4eb7b: the deploy checks never rewrite a published row."""
    site, raw_key = make_client(org, slug, "DTC site")
    publish_test_layouts()
    payload = {
        "brand_name": "DataTalks.Club",
        "website_url": "https://example.com/",
        "logo_url": "https://example.com/wordmark.png",
        "layout_html": '<main><img src="{{ brand_logo_url }}" alt="{{ brand_name }}">{{ body_html }}</main>',
    }
    response = client.put(
        reverse("mailing:api_email_layouts"),
        data=payload,
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {raw_key}",
    )
    assert response.status_code == 200, response.json()

    call_command("check_client_contracts", stdout=StringIO())
    run_db_preflight()
    layout, _ = get_layout_for_client(site)
    for field, value in payload.items():
        assert getattr(layout, field) == value
    html, _ = render_with_layout(client=site, subject="Hi", body_html="<p>Example</p>")
    assert "https://example.com/wordmark.png" in html
    assert "<p>Example</p>" in html


def test_aisl_layout_is_ported_pre_relay_base_not_invented():
    """t1385u/t1386u: AISHL layout must be the OLD pre-Relay base, not a new design."""
    specs = starter_layouts()
    aisl_html = specs["aisl"]["layout_html"]
    aisl_website_html = specs["aisl-website"]["layout_html"]
    assert aisl_html == aisl_website_html
    # Old base markers (ai-shipping-labs templates/email_app/base_email.html @ 7c65ec0d2).
    assert "<h1>AI Shipping Labs</h1>" in aisl_html
    assert "&copy; AI Shipping Labs" in aisl_html
    assert "#0a0a0a" in aisl_html  # black header from old base
    assert "#6b8e23" in aisl_html  # olive link color from old base
    assert "verify_email_url" in aisl_html
    assert "unsubscribe_url" in aisl_html
    assert "body_html" in aisl_html
    # Invented redesign markers from the discarded plumbing attempt must be gone.
    for invented in ("#4f46e5", "#38bdf8", "#0d9488", "#1e40af", "border-bottom: 3px solid"):
        assert invented not in aisl_html
    assert "Relay" not in aisl_html
    # Non-ported clients: no pre-Relay shell existed -> neutral plain shells, distinct, no Relay.
    for slug in ("agent-git-lab", "pocketshell", "hetzner-maintenance"):
        html = specs[slug]["layout_html"]
        assert "Relay" not in html
        assert "body_html" in html
        assert specs[slug]["brand_name"] in html
    assert specs["agent-git-lab"]["layout_html"] != specs["pocketshell"]["layout_html"]


def test_dtc_common_design_and_kept_legacy_shells():
    """dtc-website carries the APPROVED common design; the ported pre-Relay site
    design stays only for the clients deliberately kept off it.

    Source of the legacy shell: website repo templates/community_base/mail/
    email.html (the package-mail override rendered before the Relay migration).
    Markers that distinguish it from the generic 600px sans-serif fallback:
    the black #0a0a0a header, DTC olive #4f6f13 body links, #666666 footer with
    #595959 footer links, and the brand header/footer with
    footer_note/verify_email_url/unsubscribe_url blocks.
    """
    specs = starter_layouts()
    assert specs["dtc-website"]["brand_name"] == "DataTalks.Club"
    assert specs["dtc-website"]["website_url"] == "https://datatalks.club"
    assert "logo_main_on_white@3x.png" in specs["dtc-website"]["layout_html"]
    for slug in DTC_LEGACY_LAYOUT_CLIENTS:
        dtc_html = specs[slug]["layout_html"]
        # Pre-Relay DTC design markers.
        assert "#0a0a0a" in dtc_html  # black header from old site design
        assert "#4f6f13" in dtc_html  # DTC olive link color from old site design
        assert "#666666" in dtc_html  # footer ink from old site design
        assert "#595959" in dtc_html  # footer links from old site design
        assert "{{ brand_name }}" in dtc_html
        assert "&copy; {{ brand_name }}" in dtc_html
        assert "body_html" in dtc_html
        assert "footer_note" in dtc_html
        assert "verify_email_url" in dtc_html
        assert "unsubscribe_url" in dtc_html
        assert "Relay" not in dtc_html
    # AISL olive must not leak into a DTC shell and vice versa.
    assert "#6b8e23" not in specs["dtc-website"]["layout_html"]
    assert "#4f6f13" not in specs["aisl"]["layout_html"]


def test_layout_api_endpoints(org):
    from django.test import Client as DjangoClient  # noqa: PLC0415

    client, raw_key = make_client(org, "api-layout-client", "API")
    spec = starter_layouts()["aisl"]
    http = DjangoClient()
    auth = {"HTTP_AUTHORIZATION": f"Bearer {raw_key}"}
    put = http.put(
        reverse("mailing:api_email_layouts"),
        data={"brand_name": spec["brand_name"], "website_url": spec["website_url"], "layout_html": spec["layout_html"]},
        content_type="application/json",
        **auth,
    )
    assert put.status_code == 200, put.content[:300]
    get = http.get(reverse("mailing:api_email_layouts"), **auth)
    assert get.status_code == 200
    assert get.json()["layouts"][0]["brand_name"] == "AI Shipping Labs"
    bad = http.put(
        reverse("mailing:api_email_layouts"),
        data={"brand_name": "Relay", "layout_html": spec["layout_html"]},
        content_type="application/json",
        **auth,
    )
    assert bad.status_code == 400
