# macOS Apple Silicon (16GB) Local Development Guide

This guide explains how to run the full 5-service stack natively on **macOS Apple Silicon (M1/M2/M3/M4, 16GB unified memory)** without an NVIDIA GPU, while keeping Windows/WSL and Ubuntu/CUDA deployments completely unchanged.

## Architecture & Memory Budget (16GB Safe)

| Service | Port | macOS 16GB Backend | Typical RSS |
|---|---:|---|---:|
| HaS Text NER | `8080` | Homebrew `llama-server` (Metal GPU `-ngl -1`) + `has_4.0_0.6B.gguf` | ~1.5–2.0 GB |
| OCR | `8082` | Isolated `.venv-ocr`, `backend/scripts/mac_ocr_server.py` (Apple Vision Neural Engine / Metal GPU by default; set `MAC_OCR_BACKEND=paddle` to use PaddleOCR CPU) | ~0.15 GB (~1.5 GB w/ Paddle) |
| Visual Features | `8090` | Isolated `.venv-vision`, `backend/scripts/mac_visual_server.py` (YOLOWorld MPS with cached CLIP embeddings + OpenCV QR/Red-Seal) | ~0.5–0.7 GB |
| FastAPI Backend | `8000` | Isolated `.venv`, lightweight `backend/requirements-ci.txt` (includes `IOAccelerator` GPU memory telemetry on macOS) | ~0.2 GB |
| Vite Frontend | `3000` | Native Node + Vite | ~0.15 GB |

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
