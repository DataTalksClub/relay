"""Per-client email layouts: each site owns its own HTML shell.

A layout is a full Django template stored in the DB (EmailLayout row),
not a shared ``email_base.html`` with a substituted brand name. Markdown
transactional templates render inside their own client's layout; an
optional per-sender row (``sender_id``) overrides the client default.

A missing layout is a loud error (:class:`MissingEmailLayout`): preview
and send fail instead of wrapping mail in a generic default shell.
Hub intake 2c647759: merged via PR (merge-gate compliance, no behavior change).
"""

import re
from pathlib import Path

from django.template import Context, Template
from django.utils.safestring import mark_safe

from mailing.models import EmailLayout
from mailing.services.api_errors import ApiValidationError


class MissingEmailLayout(ApiValidationError):
    """No EmailLayout row for this client: preview/send must fail, not fall back."""

    def __init__(self, client_slug=""):
        super().__init__({"layout": "not_found"})
        self.client_slug = client_slug


# Ported pre-Relay layouts (t1385u/t1386u: "use the same template, no need to invent new ones").
#
# - AISHL: exact pre-Relay base from ai-shipping-labs git history, hardcoded brand.
#   Source: ~/git/ai-shipping-labs, templates/email_app/base_email.html @ 7c65ec0d2226ff304daedeb5a1e0132db89d86c5
#   (parent of first Relay commit 46e6a25c0; last touch 18779a72b 2026-05-19).
#   Ported AS-IS: black #0a0a0a header "AI Shipping Labs", link #6b8e23,
#   footer "© AI Shipping Labs" + footer_note/verify_email_url/unsubscribe_url blocks.
# - DataTalks.Club website (dtc-website): exact pre-Relay site email design,
#   ported from the website repo's package-mail override
#   templates/community_base/mail/email.html (black #0a0a0a header, DTC olive
#   #4f6f13 body links, #666666 footer / #595959 footer links,
#   footer_note/verify_email_url/unsubscribe_url blocks). The site template
#   renders {{ site_name }}; the Relay row renders {{ brand_name }} instead,
#   since the layout context carries brand_name, not site_name.
# - agent-git-lab / pocketshell: NO pre-Relay HTML shell ever existed (verified in git history).
#   agent-git-lab pre-Relay: cloudflare-agent-git website/relay/confirm-signup.md @ cfb7ca8fc8
#   (parent 29da523715ec; markdown body only, no shell).
#   pocketshell pre-Relay: pocketshell-site @ d445b13f3a (no email capture at all; capture arrived with Relay d0947eaa).
#   Relay canonical markdown bodies: relay templates/pocketshell/confirm-signup.md @ 18965e8 (parent e4dc005bf9),
#   relay templates/agent-git-lab/confirm-signup.md @ d77afa3 (parent 6d34abf5).
#   So these clients get a neutral plain shell carrying only their own brand (never "Relay").
# - DataTalks.Club courses (dtc-courses): no shared branded layout ever existed
#   (CMP html_body fragments are standalone, courses.datatalks.club templates
#   verified clean). Neutral plain shell with brand only.

AISL_LAYOUT_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{{ subject }}</title>
  <style>
    body {
      font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif;
      line-height: 1.6;
      color: #333333;
      background-color: #f5f5f5;
      margin: 0;
      padding: 0;
    }
    .email-wrapper {
      max-width: 600px;
      margin: 0 auto;
      background-color: #ffffff;
    }
    .email-header {
      background-color: #0a0a0a;
      color: #ffffff;
      padding: 24px 32px;
      text-align: center;
    }
    .email-header h1 {
      margin: 0;
      font-size: 20px;
      font-weight: 600;
      letter-spacing: -0.025em;
    }
    .email-body {
      padding: 32px;
    }
    .email-body h1, .email-body h2, .email-body h3 {
      color: #0a0a0a;
    }
    .email-body a {
      color: #6b8e23;
      text-decoration: underline;
    }
    .email-body p {
      margin: 12px 0;
    }
    .email-body ul, .email-body ol {
      margin: 12px 0;
      padding-left: 24px;
    }
    .email-footer {
      background-color: #f9f9f9;
      border-top: 1px solid #e0e0e0;
      padding: 24px 32px;
      text-align: center;
      font-size: 12px;
      color: #999999;
    }
    .email-footer a {
      color: #999999;
      text-decoration: underline;
    }
    .email-footer .verify-email-cta {
      color: #92400e;
      font-size: 14px;
      margin: 0 0 12px 0;
    }
    .email-footer .verify-email-cta a {
      color: #92400e;
      text-decoration: underline;
    }
  </style>
