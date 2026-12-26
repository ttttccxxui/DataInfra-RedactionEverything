"""Lightweight Apple Silicon (MPS) visual features adapter on port 8090.

Designed for 16GB macOS machines where loading LocateAnything-3B (bf16 ~6GB)
alongside PaddleOCR and HaS NER causes heavy swap pressure. Implements the same
HTTP contract as ``locate_anything_server.py``:
- GET  /health
- POST /detect
- GET  /v1/models
- POST /v1/chat/completions

Backends:
- Open-vocabulary YOLOWorld (``yolov8s-worldv2.pt``) running on Apple Silicon MPS
- Apple Vision native detectors for faces and QR/barcodes (Neural Engine / Metal)
- PP-DocLayoutV3 ONNX (Apache-2.0) for semantic ``seal`` boxes (CPU onnxruntime)
- OpenCV ``QRCodeDetector`` for QR codes
- OpenCV HSV red-ink contour detector for official seals / red stamps
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import gc
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from PIL import Image, ImageOps
from pydantic import BaseModel, Field

MODEL_NAME = os.environ.get("VISUAL_FEATURES_MODEL_NAME", "YOLOWorld-MPS-Visual")
DEFAULT_MODEL_PATH = os.environ.get("MAC_VISUAL_MODEL_PATH", "yolov8s-worldv2.pt")
DEFAULT_DEVICE = os.environ.get("MAC_VISUAL_DEVICE", "mps").strip().lower() or "mps"
DEFAULT_MAX_SIDE = int(os.environ.get("LOCATE_ANYTHING_MAX_IMAGE_SIDE", "1280"))
DEFAULT_CONF = float(os.environ.get("MAC_VISUAL_DEFAULT_CONF", "0.18"))
DEFAULT_USE_HALF = os.environ.get("MAC_VISUAL_HALF", "1").strip().lower() not in {"0", "false", "no", "off"}
DEDUPE_IOU_THRESHOLD = 0.50
DEDUPE_CONTAINMENT_THRESHOLD = 0.78
MAC_VISION_FACE_ENABLED = os.environ.get("MAC_VISION_FACE_ENABLED", "1").strip().lower() not in {"0", "false", "no", "off"}
MAC_VISION_BARCODE_ENABLED = os.environ.get("MAC_VISION_BARCODE_ENABLED", "1").strip().lower() not in {"0", "false", "no", "off"}
MAC_DOCLAYOUT_SEAL_ENABLED = os.environ.get("MAC_DOCLAYOUT_SEAL_ENABLED", "1").strip().lower() not in {"0", "false", "no", "off"}
MAC_DOC_ORIENTATION_ENABLED = os.environ.get("MAC_DOC_ORIENTATION_ENABLED", "1").strip().lower() not in {"0", "false", "no", "off"}
MAC_SIGNATURE_ENABLED = os.environ.get("MAC_SIGNATURE_ENABLED", "1").strip().lower() not in {"0", "false", "no", "off"}
MAC_VISION_DOCSEG_ENABLED = os.environ.get("MAC_VISION_DOCSEG_ENABLED", "1").strip().lower() not in {"0", "false", "no", "off"}
MAC_SIGNATURE_MODEL_PATH = os.environ.get("MAC_SIGNATURE_MODEL_PATH", "").strip()
try:
    MAC_SIGNATURE_CONF = max(0.05, min(0.95, float(os.environ.get("MAC_SIGNATURE_CONF", "0.2"))))
except ValueError:
    MAC_SIGNATURE_CONF = 0.2
MAC_DOCSEG_CARD_MIN_CONF = 0.25
MAC_DOCSEG_CARD_MIN_AREA = 0.01

# Map known slugs / Chinese display names to concise English visual prompts
# understood by YOLOWorld's CLIP text encoder. Returned boxes ALWAYS echo the
# normalized requested category tag verbatim to satisfy locate_grounding demux.
_ZH_OR_SLUG_TO_PROMPTS: dict[str, list[str]] = {
    "face": ["human face", "portrait photo"],
    "human face": ["human face", "portrait photo"],
    "人脸": ["human face", "portrait photo"],
    "fingerprint": ["red thumbprint", "fingerprint mark", "inked fingerprint"],
    "red inked thumbprint mark": ["red thumbprint", "fingerprint mark"],
    "指纹": ["red thumbprint", "fingerprint mark"],
    "palmprint": ["palmprint", "handprint"],
    "掌纹": ["palmprint", "handprint"],
    "id_card": ["id card", "identity card"],
    "id card": ["id card", "identity card"],
    "身份证": ["id card", "identity card"],
    "hk_macau_permit": ["travel permit card", "id card"],
    "travel permit card": ["travel permit card", "id card"],
    "港澳通行证": ["travel permit card", "id card"],
    "passport": ["passport"],
    "护照": ["passport"],
    "employee_badge": ["employee badge", "id badge"],
    "employee badge": ["employee badge", "id badge"],
    "工作证": ["employee badge", "id badge"],
    "license_plate": ["license plate", "number plate"],
    "license plate": ["license plate", "number plate"],
    "车牌": ["license plate", "number plate"],
    "bank_card": ["credit card", "bank card"],
    "bank card": ["credit card", "bank card"],
    "银行卡": ["credit card", "bank card"],
    "physical_key": ["metal key"],
    "physical key": ["metal key"],
    "钥匙": ["metal key"],
    "receipt": ["receipt", "invoice slip"],
    "小票/收据": ["receipt", "invoice slip"],
    "shipping_label": ["shipping label", "express waybill"],
    "shipping label": ["shipping label", "express waybill"],
    "快递面单": ["shipping label", "express waybill"],
    "official_seal": ["red round stamp", "official seal", "rubber stamp"],
    "seal": ["red round stamp", "official seal", "rubber stamp"],
    "公章": ["red round stamp", "official seal", "rubber stamp"],
    "印章": ["red round stamp", "official seal", "rubber stamp"],
    "whiteboard": ["whiteboard"],
    "白板": ["whiteboard"],
    "sticky_note": ["sticky note", "post-it note"],
    "sticky note": ["sticky note", "post-it note"],
    "便利贴": ["sticky note", "post-it note"],
    "mobile_screen": ["smartphone screen", "mobile phone"],
    "phone screen": ["smartphone screen", "mobile phone"],
    "手机屏幕": ["smartphone screen", "mobile phone"],
    "monitor_screen": ["computer monitor", "laptop screen"],
    "computer monitor": ["computer monitor", "laptop screen"],
    "电脑屏幕": ["computer monitor", "laptop screen"],
    "medical_wristband": ["hospital wristband", "medical wristband"],
    "medical wristband": ["hospital wristband", "medical wristband"],
    "医用腕带": ["hospital wristband", "medical wristband"],
    "qr_code": ["qr code"],
    "qr code": ["qr code"],
    "二维码": ["qr code"],
    "barcode": ["barcode"],
    "条形码": ["barcode"],
    "paper": ["paper document", "sheet of paper"],
    "paper document": ["paper document", "sheet of paper"],
    "纸质文档": ["paper document", "sheet of paper"],
    "signature": ["handwritten signature", "handwriting signature"],
    "handwritten name signature": ["handwritten signature", "handwriting signature"],
    "handwritten signature": ["handwritten signature", "handwriting signature"],
    "签字": ["handwritten signature", "handwriting signature"],
    "签名": ["handwritten signature", "handwriting signature"],
    "手写签名": ["handwritten signature", "handwriting signature"],
}

_SEAL_KEYWORDS = ("seal", "stamp", "公章", "印章", "章")
_QR_KEYWORDS = ("qr_code", "qr code", "qrcode", "二维码")
_FACE_KEYWORDS = ("human face", "portrait face", "人脸")
_BARCODE_KEYWORDS = ("barcode", "bar code", "条形码", "条码")
_SIGNATURE_KEYWORDS = ("signature", "handwritten", "handwriting", "签字", "签名", "手写")

# Card-like categories: Apple Vision document segmentation proposes the card
# quadrilateral; we keep only card-proportioned rectangles for that category.
_CARD_QUERY_TOKENS: dict[str, set[str]] = {
    "id_card": {"id_card", "id card", "identity card", "身份证"},
    "bank_card": {"bank_card", "bank card", "credit card", "debit card", "银行卡"},
    "hk_macau_permit": {"hk_macau_permit", "travel permit card", "港澳通行证"},
    "employee_badge": {"employee_badge", "employee badge", "id badge", "工作证"},
    "passport": {"passport", "护照"},
}
_CARD_ASPECT_RANGES: dict[str, tuple[float, float]] = {
    "id_card": (1.30, 1.85),
    "bank_card": (1.30, 1.85),
    "hk_macau_permit": (1.30, 1.85),
    "employee_badge": (1.20, 1.90),
    "passport": (1.15, 1.75),
}
_CARD_ZH_SLUGS = {
    "身份证": "id_card",
    "银行卡": "bank_card",
    "港澳通行证": "hk_macau_permit",
    "工作证": "employee_badge",
    "护照": "passport",
}
_CARD_PROPOSAL_ASPECT_RANGE = (1.10, 1.95)
_CARD_CLASSIFY_KEYWORDS: dict[str, tuple[str, ...]] = {
    "passport": ("护照", "passport"),
    "hk_macau_permit": ("港澳通行证", "往来港澳", "通行证"),
    "employee_badge": ("工作证", "员工证", "工牌", "employee badge", "staff card"),
    "id_card": ("居民身份证", "公民身份号码", "签发机关", "有效期限", "中华人民共和国", "身份证", "住址", "出生", "民族"),
    "bank_card": (
        "银行",
        "信用卡",
        "借记卡",
        "龙卡",
        "银联",
        "unionpay",
        "visa",
        "mastercard",
        "持卡人签名",
        "authorized signature",
        "credit card",
        "debit card",
    ),
}
_CARD_CLASSIFY_PRIORITY = {
    "passport": 5,
    "hk_macau_permit": 4,
    "employee_badge": 3,
    "id_card": 2,
    "bank_card": 1,
}


def _resolve_visual_model_path(raw_path: str, default_relative: str) -> Path:
    backend_root = Path(__file__).resolve().parent.parent
    value = (raw_path or default_relative).strip()
    candidate = Path(value).expanduser()
    if candidate.is_absolute():
        return candidate
    from_backend = backend_root / candidate
    if from_backend.exists():
        return from_backend
    from_repo = backend_root.parent / candidate
    if from_repo.exists():
        return from_repo
    return from_backend


def _normalize_slug(value: object) -> str:
    return str(value or "").strip().lower().replace("-", "_")


def _prompts_for_query(raw_query: str) -> list[str]:
    norm = _normalize_slug(raw_query)
    spaced = norm.replace("_", " ").strip()
    for key in (norm, spaced, str(raw_query or "").strip()):
        if key in _ZH_OR_SLUG_TO_PROMPTS:
            return list(_ZH_OR_SLUG_TO_PROMPTS[key])
    # Fallback: clean prompt string (for custom labels)
    cleaned = spaced or str(raw_query or "").strip()
    return [cleaned] if cleaned else ["object"]


def _is_seal_query(raw_query: str) -> bool:
    lower = str(raw_query or "").strip().lower()
    return any(tok in lower for tok in _SEAL_KEYWORDS)


def _is_qr_query(raw_query: str) -> bool:
    lower = str(raw_query or "").strip().lower()
    return any(tok in lower for tok in _QR_KEYWORDS)


def _is_face_query(raw_query: str) -> bool:
    norm = _normalize_slug(raw_query)
    if norm in {"face", "human_face", "portrait", "portrait_photo"}:
        return True
    lower = str(raw_query or "").strip().lower()
    return any(tok in lower for tok in _FACE_KEYWORDS)


def _is_barcode_query(raw_query: str) -> bool:
    norm = _normalize_slug(raw_query)
    if norm in {"barcode", "bar_code", "barcodes"}:
        return True
    lower = str(raw_query or "").strip().lower()
    if "二维码" in lower or "qr" in lower:
        return False
    return any(tok in lower for tok in _BARCODE_KEYWORDS)


def _is_signature_query(raw_query: str) -> bool:
    norm = _normalize_slug(raw_query)
    if norm in {
        "signature",
        "handwritten_signature",
        "handwriting_signature",
        "handwritten_name_signature",
    }:
        return True
    lower = str(raw_query or "").strip().lower()
    return any(tok in lower for tok in _SIGNATURE_KEYWORDS)


def _card_category(raw_query: str) -> str | None:
    norm = _normalize_slug(raw_query)
    spaced = norm.replace("_", " ").strip()
    lower = str(raw_query or "").strip().lower()
    for category, tokens in _CARD_QUERY_TOKENS.items():
        if norm == category or spaced in tokens or lower in tokens:
            return category
    for marker, category in _CARD_ZH_SLUGS.items():
        if marker in str(raw_query or ""):
            return category
    return None


def _box_pixel_aspect(box: dict[str, Any], image_width: int, image_height: int) -> float:
    width = max(0.0, float(box.get("width", 0.0) or 0.0))
    height = max(0.0, float(box.get("height", 0.0) or 0.0))
    px_w = width * image_width
    px_h = height * image_height
    if px_w <= 0.0 or px_h <= 0.0:
        return 0.0
    return px_w / px_h


def _is_edge_binding_seal(box: dict[str, Any], image_width: int, image_height: int) -> bool:
    """Narrow sliver hugging the left/right page edge (骑缝章 / 边缘章)."""
    x = float(box.get("x", 0.0) or 0.0)
    width = float(box.get("width", 0.0) or 0.0)
    height = float(box.get("height", 0.0) or 0.0)
    if width <= 0.0 or height <= 0.0:
        return False
    aspect = _box_pixel_aspect(box, image_width, image_height)
    if aspect <= 0.0:
        return False
    near_edge = x <= 0.03 or (x + width) >= 0.97
    return near_edge and (aspect <= 0.30 or aspect >= 3.3)


def _is_plausible_seal_box(box: dict[str, Any], image_width: int, image_height: int) -> bool:
    """Reject UI rectangles / banners while keeping round or binding seals.

    Real round seals measured 0.95-1.14 aspect and ~2-4% page area on the
    acceptance corpus; the red UI block that fooled PP-DocLayoutV3 on a
    transfer screenshot was 1.71 aspect.
    """
    width = float(box.get("width", 0.0) or 0.0)
    height = float(box.get("height", 0.0) or 0.0)
    if width <= 0.0 or height <= 0.0:
        return False
    area = width * height
    if area < 0.0005 or area > 0.30:
        return False
    aspect = _box_pixel_aspect(box, image_width, image_height)
    if 0.60 <= aspect <= 1.50:
        return True
    return _is_edge_binding_seal(box, image_width, image_height)


def _barcode_kind(symbology: object) -> str:
    """Classify a Vision barcode symbology into the project's qr_code vs barcode buckets."""
    sym = str(symbology or "").upper()
    if any(tok in sym for tok in ("QR", "AZTEC", "DATAMATRIX", "PDF417")):
        return "qr"
    return "barcode"


