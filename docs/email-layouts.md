# Email layouts: the DataTalks.Club common design

Each client owns its layout row (`EmailLayout`): a full Django template stored
in the database, with `{{ body_html }}` where the message goes. A client
without a row fails loudly (`MissingEmailLayout`); there is no generic shell.

## DataTalks.Club (Hub intake 30ddc8fa)

The owner-approved common design lives in one maintained source,
`mailing/email_layouts/dtc_common.html`. `default_layouts()` stores that file
verbatim for an explicit allowlist of client slugs
(`DTC_COMMON_LAYOUT_CLIENTS`): `dtc-website`, `talk-leads`, `dtc-courses`,
`dtc-academy`. The row is the whole email, uses only the context keys every
deployed image already provides, and is matched by slug, never by
organisation.

Two paths read that row:

- Markdown templates always render inside their client's row.
- HTML templates render inside it only when `html_fragment_uses_layout()` is
  true: a listed client and a page fragment. A full document, a
  `{{ x|safe }}` passthrough and a template that opens with its own page shell
  (a full-width presentation table) are returned exactly as before. The
  plaintext part never changes.

Deliberately kept off the design (`DTC_LEGACY_LAYOUT_CLIENTS` and any unknown
slug in the `datatalksclub` organisation): `dtc-newsletter` (the Weekly, which
also renders its own skeleton through `newsletter_layout.py`), `maven` and
`contabo-monitors`. They keep the ported pre-Relay site design, and so does
the organisation fallback in `ensure_default_layouts()`. Other brands are not
touched.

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

A row's `logo_url` wins over the layout's own default, and
`default_layouts()` stores `DTC_LOGO_MAIN_URL` there. A publication that
moves the default image must move the row's `logo_url` with it
(`set_email_layout --logo-url`), or the row keeps serving the old file.

### Rolling out

`ensure_default_layouts()` (run by `db_preflight` on every deploy) brings the
rows of listed clients in step with the file. To publish before a deploy, run
the management command against the image with the file:

```bash
python manage.py set_email_layout --client dtc-website \
  --brand-name "DataTalks.Club" --website-url https://datatalks.club \
  --logo-url https://datatalks.club/docs/assets/images/brand-assets/png/logo_main@3x.png \
  --layout-file mailing/email_layouts/dtc_common.html
```

Record the `layout_html` hash of every row before and after; only the listed
clients' rows may change.

A deploy does the same in reverse: `db_preflight` re-syncs the rows to the
image's layout file. Promote only an image built from a commit that carries
the published layout, or the rows go back to what that image has.

### Known gaps

- `dtc-courses/application-approved` and `application-rejected` carry their own
  page shell, so they keep their current look. Re-author them as body
  fragments (same copy) and they render inside the common design with no code
  change.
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

The previous row content is the ported pre-Relay shell still returned by
`default_layouts()` for `DTC_LEGACY_LAYOUT_CLIENTS`. To roll back one client
while the old image is still deployed, publish that shell with
`set_email_layout --layout-file <file containing it>`. On an image with this
change, rolling back means reverting the commit: the next `db_preflight`
restores the rows. To go back to the layout before the backed wordmark,
publish `mailing/email_layouts/dtc_common.html` at `5c74699` with
`--logo-url` set to the `0c56b36` `logo_main@3x.png` URL; that brings back
the wordmark the Gmail apps could not read.
