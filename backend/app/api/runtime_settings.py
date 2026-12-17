"""Runtime recognition mode settings API (super admin)."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from app.core.audit import audit_log
from app.core.auth import require_super_admin
from app.services import runtime_profile_service

router = APIRouter(prefix="/runtime-settings", tags=["runtime-settings"])


class RecognitionModeRequest(BaseModel):
    mode: Literal["fast", "balanced", "accurate"]


@router.get("/recognition", response_model=dict)
async def get_recognition_settings(_: str = Depends(require_super_admin)) -> dict:
    """Return the current recognition mode and resolved pipeline flags."""
    return runtime_profile_service.describe_state()


@router.put("/recognition", response_model=dict)
async def update_recognition_settings(
    req: RecognitionModeRequest,
    actor: str = Depends(require_super_admin),
) -> dict:
    """Switch the global recognition mode; applies to subsequent pages without restart."""
    previous = runtime_profile_service.get_configured_mode()
    runtime_profile_service.set_mode(req.mode)
    audit_log(
        "update",
        "runtime_settings",
        "recognition_mode",
        user=actor,
        detail={"from": previous, "to": req.mode},
    )
    return runtime_profile_service.describe_state()
