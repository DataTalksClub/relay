"""Approved common DataTalks.Club design (Hub intake 30ddc8fa).

One maintained layout source for every non-Weekly DataTalks.Club website
communication, adopted through an explicit client allowlist: Markdown mail
renders inside it through the client's layout row, HTML page fragments of the
same clients do too, and nothing else moves -- not the Weekly, not the ops
alerters, not any other brand.
"""

import hashlib
import importlib.util
import inspect
import os
import re
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from PIL import Image, ImageChops, ImageFilter, ImageStat

from mailing.models import Client, EmailLayout, EmailTemplate, Organization
from mailing.services import newsletter_layout
from mailing.services.email_layouts import (
    DTC_COMMON_LAYOUT_CLIENTS,
    DTC_LEGACY_LAYOUT_CLIENTS,
    MissingEmailLayout,
    html_fragment_uses_layout,
    render_with_layout,
)
from mailing.services.transactional_versions import draft_render_source, render_source_message_fields
from mailing.tests.layout_starters import (
    DTC_COMMON_LAYOUT_HTML,
    DTC_COMMON_LAYOUT_PATH,
    DTC_HEADER_IMAGE_COMMIT,
    DTC_LOGO_MAIN_URL,
    DTC_LOGO_WHITE_URL,
    publish_test_layouts,
    starter_layouts,
)

LAYOUT_DIR = Path(__file__).resolve().parents[1] / "email_layouts"
BRAND_DIR = LAYOUT_DIR / "brand"
ASSET_BUILDER = Path(__file__).resolve().parents[2] / "scripts" / "build_dtc_wordmark_assets.py"
OFFICIAL_WORDMARKS = {
    "logo_main@3x.png": "27db07491c57114291ac9c7e97052b082537f1b091a3b4551f224dca3ad7c7d4",
    "logo_white@3x.png": "3ef88a52f33e4625e8009bb756b7fc930a31bc520d2ac70a4d8bdbc09aefed21",
}
# Built from the official files by scripts/build_dtc_wordmark_assets.py.
HEADER_IMAGES = {
    "logo_main_on_white@3x.png": "49e8471cafbab3a1e9c4fb83604cbc8dfc171780d66b706c04bb77e6d6095fb0",
    "logo_white_padded@3x.png": "11e0ea2c8b461eec20d4891aaf28295bbb7e3954c78bff473b795b460f887deb",
}
# The width the layout gives the header image, in CSS px.
HEADER_IMAGE_WIDTH = 150
# A high-density phone shows that image at 3x; contrast is measured there.
ANALYSIS_SCALE = 3
# Header colours a client may paint around the light image it leaves alone:
# the Gmail apps turn the white card nearly black; the last is the layout's own.
FORCED_DARK_HEADERS = ("#000000", "#0d0d0d", "#1f1f1f", "#2d2d2d", "#161b22")
WEEKLY_CLIENT = "dtc-newsletter"  # the Weekly's own Relay client

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def org():
    return Organization.objects.create(name="DataTalks.Club", slug="datatalksclub")


def make_client(org, slug, name="DataTalks.Club"):
    return Client.objects.create(
        organization=org,
        name=name,
        slug=slug,
        default_sender_id="hello",
        sender_emails=[{"id": "hello", "email": f"hello@{slug}.example.com"}],
    )


def install_layout(client, slug):
    spec = starter_layouts()[slug]
    return EmailLayout.objects.create(
        client=client,
        sender_id="",
        brand_name=spec["brand_name"],
        website_url=spec["website_url"],
        logo_url=spec["logo_url"],
        layout_html=spec["layout_html"],
    )


def make_template(client, key, **fields):
    return EmailTemplate.objects.create(client=client, key=key, name=key, subject="Subj {{ name }}", **fields)


def test_one_file_is_the_single_source_for_every_common_client():
    assert DTC_COMMON_LAYOUT_PATH.name == "dtc_common.html"
    assert DTC_COMMON_LAYOUT_HTML == DTC_COMMON_LAYOUT_PATH.read_text(encoding="utf-8").strip()
    assert [path.name for path in LAYOUT_DIR.glob("*.html")] == ["dtc_common.html"]
    specs = starter_layouts()
    for slug in DTC_COMMON_LAYOUT_CLIENTS:
        assert specs[slug]["layout_html"] == DTC_COMMON_LAYOUT_HTML
        assert specs[slug]["brand_name"] == "DataTalks.Club"
        assert specs[slug]["logo_url"] == DTC_LOGO_MAIN_URL
    assert specs["dtc-website"]["website_url"] == "https://datatalks.club"
    assert specs["dtc-courses"]["website_url"] == "https://courses.datatalks.club"


