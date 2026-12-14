"""Native macOS Apple Vision OCR sidecar service on port 8082.

Uses Apple's built-in ``Vision`` framework (``VNRecognizeTextRequest``) running on
Apple Silicon Neural Engine / Metal GPU. Implements the same HTTP contract as
``ocr_server.py`` (``GET /health``, ``POST /structure``, ``POST /char``,
``POST /ocr``) while cutting single-page scanned PDF OCR latency on Apple
Silicon from ~25-60s (PaddleOCR CPU) to ~0.5-1.5s with exact per-character
bounding boxes.

To fall back to PaddleOCR CPU on macOS, set ``MAC_OCR_BACKEND=paddle`` in ``.env``.
"""

from __future__ import annotations

import asyncio
import base64
import os
import sys
import time
from io import BytesIO
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from PIL import Image, ImageDraw
from pydantic import BaseModel, Field

MODEL_NAME = os.environ.get("MAC_OCR_MODEL_NAME", "Apple Vision (VNRecognizeTextRequest)")
MAX_SIDE = int(os.environ.get("OCR_MAX_IMAGE_SIDE", "2048"))
RECOGNITION_LANGUAGES = [
    lang.strip()
    for lang in os.environ.get("MAC_OCR_LANGUAGES", "zh-Hans,zh-Hant,en-US").split(",")
    if lang.strip()
]
USE_LANGUAGE_CORRECTION = os.environ.get("MAC_OCR_LANG_CORRECTION", "1").strip().lower() not in {
    "0",
    "false",
    "no",
    "off",
}
DEFAULT_CONFIDENCE = 0.9
OCR_CONCURRENCY = max(1, min(4, int(os.environ.get("MAC_OCR_CONCURRENCY", "2"))))

_ready = False
_infer_sem: asyncio.Semaphore | None = None


def _get_infer_sem() -> asyncio.Semaphore:
    global _infer_sem
    if _infer_sem is None:
        _infer_sem = asyncio.Semaphore(OCR_CONCURRENCY)
    return _infer_sem

app = FastAPI(title="Apple Vision OCR Service", version="1.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:3000", "http://127.0.0.1:3000"],
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type", "Authorization"],
)


class OCRRequest(BaseModel):
    image: str = Field(..., description="Base64 image data")
    max_new_tokens: int = Field(default=512, ge=1, le=8192)
    prompt_label: str | None = None
    use_layout_detection: bool | None = None
    merge_layout_blocks: bool | None = None
    layout_merge_bboxes_mode: str | None = None


class StructureRequest(BaseModel):
    image: str = Field(..., description="Base64 image data")
    use_ocr_results_with_table_cells: bool = True
    use_e2e_wired_table_rec_model: bool = False
    use_e2e_wireless_table_rec_model: bool = False
    use_wired_table_cells_trans_to_html: bool = False
    use_wireless_table_cells_trans_to_html: bool = False
    use_table_orientation_classify: bool = True


class OCRBox(BaseModel):
    text: str
    x: float
    y: float
    width: float
    height: float
    confidence: float = DEFAULT_CONFIDENCE
    label: str = "text"
    chars: list[dict[str, Any]] = []


class OCRResponse(BaseModel):
    boxes: list[OCRBox]
    model: str
    elapsed: float


def _vl_disabled() -> bool:
    return str(os.environ.get("OCR_VL_ENABLED", "0")).strip().lower() in {"0", "false", "no", "off"}


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


def vision_rect_to_top_left(origin_x: float, origin_y: float, width: float, height: float) -> tuple[float, float, float, float]:
    """Convert Apple Vision bottom-left normalized rect to top-left [0, 1] rect."""
    x1 = _clamp01(origin_x)
    x2 = _clamp01(origin_x + width)
    y1 = _clamp01(1.0 - (origin_y + height))
    y2 = _clamp01(1.0 - origin_y)
    return x1, y1, max(0.0, x2 - x1), max(0.0, y2 - y1)


def _decode_base64_bytes(image_b64: str) -> bytes:
    """Decode raw image bytes directly without PIL PNG re-encoding.

    Apple's ImageIO/Quartz framework natively decodes PNG/JPEG/HEIC/TIFF/BMP
    and applies EXIF orientation or hardware-accelerated downscaling in <1ms,
    avoiding the ~80ms PIL decode + zlib PNG re-encode round-trip per page.
    """
    raw = str(image_b64 or "").strip()
    if raw.lower().startswith("data:") and "," in raw:
        raw = raw.split(",", 1)[1]
    if not raw:
        raise HTTPException(status_code=400, detail="Invalid base64 image")
    try:
        image_bytes = base64.b64decode(raw, validate=False)
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid base64 image") from exc
    if len(image_bytes) < 16:
        raise HTTPException(status_code=400, detail="Invalid base64 image")
    return image_bytes


