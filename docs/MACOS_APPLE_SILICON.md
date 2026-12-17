# macOS Apple Silicon (16GB) Local Development Guide

This guide explains how to run the full 5-service stack natively on **macOS Apple Silicon (M1/M2/M3/M4, 16GB unified memory)** without an NVIDIA GPU, while keeping Windows/WSL and Ubuntu/CUDA deployments completely unchanged.

## Architecture & Memory Budget (16GB Safe)

| Service | Port | macOS 16GB Backend | Typical RSS |
|---|---:|---|---:|
| HaS Text NER | `8080` | Homebrew `llama-server` (Metal GPU `-ngl -1 -np 4 -cb -fa on -ctk q8_0 -ctv q8_0`, P-core pinned) + auto-quantized `has_4.0_0.6B.Q8_0.gguf` | ~0.9–1.1 GB |
| OCR | `8082` | Isolated `.venv-ocr`, `backend/scripts/mac_ocr_server.py` (Apple Vision Neural Engine via zero-copy Quartz ImageIO, `MAC_OCR_CONCURRENCY=2`; set `MAC_OCR_BACKEND=paddle` for PaddleOCR CPU) | ~0.12 GB (~1.5 GB w/ Paddle) |
| Visual Features | `8090` | Isolated `.venv-vision`, `backend/scripts/mac_visual_server.py` (YOLOWorld MPS FP16 + cached CLIP embeddings + Apple Vision faces/QR-barcodes + PP-DocLayoutV3 ONNX `seal` boxes + full-page OpenCV QR/Red-Seal & binding-seal detection) | ~0.45–0.6 GB (+~0.2 GB with DocLayout ONNX) |
| FastAPI Backend | `8000` | Isolated `.venv`, lightweight `backend/requirements-ci.txt` (async thread-offloaded PyMuPDF + P-core parallel PDF redaction + `IOAccelerator` GPU telemetry) | ~0.2 GB |
| Vite Frontend | `3000` | Native Node + Vite (auto-unlocks up to 6-page concurrent single-file pipeline when `/health/services` reports `supports_concurrent_pages: true`) | ~0.15 GB |

## Apple Silicon Performance Benchmarks (M1 Pro 8-Core / 14-Core GPU / 16GB)

Measured on a real 10-page scanned PDF (`1240×1753`, 9 text NER types + `official_seal` + `signature`, 100% cold caches):

| Profile | 10-Page Wall-Clock | Effective Speed | 3-Service RSS | Notes |
|---|---:|---:|---:|---|
| PaddleOCR CPU + serial F16 | ~450–850s | 45–85 s/page | ~3.94 GB | Initial Mac bring-up |
| Apple Vision + serial F16 (`B=1`) | 40.78s | 4.08 s/page | ~2.38 GB | Single-page serial, 14 visual calls/page |
| **Apple Silicon Turbo (`Q8_0`, `B=4`, full residual)** | **15.94s** | **1.59 s/page** | **~1.64 GB** | **Default: 0 recall loss, 2.56× faster** |
| Apple Silicon Ultra (`HAS_VISION_SMART_RESIDUAL_GATE=true`) | **9.12s** | **0.91 s/page** | ~1.59–1.99 GB | Opt-in fast mode (skips unanchored residual pass on short pages) |
| Parallel 6-P-Core Scanned PDF Redaction (10 pages, 80 boxes) | **0.82s** | 0.08 s/page | — | Multi-core PyMuPDF rasterize + mosaic |

> On 32GB+ Apple Silicon Macs, you may optionally run `LocateAnything-3B` with `LOCATE_ANYTHING_DEVICE=mps` via `backend/scripts/locate_anything_server.py`. On 16GB Macs, use `mac_visual_server.py` (default in `scripts/dev-mac.mjs`) to avoid heavy swap thrashing.

### Apple Silicon Turbo 无损 CPU / 事件循环优化

在保持 OCR、NER、视觉检测输出不变的前提下，进一步去掉主进程与 sidecar 的重复图像工作：