def test_wordmarks_are_the_official_files_served_cross_origin():
    """Unmodified brand PNGs and the header images built from them, each at a pinned hash.

    datatalks.club answers with Cross-Origin-Resource-Policy: same-origin, which
    a browser-based mail client honours, so its URLs cannot go into an email.
    """
    assert sorted(path.name for path in BRAND_DIR.glob("*.png")) == sorted([*OFFICIAL_WORDMARKS, *HEADER_IMAGES])
    for name, digest in {**OFFICIAL_WORDMARKS, **HEADER_IMAGES}.items():
        assert hashlib.sha256((BRAND_DIR / name).read_bytes()).hexdigest() == digest
    prefix = f"https://raw.githubusercontent.com/DataTalksClub/relay/{DTC_HEADER_IMAGE_COMMIT}/mailing/email_layouts/brand/"
    assert DTC_LOGO_MAIN_URL == prefix + "logo_main_on_white@3x.png"
    assert DTC_LOGO_WHITE_URL == prefix + "logo_white_padded@3x.png"
    assert DTC_LOGO_MAIN_URL in DTC_COMMON_LAYOUT_HTML and DTC_LOGO_WHITE_URL in DTC_COMMON_LAYOUT_HTML
    assert "datatalks.club/docs" not in DTC_COMMON_LAYOUT_HTML