def _vision_rect_to_top_left(origin_x: float, origin_y: float, width: float, height: float) -> tuple[float, float, float, float]:
    """Convert an Apple Vision bottom-left normalized rect to a top-left [0, 1] rect."""
    x1 = max(0.0, min(1.0, float(origin_x)))
    x2 = max(0.0, min(1.0, float(origin_x) + float(width)))
    y1 = max(0.0, min(1.0, 1.0 - (float(origin_y) + float(height))))
    y2 = max(0.0, min(1.0, 1.0 - float(origin_y)))
    return x1, y1, max(0.0, x2 - x1), max(0.0, y2 - y1)


_VISION_FRAMEWORKS: tuple[Any, Any, Any] | None = None
_VISION_IMPORT_ERROR: str | None = None
_LAYOUT_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mac-doclayout")


def _get_vision_frameworks() -> tuple[Any, Any, Any] | None:
    """Lazily import PyObjC's objc/Quartz/Vision on macOS; None when unavailable."""
    global _VISION_FRAMEWORKS, _VISION_IMPORT_ERROR
    if _VISION_FRAMEWORKS is not None:
        return _VISION_FRAMEWORKS
    if _VISION_IMPORT_ERROR is not None:
        return None
    if sys.platform != "darwin":
        _VISION_IMPORT_ERROR = f"unsupported platform {sys.platform}"
        return None
    try:
        import objc
        import Quartz
        import Vision
    except Exception as exc:
        _VISION_IMPORT_ERROR = str(exc)
        print(f"[MacVisual] Apple Vision frameworks unavailable: {exc}", flush=True)
        return None
    _VISION_FRAMEWORKS = (objc, Quartz, Vision)
    return _VISION_FRAMEWORKS


def _pil_to_cgimage(image: Image.Image, quartz: Any) -> Any:
    from Foundation import NSData

    buf = BytesIO()
    image.save(buf, format="PNG")
    raw = buf.getvalue()
    ns_data = NSData.dataWithBytes_length_(raw, len(raw))
    source = quartz.CGImageSourceCreateWithData(ns_data, None)
    if source is None or quartz.CGImageSourceGetCount(source) < 1:
        raise ValueError("Invalid image data for Apple Vision")
    cg_image = quartz.CGImageSourceCreateImageAtIndex(source, 0, None)
    if cg_image is None:
        raise ValueError("Failed to decode CGImage for Apple Vision")
    return cg_image


