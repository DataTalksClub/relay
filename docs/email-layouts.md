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

### Known gaps

- `dtc-courses/application-approved` and `application-rejected` carry their own
  page shell, so they keep their current look. Re-author them as body
  fragments (same copy) and they render inside the common design with no code
  change.
- `dtc-courses/cli-message-html`, `cli-message` and `academy-email` are
  passthroughs; the caller supplies the whole page.
- Dark mode follows `prefers-color-scheme` with the white wordmark swapped in
  through `<picture>`. Clients that invert colours but skip both (Gmail apps)
  show the light wordmark on a dark card; Outlook.com keeps a light chip
  behind it. Check those clients on a real device; a browser preview cannot
  certify them.

### Recovery

The previous row content is the ported pre-Relay shell still returned by
`default_layouts()` for `DTC_LEGACY_LAYOUT_CLIENTS`. To roll back one client
while the old image is still deployed, publish that shell with
`set_email_layout --layout-file <file containing it>`. On an image with this
change, rolling back means reverting the commit: the next `db_preflight`
restores the rows.