</head>
<body>
  <div class="email-wrapper">
    <div class="email-header">
      <h1>AI Shipping Labs</h1>
    </div>
    <div class="email-body">
      {{ body_html|safe }}
    </div>
    <div class="email-footer">
      <p>&copy; AI Shipping Labs</p>
      {% if footer_note %}
      <p>{{ footer_note }}</p>
      {% endif %}
      {% if verify_email_url %}
      <p class="verify-email-cta">
        Your email is not verified on our platform.
        To verify it, <a href="{{ verify_email_url }}">click here</a>.
      </p>
      {% endif %}
      {% if unsubscribe_url %}
      <p>
        <a href="{{ unsubscribe_url }}">Unsubscribe</a> from all emails
      </p>
      {% endif %}
    </div>
  </div>
</body>
</html>
"""

# Ported pre-Relay DataTalks.Club site email design (dtc-website).
#
# Source: website repo templates/community_base/mail/email.html -- the
# package-mail override the site rendered before the Relay migration.
# Ported AS-IS except {{ site_name }} renders as {{ brand_name }}, the name
# the Relay layout context provides: black #0a0a0a header, DTC olive #4f6f13
# body links, #666666 footer with #595959 footer links, and the
# footer_note/verify_email_url/unsubscribe_url blocks.
DTC_WEBSITE_LAYOUT_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{{ subject }}</title>
  <style>
    body {
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
      line-height: 1.6;
      color: #333333;
      background-color: #f5f5f5;
      margin: 0;
      padding: 0;
    }
    .email-wrapper {
      max-width: 600px;
      margin: 0 auto;
      background-color: #ffffff;
    }
    .email-header {
      background-color: #0a0a0a;
      color: #ffffff;
      padding: 24px 32px;
      text-align: center;
    }
    .email-header h1 {
      margin: 0;
      font-size: 20px;
      font-weight: 600;
      letter-spacing: -0.025em;
    }
    .email-body {
      padding: 32px;
    }
    .email-body h1, .email-body h2, .email-body h3 {
      color: #0a0a0a;
    }
    .email-body a {
      color: #4f6f13;
      text-decoration: underline;
    }
    .email-body p {
      margin: 12px 0;
    }
    .email-body ul, .email-body ol {
      margin: 12px 0;
      padding-left: 24px;
    }
    .email-footer {
      background-color: #f9f9f9;
      border-top: 1px solid #e0e0e0;
      padding: 24px 32px;
      text-align: center;
      font-size: 12px;
      color: #666666;
    }
    .email-footer a {
      color: #595959;
      text-decoration: underline;
    }
    .email-footer .verify-email-cta {
      color: #92400e;
      font-size: 14px;
      margin: 0 0 12px 0;
    }
    .email-footer .verify-email-cta a {
      color: #92400e;
      text-decoration: underline;
    }
  </style>
</head>
<body>
  <div class="email-wrapper">
    <div class="email-header">
      <h1>{{ brand_name }}</h1>
    </div>
    <div class="email-body">
      {{ body_html|safe }}
    </div>
    <div class="email-footer">
      <p>&copy; {{ brand_name }}</p>
      {% if footer_note %}
      <p>{{ footer_note }}</p>
      {% endif %}
      {% if verify_email_url %}
      <p class="verify-email-cta">
        Your email is not verified on our platform.
        To verify it, <a href="{{ verify_email_url }}">click here</a>.
      </p>
      {% endif %}
      {% if unsubscribe_url %}
      <p>
        <a href="{{ unsubscribe_url }}">Unsubscribe</a> from all emails
      </p>
      {% endif %}
    </div>
  </div>
</body>
</html>
"""