def _vision_confidence(observation: Any, default: float = 0.85) -> float:
    try:
        return max(0.0, min(1.0, float(observation.confidence())))
    except Exception:
        return default


def _detect_faces_vision(image: Image.Image) -> list[dict[str, Any]]:
    if not MAC_VISION_FACE_ENABLED:
        return []
    frameworks = _get_vision_frameworks()
    if frameworks is None:
        return []
    objc, Quartz, Vision = frameworks
    boxes: list[dict[str, Any]] = []
    try:
        with objc.autorelease_pool():
            cg_image = _pil_to_cgimage(image, Quartz)
            request = Vision.VNDetectFaceRectanglesRequest.alloc().init()
            handler = Vision.VNImageRequestHandler.alloc().initWithCGImage_options_(cg_image, None)
            ok, err = handler.performRequests_error_([request], None)
            if not ok:
                print(f"[MacVisual] Apple Vision face request failed: {err}", flush=True)
                return []
            for obs in request.results() or []:
                bbox = obs.boundingBox()
                x, y, w, h = _vision_rect_to_top_left(
                    float(bbox.origin.x),
                    float(bbox.origin.y),
                    float(bbox.size.width),
                    float(bbox.size.height),
                )
                if w <= 1e-4 or h <= 1e-4:
                    continue
                boxes.append(
                    {
                        "x": round(x, 6),
                        "y": round(y, 6),
                        "width": round(w, 6),
                        "height": round(h, 6),
                        "confidence": round(_vision_confidence(obs, 0.9), 4),
                    }
                )
    except Exception as exc:
        print(f"[MacVisual] Apple Vision face detection failed: {exc}", flush=True)
        return []
    return boxes


def _detect_barcodes_vision(image: Image.Image) -> list[dict[str, Any]]:
    if not MAC_VISION_BARCODE_ENABLED:
        return []
    frameworks = _get_vision_frameworks()
    if frameworks is None:
        return []
    objc, Quartz, Vision = frameworks
    boxes: list[dict[str, Any]] = []
    try:
        with objc.autorelease_pool():
            cg_image = _pil_to_cgimage(image, Quartz)
            request = Vision.VNDetectBarcodesRequest.alloc().init()
            handler = Vision.VNImageRequestHandler.alloc().initWithCGImage_options_(cg_image, None)
            ok, err = handler.performRequests_error_([request], None)
            if not ok:
                print(f"[MacVisual] Apple Vision barcode request failed: {err}", flush=True)
                return []
            for obs in request.results() or []:
                bbox = obs.boundingBox()
                x, y, w, h = _vision_rect_to_top_left(
                    float(bbox.origin.x),
                    float(bbox.origin.y),
                    float(bbox.size.width),
                    float(bbox.size.height),
                )
                if w <= 1e-4 or h <= 1e-4:
                    continue
                boxes.append(
                    {
                        "x": round(x, 6),
                        "y": round(y, 6),
                        "width": round(w, 6),
                        "height": round(h, 6),
                        "confidence": round(_vision_confidence(obs, 0.92), 4),
                        "kind": _barcode_kind(obs.symbology()),
                    }
                )
    except Exception as exc:
        print(f"[MacVisual] Apple Vision barcode detection failed: {exc}", flush=True)
        return []
    return boxes


def _detect_card_rectangles_vision(image: Image.Image) -> list[dict[str, Any]]:
    """Secondary card proposals from Apple Vision rectangle detection (finds both cards on an ID photocopy)."""
    if not MAC_VISION_DOCSEG_ENABLED:
        return []
    frameworks = _get_vision_frameworks()
    if frameworks is None:
        return []
    objc, Quartz, Vision = frameworks
    boxes: list[dict[str, Any]] = []
    try:
        with objc.autorelease_pool():
            cg_image = _pil_to_cgimage(image, Quartz)
            request = Vision.VNDetectRectanglesRequest.alloc().init()
            request.setMaximumObservations_(8)
            request.setMinimumConfidence_(0.5)
            request.setMinimumAspectRatio_(0.2)
            request.setMaximumAspectRatio_(5.0)
            request.setQuadratureTolerance_(20.0)
            request.setMinimumSize_(0.08)
            handler = Vision.VNImageRequestHandler.alloc().initWithCGImage_options_(cg_image, None)
            ok, err = handler.performRequests_error_([request], None)
            if not ok:
                print(f"[MacVisual] Apple Vision rectangle proposal failed: {err}", flush=True)
                return []
            for obs in request.results() or []:
                bbox = obs.boundingBox()
                x, y, w, h = _vision_rect_to_top_left(
                    float(bbox.origin.x),
                    float(bbox.origin.y),
                    float(bbox.size.width),
                    float(bbox.size.height),
                )
                if w <= 1e-4 or h <= 1e-4:
                    continue
                boxes.append(
                    {
                        "x": round(x, 6),
                        "y": round(y, 6),
                        "width": round(w, 6),
                        "height": round(h, 6),
                        "confidence": round(_vision_confidence(obs, 0.9), 4),
                    }
                )
    except Exception as exc:
        print(f"[MacVisual] Apple Vision rectangle proposal failed: {exc}", flush=True)
        return []
    return boxes


def _classify_card_category(lines: list[dict[str, Any]]) -> str | None:
    """Classify a card crop by its OCR text (id_card vs bank_card vs passport ...)."""
    text = " ".join(str(line.get("text") or "") for line in lines).lower()
    if not text.strip():
        return None
    scores: dict[str, int] = {}
    for category, keywords in _CARD_CLASSIFY_KEYWORDS.items():
        score = sum(1 for keyword in keywords if keyword.lower() in text)
        if score:
            scores[category] = score
    if not scores:
        return None
    best_category, _ = max(
        scores.items(),
        key=lambda item: (item[1], _CARD_CLASSIFY_PRIORITY.get(item[0], 0)),
    )
    return best_category


def _vision_ocr_lines(image: Image.Image) -> list[dict[str, Any]]:
    """Apple Vision OCR on a card crop; coordinates normalized to the crop."""
    frameworks = _get_vision_frameworks()
    if frameworks is None:
        return []
    objc, Quartz, Vision = frameworks
    lines: list[dict[str, Any]] = []
    try:
        work = image.convert("RGB") if image.mode != "RGB" else image
        longest = max(work.size)
        if 0 < longest < 900:
            scale = min(2.0, 900.0 / float(longest))
            work = work.resize(
                (max(1, int(work.width * scale)), max(1, int(work.height * scale))),
                Image.Resampling.LANCZOS,
            )
        with objc.autorelease_pool():
            cg_image = _pil_to_cgimage(work, Quartz)
            request = Vision.VNRecognizeTextRequest.alloc().init()
            request.setRecognitionLevel_(Vision.VNRequestTextRecognitionLevelAccurate)
            request.setRecognitionLanguages_(["zh-Hans", "zh-Hant", "en-US"])
            request.setUsesLanguageCorrection_(True)
            handler = Vision.VNImageRequestHandler.alloc().initWithCGImage_options_(cg_image, None)
            ok, err = handler.performRequests_error_([request], None)
            if not ok:
                return []
            for obs in request.results() or []:
                candidates = obs.topCandidates_(1)
                if not candidates:
                    continue
                text = str(candidates[0].string() or "").strip()
                if not text:
                    continue
                bbox = obs.boundingBox()
                x, y, w, h = _vision_rect_to_top_left(
                    float(bbox.origin.x),
                    float(bbox.origin.y),
                    float(bbox.size.width),
                    float(bbox.size.height),
                )
                if w <= 1e-4 or h <= 1e-4:
                    continue
                try:
                    conf = float(candidates[0].confidence())
                except Exception:
                    conf = 0.5
                lines.append(
                    {
                        "text": text,
                        "x": round(x, 6),
                        "y": round(y, 6),
                        "width": round(w, 6),
                        "height": round(h, 6),
                        "confidence": round(conf, 4),
                    }
                )
    except Exception as exc:
        print(f"[MacVisual] Apple Vision card OCR failed: {exc}", flush=True)
        return []
    return lines


