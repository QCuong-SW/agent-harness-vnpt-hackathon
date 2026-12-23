"""Stage 4 pre-batch & live-gateway preflight verifier for Team `conflict rồi`.

Usage:
    python scripts/preflight_check.py --kit "D:/VNPT HACKATHON/vnptai-track2-kit-public-100/kit"
    python scripts/preflight_check.py --kit ... --live-llm
    python scripts/preflight_check.py --kit ... --check-docker
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from conflict_roi import __version__
from conflict_roi.agent import ConflictRoiAgent
from conflict_roi.config import HarnessConfig
from conflict_roi.llm import TrajectoryRecorder, VNPTLLMRouter
from conflict_roi.models import ModelTier

_REQUIRED_ENV_KEYS = ("VNPTAI_API_KEY", "VNPTAI_BASE_URL", "VNPTAI_MODELS")


def load_env_file(path: Path) -> dict[str, str]:
    """Read KEY=VALUE file without logging secret values."""
    env: dict[str, str] = {}
    if not path.is_file():
        return env
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        cleaned = re.sub(r"^export\s+", "", line.strip())
        name, eq, val = cleaned.partition("=")
        if eq and not name.startswith("#"):
            env[name.strip()] = val.strip().strip("'\"")
    return env


def check_kit_layout(kit_dir: Path) -> list[tuple[str, str, str]]:
    """Verify kit files, .env.team keys, and agent importability."""
    rows: list[tuple[str, str, str]] = []

    ok_agent = (
        ConflictRoiAgent.name() == "conflict_roi"
        and ConflictRoiAgent.MODEL_CONNECTION is not None
        and bool(ConflictRoiAgent.capabilities.base_url)
    )
    rows.append(
        (
            "harness",
            "OK" if ok_agent else "FAIL",
            f"{ConflictRoiAgent.import_path()} v{__version__} (base_url={ConflictRoiAgent.capabilities.base_url})",
        )
    )

    for fname in ("track2.json", "CHECKSUMS.json", "RELEASE", "IMAGES.txt"):
        exists = (kit_dir / fname).is_file()
        rows.append((f"kit:{fname}", "OK" if exists else "FAIL", "present" if exists else "missing"))

    pub_dir = kit_dir / "tasks" / "public"
    n_pub = len([p for p in pub_dir.iterdir() if (p / "task.toml").is_file()]) if pub_dir.is_dir() else 0
    rows.append(("tasks/public", "OK" if n_pub > 0 else "FAIL", f"{n_pub} public tasks"))

    env_path = kit_dir / ".env.team"
    env = load_env_file(env_path)
    missing = [k for k in _REQUIRED_ENV_KEYS if not env.get(k)]
    if missing:
        rows.append(("env:.env.team", "FAIL", f"missing {', '.join(missing)} in {env_path}"))
    else:
        models = [m.strip() for m in env["VNPTAI_MODELS"].split(",") if m.strip()]
        rows.append(
            (
                "env:.env.team",
                "OK",
                f"base_url={env['VNPTAI_BASE_URL']} | {len(models)} models configured (key redacted)",
            )
        )

    return rows


def check_docker_and_kernel() -> list[tuple[str, str, str]]:
    """Verify Docker daemon and Linux kernel CONFIG_NFT_FIB_INET for Harbor allowlist mode."""
    rows: list[tuple[str, str, str]] = []
    try:
        info = subprocess.run(
            ["docker", "info", "--format", "{{.ServerVersion}}|{{.KernelVersion}}"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if info.returncode != 0:
            rows.append(("docker", "FAIL", "Docker daemon is not running"))
            return rows
        rows.append(("docker", "OK", info.stdout.strip()))
    except OSError as exc:
        rows.append(("docker", "FAIL", f"docker CLI unavailable: {exc}"))
        return rows

    probe_img = "alpine:3.23.4@sha256:5b10f432ef3da1b8d4c7eb6c487f2f5a8f096bc91145e68878dd4a5019afde11"
    probe_cmd = (
        "if [ ! -f /proc/config.gz ]; then exit 0; fi; "
        "zcat /proc/config.gz 2>/dev/null | grep -qE '^CONFIG_NFT_FIB_INET=[ym]'"
    )
    try:
        res = subprocess.run(
            ["docker", "run", "--rm", probe_img, "sh", "-c", probe_cmd],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if res.returncode == 0:
            rows.append(("kernel:nft_fib", "OK", "CONFIG_NFT_FIB_INET supported (Harbor allowlist ready)"))
        else:
            rows.append(
                (
                    "kernel:nft_fib",
                    "FAIL",
                    "Missing CONFIG_NFT_FIB_INET (on Windows, upgrade to WSL >= 3.0.5 via `wsl --update`)",
                )
            )
    except OSError as exc:
        rows.append(("kernel:nft_fib", "FAIL", str(exc)))
    return rows


async def run_live_llm_smoke(kit_dir: Path) -> list[tuple[str, str, str]]:
    """Execute minimal live calls to v-flash, v-swift, and v-pro via VNPTLLMRouter."""
    env = load_env_file(kit_dir / ".env.team")
    api_key = env.get("VNPTAI_API_KEY", "")
    base_url = env.get("VNPTAI_BASE_URL", "")
    raw_models = env.get("VNPTAI_MODELS", "")
    if not (api_key and base_url and raw_models):
        return [("live_llm", "FAIL", "Cannot run live LLM check: incomplete kit/.env.team")]

    prev_models = os.environ.get("VNPTAI_MODELS")
    os.environ["VNPTAI_MODELS"] = raw_models
    rows: list[tuple[str, str, str]] = []

    sample_tools: list[dict[str, Any]] = [
        {
            "type": "function",
            "function": {
                "name": "ping_tool",
                "description": "Trả về pong để kiểm tra tool calling.",
                "parameters": {
                    "type": "object",
                    "properties": {"msg": {"type": "string"}},
                    "required": ["msg"],
                },
            },
        }
    ]

    try:
        config = HarnessConfig.from_env()
        with tempfile.TemporaryDirectory() as tmp_dir:
            recorder = TrajectoryRecorder(Path(tmp_dir), secrets=[api_key])
            router = VNPTLLMRouter(
                base_url=base_url,
                api_key=api_key,
                config=config,
                recorder=recorder,
            )
            try:
                checks = [
                    ("live:v-flash", ModelTier.FLASH, False, None, None, "Trả lời đúng chữ OK."),
                    ("live:v-swift+tool", ModelTier.SWIFT, False, None, sample_tools, "Gọi công cụ ping_tool với msg='ok'."),
                    ("live:v-pro:medium", ModelTier.PRO, False, "medium", None, "2 + 3 = ? Chỉ trả lời 1 số nguyên."),
                ]
                for label, tier, thinking, effort, tools, prompt in checks:
                    t0 = time.monotonic()
                    try:
                        res = await router.complete(
                            tier=tier,
                            messages=[
                                {"role": "system", "content": "Trả lời cực ngắn, không chào hỏi."},
                                {"role": "user", "content": prompt},
                            ],
                            tools=tools,
                            tool_choice="required" if tools else None,
                            thinking=thinking,
                            reasoning_effort=effort,
                            max_tokens=8192 if effort else 256,
                            tag=label,
                        )
                        dt = time.monotonic() - t0
                        has_id = bool(res.response_id)
                        tool_note = f", tool_calls={len(res.tool_calls)}" if tools else ""
                        content_preview = (res.content or "").strip().replace("\n", " ")[:40]
                        rows.append(
                            (
                                label,
                                "OK" if has_id else "FAIL",
                                f"{dt:.2f}s | id={res.response_id[:20]}... | tok={res.usage.total_tokens}{tool_note} | out={content_preview!r}",
                            )
                        )
                    except Exception as exc:
                        rows.append((label, "FAIL", f"{type(exc).__name__}: {str(exc)[:180]}"))

                # Verify trajectory.json exists and contains zero leaked API keys
                traj_text = (Path(tmp_dir) / "trajectory.json").read_text(encoding="utf-8")
                leaked = api_key in traj_text
                traj_data = json.loads(traj_text)
                rows.append(
                    (
                        "live:trajectory",
                        "OK" if (not leaked and len(traj_data.get("steps", [])) >= 1) else "FAIL",
                        f"steps={len(traj_data.get('steps', []))}, leaked_key={leaked}",
                    )
                )
            finally:
                await router.close()
    finally:
        if prev_models is None:
            os.environ.pop("VNPTAI_MODELS", None)
        else:
            os.environ["VNPTAI_MODELS"] = prev_models

    return rows


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Pre-batch compliance & live LLM preflight check.")
    ap.add_argument("--kit", type=Path, required=True, help="Path to starter kit directory (containing track2.json)")
    ap.add_argument("--check-docker", action="store_true", help="Also verify Docker daemon & CONFIG_NFT_FIB_INET")
    ap.add_argument("--live-llm", action="store_true", help="Run minimal live smoke test against 3 VNPT models")
    args = ap.parse_args(argv)

    rows = check_kit_layout(args.kit.resolve())
    if args.check_docker:
        rows.extend(check_docker_and_kernel())
    if args.live_llm:
        rows.extend(asyncio.run(run_live_llm_smoke(args.kit.resolve())))

    failed = False
    for check, status, detail in rows:
        print(f"{status:6s} {check:20s} {detail}")
        if status == "FAIL":
            failed = True
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