# Approved common DataTalks.Club design (Hub intake 30ddc8fa; owner approval
# 2026-12-15: "Да, мне это нравится, давай это использовать").
#
# One maintained source for every non-Weekly DataTalks.Club communication sent
# by its websites: ``mailing/email_layouts/dtc_common.html``. It is the whole
# layout (header wordmark, bordered neutral card, body, footer), so a stored
# row equals the file byte for byte and renders on any image that knows the
# layout context (it uses only subject/body_html/brand_name/brand_logo_url and
# the allowlisted footer keys).
#
# Scope is an explicit allowlist of client slugs (DTC_COMMON_LAYOUT_CLIENTS),
# never the organisation: ops alerters, the Weekly's own client and every
# unknown slug in the DataTalksClub organisation keep the design they have.
# The Weekly itself never touches a layout row: it renders its own skeleton
# (mailing/services/newsletter_layout.py) and is excluded by the owner.
#
# Light is the inline baseline. Dark follows the client's dark preference
# (prefers-color-scheme, with the white wordmark swapped in through <picture>).
# The default image needs no stylesheet to stay readable: it is the main
# wordmark on an opaque white backing that is part of the file, because the
# Gmail apps turn the page dark but show the light image unchanged, and
# Outlook.com rewrites styles without following <picture>.
#
# Two real paths carry DataTalks.Club website mail and both read this row:
#   - Markdown templates (the website's ~47 purposes, talk leads) always render
#     inside their client's layout row (render_with_layout);
#   - HTML templates (CMP course notifications, Academy follow-ups) render
#     inside it only where html_fragment_uses_layout says so: a listed client
#     AND a page fragment. Full documents, {{ x|safe }} passthroughs and
#     templates with their own page shell are returned exactly as before.
DTC_COMMON_LAYOUT_PATH = Path(__file__).resolve().parent.parent / "email_layouts" / "dtc_common.html"
# The header images the layout loads (mailing/email_layouts/brand), served
# from this public repository at the commit that added them. datatalks.club
# itself answers with Cross-Origin-Resource-Policy: same-origin, which
# browser-based mail clients honour, so its URLs cannot be linked from an
# email; GitHub serves them cross-origin. The layout file repeats the URLs: a
# test keeps the two in step.
DTC_HEADER_IMAGE_COMMIT = "e68344a56e25f7144c3e1116e4021f9f335a90b6"
DTC_LOGO_MAIN_URL = (
    "https://raw.githubusercontent.com/DataTalksClub/relay/"
    f"{DTC_HEADER_IMAGE_COMMIT}/mailing/email_layouts/brand/logo_main_on_white@3x.png"
)
DTC_LOGO_WHITE_URL = (
    "https://raw.githubusercontent.com/DataTalksClub/relay/"
    f"{DTC_HEADER_IMAGE_COMMIT}/mailing/email_layouts/brand/logo_white_padded@3x.png"
)
DTC_WEBSITE_URL = "https://datatalks.club"
DTC_COURSES_URL = "https://courses.datatalks.club"

# Clients whose mail is a DataTalks.Club website communication and not the Weekly.
DTC_COMMON_LAYOUT_CLIENTS = ("dtc-website", "talk-leads", "dtc-courses", "dtc-academy")

# Clients that stay on the ported pre-Relay site design on purpose: the Weekly's
# own Relay scope (excluded by the owner: "мы поменяем, но позже, не сейчас") and
# the ops alerters, which are not website communications.
DTC_LEGACY_LAYOUT_CLIENTS = ("dtc-newsletter", "maven", "contabo-monitors")


def _read_dtc_common_layout():
    return DTC_COMMON_LAYOUT_PATH.read_text(encoding="utf-8").strip()


DTC_COMMON_LAYOUT_HTML = _read_dtc_common_layout()


def _dtc_common_spec(website_url):
    """Spec for one client on the approved common design."""
    return {
        "brand_name": "DataTalks.Club",
        "website_url": website_url,
        "logo_url": DTC_LOGO_MAIN_URL,
        "layout_html": DTC_COMMON_LAYOUT_HTML,
    }


def _is_passthrough_html(html_body):
    """True when a template body is nothing but template tags (``{{ body|safe }}``)."""
    return not re.sub(r"\{\{.*?\}\}|\{%.*?%\}|\{#.*?#\}", "", html_body or "", flags=re.S).strip()


