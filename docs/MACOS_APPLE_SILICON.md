# macOS Apple Silicon (16GB) Local Development Guide

This guide explains how to run the full 5-service stack natively on **macOS Apple Silicon (M1/M2/M3/M4, 16GB unified memory)** without an NVIDIA GPU, while keeping Windows/WSL and Ubuntu/CUDA deployments completely unchanged.

## Architecture & Memory Budget (16GB Safe)

| Service | Port | macOS 16GB Backend | Typical RSS |
|---|---:|---|---:|
| HaS Text NER | `8080` | Homebrew `llama-server` (Metal GPU `-ngl -1 -np 4 -cb -fa on -ctk q8_0 -ctv q8_0`, P-core pinned) + auto-quantized `has_4.0_0.6B.Q8_0.gguf` | ~0.9–1.1 GB |
| OCR | `8082` | Isolated `.venv-ocr`, `backend/scripts/mac_ocr_server.py` (Apple Vision Neural Engine via zero-copy Quartz ImageIO, `MAC_OCR_CONCURRENCY=2`; set `MAC_OCR_BACKEND=paddle` for PaddleOCR CPU) | ~0.12 GB (~1.5 GB w/ Paddle) |
| Visual Features | `8090` | Isolated `.venv-vision`, `backend/scripts/mac_visual_server.py` (YOLOWorld MPS FP16 + cached CLIP embeddings + full-page OpenCV QR/Red-Seal & binding-seal detection) | ~0.45–0.6 GB |
| FastAPI Backend | `8000` | Isolated `.venv`, lightweight `backend/requirements-ci.txt` (async thread-offloaded PyMuPDF + P-core parallel PDF redaction + `IOAccelerator` GPU telemetry) | ~0.2 GB |
| Vite Frontend | `3000` | Native Node + Vite (auto-unlocks 4-page concurrent single-file pipeline when `/health/services` reports `supports_concurrent_pages: true`) | ~0.15 GB |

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
```

## Start & Stop

```bash
# Automatically dispatches to scripts/dev-mac.mjs on darwin
npm run dev

# Stop all 5 services cleanly
npm run stop
```

Once ready, open `http://localhost:3000` and verify `GET http://127.0.0.1:8000/health/services` returns `"all_online": true`.