def _signature_box_has_ink(
    image: Image.Image,
    box: dict[str, Any],
    min_ink_ratio: float = 0.02,
) -> bool:
    """Reject signature boxes landing on blank/noise paper (measured false 0.5% vs real >=9%)."""
    try:
        width, height = image.size
        x1 = max(0, int(round(float(box.get("x", 0.0)) * width)))
        y1 = max(0, int(round(float(box.get("y", 0.0)) * height)))
        x2 = min(width, int(round((float(box.get("x", 0.0)) + float(box.get("width", 0.0))) * width)))
        y2 = min(height, int(round((float(box.get("y", 0.0)) + float(box.get("height", 0.0))) * height)))
        if x2 <= x1 or y2 <= y1:
            return False
        arr = cv2.cvtColor(np.asarray(image.crop((x1, y1, x2, y2)).convert("RGB")), cv2.COLOR_RGB2GRAY).astype(np.float32)
        if arr.size == 0:
            return False
        median = float(np.median(arr))
        threshold = min(200.0, max(80.0, median - 35.0))
        return float((arr < threshold).mean()) >= float(min_ink_ratio)
    except Exception:
        return True


def _box_mostly_inside(inner: dict[str, Any], outer: dict[str, Any], threshold: float = 0.5) -> bool:
    ix1 = max(float(inner.get("x", 0.0)), float(outer.get("x", 0.0)))
    iy1 = max(float(inner.get("y", 0.0)), float(outer.get("y", 0.0)))
    ix2 = min(
        float(inner.get("x", 0.0)) + float(inner.get("width", 0.0)),
        float(outer.get("x", 0.0)) + float(outer.get("width", 0.0)),
    )
    iy2 = min(
        float(inner.get("y", 0.0)) + float(inner.get("height", 0.0)),
        float(outer.get("y", 0.0)) + float(outer.get("height", 0.0)),
    )
    inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
    inner_area = float(inner.get("width", 0.0)) * float(inner.get("height", 0.0))
    return inner_area > 0.0 and inter / inner_area >= float(threshold)


