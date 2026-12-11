"""Markdown rendering for transactional email bodies.

Ports the AI Shipping Labs email markdown pipeline so imported templates
render exactly like they did in the donor site:

1. The markdown body is a Django template first -- donor templates use
   ``{% if %}`` blocks and ``{{ name }}`` placeholders, so context
   substitution must happen before the markdown parse.
2. The substituted markdown converts to HTML with the same extension set
   AISL email uses: core extensions plus external-link rewriting, with
   mermaid and codehilite off (inboxes run no JS and ship no stylesheet).
3. The HTML is wrapped in the CLIENT'S OWN email layout shell
   (``EmailLayout.layout_html``) with that client's header and footer.
   A client without a layout fails loudly with ``MissingEmailLayout``:
   there is no shared Relay-branded shell and no generic default shell.

The plain-text part is derived from the same rendered body HTML
(:func:`email_html_to_text`), never from the markdown source: a source line
may hold raw HTML (an imported button ``<table>``) or ``[label](url)``
syntax that a reader of the text part must not see.
"""

import re
from html.parser import HTMLParser
from urllib.parse import urlparse

import markdown as markdown_lib
from django.conf import settings
from markdown.extensions import Extension
from markdown.treeprocessors import Treeprocessor

# Matches a line of the form ``<lead>: - <item1> - <item2>[ - <itemN>]`` so it
# can be rewritten into a real markdown list. The mandatory spaces around the
# hyphen keep hyphenated words and em/en dashes intact.
INLINE_BULLET_RE = re.compile(r"^(?P<lead>.*?:) - (?P<rest>.+)$")

# AISL renders email markdown with mermaid and codehilite disabled: inboxes
# cannot run the mermaid runtime and ship no codehilite stylesheet.
MARKDOWN_EMAIL_EXTENSIONS = [
    "fenced_code",
    "tables",
    "attr_list",
    "md_in_html",
]


def normalize_inline_bullets(text):
    """Rewrite inline dash-run lists into real markdown list items.

    Render-time only pass; the stored markdown source is never mutated.
    """
    if not text or " - " not in text:
        return text

    out = []
    for line in text.split("\n"):
        match = INLINE_BULLET_RE.match(line)
        if match:
            items = [item.strip() for item in match.group("rest").split(" - ")]
            if len(items) >= 2 and all(items):
                if out and out[-1].strip():
                    out.append("")
                out.append(match.group("lead"))
                out.append("")
                out.extend(f"- {item}" for item in items)
                out.append("")
                continue
        out.append(line)
    return "\n".join(out)


def email_site_hosts():
    """Lowercase hostnames treated as internal by the link rewriter.

    Source of truth is ``RELAY_EMAIL_SITE_BASE_URL``; empty means every
    absolute ``http(s)://...`` URL is treated as external, the safe default.
    """
    hosts = set()
    site_url = getattr(settings, "RELAY_EMAIL_SITE_BASE_URL", "") or ""
    if site_url:
        netloc = urlparse(site_url).netloc.lower()
        if netloc:
            hosts.add(netloc)
            if netloc.startswith("www."):
                hosts.add(netloc[4:])
            else:
                hosts.add(f"www.{netloc}")
    return hosts


class ExternalLinksTreeprocessor(Treeprocessor):
    """Add ``target="_blank"`` and ``rel="noopener"`` to external links."""

    def run(self, root):
        site_hosts = email_site_hosts()

        for element in root.iter("a"):
            href = (element.get("href") or "").strip()
            if not href:
                continue
            parsed = urlparse(href)
            if (parsed.scheme or "").lower() not in ("http", "https"):
                continue
            if not parsed.netloc or parsed.netloc.lower() in site_hosts:
                continue
            if not element.get("target"):
                element.set("target", "_blank")
            rel_tokens = (element.get("rel", "") or "").split()
            if "noopener" not in {token.lower() for token in rel_tokens}:
                rel_tokens.append("noopener")
            element.set("rel", " ".join(rel_tokens))


class ExternalLinksExtension(Extension):
    def extendMarkdown(self, md):
        md.treeprocessors.register(ExternalLinksTreeprocessor(md), "external_links", 0)


def render_email_markdown(text):
    """Convert email markdown to HTML with the donor extension set."""
    return markdown_lib.markdown(
        normalize_inline_bullets(text or ""),
        extensions=[ExternalLinksExtension(), *MARKDOWN_EMAIL_EXTENSIONS],
        output_format="html",
    )