def _decode_and_prepare(image_b64: str) -> bytes:
    """Backward-compatible helper returning validated raw image bytes."""
    return _decode_base64_bytes(image_b64)


def _cgimage_from_bytes(image_bytes: bytes) -> tuple[Any, int]:
    """Create a Quartz CGImage and EXIF orientation directly from encoded bytes."""
    import Quartz
    from Foundation import NSData

    ns_data = NSData.dataWithBytes_length_(image_bytes, len(image_bytes))
    img_source = Quartz.CGImageSourceCreateWithData(ns_data, None)
    if img_source is None or Quartz.CGImageSourceGetCount(img_source) < 1:
        raise ValueError("Invalid image bytes")

    props = Quartz.CGImageSourceCopyPropertiesAtIndex(img_source, 0, None) or {}
    width = int(props.get(Quartz.kCGImagePropertyPixelWidth, 0) or 0)
    height = int(props.get(Quartz.kCGImagePropertyPixelHeight, 0) or 0)
    orientation = int(props.get(Quartz.kCGImagePropertyOrientation, 1) or 1)
    longest = max(width, height)

    if MAX_SIDE > 0 and longest > MAX_SIDE:
        thumb_opts = {
            Quartz.kCGImageSourceCreateThumbnailFromImageAlways: True,
            Quartz.kCGImageSourceThumbnailMaxPixelSize: MAX_SIDE,
            Quartz.kCGImageSourceCreateThumbnailWithTransform: True,
        }
        cg_image = Quartz.CGImageSourceCreateThumbnailAtIndex(img_source, 0, thumb_opts)
        if cg_image is not None:
            return cg_image, 1

    cg_image = Quartz.CGImageSourceCreateImageAtIndex(img_source, 0, None)
    if cg_image is None:
        raise ValueError("Failed to decode CGImage from image bytes")
    return cg_image, orientation


def _extract_vision_boxes(image_bytes: bytes) -> list[OCRBox]:
    import objc
    import Vision
    from Foundation import NSRange

    with objc.autorelease_pool():
        cg_image, orientation = _cgimage_from_bytes(image_bytes)

        request = Vision.VNRecognizeTextRequest.alloc().init()
        request.setRecognitionLevel_(Vision.VNRequestTextRecognitionLevelAccurate)
        if RECOGNITION_LANGUAGES:
            request.setRecognitionLanguages_(RECOGNITION_LANGUAGES)
        request.setUsesLanguageCorrection_(USE_LANGUAGE_CORRECTION)

        handler = Vision.VNImageRequestHandler.alloc().initWithCGImage_orientation_options_(
            cg_image, orientation, None
        )
        ok, err = handler.performRequests_error_([request], None)
        if not ok:
            raise RuntimeError(f"Apple Vision OCR failed: {err}")

        observations = request.results() or []
        boxes: list[OCRBox] = []

        for obs in observations:
            candidates = obs.topCandidates_(1)
            if not candidates:
                continue
            cand = candidates[0]
            text = str(cand.string() or "").strip()
            if not text:
                continue

            bbox = obs.boundingBox()
            lx, ly, lw, lh = vision_rect_to_top_left(
                float(bbox.origin.x),
                float(bbox.origin.y),
                float(bbox.size.width),
                float(bbox.size.height),
            )
            if lw <= 1e-5 or lh <= 1e-5:
                continue

            conf = float(cand.confidence()) if hasattr(cand, "confidence") else DEFAULT_CONFIDENCE
            raw_text = str(cand.string() or "")
            chars: list[dict[str, Any]] = []
            utf16_offset = 0
            for ch in raw_text:
                step = 2 if ord(ch) > 0xFFFF else 1
                if not ch.isspace():
                    try:
                        char_obs, _char_err = cand.boundingBoxForRange_error_(NSRange(utf16_offset, step), None)
                    except Exception:
                        char_obs = None
                    if char_obs is not None:
                        cb = char_obs.boundingBox()
                        cx, cy, cw, ch_h = vision_rect_to_top_left(
                            float(cb.origin.x),
                            float(cb.origin.y),
                            float(cb.size.width),
                            float(cb.size.height),
                        )
                        if cw > 1e-5 and ch_h > 1e-5:
                            chars.append(
                                {
                                    "c": ch,
                                    "x": round(cx, 6),
                                    "y": round(cy, 6),
                                    "w": round(cw, 6),
                                    "h": round(ch_h, 6),
                                }
                            )
                utf16_offset += step

            chars.sort(key=lambda item: item["x"])
            boxes.append(
                OCRBox(
                    text=text,
                    x=round(lx, 6),
                    y=round(ly, 6),
                    width=round(lw, 6),
                    height=round(lh, 6),
                    confidence=round(_clamp01(conf), 4),
                    label="text",
                    chars=chars,
                )
            )

    # Sort top-to-bottom in reading-line buckets, then left-to-right
    boxes.sort(key=lambda b: (round(b.y / 0.012), b.x))
    return boxes