def _bank_card_signature_strip_box(
    card_box: dict[str, Any],
    lines: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Derive the signature strip next to the 持卡人签名 / AUTHORIZED SIGNATURE label."""
    label = None
    for line in lines:
        text = str(line.get("text") or "").strip()
        upper = text.upper()
        if "持卡人签名" in text or "AUTHORIZED SIGNATURE" in upper or upper == "SIGNATURE":
            label = line
            if "持卡人签名" in text:
                break
    if label is None:
        return None
    lab_x = float(label.get("x", 0.0))
    lab_y = float(label.get("y", 0.0))
    lab_h = float(label.get("height", 0.0))
    if lab_h <= 0.0:
        return None
    strip_left = 0.04
    strip_right = max(strip_left + 0.05, lab_x - 0.015)
    strip_top = max(0.0, lab_y - 0.6 * lab_h)
    strip_bottom = min(1.0, lab_y + 2.8 * lab_h)
    if strip_right <= strip_left or strip_bottom <= strip_top:
        return None
    card_x = float(card_box.get("x", 0.0))
    card_y = float(card_box.get("y", 0.0))
    card_w = float(card_box.get("width", 0.0))
    card_h = float(card_box.get("height", 0.0))
    strip = {
        "x": round(card_x + strip_left * card_w, 6),
        "y": round(card_y + strip_top * card_h, 6),
        "width": round((strip_right - strip_left) * card_w, 6),
        "height": round((strip_bottom - strip_top) * card_h, 6),
        "confidence": 0.75,
    }
    if strip["width"] <= 0.02 or strip["height"] <= 0.01:
        return None
    return strip


def _detect_document_segmentation_vision(image: Image.Image) -> list[dict[str, Any]]:
    """Card/document quadrilaterals from Apple Vision's document segmentation."""
    if not MAC_VISION_DOCSEG_ENABLED:
        return []
    frameworks = _get_vision_frameworks()
    if frameworks is None:
        return []
    objc, Quartz, Vision = frameworks
    request_cls = getattr(Vision, "VNDetectDocumentSegmentationRequest", None)
    if request_cls is None:
        return []
    boxes: list[dict[str, Any]] = []
    try:
        with objc.autorelease_pool():
            cg_image = _pil_to_cgimage(image, Quartz)
            request = request_cls.alloc().init()
            handler = Vision.VNImageRequestHandler.alloc().initWithCGImage_options_(cg_image, None)
            ok, err = handler.performRequests_error_([request], None)
            if not ok:
                print(f"[MacVisual] Apple Vision document segmentation failed: {err}", flush=True)
                return []
            for obs in request.results() or []:
                bbox = obs.boundingBox()
                x, y, w, h = _vision_rect_to_top_left(
                    float(bbox.origin.x),
                    float(bbox.origin.y),
                    float(bbox.size.width),
                    float(bbox.size.height),
                )
                if w <= 1e-4 or h <= 1e-4:
                    continue
                boxes.append(
                    {
                        "x": round(x, 6),
                        "y": round(y, 6),
                        "width": round(w, 6),
                        "height": round(h, 6),
                        "confidence": round(_vision_confidence(obs, 0.85), 4),
                    }
                )
    except Exception as exc:
        print(f"[MacVisual] Apple Vision document segmentation failed: {exc}", flush=True)
        return []
    return boxes


def _decode_b64_image(data: str) -> Image.Image:
    raw = str(data or "").strip()
    if raw.lower().startswith("data:") and "," in raw:
        raw = raw.split(",", 1)[1]
    try:
        image_bytes = base64.b64decode(raw, validate=False)
        image = Image.open(BytesIO(image_bytes))
        try:
            orientation = image.getexif().get(0x0112)
        except Exception:
            orientation = 2
        if orientation not in (None, 1):
            image = ImageOps.exif_transpose(image)
        if image.mode != "RGB":
            image = image.convert("RGB")
        image.load()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid base64 image") from exc
    return image


def _resize_for_inference(image: Image.Image, max_side: int) -> Image.Image:
    width, height = image.size
    longest = max(width, height)
    if max_side > 0 and longest > max_side:
        scale = max_side / longest
        return image.resize(
            (max(1, round(width * scale)), max(1, round(height * scale))),
            Image.Resampling.LANCZOS,
        )
    return image


def _detect_qr_codes(bgr: np.ndarray) -> list[dict[str, Any]]:
    height, width = bgr.shape[:2]
    if width <= 0 or height <= 0:
        return []
    detector = cv2.QRCodeDetector()
    boxes: list[dict[str, Any]] = []
    try:
        ok, _decoded, points, _ = detector.detectAndDecodeMulti(bgr)
        if ok and points is not None:
            for poly in points:
                pts = np.asarray(poly, dtype=float).reshape(-1, 2)
                x1 = max(0.0, min(float(pts[:, 0].min()), float(width)))
                y1 = max(0.0, min(float(pts[:, 1].min()), float(height)))
                x2 = max(0.0, min(float(pts[:, 0].max()), float(width)))
                y2 = max(0.0, min(float(pts[:, 1].max()), float(height)))
                if x2 > x1 and y2 > y1:
                    boxes.append(
                        {
                            "x": x1 / width,
                            "y": y1 / height,
                            "width": (x2 - x1) / width,
                            "height": (y2 - y1) / height,
                            "confidence": 0.92,
                        }
                    )
    except Exception:
        pass
    return boxes


def _detect_red_seals(bgr: np.ndarray) -> list[dict[str, Any]]:
    """Detect red official stamps via HSV saturation/hue masking + morphology."""
    height, width = bgr.shape[:2]
    if width < 32 or height < 32:
        return []
    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
    # Red wraps around H=0 and H=180 in OpenCV HSV
    mask1 = cv2.inRange(hsv, np.array([0, 75, 55]), np.array([12, 255, 255]))
    mask2 = cv2.inRange(hsv, np.array([165, 75, 55]), np.array([180, 255, 255]))
    mask = cv2.bitwise_or(mask1, mask2)

    # Dilate slightly so circular seal ring & inner star merge into one contour
    k_size = max(5, int(min(width, height) * 0.014) | 1)
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k_size, k_size))
    merged = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel, iterations=2)

    contours, _ = cv2.findContours(merged, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    min_dim = float(min(width, height))
    min_side = max(24.0, min_dim * 0.035)
    max_side = min_dim * 0.45
    edge_margin = max(12, int(width * 0.025))
    min_edge_w = max(8.0, min_dim * 0.010)
    min_edge_h = max(20.0, min_dim * 0.024)
    boxes: list[dict[str, Any]] = []

    for cnt in contours:
        x, y, w, h = cv2.boundingRect(cnt)
        if w > max_side or h > max_side:
            continue
        touches_lr_edge = x <= edge_margin or (x + w) >= (width - edge_margin)
        aspect = w / float(h)
        if touches_lr_edge:
            # Allow narrow binding-seal (骑缝章) slivers touching left/right page edges
            if w < min_edge_w or h < min_edge_h:
                continue
            if aspect < 0.08 or aspect > 3.5:
                continue
        else:
            if w < min_side or h < min_side:
                continue
            if aspect < 0.45 or aspect > 2.2:
                continue
        # Verify red ink density inside bbox: official stamps have stroke ink (not empty, not solid red photo)
        roi_mask = mask[y : y + h, x : x + w]
        red_ratio = float(np.count_nonzero(roi_mask)) / float(max(1, w * h))
        if red_ratio < 0.04 or red_ratio > 0.72:
            continue
        pad_x = max(2, int(w * 0.04))
        pad_y = max(2, int(h * 0.04))
        x1 = max(0, x - pad_x)
        y1 = max(0, y - pad_y)
        x2 = min(width, x + w + pad_x)
        y2 = min(height, y + h + pad_y)
        conf = min(0.92, 0.70 + min(0.22, red_ratio))
        boxes.append(
            {
                "x": x1 / width,
                "y": y1 / height,
                "width": (x2 - x1) / width,
                "height": (y2 - y1) / height,
                "confidence": round(conf, 4),
            }
        )
    return boxes


def _box_iou(a: dict[str, Any], b: dict[str, Any]) -> float:
    ax1, ay1 = float(a["x"]), float(a["y"])
    ax2, ay2 = ax1 + float(a["width"]), ay1 + float(a["height"])
    bx1, by1 = float(b["x"]), float(b["y"])
    bx2, by2 = bx1 + float(b["width"]), by1 + float(b["height"])
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
    if inter <= 0:
        return 0.0
    union = (ax2 - ax1) * (ay2 - ay1) + (bx2 - bx1) * (by2 - by1) - inter
    return inter / union if union > 0 else 0.0


def _box_containment(a: dict[str, Any], b: dict[str, Any]) -> float:
    ax1, ay1 = float(a["x"]), float(a["y"])
    ax2, ay2 = ax1 + float(a["width"]), ay1 + float(a["height"])
    bx1, by1 = float(b["x"]), float(b["y"])
    bx2, by2 = bx1 + float(b["width"]), by1 + float(b["height"])
    inter = max(0.0, min(ax2, bx2) - max(ax1, bx1)) * max(0.0, min(ay2, by2) - max(ay1, by1))
    min_area = min((ax2 - ax1) * (ay2 - ay1), (bx2 - bx1) * (by2 - by1))
    return inter / min_area if min_area > 0 else 0.0


def _dedupe_boxes(boxes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for box in boxes:
        grouped.setdefault(_normalize_slug(box.get("category")), []).append(box)
    kept_all: list[dict[str, Any]] = []
    for _cat, items in grouped.items():
        ordered = sorted(items, key=lambda b: float(b.get("confidence", 0.0)), reverse=True)
        kept: list[dict[str, Any]] = []
        for item in ordered:
            if any(
                _box_iou(item, existing) >= DEDUPE_IOU_THRESHOLD
                or _box_containment(item, existing) >= DEDUPE_CONTAINMENT_THRESHOLD
                for existing in kept
            ):
                continue
            kept.append(item)
        kept_all.extend(kept)
    return sorted(kept_all, key=lambda b: (b.get("category", ""), float(b["y"]), float(b["x"])))


def _extract_allowed_type_ids(prompt: str) -> list[str]:
    match = re.search(r"Allowed type_id:\s*([^\n\r]+)", prompt)
    if match:
        return [item.strip() for item in re.split(r"[,，\s]+", match.group(1)) if item.strip()]
    ids = re.findall(r"type_id=([A-Za-z0-9_\-]+)", prompt)
    return list(dict.fromkeys(ids))


def _description_for_type_id(prompt: str, type_id: str) -> str:
    escaped = re.escape(type_id)
    block_match = re.search(
        rf"type_id={escaped};.*?(?=\n-\s*type_id=|\nIf none,|\Z)",
        prompt,
        flags=re.S,
    )
    if block_match:
        # First "Query:" line of the block. A plain line scan: the old
        # r"^\s*Query:\s*(.+)$" regex backtracked polynomially on long blank runs.
        for line in block_match.group(0).split("\n"):
            stripped = line.strip()
            if stripped.startswith("Query:"):
                query = stripped[len("Query:"):].strip()
                if query:
                    return query
                break
    name_match = re.search(rf"type_id={escaped};\s*name=([^\n\r]+)", prompt)
    if name_match and name_match.group(1).strip():
        return name_match.group(1).strip()
    return type_id.replace("_", " ")


def _find_first_user_image_and_text(messages: list[dict[str, Any]]) -> tuple[Image.Image, str]:
    prompt_parts: list[str] = []
    image: Image.Image | None = None
    for message in messages:
        content = message.get("content")
        if isinstance(content, str):
            prompt_parts.append(content)
            continue
        if not isinstance(content, list):
            continue
        for item in content:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "text":
                prompt_parts.append(str(item.get("text") or ""))
            elif item.get("type") == "image_url" and image is None:
                image_url = item.get("image_url") or {}
                url = image_url.get("url") if isinstance(image_url, dict) else image_url
                image = _decode_b64_image(str(url or ""))
    if image is None:
        raise HTTPException(status_code=400, detail="No image_url found in messages")
    return image, "\n".join(part for part in prompt_parts if part)


class DetectRequest(BaseModel):
    image_base64: str = Field(...)
    conf: float = Field(default=0.25, ge=0.01, le=1.0)
    categories: list[str] | None = None
    generation_mode: str | None = None
    fast_first: bool | None = None
    signature_fallback: bool = True
    max_image_side: int | None = None
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    features: dict[str, bool] | None = None


class ChatCompletionRequest(BaseModel):
    model: str | None = None
    messages: list[dict[str, Any]]
    temperature: float | None = None
    top_p: float | None = None
    max_tokens: int | None = None
    stream: bool | None = False
    response_format: dict[str, Any] | None = None
    features: dict[str, bool] | None = None


class MacVisualService:
    def __init__(self) -> None:
        self.model: Any = None
        self.model_path: str = DEFAULT_MODEL_PATH
        self.requested_device: str = DEFAULT_DEVICE
        self.device: str = ""
        self.gpu_available: bool = False
        self.ready: bool = False
        self.lock = asyncio.Lock()
        self._active_classes: tuple[str, ...] = ()
        self._txt_feats_cache: dict[tuple[str, ...], Any] = {}
        self._detect_count: int = 0
        self._use_half: bool = False
        self.layout_detector: Any = None
        self.apple_vision_ready: bool = False
        self.orientation_classifier: Any = None
        self.signature_model: Any = None
        self.signature_ready: bool = False
        self.signature_conf: float = MAC_SIGNATURE_CONF

    def configure(self, model_path: str, device: str) -> None:
        self.model_path = model_path
        self.requested_device = device.strip().lower() or "mps"

    def _set_classes_cached(self, prompts: list[str]) -> None:
        """Apply CLIP text embeddings with in-memory caching and predictor reuse.

        ``YOLOWorld.set_classes()`` defaults to ``cache_clip_model=False`` (reloading
        the 340MB CLIP checkpoint from disk on every class switch) and resets
        ``self.predictor = None`` (rebuilding MPS graphs). Caching ``txt_feats`` per
        prompt tuple cuts alternating category switches from ~4.5s to <1ms.
        """
        key = tuple(prompts)
        if key == self._active_classes:
            return
        if key not in self._txt_feats_cache:
            feats = self.model.model.get_text_pe(list(prompts), cache_clip_model=True).detach().cpu()
            self._txt_feats_cache[key] = feats
        feats = self._txt_feats_cache[key]
        names_dict = {i: p for i, p in enumerate(prompts)}

        first_param = next(self.model.model.parameters())
        model_dev = first_param.device
        model_dtype = first_param.dtype
        self.model.model.txt_feats = feats.to(device=model_dev, dtype=model_dtype)
        self.model.model.model[-1].nc = len(prompts)
        self.model.model.names = names_dict

        predictor = getattr(self.model, "predictor", None)
        if predictor is not None and getattr(predictor, "model", None) is not None:
            pred_wrapper = predictor.model
            inner = getattr(pred_wrapper, "model", pred_wrapper)
            try:
                inner_param = next(inner.parameters())
                inner_dev, inner_dtype = inner_param.device, inner_param.dtype
            except StopIteration:
                inner_dev, inner_dtype = model_dev, model_dtype
            if hasattr(inner, "txt_feats"):
                inner.txt_feats = feats.to(device=inner_dev, dtype=inner_dtype)
            if hasattr(inner, "model") and hasattr(inner.model[-1], "nc"):
                inner.model[-1].nc = len(prompts)
            pred_wrapper.names = names_dict
            if hasattr(inner, "names"):
                inner.names = names_dict
        self._active_classes = key

    @staticmethod
    def _bucket_imgsz(width: int, height: int) -> int:
        longest = max(width, height)
        if longest <= 768:
            return 640
        if longest <= 1024:
            return 896
        return 1024

    def load(self) -> None:
        import torch
        from ultralytics import YOLOWorld

        mps_ok = bool(hasattr(torch.backends, "mps") and torch.backends.mps.is_available())
        cuda_ok = bool(torch.cuda.is_available())
        self.gpu_available = mps_ok or cuda_ok

        if self.requested_device == "mps" and mps_ok:
            self.device = "mps"
        elif self.requested_device == "cuda" and cuda_ok:
            self.device = "cuda"
        elif self.requested_device == "auto":
            self.device = "cuda" if cuda_ok else ("mps" if mps_ok else "cpu")
        elif self.requested_device == "cpu":
            self.device = "cpu"
        else:
            self.device = "mps" if mps_ok else ("cuda" if cuda_ok else "cpu")

        self._use_half = bool(DEFAULT_USE_HALF and self.device in {"mps", "cuda"})
        resolved = Path(self.model_path)
        model_arg = str(resolved) if resolved.exists() else self.model_path
        print(f"[MacVisual] loading YOLOWorld model={model_arg} device={self.device} half={self._use_half}", flush=True)
        self.model = YOLOWorld(model_arg)
        # Pre-warm CLIP embeddings for common single & batched visual categories & initialize MPS predictor
        warmup_sets = [
            ["red round stamp", "official seal", "rubber stamp", "handwritten signature", "handwriting signature"],
            ["red round stamp", "official seal", "rubber stamp"],
            ["handwritten signature", "handwriting signature"],
            ["human face", "portrait photo"],
            ["id card", "identity card"],
            ["qr code"],
        ]
        for prompts in warmup_sets:
            self._set_classes_cached(prompts)
        dummy_640 = Image.new("RGB", (640, 640), color="white")
        dummy_1024 = Image.new("RGB", (1024, 1024), color="white")
        self.model.predict(source=dummy_640, conf=0.25, imgsz=640, device=self.device, half=self._use_half, verbose=False)
        self.model.predict(source=dummy_1024, conf=0.25, imgsz=1024, device=self.device, half=self._use_half, verbose=False)
        self._load_orientation_classifier()
        self._load_signature_detector()
        self._load_layout_detector()
        self._warmup_apple_vision()
        self.ready = True
        print(f"[MacVisual] ready on device={self.device} half={self._use_half} (cached {len(self._txt_feats_cache)} prompt sets)", flush=True)

    def _load_orientation_classifier(self) -> None:
        if not MAC_DOC_ORIENTATION_ENABLED:
            print("[MacOrient] orientation auto-correction disabled (MAC_DOC_ORIENTATION_ENABLED=0)", flush=True)
            return
        try:
            from mac_doc_orientation import DocOrientationClassifier
        except ImportError:
            try:
                from scripts.mac_doc_orientation import DocOrientationClassifier
            except ImportError as exc:
                print(f"[MacOrient] orientation classifier import failed: {exc}", flush=True)
                return
        try:
            classifier = DocOrientationClassifier()
            if classifier.load():
                self.orientation_classifier = classifier
        except Exception as exc:
            print(f"[MacOrient] orientation classifier init failed: {exc}", flush=True)
            self.orientation_classifier = None

    def _load_signature_detector(self) -> None:
        if not MAC_SIGNATURE_ENABLED:
            print("[MacSignature] signature detector disabled (MAC_SIGNATURE_ENABLED=0)", flush=True)
            return
        model_path = _resolve_visual_model_path(MAC_SIGNATURE_MODEL_PATH, "models/vision/signature_yolo11n.pt")
        if not model_path.is_file():
            print(
                f"[MacSignature] signature model missing at {model_path}; "
                "run backend/scripts/download_mac_vision_models.py (signature detector disabled)",
                flush=True,
            )
            return
        try:
            from ultralytics import YOLO

            started = time.perf_counter()
            model = YOLO(str(model_path))
            dummy = Image.new("RGB", (640, 640), color="white")
            model.predict(
                source=dummy,
                conf=self.signature_conf,
                imgsz=1024,
                device=self.device,
                half=self._use_half,
                verbose=False,
            )
            self.signature_model = model
            self.signature_ready = True
            print(
                f"[MacSignature] YOLO11n signature detector ready in {time.perf_counter() - started:.2f}s "
                f"(conf={self.signature_conf})",
                flush=True,
            )
        except Exception as exc:
            print(f"[MacSignature] signature detector init failed: {exc}", flush=True)
            self.signature_model = None
            self.signature_ready = False

    def _detect_signatures(self, image: Image.Image) -> list[dict[str, Any]]:
        if not self.signature_ready or self.signature_model is None:
            return []
        try:
            preds = self.signature_model.predict(
                source=image,
                conf=self.signature_conf,
                imgsz=1024,
                device=self.device,
                half=self._use_half,
                verbose=False,
            )
        except Exception as exc:
            print(f"[MacSignature] signature detection failed: {exc}", flush=True)
            return []
        boxes: list[dict[str, Any]] = []
        for pred in preds or []:
            boxes_obj = getattr(pred, "boxes", None)
            if boxes_obj is None or len(boxes_obj) == 0:
                continue
            xyxyn = boxes_obj.xyxyn.detach().cpu().numpy()
            confs = boxes_obj.conf.detach().cpu().numpy()
            for coords, score in zip(xyxyn, confs, strict=False):
                x1, y1, x2, y2 = [max(0.0, min(1.0, float(v))) for v in coords]
                width = x2 - x1
                height = y2 - y1
                if width <= 0.002 or height <= 0.002:
                    continue
                boxes.append(
                    {
                        "x": round(x1, 6),
                        "y": round(y1, 6),
                        "width": round(width, 6),
                        "height": round(height, 6),
                        "confidence": round(float(score), 4),
                    }
                )
        return boxes

    def _load_layout_detector(self) -> None:
        if not MAC_DOCLAYOUT_SEAL_ENABLED:
            print("[MacLayout] PP-DocLayoutV3 seal detector disabled (MAC_DOCLAYOUT_SEAL_ENABLED=0)", flush=True)
            return
        try:
            from mac_doclayout_detector import DocLayoutSealDetector
        except ImportError:
            try:
                from scripts.mac_doclayout_detector import DocLayoutSealDetector
            except ImportError as exc:
                print(f"[MacLayout] PP-DocLayoutV3 detector import failed: {exc}", flush=True)
                return
        try:
            started = time.perf_counter()
            detector = DocLayoutSealDetector()
            if detector.load():
                self.layout_detector = detector
                print(
                    f"[MacLayout] PP-DocLayoutV3 seal detector attached in {time.perf_counter() - started:.2f}s "
                    f"(threshold={detector.threshold}, threads={detector.threads})",
                    flush=True,
                )
        except Exception as exc:
            print(f"[MacLayout] PP-DocLayoutV3 detector init failed: {exc}", flush=True)
            self.layout_detector = None

    def _warmup_apple_vision(self) -> None:
        if not (MAC_VISION_FACE_ENABLED or MAC_VISION_BARCODE_ENABLED):
            return
        if _get_vision_frameworks() is None:
            return
        dummy = Image.new("RGB", (64, 64), color="white")
        started = time.perf_counter()
        if MAC_VISION_FACE_ENABLED:
            _detect_faces_vision(dummy)
        if MAC_VISION_BARCODE_ENABLED:
            _detect_barcodes_vision(dummy)
        self.apple_vision_ready = True
        print(f"[MacVisual] Apple Vision face/barcode detectors warm in {time.perf_counter() - started:.2f}s", flush=True)

    def _detect_layout_seals(self, image: Image.Image) -> list[dict[str, Any]]:
        detector = self.layout_detector
        if detector is None or not getattr(detector, "ready", False):
            return []
        try:
            return detector.detect_seals(image)
        except Exception as exc:
            print(f"[MacLayout] PP-DocLayoutV3 seal detection failed: {exc}", flush=True)
            return []

    def _trim_cache(self) -> None:
        try:
            import torch

            gc.collect()
            if self.device == "mps" and hasattr(torch, "mps") and hasattr(torch.mps, "empty_cache"):
                torch.mps.empty_cache()
            elif self.device == "cuda" and torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception:
            pass

    def _detect_sync(
        self,
        image: Image.Image,
        targets: list[tuple[str, str]],
        conf: float,
        max_image_side: int,
        features: dict[str, bool] | None = None,
    ) -> list[dict[str, Any]]:
        """Detect boxes for a list of ``(echo_category, query_text)`` pairs."""
        if self.model is None or not self.ready:
            raise HTTPException(status_code=503, detail="Mac visual model is not ready")

        features = features or {}
        feature_doclayout = features.get("doclayout_seal", True)
        feature_signature = features.get("signature_model", True)
        feature_card_docseg = features.get("card_docseg", True)
        feature_orientation = features.get("orientation", True)
        feature_face = features.get("face_vision", True)
        feature_barcode = features.get("barcode_vision", True)

        infer_img = _resize_for_inference(image, max_image_side)
        if (
            feature_orientation
            and self.orientation_classifier is not None
            and getattr(self.orientation_classifier, "ready", False)
        ):
            try:
                rotation_deg, rotation_conf = self.orientation_classifier.predict_rotation(infer_img)
                if rotation_deg:
                    infer_img = infer_img.rotate(rotation_deg, expand=True)
                    print(
                        f"[MacVisual] auto-rotated page by {rotation_deg}° CCW (conf={rotation_conf:.2f})",
                        flush=True,
                    )
            except Exception as exc:
                print(f"[MacOrient] orientation probe failed: {exc}", flush=True)
        width, height = infer_img.size
        needs_bgr = any(
            _is_qr_query(query_text)
            or _is_qr_query(echo_cat)
            or _is_seal_query(query_text)
            or _is_seal_query(echo_cat)
            for echo_cat, query_text in targets
        )
        bgr: np.ndarray | None = None
        if needs_bgr:
            rgb = np.asarray(infer_img)
            bgr = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)

        results_out: list[dict[str, Any]] = []
        prompt_to_categories: dict[str, list[str]] = {}
        ordered_prompts: list[str] = []

        need_face = any(_is_face_query(q) or _is_face_query(c) for c, q in targets)
        need_qr = any(_is_qr_query(q) or _is_qr_query(c) for c, q in targets)
        need_barcode = any(_is_barcode_query(q) or _is_barcode_query(c) for c, q in targets)
        need_seal = any(_is_seal_query(q) or _is_seal_query(c) for c, q in targets)
        need_signature = any(_is_signature_query(q) or _is_signature_query(c) for c, q in targets)
        card_targets = [
            (echo_cat, card_cat)
            for echo_cat, query_text in targets
            if (card_cat := _card_category(query_text) or _card_category(echo_cat))
        ]
        seal_categories = {
            echo_cat
            for echo_cat, query_text in targets
            if _is_seal_query(query_text) or _is_seal_query(echo_cat)
        }
        layout_ready = (
            self.layout_detector is not None and getattr(self.layout_detector, "ready", False)
        )
        use_layout = layout_ready and feature_doclayout
        # PP-DocLayoutV3 runs on CPU; overlap it with the Vision + MPS YOLOWorld passes.
        layout_future = None
        if need_seal and use_layout:
            layout_future = _LAYOUT_EXECUTOR.submit(self._detect_layout_seals, infer_img)
        face_boxes = _detect_faces_vision(infer_img) if need_face and feature_face else []
        barcode_boxes = (
            _detect_barcodes_vision(infer_img)
            if (need_qr or need_barcode) and feature_barcode
            else []
        )
        card_proposal_meta: list[tuple[dict[str, Any], str | None, list[dict[str, Any]]]] = []
        if card_targets and feature_card_docseg:
            raw_props = _detect_document_segmentation_vision(
                infer_img
            ) + _detect_card_rectangles_vision(infer_img)
            filtered_props: list[dict[str, Any]] = []
            for raw_box in raw_props:
                area = float(raw_box.get("width", 0.0)) * float(raw_box.get("height", 0.0))
                if area < MAC_DOCSEG_CARD_MIN_AREA:
                    continue
                if float(raw_box.get("confidence", 0.0)) < MAC_DOCSEG_CARD_MIN_CONF:
                    continue
                aspect = _box_pixel_aspect(raw_box, width, height)
                if not (
                    _CARD_PROPOSAL_ASPECT_RANGE[0]
                    <= aspect
                    <= _CARD_PROPOSAL_ASPECT_RANGE[1]
                ):
                    continue
                filtered_props.append({**raw_box, "category": "_card"})
            requested_card_cats = {card_cat for _echo_cat, card_cat in card_targets}
            for box in _dedupe_boxes(filtered_props):
                x1 = max(0, int(round(float(box.get("x", 0.0)) * width)))
                y1 = max(0, int(round(float(box.get("y", 0.0)) * height)))
                x2 = min(
                    width,
                    int(round((float(box.get("x", 0.0)) + float(box.get("width", 0.0))) * width)),
                )
                y2 = min(
                    height,
                    int(round((float(box.get("y", 0.0)) + float(box.get("height", 0.0))) * height)),
                )
                lines: list[dict[str, Any]] = []
                if x2 - x1 >= 8 and y2 - y1 >= 8:
                    lines = _vision_ocr_lines(infer_img.crop((x1, y1, x2, y2)))
                category = _classify_card_category(lines)
                if category is None and len(requested_card_cats) == 1:
                    category = next(iter(requested_card_cats))
                card_proposal_meta.append((box, category, lines))
        card_region_boxes = [box for box, _category, _lines in card_proposal_meta]
        raw_signature_boxes = (
            [
                box
                for box in self._detect_signatures(infer_img)
                if _signature_box_has_ink(infer_img, box)
            ]
            if need_signature and feature_signature
            else []
        )
        # Card logos (UnionPay / bank emblems) sit inside the card box and are not signatures.
        signature_boxes = [
            box
            for box in raw_signature_boxes
            if not any(_box_mostly_inside(box, card_box) for card_box in card_region_boxes)
        ]
        if need_signature:
            for card_box, category, lines in card_proposal_meta:
                if category != "bank_card":
                    continue
                strip = _bank_card_signature_strip_box(card_box, lines)
                if strip is not None:
                    signature_boxes.append(strip)

        for echo_cat, query_text in targets:
            want_face = _is_face_query(query_text) or _is_face_query(echo_cat)
            want_qr = _is_qr_query(query_text) or _is_qr_query(echo_cat)
            want_barcode = _is_barcode_query(query_text) or _is_barcode_query(echo_cat)
            want_seal = _is_seal_query(query_text) or _is_seal_query(echo_cat)
            want_signature = _is_signature_query(query_text) or _is_signature_query(echo_cat)
            card_cat = _card_category(query_text) or _card_category(echo_cat)

            if want_face:
                for box in face_boxes:
                    results_out.append({**box, "category": echo_cat})
            if want_signature:
                for box in signature_boxes:
                    results_out.append({**box, "category": echo_cat})
            if want_qr or want_barcode:
                for box in barcode_boxes:
                    kind = box.get("kind")
                    if (kind == "qr" and want_qr) or (kind == "barcode" and want_barcode):
                        results_out.append(
                            {k: v for k, v in box.items() if k != "kind"} | {"category": echo_cat}
                        )
            if card_cat:
                aspect_lo, aspect_hi = _CARD_ASPECT_RANGES[card_cat]
                for box, classified_cat, _lines in card_proposal_meta:
                    if classified_cat != card_cat:
                        continue
                    aspect = _box_pixel_aspect(box, width, height)
                    if aspect_lo <= aspect <= aspect_hi:
                        candidate = {k: v for k, v in box.items() if k != "category"}
                        results_out.append({**candidate, "category": echo_cat})
            if bgr is not None:
                if want_qr:
                    for box in _detect_qr_codes(bgr):
                        results_out.append({**box, "category": echo_cat})
                if want_seal:
                    opencv_seals = _detect_red_seals(bgr)
                    if use_layout:
                        # PP-DocLayoutV3 owns interior seals; OpenCV only supplements edge/binding slivers.
                        opencv_seals = [
                            box for box in opencv_seals if _is_edge_binding_seal(box, width, height)
                        ]
                    else:
                        opencv_seals = [
                            box for box in opencv_seals if _is_plausible_seal_box(box, width, height)
                        ]
                    for box in opencv_seals:
                        results_out.append({**box, "category": echo_cat})

            for prompt in _prompts_for_query(query_text):
                if prompt not in prompt_to_categories:
                    prompt_to_categories[prompt] = []
                    ordered_prompts.append(prompt)
                if echo_cat not in prompt_to_categories[prompt]:
                    prompt_to_categories[prompt].append(echo_cat)

        if ordered_prompts:
            self._set_classes_cached(ordered_prompts)

            eff_conf = max(0.08, min(float(conf), 0.35))
            preds = self.model.predict(
                source=infer_img,
                conf=eff_conf,
                imgsz=self._bucket_imgsz(width, height),
                device=self.device,
                half=self._use_half,
                verbose=False,
            )
            for pred in preds or []:
                boxes_obj = getattr(pred, "boxes", None)
                if boxes_obj is None or len(boxes_obj) == 0:
                    continue
                xyxyn = boxes_obj.xyxyn.detach().cpu().numpy()
                confs = boxes_obj.conf.detach().cpu().numpy()
                clss = boxes_obj.cls.detach().cpu().numpy()
                for coords, score, cls_idx in zip(xyxyn, confs, clss, strict=False):
                    idx = int(cls_idx)
                    if idx < 0 or idx >= len(ordered_prompts):
                        continue
                    x1, y1, x2, y2 = [max(0.0, min(1.0, float(v))) for v in coords]
                    w = x2 - x1
                    h = y2 - y1
                    if w <= 0.002 or h <= 0.002:
                        continue
                    prompt_label = ordered_prompts[idx]
                    for echo_cat in prompt_to_categories.get(prompt_label, []):
                        candidate = {
                            "x": round(x1, 6),
                            "y": round(y1, 6),
                            "width": round(w, 6),
                            "height": round(h, 6),
                            "category": echo_cat,
                            "confidence": round(float(score), 4),
                        }
                        if echo_cat in seal_categories and not _is_plausible_seal_box(
                            candidate, width, height
                        ):
                            continue
                        if _is_signature_query(echo_cat) and any(
                            _box_mostly_inside(candidate, card_box) for card_box in card_region_boxes
                        ):
                            continue
                        results_out.append(candidate)

        self._detect_count += 1
        if self._detect_count % 32 == 0:
            self._trim_cache()
        layout_seals: list[dict[str, Any]] = []
        if layout_future is not None:
            try:
                layout_seals = layout_future.result()
            except Exception as exc:
                print(f"[MacLayout] PP-DocLayoutV3 future failed: {exc}", flush=True)
                layout_seals = []
            valid_layout_seals = [
                box for box in layout_seals if _is_plausible_seal_box(box, width, height)
            ]
            if valid_layout_seals and seal_categories:
                for box in valid_layout_seals:
                    for echo_cat in seal_categories:
                        results_out.append({**box, "category": echo_cat})
        return _dedupe_boxes(results_out)


service = MacVisualService()
app = FastAPI(title="Mac Visual Features Adapter (YOLOWorld MPS)", version="1.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:3000", "http://127.0.0.1:3000"],
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type", "Authorization"],
)


