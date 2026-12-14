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
import time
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


def _decode_b64_image(data: str) -> Image.Image:
    raw = str(data or "").strip()
    if raw.lower().startswith("data:") and "," in raw:
        raw = raw.split(",", 1)[1]
    try:
        image_bytes = base64.b64decode(raw, validate=False)
        image = Image.open(BytesIO(image_bytes))
        image = ImageOps.exif_transpose(image)
        if image.mode != "RGB":
            image = image.convert("RGB")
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
        query_match = re.search(r"^\s*Query:\s*(.+)$", block_match.group(0), flags=re.M)
        if query_match and query_match.group(1).strip():
            return query_match.group(1).strip()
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


class ChatCompletionRequest(BaseModel):
    model: str | None = None
    messages: list[dict[str, Any]]
    temperature: float | None = None
    top_p: float | None = None
    max_tokens: int | None = None
    stream: bool | None = False
    response_format: dict[str, Any] | None = None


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
        self.ready = True
        print(f"[MacVisual] ready on device={self.device} half={self._use_half} (cached {len(self._txt_feats_cache)} prompt sets)", flush=True)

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
    ) -> list[dict[str, Any]]:
        """Detect boxes for a list of ``(echo_category, query_text)`` pairs."""
        if self.model is None or not self.ready:
            raise HTTPException(status_code=503, detail="Mac visual model is not ready")

        infer_img = _resize_for_inference(image, max_image_side)
        width, height = infer_img.size
        rgb = np.asarray(infer_img)
        bgr = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)

        results_out: list[dict[str, Any]] = []
        prompt_to_categories: dict[str, list[str]] = {}
        ordered_prompts: list[str] = []

        for echo_cat, query_text in targets:
            if _is_qr_query(query_text) or _is_qr_query(echo_cat):
                for box in _detect_qr_codes(bgr):
                    results_out.append({**box, "category": echo_cat})
            if _is_seal_query(query_text) or _is_seal_query(echo_cat):
                for box in _detect_red_seals(bgr):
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
                        results_out.append(
                            {
                                "x": round(x1, 6),
                                "y": round(y1, 6),
                                "width": round(w, 6),
                                "height": round(h, 6),
                                "category": echo_cat,
                                "confidence": round(float(score), 4),
                            }
                        )

        self._detect_count += 1
        if self._detect_count % 32 == 0:
            self._trim_cache()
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
    }


@app.get("/v1/models")
async def models() -> dict[str, Any]:
    return {"object": "list", "data": [{"id": MODEL_NAME, "object": "model", "owned_by": "local"}]}


@app.post("/detect")
async def detect(req: DetectRequest) -> dict[str, Any]:
    image = _decode_b64_image(req.image_base64)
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
        )
    elapsed = time.perf_counter() - start
    print(f"[MacVisual] detect categories={[t[0] for t in targets]} boxes={len(boxes)} elapsed={elapsed:.2f}s", flush=True)
    return {"boxes": boxes, "elapsed": elapsed, "model": MODEL_NAME}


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
        m = re.search(r"Locate all\s+(.+?)(?:\s+in box format|\.|$)", prompt, flags=re.I)
        desc = m.group(1).strip() if m else "object"
        targets = [("object", desc)]

    async with service.lock:
        boxes = await asyncio.to_thread(service._detect_sync, image, targets, DEFAULT_CONF, DEFAULT_MAX_SIDE)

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
