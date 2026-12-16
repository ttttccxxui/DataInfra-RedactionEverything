"""PP-LCNet document orientation classifier for the macOS visual sidecar.

Model: PaddlePaddle/PP-LCNet_x1_0_doc_ori_onnx (Apache-2.0, ~6.5 MB).
Predicts the counter-clockwise rotation (0/90/180/270 degrees) needed to make a
document or ID photo upright. Runs on CPU via onnxruntime (~10 ms/image).
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

DEFAULT_INPUT_SIZE = 224
DEFAULT_MIN_CONF = 0.35
LABEL_ANGLES = (0, 90, 180, 270)
_MEAN = np.array([0.485, 0.456, 0.406], dtype=np.float32)
_STD = np.array([0.229, 0.224, 0.225], dtype=np.float32)


def default_model_dir() -> Path:
    backend_root = Path(__file__).resolve().parent.parent
    raw = os.environ.get("MAC_DOC_ORIENTATION_MODEL_DIR", "").strip()
    if raw:
        candidate = Path(raw).expanduser()
        if candidate.is_absolute():
            return candidate
        from_backend = backend_root / candidate
        if from_backend.exists():
            return from_backend
        return backend_root.parent / candidate
    return backend_root / "models" / "vision" / "doc_orientation"


def preprocess_orientation_image(image: Image.Image, size: int = DEFAULT_INPUT_SIZE) -> np.ndarray:
    """Resize short side to 256, center-crop 224, ImageNet-normalize, NCHW float32."""
    import cv2

    rgb = image.convert("RGB") if image.mode != "RGB" else image
    arr = np.asarray(rgb)
    height, width = arr.shape[:2]
    if height <= 0 or width <= 0:
        raise ValueError("empty image")
    scale = 256.0 / float(min(height, width))
    new_w = max(1, int(round(width * scale)))
    new_h = max(1, int(round(height * scale)))
    resized = cv2.resize(arr, (new_w, new_h), interpolation=cv2.INTER_LINEAR)
    left = max(0, (new_w - size) // 2)
    top = max(0, (new_h - size) // 2)
    crop = resized[top : top + size, left : left + size]
    if crop.shape[0] < size or crop.shape[1] < size:
        padded = np.zeros((size, size, 3), dtype=np.uint8)
        padded[: crop.shape[0], : crop.shape[1]] = crop
        crop = padded
    normalized = crop.astype(np.float32) / 255.0
    normalized = (normalized - _MEAN) / _STD
    return np.ascontiguousarray(normalized.transpose(2, 0, 1)[np.newaxis, ...])


def rotation_from_scores(scores: Any, min_conf: float = DEFAULT_MIN_CONF) -> tuple[int, float]:
    """Softmax four class logits -> (CCW correction angle, confidence)."""
    arr = np.asarray(scores, dtype=np.float32).reshape(-1)
    if arr.size < len(LABEL_ANGLES):
        return 0, 0.0
    arr = arr[: len(LABEL_ANGLES)]
    shifted = arr - float(arr.max())
    exp = np.exp(shifted)
    probs = exp / float(exp.sum())
    index = int(np.argmax(probs))
    confidence = float(probs[index])
    if confidence < float(min_conf):
        return 0, confidence
    return int(LABEL_ANGLES[index]), confidence


class DocOrientationClassifier:
    def __init__(
        self,
        model_dir: str | os.PathLike[str] | None = None,
        *,
        threads: int | None = None,
        min_conf: float | None = None,
    ) -> None:
        self.model_dir = Path(model_dir).expanduser() if model_dir else default_model_dir()
        if threads is None:
            raw_threads = os.environ.get("MAC_DOC_ORIENTATION_THREADS", "").strip()
            try:
                threads = int(raw_threads) if raw_threads else max(1, min(2, (os.cpu_count() or 2) // 2))
            except ValueError:
                threads = 1
        self.threads = max(1, int(threads))
        if min_conf is None:
            try:
                min_conf = float(os.environ.get("MAC_DOC_ORIENTATION_MIN_CONF", str(DEFAULT_MIN_CONF)))
            except ValueError:
                min_conf = DEFAULT_MIN_CONF
        self.min_conf = float(min_conf)
        self.ready = False
        self._session: Any = None
        self._input_name = "x"

    def load(self) -> bool:
        model_path = self.model_dir / "inference.onnx"
        if not model_path.is_file():
            print(
                f"[MacOrient] PP-LCNet doc orientation model missing at {model_path}; "
                "run backend/scripts/download_mac_vision_models.py (auto-rotation disabled)",
                flush=True,
            )
            return False
        try:
            import onnxruntime as ort
        except Exception as exc:
            print(f"[MacOrient] onnxruntime unavailable: {exc}; auto-rotation disabled", flush=True)
            return False
        try:
            options = ort.SessionOptions()
            options.intra_op_num_threads = self.threads
            options.inter_op_num_threads = 1
            options.log_severity_level = 3
            options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            session = ort.InferenceSession(
                str(model_path),
                sess_options=options,
                providers=["CPUExecutionProvider"],
            )
            self._input_name = session.get_inputs()[0].name
            session.run(None, {self._input_name: np.zeros((1, 3, DEFAULT_INPUT_SIZE, DEFAULT_INPUT_SIZE), dtype=np.float32)})
            self._session = session
            self.ready = True
            print(
                f"[MacOrient] PP-LCNet doc orientation ready (min_conf={self.min_conf}, threads={self.threads})",
                flush=True,
            )
            return True
        except Exception as exc:
            print(f"[MacOrient] PP-LCNet doc orientation init failed: {exc}", flush=True)
            self.ready = False
            self._session = None
            return False

    def predict_rotation(self, image: Image.Image) -> tuple[int, float]:
        if not self.ready or self._session is None:
            return 0, 0.0
        pixel_values = preprocess_orientation_image(image, DEFAULT_INPUT_SIZE)
        output = self._session.run(None, {self._input_name: pixel_values})[0]
        return rotation_from_scores(output, self.min_conf)