@app.on_event("startup")
async def startup() -> None:
    await asyncio.to_thread(service.load)


@app.get("/health")
async def health() -> dict[str, Any]:
    is_gpu = service.device in {"mps", "cuda"}
    runtime_mode = "gpu" if (is_gpu or (not service.ready and service.gpu_available)) else "cpu"
    return {
        "status": "ok" if service.ready else "loading",
        "ready": service.ready,
        "model": MODEL_NAME,
        "runtime": "yoloworld-mps",
        "runtime_mode": runtime_mode,
        "gpu_available": service.gpu_available,
        "device": service.device or service.requested_device or "unknown",
        "gpu_only_mode": runtime_mode == "gpu",
        "cpu_fallback_risk": False,
        "max_image_side": DEFAULT_MAX_SIDE,
        "supports_concurrent_pages": True,
        "apple_vision_ready": service.apple_vision_ready,
        "doclayout_seal_ready": service.layout_detector is not None,
        "doc_orientation_ready": service.orientation_classifier is not None
        and bool(getattr(service.orientation_classifier, "ready", False)),
        "signature_ready": service.signature_ready,
    }


@app.get("/v1/models")
async def models() -> dict[str, Any]:
    return {"object": "list", "data": [{"id": MODEL_NAME, "object": "model", "owned_by": "local"}]}


