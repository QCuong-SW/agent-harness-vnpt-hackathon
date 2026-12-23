"""Unit tests for Stage 6 Round 2 compliance audit and clean ZIP packager."""

from __future__ import annotations

import zipfile
from pathlib import Path

from scripts.audit_release import run_audit
from scripts.pack_round2 import build_round2_zip


def test_round2_audit_passes_on_real_repo() -> None:
    repo_dir = Path(__file__).resolve().parent.parent
    rows = run_audit(repo_dir)
    failures = [(name, detail) for name, status, detail in rows if status == "FAIL"]
    assert not failures, f"Audit failed: {failures}"


def test_build_round2_zip_creates_clean_archive(tmp_path: Path) -> None:
    repo_dir = Path(__file__).resolve().parent.parent
    out_zip = build_round2_zip(repo_dir, tmp_path / "release_test.zip")
    assert out_zip.is_file()
    with zipfile.ZipFile(out_zip, "r") as zf:
        names = set(zf.namelist())
    assert "conflict_roi/agent.py" in names
    assert "Dockerfile" in names
    assert "THIRD_PARTY_LICENSES.md" in names
    assert not any(n.endswith(".env.team") or "api-keys.json" in n for n in names)
