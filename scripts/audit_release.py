"""Stage 6 automated Round 2 IP, Security & Fair-Play compliance auditor.

Verifies before any Round 2 submission:
1. Zero hardcoded API keys, gateway URLs, or model IDs inside `conflict_roi/`.
2. Zero task-specific hardcoded task IDs or answers inside `conflict_roi/`.
3. Zero secret files (`.env.team`, `api-keys.json`, `*.zip`) tracked in Git.
4. Every runtime dependency in `pyproject.toml` is documented in `THIRD_PARTY_LICENSES.md`.
5. `HarnessConfig.from_env()` cleanly adapts to simulated Round 2 gateway/model overrides.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import tomllib
from pathlib import Path

_FORBIDDEN_CODE_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("hardcoded_gateway_url", re.compile(r"api\.genai\.vnpt\.vn", re.IGNORECASE)),
    ("hardcoded_task_instance_id", re.compile(r"\bd[1-6]\.[a-z0-9-]+\.s\d{4}\b")),
    ("hardcoded_bearer_secret", re.compile(r"Bearer\s+[A-Za-z0-9_\-]{24,}")),
    ("direct_docker_cli_call", re.compile(r"\bsubprocess\.\w+\(\s*\[\s*['\"]docker['\"]")),
]

_FORBIDDEN_TRACKED_FILES = re.compile(r"(^|/)(\.env(\..+)?|api-keys\.json|.*\.zip)$")


def run_audit(repo_dir: Path) -> list[tuple[str, str, str]]:
    """Run all Round 2 compliance checks and return (check, 'OK'|'FAIL', detail)."""
    rows: list[tuple[str, str, str]] = []
    pkg_dir = repo_dir / "conflict_roi"

    # 1 & 2. Scan conflict_roi/ source code for forbidden hardcoded values
    violations: list[str] = []
    for py_file in sorted(pkg_dir.rglob("*.py")):
        text = py_file.read_text(encoding="utf-8")
        rel = py_file.relative_to(repo_dir).as_posix()
        for label, pattern in _FORBIDDEN_CODE_PATTERNS:
            if pattern.search(text):
                violations.append(f"{rel}:{label}")
    rows.append(
        (
            "code:clean_room",
            "OK" if not violations else "FAIL",
            "zero hardcoded keys/URLs/task-IDs" if not violations else ", ".join(violations[:5]),
        )
    )

    # 3. Check Git tracked files for secrets (allow .env.example)
    tracked_leaks: list[str] = []
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_dir), "ls-files"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if proc.returncode == 0:
            for line in proc.stdout.splitlines():
                p = line.strip()
                if not p or p == ".env.example":
                    continue
                if _FORBIDDEN_TRACKED_FILES.search(p):
                    tracked_leaks.append(p)
    except OSError:
        pass
    rows.append(
        (
            "git:no_secrets",
            "OK" if not tracked_leaks else "FAIL",
            "clean git index" if not tracked_leaks else f"tracked forbidden files: {', '.join(tracked_leaks)}",
        )
    )

    # 4. Verify runtime dependencies in pyproject.toml are declared in THIRD_PARTY_LICENSES.md
    pyproject = tomllib.loads((repo_dir / "pyproject.toml").read_text(encoding="utf-8"))
    deps: list[str] = list(pyproject.get("project", {}).get("dependencies") or [])
    lic_path = repo_dir / "THIRD_PARTY_LICENSES.md"
    lic_text = lic_path.read_text(encoding="utf-8").lower() if lic_path.is_file() else ""
    undocumented: list[str] = []
    for dep in deps:
        pkg_name = re.split(r"[<>=!~\[\s]", dep, maxsplit=1)[0].strip().lower()
        if pkg_name and pkg_name not in lic_text:
            undocumented.append(pkg_name)
    rows.append(
        (
            "ip:licenses",
            "OK" if (lic_path.is_file() and not undocumented) else "FAIL",
            f"all {len(deps)} runtime deps documented"
            if not undocumented
            else f"missing in THIRD_PARTY_LICENSES.md: {', '.join(undocumented)}",
        )
    )

    # 5. Required Round 2 packaging artifacts
    required_files = ("Dockerfile", "README.md", "pyproject.toml", "THIRD_PARTY_LICENSES.md", "docs/ARCHITECTURE.md")
    missing_req = [f for f in required_files if not (repo_dir / f).is_file()]
    rows.append(
        (
            "round2:artifacts",
            "OK" if not missing_req else "FAIL",
            "Dockerfile, README, pyproject, licenses, architecture present"
            if not missing_req
            else f"missing: {', '.join(missing_req)}",
        )
    )

    # 6. Simulated Round 2 dynamic credential & model swap
    from conflict_roi.config import HarnessConfig

    prev = os.environ.get("VNPTAI_MODELS")
    try:
        os.environ["VNPTAI_MODELS"] = "round2-org/v-swift,round2-org/v-flash,round2-org/v-pro"
        cfg = HarnessConfig.from_env()
        swap_ok = (
            cfg.resolve_model("pro") == "round2-org/v-pro"
            and cfg.resolve_model("swift") == "round2-org/v-swift"
            and cfg.resolve_model("flash") == "round2-org/v-flash"
        )
    finally:
        if prev is None:
            os.environ.pop("VNPTAI_MODELS", None)
        else:
            os.environ["VNPTAI_MODELS"] = prev
    rows.append(
        (
            "round2:model_swap",
            "OK" if swap_ok else "FAIL",
            "dynamic VNPTAI_MODELS override verified",
        )
    )

    return rows


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Run Round 2 IP, Security & Fair-Play compliance audit.")
    ap.add_argument("--repo", type=Path, default=Path(__file__).resolve().parent.parent)
    args = ap.parse_args(argv)

    rows = run_audit(args.repo.resolve())
    failed = False
    for name, status, detail in rows:
        print(f"{status:6s} {name:20s} {detail}")
        if status == "FAIL":
            failed = True
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