def html_fragment_uses_layout(client, html_body):
    """Whether a non-Markdown template body renders inside the client's layout.

    Markdown templates always do. An HTML template does so only for a client
    on the common-design allowlist (``DTC_COMMON_LAYOUT_CLIENTS``) and only
    when the body is a page fragment. Everything else is returned exactly as
    before: a full document (``<html>``/``<body>``/doctype), a passthrough
    that is just a ``{{ ...|safe }}`` variable the caller fills with whole
    pages, and a template that carries its own page shell (it opens with a
    full-width presentation table). Classification reads the stored source, so
    it never depends on what a send puts in the context.
    """
    if (getattr(client, "slug", "") or "") not in DTC_COMMON_LAYOUT_CLIENTS:
        return False
    source = (html_body or "").lstrip()
    lowered = source.lower()
    if re.search(r"</?(html|body|head)\b", lowered) or "<!doctype" in lowered or _is_passthrough_html(source):
        return False
    first_tag = re.match(r"<[a-z][a-z0-9]*\b[^>]*>", lowered)
    if first_tag and first_tag.group(0).startswith("<table") and 'width="100%"' in first_tag.group(0):
        return False
    return True


def _dtc_legacy_spec():
    """Spec that keeps a client exactly on the ported pre-Relay site design."""
    return {
        "brand_name": "DataTalks.Club",
        "website_url": DTC_WEBSITE_URL,
        "logo_url": "",
        "layout_html": DTC_WEBSITE_LAYOUT_HTML,
    }