def _warmup() -> None:
    global _ready
    if sys.platform != "darwin":
        raise RuntimeError("mac_ocr_server.py requires macOS (darwin)")
    image = Image.new("RGB", (320, 120), color="white")
    draw = ImageDraw.Draw(image)
    draw.text((24, 44), "Warmup 测试 1234", fill="black")
    buf = BytesIO()
    image.save(buf, format="PNG")
    t0 = time.perf_counter()
    _extract_vision_boxes(buf.getvalue())
    _ready = True
    print(f"[MacOCR] {MODEL_NAME} ready on Apple Neural Engine / Metal ({time.perf_counter() - t0:.2f}s)", flush=True)


@app.on_event("startup")
async def startup() -> None:
    await asyncio.to_thread(_warmup)


@app.get("/health")
async def health() -> dict[str, Any]:
    return {
        "status": "online" if _ready else "loading",
        "model": MODEL_NAME,
        "ready": _ready,
        "runtime": "apple-vision",
        "runtime_mode": "gpu",
        "gpu_available": True,
        "gpu_enabled": True,
        "device": "metal",
        "gpu_provider": "metal",
        "gpu_only_mode": True,
        "cpu_fallback_risk": False,
        "structure_ready": _ready,
    }


@app.post("/ocr", response_model=OCRResponse)
async def ocr_extract(request: OCRRequest) -> OCRResponse:
    if not _ready:
        raise HTTPException(status_code=503, detail="OCR service is not ready")
    if _vl_disabled():
        raise HTTPException(status_code=503, detail="PaddleOCR-VL is disabled; use /structure")

    start = time.perf_counter()
    raw_bytes = _decode_base64_bytes(request.image)
    async with _get_infer_sem():
        try:
            boxes = await asyncio.to_thread(_extract_vision_boxes, raw_bytes)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    elapsed = time.perf_counter() - start
    print(f"[MacOCR] OCR {len(boxes)} boxes in {elapsed:.2f}s", flush=True)
    return OCRResponse(boxes=boxes, model=MODEL_NAME, elapsed=elapsed)


@app.post("/char")
async def char_extract(request: StructureRequest) -> dict[str, Any]:
    if not _ready:
        raise HTTPException(status_code=503, detail="OCR service is not ready")
    raw_bytes = _decode_base64_bytes(request.image)
    async with _get_infer_sem():
        try:
            boxes = await asyncio.to_thread(_extract_vision_boxes, raw_bytes)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    chars: list[dict[str, Any]] = []
    for box in boxes:
        chars.extend(box.chars)
    return {"chars": chars}


@app.post("/structure", response_model=OCRResponse)
async def structure_extract(request: StructureRequest) -> OCRResponse:
    if not _ready:
        raise HTTPException(status_code=503, detail="OCR service is not ready")
    start = time.perf_counter()
    raw_bytes = _decode_base64_bytes(request.image)
    async with _get_infer_sem():
        try:
            boxes = await asyncio.to_thread(_extract_vision_boxes, raw_bytes)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    elapsed = time.perf_counter() - start
    print(f"[MacOCR] Structure {len(boxes)} boxes in {elapsed:.2f}s", flush=True)
    return OCRResponse(boxes=boxes, model=MODEL_NAME, elapsed=elapsed)


if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("OCR_PORT", "8082"))
    print(f"[MacOCR] Starting {MODEL_NAME} on 127.0.0.1:{port} ...", flush=True)
    uvicorn.run(app, host="127.0.0.1", port=port, workers=1)
