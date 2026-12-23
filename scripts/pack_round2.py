"""Stage 6 clean Round 2 Harness ZIP packager for Team `conflict rồi` (Quang Cường).

Runs `audit_release.py` first; refuses to build if any IP/security/fair-play check fails.
Outputs: `dist/conflict_roi_round2_v<version>.zip` (gitignored).
"""

from __future__ import annotations

import argparse
import zipfile
from pathlib import Path

from conflict_roi import __version__
from scripts.audit_release import run_audit

_INCLUDE_PATHS = (
    "conflict_roi",
    "docs",
    "scripts",
    "pyproject.toml",
    "Dockerfile",
    "Makefile",
    "README.md",
    "THIRD_PARTY_LICENSES.md",
    ".env.example",
)

_SKIP_PARTS = frozenset({"__pycache__", ".git", ".venv", ".pytest_cache", ".mypy_cache", ".ruff_cache", "dist"})


def build_round2_zip(repo_dir: Path, out_path: Path | None = None) -> Path:
    """Audit and package the clean Round 2 Harness release ZIP."""
    rows = run_audit(repo_dir)
    failures = [f"{name}: {detail}" for name, status, detail in rows if status == "FAIL"]
    if failures:
        raise RuntimeError("Round 2 audit failed:\n  - " + "\n  - ".join(failures))

    target = out_path or (repo_dir / "dist" / f"conflict_roi_round2_v{__version__}.zip")
    target.parent.mkdir(parents=True, exist_ok=True)

    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as zf:
        for rel_root in _INCLUDE_PATHS:
            src = repo_dir / rel_root
            if src.is_file():
                zf.write(src, src.relative_to(repo_dir).as_posix())
            elif src.is_dir():
                for item in sorted(src.rglob("*")):
                    if not item.is_file():
                        continue
                    if any(part in _SKIP_PARTS for part in item.parts):
                        continue
                    if item.suffix in (".pyc", ".pyo", ".zip"):
                        continue
                    zf.write(item, item.relative_to(repo_dir).as_posix())
    return target


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Package clean Round 2 Harness ZIP after compliance audit.")
    ap.add_argument("--repo", type=Path, default=Path(__file__).resolve().parent.parent)
    ap.add_argument("--out", type=Path, default=None)
    args = ap.parse_args(argv)

    out = build_round2_zip(args.repo.resolve(), args.out)
    size_kb = out.stat().st_size / 1024.0
    print(f"Created clean Round 2 release package: {out} ({size_kb:.1f} KB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
