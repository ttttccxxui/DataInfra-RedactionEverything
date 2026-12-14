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
