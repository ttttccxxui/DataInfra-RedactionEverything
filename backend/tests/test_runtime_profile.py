"""Runtime recognition mode presets, main-equivalent default and persistence."""
from __future__ import annotations

import pytest

from app.core.config import settings
from app.services import runtime_profile_service as rp

_FAST_SIDECAR_FEATURES = {
    "doclayout_seal": False,
    "signature_model": False,
    "card_docseg": False,
    "orientation": False,
    "face_vision": False,
    "barcode_vision": False,
}
_ALL_ON_SIDECAR_FEATURES = {key: True for key in _FAST_SIDECAR_FEATURES}


@pytest.fixture()
def profile_store(tmp_path, monkeypatch):
    path = tmp_path / "runtime_settings.json"
    monkeypatch.setattr(settings, "RUNTIME_SETTINGS_STORE_PATH", str(path))
    monkeypatch.setattr(settings, "VISUAL_TILE_RETRY", True)
    monkeypatch.setattr(settings, "VISUAL_TILE_RETRY_EXCLUDE_SLUGS", "official_seal")
    monkeypatch.setattr(settings, "HAS_VISION_SMART_RESIDUAL_GATE", False)
    monkeypatch.setattr(settings, "VISUAL_EDGE_SEAL_REFINE", False)
    return path


def test_default_mode_matches_main_and_follows_env(profile_store, monkeypatch):
    assert rp.get_configured_mode() is None
    assert rp.get_mode() == "fast"
    assert rp.get_sidecar_features() == _FAST_SIDECAR_FEATURES
    assert rp.effective_flag("visual_tile_retry") is True
    assert rp.effective_tile_retry_excluded_slugs() == "official_seal"
    assert rp.effective_flag("has_vision_smart_residual_gate") is False
    assert rp.effective_flag("visual_edge_seal_refine") is False

    monkeypatch.setattr(settings, "HAS_VISION_SMART_RESIDUAL_GATE", True)
    assert rp.effective_flag("has_vision_smart_residual_gate") is True

    state = rp.describe_state()
    assert state["mode"] == "fast"
    assert state["configured"] is False


def test_mode_presets_override_env_and_persist(profile_store):
    rp.set_mode("fast")
    assert rp.get_mode() == "fast"
    assert rp.get_configured_mode() == "fast"
    assert rp.get_sidecar_features() == _FAST_SIDECAR_FEATURES
    assert rp.effective_flag("visual_tile_retry") is True
    assert rp.effective_tile_retry_excluded_slugs() == "official_seal"
    assert rp.effective_flag("has_vision_smart_residual_gate") is False
    assert rp.effective_flag("visual_edge_seal_refine") is False
    state = rp.describe_state()
    assert state["mode"] == "fast"
    assert state["configured"] is True
    assert state["updated_at"]

    rp.set_mode("balanced")
    assert rp.get_mode() == "balanced"
    assert rp.get_sidecar_features() == _ALL_ON_SIDECAR_FEATURES
    assert rp.effective_flag("visual_tile_retry") is True
    assert rp.effective_tile_retry_excluded_slugs() == "official_seal"
    assert rp.effective_flag("has_vision_smart_residual_gate") is False
    assert rp.effective_flag("visual_edge_seal_refine") is False

    rp.set_mode("accurate")
    assert rp.get_mode() == "accurate"
    assert rp.get_sidecar_features() == _ALL_ON_SIDECAR_FEATURES
    assert rp.effective_flag("visual_tile_retry") is True
    assert rp.effective_tile_retry_excluded_slugs() == ""
    assert rp.effective_flag("has_vision_smart_residual_gate") is False
    assert rp.effective_flag("visual_edge_seal_refine") is True
    assert profile_store.is_file()


def test_invalid_mode_rejected(profile_store):
    with pytest.raises(ValueError):
        rp.set_mode("turbo")
    assert rp.get_configured_mode() is None
    assert rp.get_mode() == "fast"
