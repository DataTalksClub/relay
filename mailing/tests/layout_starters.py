"""Starter email layouts for tests -- never imported by the running application.

Until Hub intake 40d4eb7b these shells lived in ``mailing/services/email_layouts.py``
and ``ensure_default_layouts()`` wrote them into the database on every deploy,
overwriting rows that operators had published through the Relay CLI. An
``EmailLayout`` row is now published by an operator and read by the application:
deployment only validates it. The starters stay here as the content tests
publish through the API write path that ``relay layout --set-file`` calls, so a
new operator still has a proven starting point and the tests keep proving that
the starters render.

Ported pre-Relay layouts (t1385u/t1386u: "use the same template, no need to invent new ones").

- AISHL: exact pre-Relay base from ai-shipping-labs git history, hardcoded brand.
  Source: ~/git/ai-shipping-labs, templates/email_app/base_email.html @ 7c65ec0d2226ff304daedeb5a1e0132db89d86c5
  (parent of first Relay commit 46e6a25c0; last touch 18779a72b 2026-05-19).
  Ported AS-IS: black #0a0a0a header "AI Shipping Labs", link #6b8e23,
  footer "© AI Shipping Labs" + footer_note/verify_email_url/unsubscribe_url blocks.
- DataTalks.Club website (dtc-website): exact pre-Relay site email design,
  ported from the website repo's package-mail override
  templates/community_base/mail/email.html (black #0a0a0a header, DTC olive
  #4f6f13 body links, #666666 footer / #595959 footer links,
  footer_note/verify_email_url/unsubscribe_url blocks). The site template
  renders {{ site_name }}; the Relay row renders {{ brand_name }} instead,
  since the layout context carries brand_name, not site_name.
- agent-git-lab / pocketshell: NO pre-Relay HTML shell ever existed (verified in git history).
  agent-git-lab pre-Relay: cloudflare-agent-git website/relay/confirm-signup.md @ cfb7ca8fc8
  (parent 29da523715ec; markdown body only, no shell).
  pocketshell pre-Relay: pocketshell-site @ d445b13f3a (no email capture at all; capture arrived with Relay d0947eaa).
  Relay canonical markdown bodies: relay templates/pocketshell/confirm-signup.md @ 18965e8 (parent e4dc005bf9),
  relay templates/agent-git-lab/confirm-signup.md @ d77afa3 (parent 6d34abf5).
  So these clients get a neutral plain shell carrying only their own brand (never "Relay").
- DataTalks.Club courses (dtc-courses): no shared branded layout ever existed
  (CMP html_body fragments are standalone, courses.datatalks.club templates
  verified clean). Neutral plain shell with brand only.
"""

from pathlib import Path

from mailing.models import Client
from mailing.services.email_layouts import upsert_layout_for_client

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


def starter_layouts():
    """Starter shells by client slug: ported AISHL + ported DTC website + neutral brand shells.

    Test and operator starting points only. Nothing in the application reads
    them: a client renders whatever its published ``EmailLayout`` row holds.
    No Relay branding anywhere.
    """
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


def publish_test_layouts():
    """Publish a starter for every test client that has a starter, through the API write path.

    Replaces the old ``ensure_default_layouts()`` in test setUp code. It goes
    through :func:`upsert_layout_for_client`, the function behind
    ``relay layout --set-file``, and like that CLI command it overwrites the
    row it names. Tests that need a pre-existing row call it once, up front.
    """
    published = 0
    starters = starter_layouts()
    for client in Client.objects.all():
        spec = starters.get(client.slug)
        if spec is None:
            continue
        upsert_layout_for_client(
            client,
            {
                "brand_name": spec["brand_name"],
                "website_url": spec.get("website_url", ""),
                "logo_url": spec.get("logo_url", ""),
                "layout_html": spec["layout_html"],
            },
        )
        published += 1
    return published
