"""Tests for macOS Apple Silicon (16GB) compatibility and bug fixes."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.core.health_checks import (
    _apply_runtime_contract,
    _has_text_runtime_detail,
    _infer_gpu_provider,
    get_visual_features_runtime_detail,
)
from app.services.hybrid_ner_service import HybridNERService


def test_infer_gpu_provider_supports_metal_and_mps() -> None:
    assert _infer_gpu_provider("metal") == "metal"
    assert _infer_gpu_provider("mps") == "metal"
    assert _infer_gpu_provider("cuda") == "cuda"
    assert _infer_gpu_provider("CUDA0") == "cuda"
    assert _infer_gpu_provider("vulkan") == "vulkan"


def test_apply_runtime_contract_recognizes_mps_and_metal_as_gpu() -> None:
    detail_mps = {"device": "mps", "gpu_available": True}
    _apply_runtime_contract(detail_mps, service_kind="visual_features")
    assert detail_mps["runtime_mode"] == "gpu"
    assert detail_mps["cpu_fallback_risk"] is False

    detail_metal = {"device": "metal", "gpu_available": True}
    _apply_runtime_contract(detail_metal, service_kind="model")
    assert detail_metal["runtime_mode"] == "gpu"
    assert detail_metal["cpu_fallback_risk"] is False


def test_has_and_visual_runtime_expectation_metal_vs_cuda(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HAS_TEXT_RUNTIME", "llamacpp")
    monkeypatch.setenv("HAS_TEXT_DEVICE", "metal")
    monkeypatch.setenv("HAS_TEXT_GPU_PROVIDER", "metal")
    monkeypatch.setenv("HAS_TEXT_N_GPU_LAYERS", "-1")
    has_detail = _has_text_runtime_detail()
    assert has_detail["runtime_mode"] == "gpu"
    assert has_detail["gpu_provider"] == "metal"
    assert has_detail["runtime_expectation"] == "metal-gpu"
    assert has_detail["cpu_fallback_risk"] is False

    monkeypatch.setenv("LOCATE_ANYTHING_DEVICE", "mps")
    visual_detail = get_visual_features_runtime_detail()
    assert visual_detail["gpu_provider"] == "metal"
    assert visual_detail["runtime_expectation"] == "metal-gpu"

    monkeypatch.setenv("LOCATE_ANYTHING_DEVICE", "cuda")
    visual_cuda = get_visual_features_runtime_detail()
    assert visual_cuda["gpu_provider"] == "cuda"
    assert visual_cuda["runtime_expectation"] == "cuda-gpu"


def test_ocr_server_allow_cpu_health_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    import scripts.ocr_server as ocr_server

    monkeypatch.setattr(ocr_server, "_ready", True)
    monkeypatch.setattr(ocr_server, "_paddle_device", "cpu")
    monkeypatch.setenv("OCR_ALLOW_CPU", "1")
    health_cpu_allowed = asyncio.run(ocr_server.health())
    assert health_cpu_allowed["gpu_only_mode"] is False
    assert health_cpu_allowed["cpu_fallback_risk"] is False

    monkeypatch.setenv("OCR_ALLOW_CPU", "0")
    health_gpu_only = asyncio.run(ocr_server.health())
    assert health_gpu_only["gpu_only_mode"] is True
    assert health_gpu_only["cpu_fallback_risk"] is True


def test_hybrid_ner_propagate_handles_none_confidence() -> None:
    service = HybridNERService()
    text = "甲方：张三，代理人：张三。"
    source = SimpleNamespace(
        id="has_0",
        text="张三",
        type="PERSON",
        start=3,
        end=5,
        page=1,
        confidence=None,
        source="has",
        coref_id=None,
    )
    propagated = service._propagate_confirmed_semantic_mentions([source], text)
    assert len(propagated) == 1
    assert propagated[0].text == "张三"
    assert propagated[0].start == 10
    assert propagated[0].end == 12
    assert propagated[0].confidence == 0.9


def test_locate_anything_server_importable_from_backend_root() -> None:
    import scripts.locate_anything_server as la_server

    assert callable(la_server.health)
    assert callable(la_server.detect)


def test_apple_silicon_gpu_memory_query(monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    from app.core import gpu_memory

    # Non-darwin must immediately return None without spawning subprocesses
    monkeypatch.setattr(gpu_memory.sys, "platform", "linux")
    assert gpu_memory._query_gpu_memory_apple_silicon() is None

    # Darwin parses IOAccelerator + hw.memsize accurately
    monkeypatch.setattr(gpu_memory.sys, "platform", "darwin")

    def fake_run(cmd, **_kwargs):
        if cmd[0] == "ioreg":
            return SimpleNamespace(
                returncode=0,
                stdout='"PerformanceStatistics" = {"Alloc system memory"=4294967296,"In use system memory"=2147483648}',
            )
        if cmd[0] == "sysctl":
            return SimpleNamespace(returncode=0, stdout="8589934592\n")
        return SimpleNamespace(returncode=1, stdout="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    mem = gpu_memory._query_gpu_memory_apple_silicon()
    assert mem == {"used_mb": 2048, "total_mb": 8192}


def test_mac_ocr_server_rect_conversion_and_health(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    import scripts.mac_ocr_server as mac_ocr

    x, y, w, h = mac_ocr.vision_rect_to_top_left(0.1, 0.2, 0.5, 0.1)
    assert x == pytest.approx(0.1)
    assert y == pytest.approx(0.7)
    assert w == pytest.approx(0.5)
    assert h == pytest.approx(0.1)

    monkeypatch.setattr(mac_ocr, "_ready", True)
    health = asyncio.run(mac_ocr.health())
    assert health["status"] == "online"
    assert health["runtime"] == "apple-vision"
    assert health["runtime_mode"] == "gpu"
    assert health["gpu_available"] is True
    assert health["cpu_fallback_risk"] is False
    assert health["structure_ready"] is True


def test_mac_visual_imgsz_bucketing() -> None:
    import scripts.mac_visual_server as mac_visual

    assert mac_visual.MacVisualService._bucket_imgsz(600, 480) == 640
    assert mac_visual.MacVisualService._bucket_imgsz(876, 620) == 896
    assert mac_visual.MacVisualService._bucket_imgsz(1240, 1753) == 1024


def test_mac_visual_detects_narrow_edge_binding_seal_and_health_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    import numpy as np

    import scripts.mac_visual_server as mac_visual

    # Narrow 22x180 red binding-seal sliver touching right edge of 1240x1753 page
    bgr = np.full((1753, 1240, 3), 255, dtype=np.uint8)
    bgr[700:880, 1218:1224] = (30, 30, 220)
    bgr[700:712, 1218:1240] = (30, 30, 220)
    bgr[868:880, 1218:1240] = (30, 30, 220)
    seals = mac_visual._detect_red_seals(bgr)
    assert len(seals) == 1
    assert seals[0]["x"] > 0.95

    monkeypatch.setattr(mac_visual.service, "ready", True)
    monkeypatch.setattr(mac_visual.service, "device", "mps")
    monkeypatch.setattr(mac_visual.service, "gpu_available", True)
    health = asyncio.run(mac_visual.health())
    assert health["supports_concurrent_pages"] is True


def test_smart_residual_gate_keeps_partial_blocks_and_skips_unanchored() -> None:
    from app.services.vision.has_text_analysis import _block_residual_ink

    # Multi-column block with one anchored value and one unexplained sibling value -> MUST keep
    # IDs are masked placeholders (区划+生日保留 18 位形状, 顺序码与校验位打星) — never real numbers.
    two_col = "身份证号码11010119900307****配偶32010219920512****"
    assert _block_residual_ink(two_col, ["11010119900307****"], include_unanchored=False) is not None
    # Unanchored boilerplate sentence -> skipped when include_unanchored=False, kept when True
    boilerplate = "本合同自双方签字盖章之日起生效"
    assert _block_residual_ink(boilerplate, ["11010119900307****"], include_unanchored=False) is None
    assert _block_residual_ink(boilerplate, ["11010119900307****"], include_unanchored=True) == boilerplate


def test_tile_retry_excluded_slugs_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.vision import locate_grounding

    monkeypatch.setattr(
        locate_grounding.settings,
        "VISUAL_TILE_RETRY_EXCLUDE_SLUGS",
        "official_seal, qr-code",
        raising=False,
    )
    excluded = locate_grounding._tile_retry_excluded_slugs()
    assert excluded == {"official_seal", "qr_code"}
