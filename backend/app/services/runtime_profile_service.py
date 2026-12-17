"""Recognition speed/recall profile stored by the system settings UI.

Three presets control optional detection stages. The default mode is ``fast``,
which mirrors the pre-branch (main) configuration: only the original
YOLOWorld/OpenCV chain runs and backend flags follow the deployment ``.env``.
An explicit selection is persisted to ``RUNTIME_SETTINGS_STORE_PATH``.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from typing import Any

from app.core.config import settings
from app.core.persistence import load_json, save_json
from app.core.tenant_config import store_lock

MODE_FAST = "fast"
MODE_BALANCED = "balanced"
MODE_ACCURATE = "accurate"
DEFAULT_MODE = MODE_FAST
RECOGNITION_MODES = (MODE_FAST, MODE_BALANCED, MODE_ACCURATE)

_ALL_NEW_VISUAL_FEATURES_ON = {
    "doclayout_seal": True,
    "signature_model": True,
    "card_docseg": True,
    "orientation": True,
    "face_vision": True,
    "barcode_vision": True,
}

_MODE_PRESETS: dict[str, dict[str, Any]] = {
    # Main-equivalent: disable every detector added on this branch and leave
    # backend flags to the existing .env configuration.
    MODE_FAST: {
        "sidecar_features": {
            "doclayout_seal": False,
            "signature_model": False,
            "card_docseg": False,
            "orientation": False,
            "face_vision": False,
            "barcode_vision": False,
        },
        "visual_tile_retry": None,
        "visual_tile_retry_exclude_slugs": None,
        "has_vision_smart_residual_gate": None,
        "visual_edge_seal_refine": None,
    },
    MODE_BALANCED: {
        "sidecar_features": dict(_ALL_NEW_VISUAL_FEATURES_ON),
        "visual_tile_retry": True,
        "visual_tile_retry_exclude_slugs": None,
        "has_vision_smart_residual_gate": False,
        "visual_edge_seal_refine": None,
    },
    MODE_ACCURATE: {
        "sidecar_features": dict(_ALL_NEW_VISUAL_FEATURES_ON),
        "visual_tile_retry": True,
        "visual_tile_retry_exclude_slugs": "",
        "has_vision_smart_residual_gate": False,
        "visual_edge_seal_refine": True,
    },
}

_ENV_FLAG_DEFAULTS = {
    "visual_tile_retry": ("VISUAL_TILE_RETRY", True),
    "has_vision_smart_residual_gate": ("HAS_VISION_SMART_RESIDUAL_GATE", False),
    "visual_edge_seal_refine": ("VISUAL_EDGE_SEAL_REFINE", True),
}

_cache_key: tuple[str, int, int] | None = None
_cache_state: dict[str, Any] = {}


def _store_path() -> str:
    return settings.RUNTIME_SETTINGS_STORE_PATH


def _load_state() -> dict[str, Any]:
    global _cache_key, _cache_state
    path = _store_path()
    try:
        stat = os.stat(path)
    except OSError:
        return {}
    key = (path, stat.st_mtime_ns, stat.st_size)
    if key == _cache_key:
        return _cache_state
    raw = load_json(path, default={})
    state = raw if isinstance(raw, dict) else {}
    _cache_key = key
    _cache_state = state
    return state


def get_configured_mode() -> str | None:
    mode = _load_state().get("recognition_mode")
    if isinstance(mode, str) and mode in _MODE_PRESETS:
        return mode
    return None


def get_mode() -> str:
    return get_configured_mode() or DEFAULT_MODE


def set_mode(mode: str) -> str:
    global _cache_key, _cache_state
    if mode not in _MODE_PRESETS:
        raise ValueError(f"unknown recognition mode: {mode}")
    path = _store_path()
    with store_lock(path):
        save_json(
            path,
            {
                "recognition_mode": mode,
                "updated_at": datetime.now(UTC).isoformat(),
            },
        )
    _cache_key = None
    _cache_state = {}
    return mode


def _active_preset() -> dict[str, Any]:
    return _MODE_PRESETS[get_mode()]


def get_sidecar_features() -> dict[str, bool]:
    """Per-request feature gates for the macOS visual sidecar."""
    return dict(_active_preset()["sidecar_features"])


def effective_flag(name: str) -> bool:
    value = _active_preset().get(name)
    if value is not None:
        return bool(value)
    attr, default = _ENV_FLAG_DEFAULTS[name]
    return bool(getattr(settings, attr, default))


def effective_tile_retry_excluded_slugs() -> str:
    value = _active_preset().get("visual_tile_retry_exclude_slugs")
    if value is not None:
        return str(value).strip()
    return str(getattr(settings, "VISUAL_TILE_RETRY_EXCLUDE_SLUGS", "") or "").strip()


def describe_state() -> dict[str, Any]:
    configured = get_configured_mode()
    updated_at = _load_state().get("updated_at")
    return {
        "mode": configured or DEFAULT_MODE,
        "configured": configured is not None,
        "updated_at": updated_at if isinstance(updated_at, str) else None,
        "available_modes": list(RECOGNITION_MODES),
        "effective_flags": {
            "visual_tile_retry": effective_flag("visual_tile_retry"),
            "visual_tile_retry_exclude_slugs": effective_tile_retry_excluded_slugs(),
            "has_vision_smart_residual_gate": effective_flag("has_vision_smart_residual_gate"),
            "visual_edge_seal_refine": effective_flag("visual_edge_seal_refine"),
            "sidecar_features": get_sidecar_features(),
        },
    }
