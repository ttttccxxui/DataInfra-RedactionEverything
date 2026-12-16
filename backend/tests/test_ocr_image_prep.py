import io

import pytest
from PIL import Image, ImageCms

from app.services.vision import ocr_image_prep
from app.services.vision.ocr_image_prep import prepare_image, reusable_png_bytes


def _png_bytes(image: Image.Image, **save_kwargs) -> bytes:
    buf = io.BytesIO()
    image.save(buf, format="PNG", **save_kwargs)
    return buf.getvalue()


def _rotated_png() -> bytes:
    exif = Image.Exif()
    exif[0x0112] = 6
    return _png_bytes(Image.new("RGB", (4, 2), "red"), exif=exif)


def test_prepare_image_skips_exif_transpose_for_upright(monkeypatch):
    raw = _png_bytes(Image.new("RGB", (4, 2), "red"))

    def _fail(_image):
        raise AssertionError("exif_transpose should not run for upright images")

    monkeypatch.setattr(ocr_image_prep.ImageOps, "exif_transpose", _fail)
    image, width, height = prepare_image(raw)
    assert (width, height) == (4, 2)
    assert image.mode == "RGB"
    assert image.getpixel((0, 0)) == (255, 0, 0)


def test_prepare_image_applies_exif_orientation():
    image, width, height = prepare_image(_rotated_png())
    assert (width, height) == (2, 4)
    assert image.mode == "RGB"


def test_reusable_png_bytes_reuses_plain_rgb_png():
    raw = _png_bytes(Image.new("RGB", (4, 2), "red"))
    image, _, _ = prepare_image(raw)
    assert reusable_png_bytes(image, raw) is raw


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"not an image",
        b"\x89PNG\r\n\x1a\n",
        _rotated_png(),
    ],
)
def test_reusable_png_bytes_rejects_non_reusable_sources(raw):
    image = Image.new("RGB", (4, 2), "red")
    assert reusable_png_bytes(image, raw) is None


def test_reusable_png_bytes_rejects_jpeg_and_non_rgb_png():
    jpeg = io.BytesIO()
    Image.new("RGB", (4, 2), "red").save(jpeg, format="JPEG")
    image = Image.new("RGB", (4, 2), "red")
    assert reusable_png_bytes(image, jpeg.getvalue()) is None

    for mode in ("RGBA", "L", "P"):
        raw = _png_bytes(Image.new(mode, (4, 2)))
        assert reusable_png_bytes(image, raw) is None


def test_reusable_png_bytes_rejects_color_metadata_and_size_mismatch():
    profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    raw = _png_bytes(Image.new("RGB", (4, 2), "red"), icc_profile=profile)
    image = Image.new("RGB", (4, 2), "red")
    assert reusable_png_bytes(image, raw) is None
    assert reusable_png_bytes(Image.new("RGB", (5, 2), "red"), _png_bytes(image)) is None


def test_plain_png_path_skips_exif_parsing(monkeypatch):
    raw = _png_bytes(Image.new("RGB", (4, 2), "red"))

    def _fail(_self):
        raise AssertionError("getexif should not be needed when info has no exif")

    monkeypatch.setattr(Image.Image, "getexif", _fail)
    image, width, height = prepare_image(raw)
    assert (width, height) == (4, 2)
    assert reusable_png_bytes(image, raw) is raw
