"""Per-client email layouts: each site owns its own HTML shell.

A layout is a full Django template stored in the DB (EmailLayout row),
not a shared ``email_base.html`` with a substituted brand name. Markdown
transactional templates render inside their own client's layout; an
optional per-sender row (``sender_id``) overrides the client default.

A missing layout is a loud error (:class:`MissingEmailLayout`): preview
and send fail instead of wrapping mail in a generic default shell.

Ownership (Hub intake 40d4eb7b): an ``EmailLayout`` row is written only by an
operator, through the layout API that ``relay layout --set-file`` calls
(:func:`upsert_layout_for_client`), the host command ``set_email_layout``
with an operator-supplied file, or the transfer importer with an
operator-supplied archive. Nothing else creates, refreshes or falls back on
a row: deployment validates (:mod:`mailing.services.client_contract_preflight`)
and a missing row fails it with the CLI command that publishes one. This
module ships no layout content; the starter shells tests publish live in
``mailing/tests/layout_starters.py``.
Hub intake 2c647759: merged via PR (merge-gate compliance, no behavior change).
"""

import re

from django.template import Context, Template
from django.utils.safestring import mark_safe

from mailing.models import EmailLayout
from mailing.services.api_errors import ApiValidationError


class MissingEmailLayout(ApiValidationError):
    """No EmailLayout row for this client: preview/send must fail, not fall back."""

    def __init__(self, client_slug=""):
        super().__init__({"layout": "not_found"})
        self.client_slug = client_slug


# Approved common DataTalks.Club design (Hub intake 30ddc8fa; owner approval
# 2026-12-15). Its starter is ``mailing/email_layouts/dtc_common.html``; an
# operator publishes it to a client's row with the Relay CLI and edits it there.
#
# Which clients' mail is a DataTalks.Club website communication is an explicit
# allowlist of client slugs (DTC_COMMON_LAYOUT_CLIENTS), never the organisation.
# It only decides where an HTML template fragment renders:
#   - Markdown templates (the website's ~47 purposes, talk leads) always render
#     inside their client's layout row (render_with_layout);
#   - HTML templates (CMP course notifications, Academy follow-ups) render
#     inside it only where html_fragment_uses_layout says so: a listed client
#     AND a page fragment. Full documents, {{ x|safe }} passthroughs and
#     templates with their own page shell are returned exactly as before.
DTC_COMMON_LAYOUT_CLIENTS = ("dtc-website", "talk-leads", "dtc-courses", "dtc-academy")

# Clients the owner kept off that design on purpose: the Weekly's own Relay
# scope ("мы поменяем, но позже, не сейчас") and the ops alerters, which are not
# website communications. Their rows are published like any other; this list
# only names them so nothing moves them onto the common design by accident.
DTC_LEGACY_LAYOUT_CLIENTS = ("dtc-newsletter", "maven", "contabo-monitors")

# Published version keys are scoped to a client and template.
ASL_CONFIRMATION_LAYOUT_VERSIONS = frozenset({("aisl-website", "campaign-broadcast", 3)})
ASL_LEGACY_VERIFY_BLOCK = re.compile(
    r'[ \t]*{% if verify_email_url %}\s*<p class="verify-email-cta">.*?</p>\s*{% endif %}\n?',
    re.DOTALL,
)
ASL_FOOTER_START = '    <div class="email-footer">'
ASL_CONFIRMATION_BLOCK = """    <table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0">
      <tr>
        <td align="center" style="padding:0 32px 24px;">
          <!--[if mso]><table role="presentation" width="320" align="center"><tr><td><![endif]-->
          <table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0"
                 align="center" style="max-width:320px;">
            <tr>
              <td align="center" bgcolor="#111111" style="border-radius:6px;mso-padding-alt:14px 24px;">
                <a href="{{ verify_email_url }}"
                   style="display:block;padding:14px 24px;mso-padding-alt:0;background-color:#111111;border-radius:6px;color:#ffffff;font-size:16px;font-weight:bold;text-decoration:none;">Confirm my email</a>
              </td>
            </tr>
          </table>
          <!--[if mso]></td></tr></table><![endif]-->
          <p style="margin:12px 0 0;color:#666666;font-size:13px;overflow-wrap:anywhere;">
            Or open this link: <a href="{{ verify_email_url }}" style="color:#666666;">{{ verify_email_url }}</a>
          </p>
        </td>
      </tr>
    </table>
"""


def asl_confirmation_layout(layout_html):
    """Keep the stored ASL shell and move verification out of its footer."""
    layout_html, removed = ASL_LEGACY_VERIFY_BLOCK.subn("", layout_html)
    if removed != 1 or layout_html.count(ASL_FOOTER_START) != 1:
        raise ApiValidationError({"layout": "unexpected_asl_confirmation_layout"})
    return layout_html.replace(ASL_FOOTER_START, ASL_CONFIRMATION_BLOCK + ASL_FOOTER_START, 1)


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


def get_layout_for_client(client, sender_id=""):
    """Return (layout_or_None, is_sender_override)."""
    sender_id = (sender_id or "").strip()
    if sender_id:
        override = EmailLayout.objects.filter(client=client, sender_id=sender_id).first()
        if override is not None:
            return override, True
    default = EmailLayout.objects.filter(client=client, sender_id="").first()
    return default, False



MARKDOWN_LAYOUT_CONTEXT_KEYS = (
    "footer_note",
    "verify_email_url",
    "unsubscribe_url",
)


def render_with_layout(
    *, client, subject, body_html, sender_id="", footer_note="", markdown_layout_context=None,
    asl_confirmation_button=False,
):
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
    layout_html = layout.layout_html
    if asl_confirmation_button and layout_context["verify_email_url"]:
        layout_html = asl_confirmation_layout(layout_html)
    template = Template(layout_html)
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
