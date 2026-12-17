# Email layouts: the DataTalks.Club common design

Each client owns its layout row (`EmailLayout`): a full Django template stored
in the database, with `{{ body_html }}` where the message goes. A client
without a row fails loudly (`MissingEmailLayout`); there is no generic shell.

## The CLI is the only write path (Hub intake 40d4eb7b)

A layout row is written by an operator, never by code. The application reads
and renders it, and a deployment only checks that each active client which
needs one has one. Nothing creates, refreshes or replaces a row on deploy, on
container start, on a transfer that is not explicitly asked for, or on a
rollback. The image ships no layout content: it cannot overwrite a published
layout even by accident.

Consequences:

- Editing a layout or a versioned template never needs a Relay release. Use
  the Relay CLI (below); the change is live on the saved row.
- A client whose row is missing fails the deploy preflight with the exact CLI
  command that publishes one. The deploy does not invent a default. Publish
  the layout, then deploy again.
- A new client is bootstrapped the same way: publish a layout with the CLI
  before its first send. `manage.py set_email_layout --layout-file` is the
  host-side equivalent when the CLI is unavailable; it needs the file.
- Rolling back to an image built before this rule is refused, because that
  image's preflight still rewrote layout rows (see
  [relay-deployment.md](relay-deployment.md#email-layouts-are-cli-owned)).

## DataTalks.Club (Hub intake 30ddc8fa)

The owner-approved common design lives in one maintained source,
`mailing/email_layouts/dtc_common.html`. It is the starter for an explicit
allowlist of client slugs (`DTC_COMMON_LAYOUT_CLIENTS`): `dtc-website`,
`talk-leads`, `dtc-courses`, `dtc-academy`. The row is the whole email, uses
only the context keys every deployed image already provides, and is matched by
slug, never by organisation.

Two paths read that row:

- Markdown templates always render inside their client's row.
- HTML templates render inside it only when `html_fragment_uses_layout()` is
  true: a listed client and a page fragment. A full document, a
  `{{ x|safe }}` passthrough and a template that opens with its own page shell
  (a full-width presentation table) are returned exactly as before. The
  plaintext part never changes.

Deliberately kept off the design (`DTC_LEGACY_LAYOUT_CLIENTS`): `dtc-newsletter`
(the Weekly, which also renders its own skeleton through
`newsletter_layout.py`), `maven` and `contabo-monitors`. They keep whatever
their published row holds, as does every other brand. The organisation never
implies a design: an unlisted client has no row until an operator publishes
one.

### Wordmarks

The header loads `logo_main_on_white@3x.png` and swaps in
`logo_white_padded@3x.png` under the dark preference. Both are built from the
unmodified brand files committed under `mailing/email_layouts/brand/` by
`scripts/build_dtc_wordmark_assets.py` (see the README there) and served from
this public repository at the commit that added them
(`DTC_HEADER_IMAGE_COMMIT`). The `datatalks.club` copies cannot be linked from
an email: the site answers with `Cross-Origin-Resource-Policy: same-origin`,
which a browser-based mail client honours on a directly loaded image. To move
them, add a commit that contains the files, point the two URLs in the layout
and in the constants at it, and run the tests.

The default image is the main wordmark on an opaque white backing that is
part of the file. The Gmail apps turn the page dark but show the light image
unchanged, and they skip `<picture>`, so the transparent wordmark left its
dark lettering on a nearly black header. The backing is white like the light
card, where it is invisible. Both header images are 150px wide with 3px of
padding on every side, and the header padding is 3px tighter than the body's,
so the 144px wordmark lines up with the text and the header keeps the
approved height.

A row's `logo_url` wins over the layout's own default. When publishing the
starter, pass the wordmark with `relay layout --logo` (the
`logo_main_on_white@3x.png` URL in the layout); a publication that moves the
default image must move the row's `logo_url` with it, or the row keeps serving
the old file.

### Editing a layout with the CLI

Use the Relay CLI with the intended client's scoped connection. Export the
current layout before editing. Set the brand, website and logo along with the
HTML, as the CLI saves the complete layout. Repeat for the intended clients.

```bash
relay layout --json
relay layout --set-file path/to/layout.html \
  --brand "DataTalks.Club" --website https://datatalks.club \
  --logo "$DTC_WORDMARK_URL"
```

Read back each updated layout with `relay layout --json` and preview a
representative template before relying on the change. Layout edits take effect
on the saved row and survive every later deployment. For an individual
message, edit and publish the versioned template through the corresponding
Relay CLI commands.

A per-sender layout is the same command with `--sender <sender_id>`.

A client without a row (a new client, or one reported by the deploy preflight)
is published with the same command; `mailing/email_layouts/dtc_common.html`
is the starter for the common DataTalks.Club design.

### Known gaps

- `dtc-courses/application-approved` and `application-rejected` use the common
  layout after publication as HTML body fragments through the Relay CLI.
- `dtc-courses/cli-message-html`, `cli-message` and `academy-email` are
  passthroughs; the caller supplies the whole page.
- The website's button markup changed from black to the design's blue in
  website commit `6d385f990`. Until the website deploy republishes every
  purpose, buttons still stored black are recoloured by a transitional rule in
  the layout (`td[bgcolor="#0a0a0a"]`); remove it once no published version
  carries that markup.
- Dark mode follows `prefers-color-scheme` with the white wordmark swapped in
  through `<picture>`. Clients that turn the page dark but skip both (the
  Gmail apps, Outlook.com) show the main wordmark on its white backing, a
  light chip on the dark header. The tests simulate that with the stylesheet
  and `<picture>` removed and measure the lettering's contrast; they are not a
  capture of those clients. Check the chip on a real device.

### Recovery

Restore the exported HTML and brand fields with the same `relay layout`
command. The next send reads the restored row. No deployment step can help or
hinder: it never writes the row.
