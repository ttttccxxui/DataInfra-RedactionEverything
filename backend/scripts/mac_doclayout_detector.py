"""PP-DocLayoutV3 ONNX seal detector for the macOS visual service.

Uses the Apache-2.0 PP-DocLayoutV3 layout model (33M params, 25 layout classes
including ``seal``) exported to ONNX. Runs on CPU via onnxruntime so it does
not contend with the MPS YOLOWorld predictor, and adds semantic seal boxes for
faint, blue or edge seals that the OpenCV red-contour heuristic misses.

The ONNX weights are not committed to the repo. Download them with
``backend/scripts/download_mac_vision_models.py`` or point
``MAC_DOCLAYOUT_MODEL_DIR`` at any directory holding ``PP-DocLayoutV3.onnx``
and its ``.onnx.data`` sidecar.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

DEFAULT_INPUT_SIZE = 800
DEFAULT_SEAL_CONF = 0.5
FALLBACK_SEAL_LABEL_ID = 20
MODEL_FILES = (
    "PP-DocLayoutV3.onnx",
    "PP-DocLayoutV3.onnx.data",
)


def default_model_dir() -> Path:
    """Resolve the DocLayout ONNX model directory.

    ``MAC_DOCLAYOUT_MODEL_DIR`` may be absolute or relative; relative values
    are tried against the backend directory first (``./models/vision/...``),
    then the repository root.
    """
    backend_root = Path(__file__).resolve().parent.parent
    raw = os.environ.get("MAC_DOCLAYOUT_MODEL_DIR", "").strip()
    if raw:
        candidate = Path(raw).expanduser()
        if candidate.is_absolute():
            return candidate
        from_backend = backend_root / candidate
        if from_backend.exists():
            return from_backend
        return backend_root.parent / candidate
    return backend_root / "models" / "vision" / "pp_doclayoutv3"


def _load_seal_label_id(model_dir: Path) -> int:
    config_path = model_dir / "config.json"
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
        id2label = config.get("id2label") or {}
        for raw_id, label in id2label.items():
            if str(label).strip().lower() == "seal":
                return int(raw_id)
    except Exception:
        pass
    return FALLBACK_SEAL_LABEL_ID


def _sigmoid(values: np.ndarray) -> np.ndarray:
    return 1.0 / (1.0 + np.exp(-np.clip(values, -60.0, 60.0)))


def preprocess_image(image: Image.Image, size: int = DEFAULT_INPUT_SIZE) -> np.ndarray:
    """RGB -> 800x800 bicubic (antialias off, matching the HF preprocessor) -> NCHW float32."""
    rgb = image.convert("RGB") if image.mode != "RGB" else image
    arr = np.asarray(rgb)
    if arr.shape[0] != size or arr.shape[1] != size:
        import cv2

        arr = cv2.resize(arr, (size, size), interpolation=cv2.INTER_CUBIC)
    normalized = arr.astype(np.float32) / 255.0
    return np.ascontiguousarray(normalized.transpose(2, 0, 1)[np.newaxis, ...])


def postprocess_seal_boxes(
    logits: np.ndarray,
    pred_boxes: np.ndarray,
    seal_label_id: int = FALLBACK_SEAL_LABEL_ID,
    threshold: float = DEFAULT_SEAL_CONF,
    min_side: float = 0.002,
) -> list[dict[str, Any]]:
    """Convert raw ONNX outputs into normalized top-left seal boxes.

    ``logits`` is ``(1|B, 300, 25)`` and ``pred_boxes`` is
    ``(1|B, 300, 4)`` normalized ``(cx, cy, w, h)`` — mirrors the official
    ``post_process_object_detection`` kept to the class we need.
    """
    logits_arr = np.asarray(logits, dtype=np.float32)
    if logits_arr.ndim == 3:
        logits_arr = logits_arr[0]
    boxes_arr = np.asarray(pred_boxes, dtype=np.float32)
    if boxes_arr.ndim == 3:
        boxes_arr = boxes_arr[0]
    if logits_arr.ndim != 2 or boxes_arr.ndim != 2:
        return []
    num_queries, num_classes = logits_arr.shape
    if seal_label_id < 0 or seal_label_id >= num_classes:
        return []
    if boxes_arr.shape[0] != num_queries or boxes_arr.shape[1] < 4:
        return []

    scores = _sigmoid(logits_arr[:, seal_label_id])
    selected = np.where(scores >= float(threshold))[0]
    results: list[dict[str, Any]] = []
    for query_index in selected:
        score = float(scores[int(query_index)])
        cx, cy, bw, bh = (float(v) for v in boxes_arr[int(query_index), :4])
        half_w = abs(bw) * 0.5
        half_h = abs(bh) * 0.5
        x1 = max(0.0, min(1.0, cx - half_w))
        y1 = max(0.0, min(1.0, cy - half_h))
        x2 = max(0.0, min(1.0, cx + half_w))
        y2 = max(0.0, min(1.0, cy + half_h))
        width = x2 - x1
        height = y2 - y1
        if width <= min_side or height <= min_side:
            continue
        results.append(
            {
                "x": round(x1, 6),
                "y": round(y1, 6),
                "width": round(width, 6),
                "height": round(height, 6),
                "confidence": round(max(0.0, min(1.0, score)), 4),
            }
        )
    results.sort(key=lambda box: float(box["confidence"]), reverse=True)
    return results


class DocLayoutSealDetector:
    def __init__(
        self,
        model_dir: str | os.PathLike[str] | None = None,
        *,
        threshold: float | None = None,
        threads: int | None = None,
    ) -> None:
        self.model_dir = Path(model_dir).expanduser() if model_dir else default_model_dir()
        if threshold is None:
            try:
                threshold = float(os.environ.get("MAC_DOCLAYOUT_SEAL_CONF", str(DEFAULT_SEAL_CONF)))
            except ValueError:
                threshold = DEFAULT_SEAL_CONF
        self.threshold = float(threshold)
        if threads is None:
            raw_threads = os.environ.get("MAC_DOCLAYOUT_THREADS", "").strip()
            try:
                threads = int(raw_threads) if raw_threads else max(1, min(4, (os.cpu_count() or 4) // 2))
            except ValueError:
                threads = max(1, min(4, (os.cpu_count() or 4) // 2))
        self.threads = max(1, int(threads))
        self.ready = False
        self.seal_label_id = FALLBACK_SEAL_LABEL_ID
        self._session: Any = None
        self._input_name = "pixel_values"
        self._input_size = DEFAULT_INPUT_SIZE

    def missing_files(self) -> list[str]:
        return [name for name in MODEL_FILES if not (self.model_dir / name).is_file()]

    def load(self) -> bool:
        missing = self.missing_files()
        if missing:
            print(
                f"[MacLayout] PP-DocLayoutV3 model files missing in {self.model_dir}: "
                f"{', '.join(missing)}; run backend/scripts/download_mac_vision_models.py "
                "(OpenCV seal fallback stays active)",
                flush=True,
            )
            return False
        try:
            import onnxruntime as ort
        except Exception as exc:
            print(f"[MacLayout] onnxruntime unavailable: {exc}; PP-DocLayoutV3 disabled", flush=True)
            return False
        try:
            options = ort.SessionOptions()
            options.intra_op_num_threads = self.threads
            options.inter_op_num_threads = 1
            options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            session = ort.InferenceSession(
                str(self.model_dir / "PP-DocLayoutV3.onnx"),
                sess_options=options,
                providers=["CPUExecutionProvider"],
            )
            self._input_name = session.get_inputs()[0].name
            self.seal_label_id = _load_seal_label_id(self.model_dir)
            self._session = session
            # Warm the session once so the first real page does not pay the cold cost.
            started = time.perf_counter()
            self._run(np.zeros((1, 3, self._input_size, self._input_size), dtype=np.float32))
            print(
                f"[MacLayout] PP-DocLayoutV3 ONNX ready in {time.perf_counter() - started:.2f}s "
                f"(seal_label_id={self.seal_label_id}, threads={self.threads}, threshold={self.threshold})",
                flush=True,
            )
            self.ready = True
            return True
        except Exception as exc:
            print(f"[MacLayout] PP-DocLayoutV3 init failed: {exc}", flush=True)
            self.ready = False
            self._session = None
            return False

    def _run(self, pixel_values: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        logits, pred_boxes = self._session.run(
            ["logits", "pred_boxes"], {self._input_name: pixel_values}
        )
        return logits, pred_boxes

    def detect_seals(self, image: Image.Image) -> list[dict[str, Any]]:
        if not self.ready or self._session is None:
            return []
        pixel_values = preprocess_image(image, self._input_size)
        logits, pred_boxes = self._run(pixel_values)
        return postprocess_seal_boxes(
            logits,
            pred_boxes,
            seal_label_id=self.seal_label_id,
            threshold=self.threshold,
        )