@app.post("/detect")
async def detect(req: DetectRequest) -> dict[str, Any]:
    image = await asyncio.to_thread(_decode_b64_image, req.image_base64)
    raw_categories = [str(item).strip() for item in (req.categories or []) if str(item or "").strip()]
    targets: list[tuple[str, str]] = []
    seen: set[str] = set()
    for raw in raw_categories:
        norm = _normalize_slug(raw)
        if not norm or norm in seen:
            continue
        seen.add(norm)
        targets.append((norm, raw))
    if not targets:
        return {"boxes": [], "elapsed": 0.0, "model": MODEL_NAME}

    start = time.perf_counter()
    async with service.lock:
        boxes = await asyncio.to_thread(
            service._detect_sync,
            image,
            targets,
            req.conf if req.conf is not None else DEFAULT_CONF,
            req.max_image_side or DEFAULT_MAX_SIDE,
            req.features,
        )
    elapsed = time.perf_counter() - start
    print(f"[MacVisual] detect categories={[t[0] for t in targets]} boxes={len(boxes)} elapsed={elapsed:.2f}s", flush=True)
    return {"boxes": boxes, "elapsed": elapsed, "model": MODEL_NAME}


def _free_form_description(prompt: str) -> str:
    """X in a free-form "Locate all X[ in box format][.]" prompt, else "object".

    Linear scan; the old lazy-group regex backtracked polynomially on long
    whitespace runs.
    """
    m = re.search(r"Locate all\s", prompt, flags=re.I)
    if not m:
        return "object"
    line = prompt[m.end():].lstrip().split("\n", 1)[0]
    end = len(line)
    dot = line.find(".")
    if dot >= 0:
        end = dot
    in_box = re.search(r"\sin box format", line, flags=re.I)
    if in_box and in_box.start() < end:
        end = in_box.start()
    return line[:end].strip() or "object"


