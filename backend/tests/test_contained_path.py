"""contained_path(): user-influenced paths must stay under their base directory."""
from __future__ import annotations

import os

import pytest
from fastapi import HTTPException

import app.api.files  # noqa: F401  (loads files_resumable; importing it first is circular)
from app.api import files_resumable
from app.core.config import settings
from app.core.file_validation import contained_path


def test_children_and_base_itself_are_allowed(tmp_path):
    base = os.path.realpath(tmp_path)
    assert contained_path(str(tmp_path), "a", "b.txt") == os.path.join(base, "a", "b.txt")
    assert contained_path(str(tmp_path)) == base


@pytest.mark.parametrize("parts", [("..",), ("..", "x"), ("a", "..", "..", "x"), ("../base2/x",)])
def test_escapes_are_rejected(tmp_path, parts):
    with pytest.raises(ValueError):
        contained_path(str(tmp_path / "base"), *parts)


def test_absolute_part_is_rejected(tmp_path):
    with pytest.raises(ValueError):
        contained_path(str(tmp_path / "base"), str(tmp_path / "other" / "x"))


def test_symlink_escape_is_rejected(tmp_path):
    base = tmp_path / "base"
    outside = tmp_path / "outside"
    base.mkdir()
    outside.mkdir()
    try:
        os.symlink(outside, base / "link", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable on this platform/account")
    with pytest.raises(ValueError):
        contained_path(str(base), "link", "f.txt")


def test_resumable_partial_dir_stays_under_upload_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path / "uploads"))
    partial_root = os.path.join(os.path.realpath(tmp_path / "uploads"), "partial")
    assert files_resumable._resumable_owner_dir("alice") == os.path.join(partial_root, "alice")
    # ".." survives the character filter; it must not turn UPLOAD_DIR itself
    # into a partial dir (stale-partial cleanup would then delete real uploads).
    with pytest.raises(HTTPException) as exc:
        files_resumable._resumable_owner_dir("..")
    assert exc.value.status_code == 400
