"""Image preparation: decode/EXIF-orient/RGB-convert plus blank-page detection.

Split out of ocr_pipeline.py (which stays the public facade).
"""
from __future__ import annotations

import io

from PIL import Image, ImageOps

from app.services.vision.ocr_tuning import (
    _BLANK_PAGE_DARK_PIXEL_MAX,
    _BLANK_PAGE_DARK_RATIO_MAX,
    _BLANK_PAGE_INK_PIXEL_MAX,
    _BLANK_PAGE_INK_RATIO_MAX,
    _BLANK_PAGE_MIN_HEIGHT_PX,
    _BLANK_PAGE_MIN_WIDTH_PX,
    _BLANK_PAGE_THUMBNAIL_PX,
)


_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_PNG_COLOR_KEYS = ("icc_profile", "gamma", "srgb", "chromaticity", "transparency")


def prepare_image(image_bytes: bytes) -> tuple[Image.Image, int, int]:
    """Decode image bytes, apply EXIF orientation, convert to RGB."""
    image = Image.open(io.BytesIO(image_bytes))
    if "exif" in image.info or image.format not in {"PNG", "JPEG", "MPO", "WEBP"}:
        # For PNG/JPEG without an EXIF payload, Pillow exposes no orientation
        # at open time and getexif() would force a full pixel decode just to
        # return an empty map.
        try:
            orientation = image.getexif().get(0x0112)
        except Exception:
            orientation = 2  # force the full exif_transpose fallback path
    else:
        orientation = None
    if orientation not in (None, 1):
        image = ImageOps.exif_transpose(image)
    if image.mode != "RGB":
        image = image.convert("RGB")
    return image, image.width, image.height


def reusable_png_bytes(image: Image.Image, source_bytes: bytes | None) -> bytes | None:
    """Return ``source_bytes`` when it is an 8-bit RGB PNG with the same pixels.

    PDF pages are rendered by PyMuPDF as plain 8-bit RGB PNGs; re-encoding the
    decoded PIL image costs ~25ms/page and produces a larger payload for no
    benefit. Anything carrying colour metadata, EXIF rotation or another mode
    keeps the PIL re-encode path so OCR receives the same pixels as before.
    """
    if not source_bytes or not source_bytes.startswith(_PNG_MAGIC):
        return None
    # PNG IHDR: bit depth at byte 24, colour type at byte 25 (2 = truecolour RGB).
    if len(source_bytes) < 26 or source_bytes[24] != 8 or source_bytes[25] != 2:
        return None
    try:
        with Image.open(io.BytesIO(source_bytes)) as source:
            if source.format != "PNG" or source.mode != "RGB" or source.size != image.size:
                return None
            if "exif" in source.info:
                return None
            if any(key in source.info for key in _PNG_COLOR_KEYS):
                return None
    except Exception:
        return None
    return source_bytes


def _is_effectively_blank_page(image: Image.Image) -> tuple[bool, float, float]:
    """Return whether a page is blank enough to skip expensive OCR inference."""
    if image.width < _BLANK_PAGE_MIN_WIDTH_PX or image.height < _BLANK_PAGE_MIN_HEIGHT_PX:
        return False, 1.0, 1.0

    sample = image.convert("RGB")
    sample.thumbnail((_BLANK_PAGE_THUMBNAIL_PX, _BLANK_PAGE_THUMBNAIL_PX))
    gray = sample.convert("L")
    histogram = gray.histogram()
    total = sum(histogram)
    if total == 0:
        return True, 0.0, 0.0

    dark_pixels = sum(histogram[:_BLANK_PAGE_DARK_PIXEL_MAX])
    ink_pixels = sum(histogram[:_BLANK_PAGE_INK_PIXEL_MAX])
    dark_ratio = dark_pixels / total
    ink_ratio = ink_pixels / total

    # Keep this threshold deliberately low: it only skips pages with essentially
    # no visible ink, while preserving faint scans, small seals, and single-line
    # pages for the semantic OCR path.
    return dark_ratio <= _BLANK_PAGE_DARK_RATIO_MAX and ink_ratio <= _BLANK_PAGE_INK_RATIO_MAX, dark_ratio, ink_ratio
