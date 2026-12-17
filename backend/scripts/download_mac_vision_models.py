"""Download optional macOS visual sidecar models.

All weights are Apache-2.0 (PP-DocLayoutV3, PP-LCNet doc orientation) or the
author-declared MIT signature model; none are committed to the repository.

Usage:
    python backend/scripts/download_mac_vision_models.py
    HF_ENDPOINT=https://hf-mirror.com python backend/scripts/download_mac_vision_models.py
"""

from __future__ import annotations

import argparse
import os
import sys
import urllib.request
from pathlib import Path

ENDPOINTS = ("https://huggingface.co", "https://hf-mirror.com")

DOCLAYOUT_REPO = "Bei0001/PP-DocLayoutV3-ONNX"
ORIENTATION_REPO = "PaddlePaddle/PP-LCNet_x1_0_doc_ori_onnx"
SIGNATURE_REPO = "liberty666/yolo11n-chinese-signature"

# (bucket, repo_id, remote_name, local_name, min_bytes)
MODEL_FILES = (
    ("doclayout", DOCLAYOUT_REPO, "config.json", "config.json", 100),
    ("doclayout", DOCLAYOUT_REPO, "preprocessor_config.json", "preprocessor_config.json", 100),
    ("doclayout", DOCLAYOUT_REPO, "inference.yml", "inference.yml", 100),
    ("doclayout", DOCLAYOUT_REPO, "PP-DocLayoutV3.onnx", "PP-DocLayoutV3.onnx", 1_000_000),
    ("doclayout", DOCLAYOUT_REPO, "PP-DocLayoutV3.onnx.data", "PP-DocLayoutV3.onnx.data", 10_000_000),
    ("orientation", ORIENTATION_REPO, "inference.onnx", "inference.onnx", 1_000_000),
    ("orientation", ORIENTATION_REPO, "inference.yml", "inference.yml", 100),
    ("signature", SIGNATURE_REPO, "best.pt", "signature_yolo11n.pt", 1_000_000),
)


def _backend_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _resolve(raw: str, default_rel: str) -> Path:
    value = (raw or default_rel).strip()
    candidate = Path(value).expanduser()
    return candidate if candidate.is_absolute() else _backend_root() / candidate


def _target_for(bucket: str, local_name: str, vision_dir: Path | None) -> Path:
    if bucket == "doclayout":
        base = vision_dir or _resolve(os.environ.get("MAC_DOCLAYOUT_MODEL_DIR", ""), "models/vision/pp_doclayoutv3")
        return base / local_name
    if bucket == "orientation":
        base = _resolve(os.environ.get("MAC_DOC_ORIENTATION_MODEL_DIR", ""), "models/vision/doc_orientation")
        return base / local_name
    return _resolve(os.environ.get("MAC_SIGNATURE_MODEL_PATH", ""), "models/vision/signature_yolo11n.pt")


def _download(url: str, dest: Path, timeout: float = 300.0) -> int:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    written = 0
    with urllib.request.urlopen(req, timeout=timeout) as resp, dest.open("wb") as fh:
        while True:
            chunk = resp.read(1 << 20)
            if not chunk:
                break
            fh.write(chunk)
            written += len(chunk)
    return written


def main() -> int:
    parser = argparse.ArgumentParser(description="Download optional macOS visual sidecar models.")
    parser.add_argument("--model-dir", default=None, help="Override PP-DocLayoutV3 model directory")
    parser.add_argument("--force", action="store_true", help="Re-download files that already exist")
    args = parser.parse_args()
    vision_dir = Path(args.model_dir).expanduser() if args.model_dir else None

    endpoint = os.environ.get("HF_ENDPOINT", "").strip().rstrip("/")
    endpoints = [endpoint] if endpoint else list(ENDPOINTS)
    failed = 0
    for bucket, repo_id, remote_name, local_name, min_bytes in MODEL_FILES:
        dest = _target_for(bucket, local_name, vision_dir)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.is_file() and dest.stat().st_size >= min_bytes and not args.force:
            print(f"[skip] {bucket}/{local_name} ({dest.stat().st_size / 1e6:.1f} MB)")
            continue
        part = dest.with_name(dest.name + ".part")
        last_error: Exception | None = None
        for base in endpoints:
            url = f"{base}/{repo_id}/resolve/main/{remote_name}"
            print(f"[download] {bucket}/{local_name} <- {base}", flush=True)
            try:
                size = _download(url, part)
                if size < min_bytes:
                    raise RuntimeError(f"unexpectedly small file: {size} bytes")
                part.replace(dest)
                print(f"[done] {bucket}/{local_name} ({size / 1e6:.1f} MB)", flush=True)
                last_error = None
                break
            except Exception as exc:
                last_error = exc
                print(f"[warn] {base} failed: {exc}", flush=True)
                try:
                    part.unlink(missing_ok=True)
                except OSError:
                    pass
        if last_error is not None:
            print(f"[error] could not download {bucket}/{local_name}: {last_error}", file=sys.stderr)
            failed += 1
    if failed:
        print(f"[error] {failed} file(s) failed to download", file=sys.stderr)
        return 1
    print("[ok] optional macOS visual models ready")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