def wrap_email_html(
    subject,
    body_html,
    *,
    footer_note="",
    client=None,
    sender_id="",
    markdown_layout_context=None,
):
    """Wrap rendered body HTML in the CLIENT'S OWN layout shell.

    ``client`` selects the EmailLayout row (with optional per-sender
    override). A missing client or a client without a layout raises
    ``MissingEmailLayout`` -- never a generic default shell.
    """
    if client is None:
        from mailing.services.email_layouts import MissingEmailLayout  # noqa: PLC0415

        raise MissingEmailLayout("")
    from mailing.services.email_layouts import render_with_layout  # noqa: PLC0415

    html, _ = render_with_layout(
        client=client,
        subject=subject,
        body_html=body_html,
        sender_id=sender_id,
        footer_note=footer_note,
        markdown_layout_context=markdown_layout_context,
    )
    return html


BLOCK_TAGS = frozenset(
    "address article aside blockquote dd div dl dt figcaption figure footer "
    "h1 h2 h3 h4 h5 h6 header hr li main ol p pre section table tbody td "
    "tfoot th thead tr ul".split()
)
SKIPPED_TAGS = frozenset({"head", "script", "style", "title"})
HORIZONTAL_SPACE_RE = re.compile(r"[^\S\n]+")
# Survives the whitespace cleanup so nested list items keep their indent.
LIST_INDENT = "\x00"


class _EmailTextParser(HTMLParser):
    """Collect readable paragraphs from rendered email body HTML."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.blocks = []
        self.current = []
        self.lists = []
        self.links = []
        self.skip_depth = 0
        self.pre_depth = 0

    def flush(self):
        text = "".join(self.current)
        self.current = []
        self.links = [(href, 0) for href, _start in self.links]
        if self.pre_depth:
            text = text.strip("\n")
        else:
            lines = (HORIZONTAL_SPACE_RE.sub(" ", line).strip() for line in text.split("\n"))
            text = "\n".join(line for line in lines if line).replace(LIST_INDENT, "   ")
        if text.strip():
            self.blocks.append(text)

    def handle_starttag(self, tag, attrs):
        if tag in SKIPPED_TAGS:
            self.skip_depth += 1
            return
        if self.skip_depth:
            return
        if tag in BLOCK_TAGS:
            self.flush()
        if tag == "pre":
            self.pre_depth += 1
        elif tag == "br":
            self.current.append("\n")
        elif tag in ("ol", "ul"):
            self.lists.append([tag, 0])
        elif tag == "li":
            indent = LIST_INDENT * max(len(self.lists) - 1, 0)
            if self.lists and self.lists[-1][0] == "ol":
                self.lists[-1][1] += 1
                self.current.append(f"{indent}{self.lists[-1][1]}. ")
            else:
                self.current.append(f"{indent}- ")
        elif tag == "a":
            self.links.append((dict(attrs).get("href") or "", len(self.current)))
        elif tag == "img":
            alt = dict(attrs).get("alt") or ""
            if alt:
                self.current.append(alt)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in ("br", "img", "hr"):
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if tag in SKIPPED_TAGS:
            self.skip_depth = max(self.skip_depth - 1, 0)
            return
        if self.skip_depth:
            return
        if tag == "a" and self.links:
            href, start = self.links.pop()
            label = " ".join("".join(self.current[start:]).split())
            href = href.strip()
            shown = href.removeprefix("mailto:")
            if href.lower().startswith(("http://", "https://", "mailto:")) and shown != label:
                self.current.append(f" ({shown})" if label else shown)
        if tag in ("ol", "ul") and self.lists:
            self.lists.pop()
        if tag in BLOCK_TAGS:
            self.flush()
        if tag == "pre":
            self.pre_depth = max(self.pre_depth - 1, 0)

    def handle_data(self, data):
        if not self.skip_depth:
            self.current.append(data)


def email_html_to_text(body_html):
    """Readable plain text for a rendered email body.

    Links read ``label (url)``, list items keep their number or dash,
    ``<br>`` keeps its line break and blocks become paragraphs. Tags, raw
    markup and markdown syntax never reach the text part.
    """
    parser = _EmailTextParser()
    parser.feed(body_html or "")
    parser.close()
    parser.flush()
    return "\n\n".join(parser.blocks)