@app.post("/v1/chat/completions")
async def chat_completions(req: ChatCompletionRequest) -> dict[str, Any]:
    if req.stream:
        raise HTTPException(status_code=400, detail="stream=true is not supported")
    image, prompt = _find_first_user_image_and_text(req.messages)
    allowed_ids = _extract_allowed_type_ids(prompt)
    wants_json = (
        str((req.response_format or {}).get("type") or "") == "json_object"
        or "Schema:" in prompt
        or "Allowed type_id:" in prompt
        or '"objects"' in prompt
    )

    if allowed_ids:
        targets = [(tid, _description_for_type_id(prompt, tid)) for tid in allowed_ids]
    else:
        # Free-form grounding prompt (e.g. warmup_models.py)
        targets = [("object", _free_form_description(prompt))]

    async with service.lock:
        boxes = await asyncio.to_thread(
            service._detect_sync, image, targets, DEFAULT_CONF, DEFAULT_MAX_SIDE, req.features
        )

    if wants_json:
        objects = [
            {
                "type_id": box["category"],
                "label": box["category"],
                "box_2d": [
                    max(0, min(1000, round(float(box["x"]) * 1000))),
                    max(0, min(1000, round(float(box["y"]) * 1000))),
                    max(0, min(1000, round((float(box["x"]) + float(box["width"])) * 1000))),
                    max(0, min(1000, round((float(box["y"]) + float(box["height"])) * 1000))),
                ],
                "confidence": float(box.get("confidence", 0.75)),
                "rule_matched": f"{box['category']}#yoloworld_mps",
                "text": str(box["category"]),
            }
            for box in boxes
        ]
        content = json.dumps({"objects": objects}, ensure_ascii=False, separators=(",", ":"))
    else:
        if boxes:
            parts = []
            for box in boxes:
                x1 = max(0, min(1000, round(float(box["x"]) * 1000)))
                y1 = max(0, min(1000, round(float(box["y"]) * 1000)))
                x2 = max(0, min(1000, round((float(box["x"]) + float(box["width"])) * 1000)))
                y2 = max(0, min(1000, round((float(box["y"]) + float(box["height"])) * 1000)))
                parts.append(f"<ref>{box['category']}</ref><box><{x1}><{y1}><{x2}><{y2}></box>")
            content = "".join(parts)
        else:
            content = "<box>None</box>"

    return {
        "id": f"chatcmpl-macvisual-{int(time.time() * 1000)}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": req.model or MODEL_NAME,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default=DEFAULT_MODEL_PATH)
    parser.add_argument("--device", default=DEFAULT_DEVICE)
    parser.add_argument("--host", default=os.environ.get("LOCATE_ANYTHING_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("LOCATE_ANYTHING_PORT", "8090")))
    args = parser.parse_args()

    service.configure(args.model, args.device)

    import uvicorn

    uvicorn.run(app, host=args.host, port=args.port, workers=1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
