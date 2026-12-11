"""The text part of a markdown template is readable text, not markup.

Client sites import templates whose markdown already carries an expanded
button (a raw inline-styled ``<table>``) and ``[label](url)`` links. The HTML
part renders both; the text part must show ``label (url)`` and never the raw
HTML or markdown syntax.
"""

import pytest

from mailing.models import Client, EmailLayout, EmailTemplate, Organization
from mailing.services.email_layouts import default_layouts
from mailing.services.transactional_markdown import email_html_to_text, render_email_markdown
from mailing.services.transactional_versions import draft_render_source, render_source_message_fields

BUTTON = (
    '<table role="presentation" border="0" cellpadding="0" cellspacing="0" '
    'style="margin:20px 0;border-collapse:separate"><tr><td align="center" bgcolor="#0a0a0a" '
    'style="border-radius:6px;background-color:#0a0a0a"><a href="{{ request_url }}" '
    'style="display:inline-block;padding:14px 28px;color:#ffffff">Open your Slack request</a>'
    "</td></tr></table>"
)

MARKDOWN = (
    "Hi there,\n\n"
    "You can finish your request in either of these ways.\n\n"
    "1. Ask a member to vouch. [How member vouching works](https://datatalks.club/slack#member-vouch)\n"
    "2. Use LinkedIn &amp; post. [How LinkedIn verification works](https://datatalks.club/slack#linkedin-verification)\n\n"
    "Hey everyone! I'm [name].\n\n"
    "[Paste your personal vouch link here]\n\n\n"
    f"{BUTTON}\n\n\n"
    "See you in Slack,  \n"
    "The {{ site_name }} team"
)

EXPECTED_TEXT = (
    "Hi there,\n\n"
    "You can finish your request in either of these ways.\n\n"
    "1. Ask a member to vouch. How member vouching works (https://datatalks.club/slack#member-vouch)\n\n"
    "2. Use LinkedIn & post. How LinkedIn verification works (https://datatalks.club/slack#linkedin-verification)\n\n"
    "Hey everyone! I'm [name].\n\n"
    "[Paste your personal vouch link here]\n\n"
    "Open your Slack request (https://datatalks.club/community/slack/)\n\n"
    "See you in Slack,\n"
    "The DataTalks.Club team"
)


@pytest.fixture
def dtc_template(db):
    organization = Organization.objects.create(name="DTC", slug="dtc-plain")
    client = Client.objects.create(organization=organization, name="DTC", slug="dtc-plain")
    spec = default_layouts()["dtc-courses"]
    EmailLayout.objects.create(
        client=client,
        sender_id="",
        brand_name=spec["brand_name"],
        website_url=spec["website_url"],
        layout_html=spec["layout_html"],
    )
    return EmailTemplate.objects.create(
        client=client,
        key="slack-pending-reminder",
        name="Reminder",
        subject="How to join the {{ site_name }} Slack",
        markdown_body=MARKDOWN,
    )


CONTEXT = {"request_url": "https://datatalks.club/community/slack/", "site_name": "DataTalks.Club"}


def test_markdown_text_part_has_no_markup_and_keeps_wording_and_links(dtc_template):
    fields = render_source_message_fields(draft_render_source(dtc_template), CONTEXT)

    assert fields["text_body"] == EXPECTED_TEXT
    for markup in ("<table", "<a ", "</", "](", "style="):
        assert markup not in fields["text_body"]
    # The HTML part is unchanged: it still renders the button and the links.
    assert 'href="https://datatalks.club/community/slack/"' in fields["html_body"]
    assert 'href="https://datatalks.club/slack#member-vouch"' in fields["html_body"]
    assert "<table" in fields["html_body"]


def test_layout_actions_still_follow_the_derived_text(dtc_template):
    dtc_template.markdown_layout_context = True
    dtc_template.save(update_fields=["markdown_layout_context", "updated_at"])
    context = {**CONTEXT, "unsubscribe_url": "https://datatalks.club/u/tok"}

    text = render_source_message_fields(draft_render_source(dtc_template), context)["text_body"]

    assert text.startswith(EXPECTED_TEXT)
    assert text.endswith("Unsubscribe from all emails: https://datatalks.club/u/tok")


@pytest.mark.parametrize(
    ("markdown", "expected"),
    [
        ("# Hi Ada\n\nReset: https://x.example/r", "Hi Ada\n\nReset: https://x.example/r"),
        ("Go to <https://x.example/a>", "Go to https://x.example/a"),
        ("Mail [us](mailto:team@example.com)", "Mail us (team@example.com)"),
        ("Jump [below](#faq)", "Jump below"),
        ("- one\n- two\n    1. nested", "- one\n\n- two\n\n   1. nested"),
        ("```\nkeep  spacing\n  here\n```", "keep  spacing\n  here"),
        ("Soft\nwrap stays", "Soft\nwrap stays"),
        ("Join link: ", "Join link:"),
        ("", ""),
    ],
)
def test_email_html_to_text_cases(markdown, expected):
    assert email_html_to_text(render_email_markdown(markdown)) == expected
