# DataTalks.Club wordmarks for the common email layout

## Official files

Unmodified copies of the brand assets published at
`https://datatalks.club/docs/assets/images/brand-assets/png/`:

| file | sha256 |
| --- | --- |
| `logo_main@3x.png` (1910x667) | `27db07491c57114291ac9c7e97052b082537f1b091a3b4551f224dca3ad7c7d4` |
| `logo_white@3x.png` (1907x676) | `3ef88a52f33e4625e8009bb756b7fc930a31bc520d2ac70a4d8bdbc09aefed21` |

Never edit these two.

## Header images

The common email layout (`../dtc_common.html`) does not link the official
files directly. `scripts/build_dtc_wordmark_assets.py` builds two header
images from them, with padding on every side:

| file | sha256 |
| --- | --- |
| `logo_main_on_white@3x.png` (1990x747, no alpha channel) | `49e8471cafbab3a1e9c4fb83604cbc8dfc171780d66b706c04bb77e6d6095fb0` |
| `logo_white_padded@3x.png` (1990x747, transparent padding) | `11e0ea2c8b461eec20d4891aaf28295bbb7e3954c78bff473b795b460f887deb` |

`logo_main_on_white@3x.png` is the default image. It is the main wordmark,
pixel for pixel, on an opaque white backing. The Gmail apps turn the page
dark but show the light image unchanged, so the transparent original left its
dark lettering on a nearly black header. The backing is part of the file, so
no stylesheet is needed for it. White is the colour of the light card, where
the backing is invisible.

`logo_white_padded@3x.png` is the image the dark preference swaps in: the
white wordmark on a transparent canvas of the same size, placed where the
main wordmark sits. Both files fill one image box, so the wordmark does not
move between light and dark.

To rebuild them, from the repository root:

```bash
uv run --no-project --with pillow python scripts/build_dtc_wordmark_assets.py
```

Then update the two hashes here and in
`mailing/tests/test_dtc_common_layout.py`. To publish new pixels, add a
commit that contains the files, point the layout and the constants at it, and
run the tests.

## Why they are served from this repository

`datatalks.club` answers every request with
`Cross-Origin-Resource-Policy: same-origin`, which a browser-based mail client
honours when it loads an image from another origin. The layout loads the
header images from this public repository at a pinned commit, where GitHub
serves `cross-origin-resource-policy: cross-origin`.