def _neutral_brand_shell(brand_name, website_url=""):
    """Minimal neutral plain shell with hardcoded brand (no invented styling, never Relay)."""
    site_line = (
        f'      <p><a href="{website_url}" style="color:#999999;">{website_url}</a></p>\n' if website_url else ""
    )
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{{{{ subject }}}}</title>
  <style>
    body {{
      font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif;
      line-height: 1.6; color: #333333; background-color: #f5f5f5; margin: 0; padding: 0;
    }}
    .email-wrapper {{ max-width: 600px; margin: 0 auto; background-color: #ffffff; }}
    .email-header {{ background-color: #ffffff; color: #111111; padding: 24px 32px; text-align: center; border-bottom: 1px solid #e0e0e0; }}
    .email-header h1 {{ margin: 0; font-size: 20px; font-weight: 600; }}
    .email-body {{ padding: 32px; }}
    .email-footer {{ background-color: #f9f9f9; border-top: 1px solid #e0e0e0; padding: 24px 32px; text-align: center; font-size: 12px; color: #999999; }}
    .email-footer a {{ color: #999999; text-decoration: underline; }}
  </style>
</head>
<body>
  <div class="email-wrapper">
    <div class="email-header">
      <h1>{brand_name}</h1>
    </div>
    <div class="email-body">
      {{{{ body_html|safe }}}}
    </div>
    <div class="email-footer">
      <p>&copy; {brand_name}</p>
{site_line}      {{% if footer_note %}}<p>{{{{ footer_note }}}}</p>{{% endif %}}
    </div>
  </div>
</body>
</html>"""


def default_layouts():
    """Per-client shells: ported AISHL + ported DTC website + neutral brand shells. No Relay branding anywhere."""
    return {
        "aisl": {
            "brand_name": "AI Shipping Labs",
            "website_url": "https://aishippinglabs.com",
            "logo_url": "",
            "layout_html": AISL_LAYOUT_HTML,
        },
        "aisl-website": {
            "brand_name": "AI Shipping Labs",
            "website_url": "https://aishippinglabs.com",
            "logo_url": "",
            "layout_html": AISL_LAYOUT_HTML,
        },
        "agent-git-lab": {
            "brand_name": "Agent Git Lab",
            "website_url": "https://alexeygrigorev.com/cloudflare-agent-git/",
            "logo_url": "",
            "layout_html": _neutral_brand_shell("Agent Git Lab", "https://alexeygrigorev.com/cloudflare-agent-git/"),
        },
        "pocketshell": {
            "brand_name": "PocketShell",
            "website_url": "https://pocketshell.io",
            "logo_url": "",
            "layout_html": _neutral_brand_shell("PocketShell", "https://pocketshell.io"),
        },
        # Approved common DataTalks.Club design (explicit allowlist, see DTC_COMMON_LAYOUT_CLIENTS).
        "dtc-courses": _dtc_common_spec(DTC_COURSES_URL),
        "dtc-website": _dtc_common_spec(DTC_WEBSITE_URL),
        "talk-leads": _dtc_common_spec(DTC_WEBSITE_URL),
        "dtc-academy": _dtc_common_spec(DTC_WEBSITE_URL),
        # Kept on the ported pre-Relay site design (see DTC_LEGACY_LAYOUT_CLIENTS).
        "dtc-newsletter": _dtc_legacy_spec(),
        "maven": _dtc_legacy_spec(),
        "contabo-monitors": _dtc_legacy_spec(),
        "hetzner-maintenance": {
            "brand_name": "DataTalks.Club Ops",
            "website_url": "https://datatalks.club",
            "logo_url": "",
            "layout_html": _neutral_brand_shell("DataTalks.Club Ops", "https://datatalks.club"),
        },
    }


def get_layout_for_client(client, sender_id=""):
    """Return (layout_or_None, is_sender_override)."""
    sender_id = (sender_id or "").strip()
    if sender_id:
        override = EmailLayout.objects.filter(client=client, sender_id=sender_id).first()
        if override is not None:
            return override, True
    default = EmailLayout.objects.filter(client=client, sender_id="").first()
    return default, False


def ensure_default_layouts(*, sender_id=""):
    """Create known defaults and refresh legacy brand shells.

    Matches clients by slug (org-agnostic) so DEV seed slugs
    (``asl-platform``) and prod slugs (``aisl-website``) both resolve.
    Existing common DTC layouts are managed through the layout API and
    survive deployment. Never deletes rows or touches sender overrides
    unless asked. Returns (created, updated).
    """
    from mailing.models import Client  # noqa: PLC0415

    created = updated = 0
    defaults = default_layouts()
    for client in Client.objects.all():
        spec = defaults.get(client.slug)
        if spec is None:
            # Unknown slug: organisation-based fallback for the DTC family. It
            # stays the ported pre-Relay site design on purpose: an unlisted
            # client never picks up the approved common design by accident.
            org = (client.organization.slug if client.organization_id else "").lower()
            if org == "datatalksclub":
                spec = _dtc_legacy_spec()
            else:
                continue
        layout, was_created = EmailLayout.objects.get_or_create(
            client=client,
            sender_id=sender_id,
            defaults={
                "brand_name": spec["brand_name"],
                "website_url": spec.get("website_url", ""),
                "logo_url": spec.get("logo_url", ""),
                "layout_html": spec["layout_html"],
            },
        )
        if was_created:
            created += 1
            continue
        if client.slug in DTC_COMMON_LAYOUT_CLIENTS:
            continue
        changed = False
        for field in ("brand_name", "website_url", "logo_url", "layout_html"):
            want = spec.get(field, "") if field != "layout_html" else spec["layout_html"]
            if getattr(layout, field) != want:
                setattr(layout, field, want)
                changed = True
        if changed:
            # Brand shells evolve with the site look; keep stored rows in step.
            layout.save(update_fields=["brand_name", "website_url", "logo_url", "layout_html", "updated_at"])
            updated += 1
    return created, updated


MARKDOWN_LAYOUT_CONTEXT_KEYS = (
    "footer_note",
    "verify_email_url",
    "unsubscribe_url",
)


def render_with_layout(*, client, subject, body_html, sender_id="", footer_note="", markdown_layout_context=None):
    """Render body HTML inside the client's own layout shell.

    A client without an EmailLayout row fails loudly with
    :class:`MissingEmailLayout`: there is deliberately no generic default
    shell to fall back to.
    """
    layout_context = {name: "" for name in MARKDOWN_LAYOUT_CONTEXT_KEYS}
    layout_context["footer_note"] = footer_note or ""
    if markdown_layout_context:
        layout_context.update(
            {
                name: markdown_layout_context[name]
                for name in MARKDOWN_LAYOUT_CONTEXT_KEYS
                if name in markdown_layout_context
            }
        )

    layout, _ = get_layout_for_client(client, sender_id=sender_id)
    if layout is None:
        raise MissingEmailLayout(getattr(client, "slug", ""))
    template = Template(layout.layout_html)
    context = {
        "subject": subject,
        "body_html": mark_safe(body_html),  # noqa: S308 -- rendered Markdown HTML
        **layout_context,
        "brand_name": layout.brand_name,
        "brand_website_url": layout.website_url,
        "brand_logo_url": layout.logo_url,
        "layout": layout,
    }
    return template.render(Context(context, autoescape=True)), layout


def layout_payload(layout):
    return {
        "id": layout.id,
        "client": layout.client.slug if layout.client_id else "",
        "sender_id": layout.sender_id,
        "brand_name": layout.brand_name,
        "logo_url": layout.logo_url,
        "website_url": layout.website_url,
        "layout_html": layout.layout_html,
        "updated_at": layout.updated_at.isoformat() if layout.updated_at else None,
    }


def list_layouts_for_client(client):
    return {
        "client": client.slug,
        "layouts": [layout_payload(item) for item in EmailLayout.objects.filter(client=client).order_by("sender_id")],
    }


def validate_layout_payload(data):
    from mailing.services.api_errors import ApiValidationError  # noqa: PLC0415

    if not isinstance(data, dict):
        raise ApiValidationError({"body": "must_be_object"})
    errors = {}
    sender_id = data.get("sender_id", "")
    if sender_id in (None, ""):
        sender_id = ""
    elif not isinstance(sender_id, str):
        errors["sender_id"] = "must_be_string"
    else:
        sender_id = sender_id.strip()
        if sender_id:
            from django.core.exceptions import ValidationError as DjangoValidationError  # noqa: PLC0415
            from django.core.validators import validate_slug  # noqa: PLC0415

            try:
                validate_slug(sender_id)
            except DjangoValidationError:
                errors["sender_id"] = "invalid"
    brand_name = data.get("brand_name", "")
    if not isinstance(brand_name, str) or not brand_name.strip():
        errors["brand_name"] = "required"
    elif len(brand_name.strip()) > 120:
        errors["brand_name"] = "too_long"
    else:
        brand_name = brand_name.strip()
    layout_html = data.get("layout_html", "")
    if not isinstance(layout_html, str) or not layout_html.strip():
        errors["layout_html"] = "required"
    else:
        layout_html = layout_html.strip() if isinstance(layout_html, str) else layout_html
        for marker in ("{{ body_html", "{%", "{{ subject", "{{ brand_name"):
            pass
        if "body_html" not in layout_html:
            errors["layout_html"] = "must_include_body_html"
        if "Relay" in layout_html and "brand_name" not in layout_html:
            pass
    logo_url = data.get("logo_url", "")
    if logo_url in (None, ""):
        logo_url = ""
    elif not isinstance(logo_url, str):
        errors["logo_url"] = "must_be_string"
    else:
        logo_url = logo_url.strip()
    website_url = data.get("website_url", "")
    if website_url in (None, ""):
        website_url = ""
    elif not isinstance(website_url, str):
        errors["website_url"] = "must_be_string"
    else:
        website_url = website_url.strip()
    if errors:
        raise ApiValidationError(errors)
    if "Relay" in (brand_name or ""):
        raise ApiValidationError({"brand_name": "relay_reserved"})
    if "Relay" in layout_html:
        # Literal Relay text in a client layout is never allowed: layouts
        # must carry the client's own brand, not the Relay name.
        raise ApiValidationError({"layout_html": "must_not_contain_relay"})
    return {
        "sender_id": sender_id,
        "brand_name": brand_name,
        "logo_url": logo_url,
        "website_url": website_url,
        "layout_html": layout_html,
    }


def upsert_layout_for_client(client, data):
    cleaned = validate_layout_payload(data)
    layout, _ = EmailLayout.objects.update_or_create(
        client=client,
        sender_id=cleaned["sender_id"],
        defaults={
            "brand_name": cleaned["brand_name"],
            "logo_url": cleaned["logo_url"],
            "website_url": cleaned["website_url"],
            "layout_html": cleaned["layout_html"],
        },
    )
    return layout_payload(layout)


def get_layout_for_client_api(client, sender_id=""):
    sender_id = (sender_id or "").strip()
    layout = EmailLayout.objects.filter(client=client, sender_id=sender_id).first()
    if layout is None and sender_id:
        layout = EmailLayout.objects.filter(client=client, sender_id="").first()
    if layout is None:
        from mailing.services.api_errors import ApiValidationError  # noqa: PLC0415

        raise ApiValidationError({"layout": "not_found"}, status_code=404)
    return layout_payload(layout)