def _asset_builder():
    spec = importlib.util.spec_from_file_location("build_dtc_wordmark_assets", ASSET_BUILDER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _rgb(hex_colour):
    return tuple(int(hex_colour[i : i + 2], 16) for i in (1, 3, 5))


def _contrast(first, second):
    """WCAG contrast ratio between two sRGB colours."""

    def luminance(rgb):
        linear = [c / 255 / 12.92 if c / 255 <= 0.04045 else ((c / 255 + 0.055) / 1.055) ** 2.4 for c in rgb]
        return sum(weight * channel for weight, channel in zip((0.2126, 0.7152, 0.0722), linear, strict=True))

    lighter, darker = sorted((luminance(first), luminance(second)), reverse=True)
    return (lighter + 0.05) / (darker + 0.05)


def _analysis_size(canvas):
    width = HEADER_IMAGE_WIDTH * ANALYSIS_SCALE
    return width, round(width * canvas[1] / canvas[0])


def _shown_on(artwork, header):
    """A header image as a client shows it: HEADER_IMAGE_WIDTH wide, on the given header colour."""
    scaled = artwork.resize(_analysis_size(artwork.size), Image.LANCZOS).convert("RGBA")
    return Image.alpha_composite(Image.new("RGBA", scaled.size, _rgb(header) + (255,)), scaled).convert("RGB")


def _edge_pixels(image):
    """The outermost pixels of the image box: what touches the header around it."""
    width, height = image.size
    strips = (
        image.crop((0, 0, width, 1)),
        image.crop((0, height - 1, width, height)),
        image.crop((0, 0, 1, height)),
        image.crop((width - 1, 0, width, height)),
    )
    data = b"".join(strip.tobytes() for strip in strips)
    return [data[i : i + 3] for i in range(0, len(data), 3)]


def _ink_mask(builder):
    """The wordmark's own pixels, where they land in a header image, at analysis size."""
    official = Image.open(BRAND_DIR / builder.OFFICIAL_MAIN).convert("RGBA")
    canvas = (official.width + 2 * builder.PADDING, official.height + 2 * builder.PADDING)
    mask = Image.new("L", canvas, 0)
    mask.paste(official.getchannel("A").point(lambda alpha: 255 if alpha >= 128 else 0), (builder.PADDING, builder.PADDING))
    return mask.resize(_analysis_size(canvas), Image.BILINEAR).point(lambda value: 255 if value >= 128 else 0)


def _lettering_contrast(shown, mask):
    """Contrast between the wordmark's strokes and what the client shows right around them."""
    strokes = mask.filter(ImageFilter.MinFilter(3))  # without their anti-aliased edge
    surround = ImageChops.subtract(mask.filter(ImageFilter.MaxFilter(7)), mask)

    def mean_over(region):
        # multiply() divides by 255, so dividing by the pixel count gives 0..255 again.
        weighted = (ImageChops.multiply(channel, region) for channel in shown.split())
        pixels = ImageStat.Stat(region).sum[0] / 255
        return tuple(ImageStat.Stat(channel).sum[0] / pixels for channel in weighted)

    return _contrast(mean_over(strokes), mean_over(surround))


def _same_wordmark_without_backing(builder):
    """The official main wordmark where the backed image has it, on nothing."""
    official = Image.open(BRAND_DIR / builder.OFFICIAL_MAIN).convert("RGBA")
    canvas = (official.width + 2 * builder.PADDING, official.height + 2 * builder.PADDING)
    bare = Image.new("RGBA", canvas, (0, 0, 0, 0))
    bare.alpha_composite(official, (builder.PADDING, builder.PADDING))
    return bare


def test_header_images_are_rebuilt_from_the_official_wordmarks():
    """The committed header images are exactly what the builder makes of the official files."""
    builder = _asset_builder()
    backed, padded = builder.build(BRAND_DIR / builder.OFFICIAL_MAIN, BRAND_DIR / builder.OFFICIAL_WHITE)
    for name, image in ((builder.BACKED_MAIN, backed), (builder.PADDED_WHITE, padded)):
        stored = Image.open(BRAND_DIR / name)
        assert stored.size == image.size and stored.mode == image.mode
        assert stored.convert("RGBA").tobytes() == image.convert("RGBA").tobytes()

    # The main wordmark pixel for pixel, on a backing that has no alpha channel.
    pad = builder.PADDING
    official = Image.open(BRAND_DIR / builder.OFFICIAL_MAIN).convert("RGBA")
    on_white = Image.alpha_composite(Image.new("RGBA", official.size, builder.BACKING + (255,)), official)
    placed = backed.convert("RGBA").crop((pad, pad, pad + official.width, pad + official.height))
    assert ImageChops.difference(placed, on_white).getbbox() is None
    assert backed.mode == "RGB" and "A" in padded.getbands()

    # Both wordmarks start on the same pixels, so one image box serves light and dark.
    origin = (pad + official.getchannel("A").getbbox()[0], pad + official.getchannel("A").getbbox()[1])
    not_backing = ImageChops.difference(backed, Image.new("RGB", backed.size, builder.BACKING)).convert("L")
    assert not_backing.point(lambda value: 255 if value > 8 else 0).getbbox()[:2] == origin
    assert padded.getchannel("A").point(lambda value: 255 if value >= 128 else 0).getbbox()[:2] == origin


@pytest.mark.parametrize("header", FORCED_DARK_HEADERS)
def test_backed_wordmark_reads_on_a_forced_dark_header(header):
    """The default header image needs no stylesheet to stay readable on a dark header.

    The Gmail apps turn the card dark but show the light image unchanged. The
    backing is in the file: opaque, visible as a light chip all around the
    wordmark, and the lettering keeps its contrast wherever the header goes.
    """
    builder = _asset_builder()
    artwork = Image.open(BRAND_DIR / builder.BACKED_MAIN)
    assert "A" not in artwork.getbands()
    shown = _shown_on(artwork, header)
    assert min(_contrast(pixel, _rgb(header)) for pixel in _edge_pixels(shown)) >= 3
    assert _lettering_contrast(shown, _ink_mask(builder)) >= 7


@pytest.mark.parametrize("header", FORCED_DARK_HEADERS)
def test_transparent_wordmark_fails_the_same_check(header):
    """What the production screenshot showed: the official file alone on that header.

    Same wordmark, same place, only the backing missing: nothing separates it
    from the header and the lettering loses its contrast.
    """
    builder = _asset_builder()
    shown = _shown_on(_same_wordmark_without_backing(builder), header)
    assert max(_contrast(pixel, _rgb(header)) for pixel in _edge_pixels(shown)) < 3
    assert _lettering_contrast(shown, _ink_mask(builder)) < 3


def _header_file(url):
    """The committed file behind a header image URL, which must be pinned to the published commit."""
    prefix = f"https://raw.githubusercontent.com/DataTalksClub/relay/{DTC_HEADER_IMAGE_COMMIT}/mailing/email_layouts/brand/"
    assert url.startswith(prefix)
    return BRAND_DIR / url[len(prefix) :]


def _image_a_client_keeps_without_styles(html):
    """The <img> a client keeps that paints the page itself and skips <picture>: no <style>, no <source>."""
    html = re.sub(r"<style\b.*?</style>", "", html, flags=re.S)
    html = re.sub(r"</?picture\b[^>]*>|<source\b[^>]*>", "", html)
    return re.search(r"<img\b[^>]*>", html).group(0)


def test_dark_swap_shares_the_image_box_of_the_default():
    """Light and dark fill one 150x56 box, so the wordmark does not move between them."""
    html = DTC_COMMON_LAYOUT_HTML
    dark = re.search(r'<source media="\(prefers-color-scheme: dark\)" srcset="([^"]+)"', html).group(1)
    light = re.search(r"\{% else %}([^{]+)\{% endif %}", html).group(1)
    assert DTC_LOGO_WHITE_URL == dark and DTC_LOGO_MAIN_URL == light
    assert Image.open(_header_file(dark)).size == Image.open(_header_file(light)).size == (1990, 747)


def test_header_keeps_the_approved_spacing_around_the_larger_image_box():
    """The box grew by the backing on every side and the padding shrank by the same amount.

    So the wordmark is still 144px wide, 32px (20px on mobile) from the card's
    edge and 20px (16px) below the top of the header, and the header is as
    tall as the approved design.
    """
    html = DTC_COMMON_LAYOUT_HTML
    official_width = Image.open(BRAND_DIR / "logo_main@3x.png").width
    padding = _asset_builder().PADDING
    baked = HEADER_IMAGE_WIDTH * padding / (official_width + 2 * padding)
    assert abs(baked - 3) < 0.1 and abs(HEADER_IMAGE_WIDTH - 2 * baked - 144) < 0.1
    assert "width:150px" in html and 'width="150" height="56"' in html
    assert "padding:17px 29px 13px" in html  # was 20px 32px 16px
    assert ".logo-h { padding: 13px 17px 8px !important; }" in html  # was 16px top, 11px bottom, 20px sides


@pytest.mark.parametrize("header", FORCED_DARK_HEADERS)
def test_layout_reads_on_a_forced_dark_header_without_its_styles(org, header):
    """The regression: a client that turns the header dark and ignores the stylesheet.

    The Gmail apps keep the <img> of an email and skip <style> and <picture>.
    With both gone, the image the layout falls back to must be the backed
    wordmark by itself: with the logo URL a stored row carries, which is what
    production renders, and with the layout's own default.
    """
    builder = _asset_builder()
    client = make_client(org, "dtc-website")
    install_layout(client, "dtc-website")
    template = make_template(client, "event-reminder", markdown_body="# {{ name }}\n\nSee you there.")
    sent = render_source_message_fields(draft_render_source(template), {"name": "Tomorrow's event"}, sender_id="hello")
    assert starter_layouts()["dtc-website"]["logo_url"] == DTC_LOGO_MAIN_URL
    EmailLayout.objects.filter(client=client, sender_id="").update(logo_url="")
    own_default, _ = render_with_layout(client=client, subject="s", body_html="<p>Hello</p>")
    for html in (sent["html_body"], own_default):
        assert "<style" in html and "<picture" in html  # the whole layout, as a send stores it
        img = _image_a_client_keeps_without_styles(html)
        assert 'alt="DataTalks.Club"' in img and 'width="150" height="56"' in img
        artwork = Image.open(_header_file(re.search(r'src="([^"]+)"', img).group(1)))
        assert "A" not in artwork.getbands()
        shown = _shown_on(artwork, header)
        assert min(_contrast(pixel, _rgb(header)) for pixel in _edge_pixels(shown)) >= 3
        assert _lettering_contrast(shown, _ink_mask(builder)) >= 7


@pytest.mark.parametrize("url", [DTC_LOGO_MAIN_URL, DTC_LOGO_WHITE_URL])
def test_header_images_are_published_cross_origin(url):
    """The pinned URLs serve the committed bytes to a client on another origin.

    Set RELAY_WORDMARK_FETCH=0 to skip; without a network the test skips too.
    """
    if os.environ.get("RELAY_WORDMARK_FETCH") == "0":
        pytest.skip("RELAY_WORDMARK_FETCH=0")
    request = urllib.request.Request(url, headers={"User-Agent": "relay-email-layout-test"})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            body, headers, status = response.read(), response.headers, response.status
    except urllib.error.HTTPError as exc:
        pytest.fail(f"pinned artwork is not published: HTTP {exc.code} at {url}")
    except OSError as exc:
        pytest.skip(f"cannot reach the pinned commit: {exc}")
    assert status == 200 and headers.get_content_type() == "image/png"
    assert (headers.get("cross-origin-resource-policy") or "").lower() == "cross-origin"
    assert hashlib.sha256(body).hexdigest() == HEADER_IMAGES[url.rsplit("/", 1)[-1]]


def test_common_layout_carries_the_approved_design_tokens():
    html = DTC_COMMON_LAYOUT_HTML
    # Light baseline (inline) and dark preference.
    for token in ("#f6f8fa", "#d0d7de", "#24292f", "#0f172a", "#315f8f", "#ffffff"):
        assert token in html
    for token in ("#0d1117", "#161b22", "#30363d", "#e6edf3", "#f0f6fc", "#58a6ff"):
        assert token in html
    assert "prefers-color-scheme: dark" in html
    assert "max-width:600px" in html
    assert "font-size:16px" in html and "font-family:Arial" in html
    assert ".bd h1 { font-size: 22px;" in html
    # Desktop 32px inset, 20px on mobile.
    assert "padding-left: 20px !important" in html
    # Independent review: the 144px wordmark stays on mobile, in a tighter header.
    assert ".logo { width: 132px" not in html
    assert "font-size:16px;line-height:1.5;color:#24292f" in html
    # Official wordmarks: main as the image, white swapped in for dark, readable alt text.
    assert "logo_main_on_white@3x.png" in html and "logo_white_padded@3x.png" in html
    # The page around the card follows the dark preference too (tall screens).
    assert "html, body, .page-t, .page { background-color: #0d1117 !important; }" in html
    assert 'class="page-t"' in html
    # A button still stored black in an already-published template version.
    assert 'td[bgcolor="#0a0a0a"] a { background-color: #315f8f !important; color: #ffffff !important; }' in html
    assert 'td[bgcolor="#0a0a0a"] a { background-color: #58a6ff !important; color: #0d1117 !important; }' in html
    # ...and the light recolour precedes the dark block, so dark wins over it
    # (same specificity: source order decides).
    assert html.index('td[bgcolor="#0a0a0a"] a { background-color: #315f8f') < html.index(
        "@media (prefers-color-scheme: dark)"
    )
    assert 'alt="DataTalks.Club" width="150" height="56"' in html
    # The backing travels in the image, so no client-specific stylesheet paints it.
    assert "[data-ogsc]" not in html
    assert "{{ body_html" in html
    for key in ("footer_note", "verify_email_url", "unsubscribe_url", "{{ brand_name }}"):
        assert key in html
    # Left aligned, no centered shell, no ported pre-Relay markers, no Relay.
    assert 'align="center"' not in html.split('class="card"', 1)[1]
    for old in ("#4f6f13", "#666666", "#595959", "Relay"):
        assert old not in html
    # The old black survives only as a selector that recolours legacy buttons.
    for painted in ("background-color:#0a0a0a", "background-color: #0a0a0a", '<td bgcolor="#0a0a0a"'):
        assert painted not in html


@pytest.mark.browser
def test_common_layout_preserves_button_and_link_contrast_in_dark_mode(org):
    playwright = pytest.importorskip("playwright.sync_api")
    client = make_client(org, "dtc-website")
    install_layout(client, "dtc-website")
    template = make_template(
        client,
        "event-stream-calendar-update",
        markdown_body=(
            '<table role="presentation"><tr><td class="btn-td" bgcolor="#315f8f" style="background-color:#315f8f">'
            '<a class="btn-a" href="{{ stream_url }}" style="color:#ffffff">Watch on YouTube</a></td></tr></table>\n\n'
            '<table role="presentation"><tr><td bgcolor="#0a0a0a" style="background-color:#0a0a0a">'
            '<a href="{{ legacy_url }}" style="color:#ffffff">Legacy CTA</a></td></tr></table>\n\n'
            "[Event page]({{ event_url }})"
        ),
    )
    urls = {
        "stream_url": "https://example.com/stream",
        "legacy_url": "https://example.com/legacy",
        "event_url": "https://example.com/event",
    }
    html = render_source_message_fields(draft_render_source(template), urls)["html_body"]
    with playwright.sync_playwright() as browser_api, browser_api.chromium.launch() as browser:
        page = browser.new_page(viewport={"width": 360, "height": 844}, color_scheme="dark")
        page.route("**/*", lambda route: route.abort())
        page.set_content(html)
        for label, url in (("Watch on YouTube", urls["stream_url"]), ("Legacy CTA", urls["legacy_url"])):
            link = page.get_by_role("link", name=label)
            assert link.get_attribute("href") == url
            assert link.evaluate("""anchor => [
                getComputedStyle(anchor).color,
                getComputedStyle(anchor).backgroundColor,
                getComputedStyle(anchor.closest('td')).backgroundColor
            ]""") == ["rgb(13, 17, 23)", "rgb(88, 166, 255)", "rgb(88, 166, 255)"]
        event_link = page.get_by_role("link", name="Event page")
        assert event_link.get_attribute("href") == urls["event_url"]
        assert event_link.evaluate("link => getComputedStyle(link).color") == "rgb(88, 166, 255)"
        assert event_link.evaluate("link => getComputedStyle(link).textDecorationLine") == "underline"
    assert _contrast(_rgb("#0d1117"), _rgb("#58a6ff")) >= 4.5


def test_common_layout_uses_only_the_keys_every_deployed_render_provides():
    """The stored row renders the same on any image: no new context key is needed."""
    used = set(re.findall(r"{{\s*([a-z_]+)", DTC_COMMON_LAYOUT_HTML))
    provided = {
        "subject",
        "body_html",
        "brand_name",
        "brand_website_url",
        "brand_logo_url",
        "footer_note",
        "verify_email_url",
        "unsubscribe_url",
    }
    assert used <= provided
    assert used >= {"subject", "body_html", "brand_name", "brand_logo_url"}


def test_scope_is_an_explicit_allowlist_not_the_organisation(org):
    """The common design reaches a client only through its own slug, and only
    when an operator publishes it: the organisation never implies a layout."""
    slugs = (*DTC_COMMON_LAYOUT_CLIENTS, *DTC_LEGACY_LAYOUT_CLIENTS, "dtc-unknown-future", "hetzner-maintenance")
    clients = {slug: make_client(org, slug) for slug in slugs}
    specs = starter_layouts()
    for slug in DTC_COMMON_LAYOUT_CLIENTS:
        assert specs[slug]["layout_html"] == DTC_COMMON_LAYOUT_HTML
    for slug in DTC_LEGACY_LAYOUT_CLIENTS:
        # The ported pre-Relay site design, exactly as before this change.
        assert specs[slug]["layout_html"] == specs["dtc-newsletter"]["layout_html"]
        assert "#0a0a0a" in specs[slug]["layout_html"] and "#4f6f13" in specs[slug]["layout_html"]
    assert "dtc-unknown-future" not in specs
    # Publishing the starters -- one `relay layout --set-file` per client --
    # stores each family's design on its own clients and nothing anywhere else.
    publish_test_layouts()
    for slug in DTC_COMMON_LAYOUT_CLIENTS:
        row = EmailLayout.objects.get(client=clients[slug], sender_id="")
        assert row.layout_html == DTC_COMMON_LAYOUT_HTML
    for slug in DTC_LEGACY_LAYOUT_CLIENTS:
        row = EmailLayout.objects.get(client=clients[slug], sender_id="")
        # The API write path trims the file, like `relay layout --set-file`.
        assert row.layout_html == specs["dtc-newsletter"]["layout_html"].strip()
        assert row.layout_html != DTC_COMMON_LAYOUT_HTML
    ops = EmailLayout.objects.get(client=clients["hetzner-maintenance"], sender_id="")
    assert ops.brand_name == "DataTalks.Club Ops" and "Ops" in ops.layout_html
    # A client nobody published for has no row and no implied design, even in
    # the DataTalks.Club organisation; the slug still decides where a fragment
    # would render once an operator publishes one.
    assert not EmailLayout.objects.filter(client=clients["dtc-unknown-future"]).exists()
    fragment = "<p>{{ name }}</p>"
    assert html_fragment_uses_layout(clients["dtc-website"], fragment)
    for slug in (*DTC_LEGACY_LAYOUT_CLIENTS, "dtc-unknown-future"):
        assert not html_fragment_uses_layout(clients[slug], fragment)
    other_org = Organization.objects.create(name="Other", slug="other-org")
    stranger = make_client(other_org, "some-other-product", "Other")
    assert not EmailLayout.objects.filter(client=stranger).exists()


def test_other_brands_keep_their_own_layouts(org):
    specs = starter_layouts()
    for slug, marker in (("aisl-website", "AI Shipping Labs"), ("aisl", "AI Shipping Labs"), ("agent-git-lab", "Agent Git Lab"), ("pocketshell", "PocketShell")):
        html = specs[slug]["layout_html"]
        assert marker in html
        assert "logo_main_on_white@3x.png" not in html and DTC_COMMON_LAYOUT_HTML != html


def test_markdown_mail_renders_in_the_common_design_for_each_listed_client(org):
    for slug in DTC_COMMON_LAYOUT_CLIENTS:
        client = make_client(org, slug)
        install_layout(client, slug)
        template = make_template(
            client,
            "event-reminder",
            markdown_body="# {{ name }} starts soon\n\nWhen: tomorrow\n\n[Event page](https://x.example/e)",
        )
        fields = render_source_message_fields(
            draft_render_source(template), {"name": "Giving AI agents reliable access to the web"}, sender_id="hello"
        )
        assert "logo_main_on_white@3x.png" in fields["html_body"]
        assert 'max-width:600px' in fields["html_body"]
        assert '<h1>Giving AI agents reliable access to the web starts soon</h1>' in fields["html_body"]
        assert "background-color:#0a0a0a" not in fields["html_body"]
        assert "Relay" not in fields["html_body"]


@pytest.mark.parametrize(
    ("slug", "wrapped"),
    [
        ("dtc-courses", True),
        ("dtc-academy", True),
        ("aisl-website", False),  # another brand: HTML never gets a shell
        ("dtc-newsletter", False),  # the Weekly's client
        ("contabo-monitors", False),
    ],
)
def test_html_fragment_wraps_only_for_listed_clients(org, slug, wrapped):
    client = make_client(org, slug, "X")
    install_layout(client, "dtc-website" if wrapped else "aisl-website")
    template = make_template(
        client,
        "deadline-reminder",
        html_body='<p>Hi {{ name }}, the deadline is near.</p><p><a href="{{ url }}">Open</a></p>',
        text_body="Hi {{ name }}, the deadline is near.\nOpen: {{ url }}",
    )
    fields = render_source_message_fields(draft_render_source(template), {"name": "Ada", "url": "https://x.example/"})
    body = '<p>Hi Ada, the deadline is near.</p><p><a href="https://x.example/">Open</a></p>'
    if wrapped:
        assert body in fields["html_body"] and "logo_main_on_white@3x.png" in fields["html_body"]
    else:
        assert fields["html_body"] == body
    # The plaintext part never changes.
    assert fields["text_body"] == "Hi Ada, the deadline is near.\nOpen: https://x.example/"


@pytest.mark.parametrize(
    "html_body",
    [
        "<!DOCTYPE html><html><body><p>{{ name }}</p></body></html>",  # full document
        "<p>{{ name }}</p></body>",  # anything carrying a document body tag
        "{{ html_body|safe }}",  # passthrough: the caller sends whole pages
        "  {% if x %}{{ body|safe }}{% endif %}\n",  # passthrough with template logic
        '<table role="presentation" width="100%" cellpadding="0"><tr><td style="background:#f4f4f4">'
        "<p>{{ name }}</p></td></tr></table>",  # its own page shell
    ],
)
def test_self_contained_html_is_never_wrapped(org, html_body):
    client = make_client(org, "dtc-courses")
    install_layout(client, "dtc-courses")
    assert html_fragment_uses_layout(client, html_body) is False
    template = make_template(client, "passthrough", html_body=html_body, text_body="{{ name }}")
    context = {"name": "Ada", "html_body": "<p>whole page</p>", "body": "<p>whole page</p>", "x": "1"}
    fields = render_source_message_fields(draft_render_source(template), context)
    from mailing.services.transactional_rendering import render_template_string  # noqa: PLC0415

    assert fields["html_body"] == render_template_string(html_body, context)
    assert "logo_main_on_white@3x.png" not in fields["html_body"]


@pytest.mark.parametrize(
    "html_body",
    [
        "<p>Hi {{ first_name }}, thanks for coming.</p>",
        "<div>{{ intro_text }} <a href=\"{{ update_url }}\">Update</a></div>",
        '<hr><p style="color:#57606a;font-size:13px">{{ footer }}</p>',
        "<h2>Submitted answers</h2><ol><li>{{ answer }}</li></ol>",
    ],
)
def test_body_fragments_are_wrapped(org, html_body):
    client = make_client(org, "dtc-courses")
    assert html_fragment_uses_layout(client, html_body) is True


def test_html_fragment_without_a_layout_row_fails_loud(org):
    """The existing client contract: no row, no send -- never a generic shell."""
    client = make_client(org, "dtc-courses")
    template = make_template(client, "deadline-reminder", html_body="<p>{{ name }}</p>", text_body="{{ name }}")
    with pytest.raises(MissingEmailLayout) as exc_info:
        render_source_message_fields(draft_render_source(template), {"name": "Ada"})
    assert exc_info.value.errors == {"layout": "not_found"}


def test_html_fragment_honours_the_per_sender_layout_row(org):
    client = make_client(org, "dtc-courses")
    install_layout(client, "dtc-courses")
    common = starter_layouts()["dtc-courses"]["layout_html"]
    EmailLayout.objects.create(
        client=client,
        sender_id="news",
        brand_name="Sender Brand",
        website_url="",
        logo_url="",
        layout_html=common.replace("DataTalks.Club", "Sender Brand"),
    )
    template = make_template(client, "deadline-reminder", html_body="<p>{{ name }}</p>", text_body="{{ name }}")
    html = render_source_message_fields(draft_render_source(template), {"name": "Ada"}, sender_id="news")["html_body"]
    assert 'alt="Sender Brand"' in html
    other = render_source_message_fields(draft_render_source(template), {"name": "Ada"}, sender_id="hello")["html_body"]
    assert 'alt="DataTalks.Club"' in other


def test_the_weekly_renders_its_own_skeleton_and_never_a_layout_row(org):
    """Owner exclusion: the Weekly is changed later, not now. It must not pick up
    the common design even though its Relay client sits in the same organisation."""
    source = inspect.getsource(newsletter_layout)
    for reference in ("email_layouts", "EmailLayout", "render_with_layout", "get_layout_for_client"):
        assert reference not in source
    document = newsletter_layout.document(
        title="DataTalks.Club Weekly",
        preheader="This week",
        banner_html="",
        intro_html="<p>Hi</p>",
        sections=newsletter_layout.sections_html([]),
        web_view_url="https://x.example/w",
        forward_url="https://x.example/f",
    )
    assert "DataTalks.Club Weekly" in document
    assert "logo_main_on_white@3x.png" not in document
    assert "max-width:600px" not in document
    # And its Relay client is deliberately not on the allowlist.
    assert WEEKLY_CLIENT not in DTC_COMMON_LAYOUT_CLIENTS
    assert WEEKLY_CLIENT in DTC_LEGACY_LAYOUT_CLIENTS


def test_layout_row_renders_from_the_stored_string_alone(org):
    """What production stores is what a send renders: no Python-side markup."""
    client = make_client(org, "dtc-website")
    install_layout(client, "dtc-website")
    html, layout = render_with_layout(client=client, subject="Tomorrow's event", body_html="<p>Hello</p>")
    assert html.startswith("<!DOCTYPE html>") and layout.layout_html == DTC_COMMON_LAYOUT_HTML
    assert "<title>Tomorrow&#x27;s event</title>" in html
    assert "<p>Hello</p>" in html