- **PDF 原始 PNG 直通 OCR**：PyMuPDF 渲染出的 8-bit RGB 无 EXIF/色彩元数据 PNG 直接发送给 Apple Vision OCR，不再由 Pillow 重编码；实测每页省 ~25ms 编码、请求体由 283KB 降到 217KB，OCR 框与重编码路径逐框一致。
- **图像准备 EXIF 快路径**：PNG/JPEG 无 EXIF 时不调用 `getexif()` 触发整页解码；视觉后处理只裁剪印章/指纹候选框做色度统计（整页 solid-fill 检测 45.6ms → 5.2ms/页），并移到 worker 线程执行。
- **视觉主循环减负**：tile 解码/裁剪/JPEG 编码与后处理全部 `to_thread`；`mac_visual_server.py` 仅在二维码/红章查询时才构造 BGR 副本，签名 tile 不再重复整页解码。
- **默认页并发 4 → 6**（`.env.mac.example` / `scripts/dev-mac.mjs`）：6 页在飞可提前完成 OCR/视觉预取，让 4 个 llama-server slot 持续满载。10 页实测 c4 均值 9.65s、c6 均值 8.22s（约 15% 提升，视觉框与基线完全一致）；如本机 `.env` 仍写死 `BATCH_RECOGNITION_PAGE_CONCURRENCY=4`，可改为 `6` 生效。

> 以上微基准在存在其他应用负载的 M1 Pro 上测得；整栈 wall-clock 会随系统负载波动，请以同机交替重复测试为准。

## Prerequisites

1. Install Homebrew dependencies:
   ```bash
   brew install llama.cpp uv
   ```
2. Ensure Python 3.11 and Node.js are installed.

## One-Time Setup

```bash
# 1. Copy macOS environment template
cp .env.mac.example .env

# 2. Create 3 isolated Python 3.11 environments (avoids Paddle/Torch dependency conflicts)
uv venv --python 3.11 .venv
uv pip install --python .venv/bin/python -r backend/requirements-ci.txt

uv venv --python 3.11 .venv-ocr
uv pip install --python .venv-ocr/bin/python -r backend/requirements-mac-ocr.txt

uv venv --python 3.11 .venv-vision
uv pip install --python .venv-vision/bin/python -r backend/requirements-mac-vision.txt

# 3. Install frontend dependencies
npm --prefix frontend install

# 4. Download HaS 4.0 0.6B GGUF model
mkdir -p backend/models/has backend/models/vision
curl -fL -o backend/models/has/has_4.0_0.6B.gguf \
  https://huggingface.co/xuanwulab/HaS_4.0_0.6B_GGUF/resolve/main/has_4.0_0.6B.gguf
# (In mainland China, replace huggingface.co with hf-mirror.com)

# 5. Optional macOS visual models (~150 MB total, auto-download; Apache-2.0 / MIT):
#    PP-DocLayoutV3 seal layout + PP-LCNet doc orientation + YOLO11n signature detector.
#    Missing pieces are skipped gracefully (OpenCV/YOLOWorld fallbacks stay active).
python backend/scripts/download_mac_vision_models.py
```

Visual features now combine several detectors behind the same `/detect` contract:
YOLOWorld-MPS for the 22 open-vocabulary prompts, Apple Vision for faces, QR/barcodes and
document/card segmentation (ID cards & bank cards), PP-DocLayoutV3 ONNX as the primary
`seal` detector (with OpenCV only supplementing edge/binding seals and UI red-rectangle false
positives filtered out), PP-LCNet ONNX for auto-rotating sideways/upside-down documents, and a
YOLO11n handwritten signature detector. Disable individual pieces with
`MAC_VISION_FACE_ENABLED=0`, `MAC_VISION_BARCODE_ENABLED=0`, `MAC_VISION_DOCSEG_ENABLED=0`,
`MAC_DOCLAYOUT_SEAL_ENABLED=0`, `MAC_DOC_ORIENTATION_ENABLED=0`, `MAC_SIGNATURE_ENABLED=0`.
Tile-retried signature boxes below 0.5 confidence are dropped (they were false hits on chat/ID crops);
real tile-recovered signatures scored >=0.58.

For an existing Mac checkout, refresh the visual venv and fetch the optional DocLayout weights
before restarting the stack:

```bash
uv pip install --python .venv-vision/bin/python -r backend/requirements-mac-vision.txt
python backend/scripts/download_mac_vision_models.py
```

## Start & Stop

```bash
# Automatically dispatches to scripts/dev-mac.mjs on darwin
npm run dev

# Stop all 5 services cleanly
npm run stop
```

Once ready, open `http://localhost:3000` and verify `GET http://127.0.0.1:8000/health/services` returns `"all_online": true`.
