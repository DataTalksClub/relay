"""Build the header images of the common DataTalks.Club email layout.

The two official brand PNGs in ``mailing/email_layouts/brand`` are the inputs
and are never modified. From them this writes the two files the layout loads:

- ``logo_main_on_white@3x.png``: the main wordmark, its pixels unchanged, on
  an opaque white backing. A client that turns the page dark but keeps the
  light image (the Gmail apps) would otherwise show its dark lettering on a
  nearly black header.
- ``logo_white_padded@3x.png``: the white wordmark, its pixels unchanged, on
  a transparent canvas of the same size, placed where the main wordmark sits.
  Both files then share one image box, and the wordmark is in the same place
  whichever of the two a client shows.

The backing is part of the image, so the wordmark stays readable without any
stylesheet. Pillow is not a project dependency; from the repository root run:

    uv run --no-project --with pillow python scripts/build_dtc_wordmark_assets.py

The tests rebuild both files and compare pixels, not bytes.
"""

import pathlib
import sys

from PIL import Image

BRAND_DIR = pathlib.Path(__file__).resolve().parent.parent / "mailing" / "email_layouts" / "brand"
OFFICIAL_MAIN = "logo_main@3x.png"
OFFICIAL_WHITE = "logo_white@3x.png"
BACKED_MAIN = "logo_main_on_white@3x.png"
PADDED_WHITE = "logo_white_padded@3x.png"

# White, the colour of the light card: invisible there, a light chip on any
# dark header the client paints around it. The file has no alpha channel at
# all, so nothing can show through it.
BACKING = (255, 255, 255)
# Padding on every side, in source pixels. The layout shows the image 150 CSS
# px wide, which makes this 3 CSS px.
PADDING = 40


def build(main_path, white_path):
    """Return ``(backed main as RGB, padded white as RGBA)`` as new images."""
    main = Image.open(main_path).convert("RGBA")
    white = Image.open(white_path).convert("RGBA")
    size = (main.width + 2 * PADDING, main.height + 2 * PADDING)

    backed = Image.new("RGB", size, BACKING)
    backed.paste(main, (PADDING, PADDING), main)

    # The official files crop their lettering differently. Offset the white
    # one by the difference so both wordmarks land on the same pixels.
    main_box = main.getchannel("A").getbbox()
    white_box = white.getchannel("A").getbbox()
    padded = Image.new("RGBA", size, (0, 0, 0, 0))
    padded.alpha_composite(white, (PADDING + main_box[0] - white_box[0], PADDING + main_box[1] - white_box[1]))
    return backed, padded


def main():
    backed, padded = build(BRAND_DIR / OFFICIAL_MAIN, BRAND_DIR / OFFICIAL_WHITE)
    dpi = Image.open(BRAND_DIR / OFFICIAL_MAIN).info.get("dpi")
    for name, image in ((BACKED_MAIN, backed), (PADDED_WHITE, padded)):
        image.save(BRAND_DIR / name, optimize=True, dpi=dpi)
        print(f"{name} {image.width}x{image.height} {image.mode}")


if __name__ == "__main__":
    sys.exit(main())
