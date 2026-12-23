"""Unit tests for Stage 4 preflight_check and inspect_trajectory scripts."""

from __future__ import annotations

import json
from pathlib import Path

from scripts.inspect_trajectory import inspect_single_trajectory, scan_job_for_secret_leaks
from scripts.preflight_check import check_kit_layout, load_env_file


def test_load_env_file_handles_bom_and_export(tmp_path: Path) -> None:
    env_file = tmp_path / ".env.team"
    env_file.write_text(
        "\ufeff# comment\n"
        "export VNPTAI_API_KEY='test_secret_123456'\n"
        "VNPTAI_BASE_URL=https://api.genai.vnpt.vn/llm/v1\n"
        "VNPTAI_MODELS=vnptai-hackathon-2026/v-swift,vnptai-hackathon-2026/v-flash,vnptai-hackathon-2026/v-pro\n",
        encoding="utf-8",
    )
    env = load_env_file(env_file)
    assert env["VNPTAI_API_KEY"] == "test_secret_123456"
    assert env["VNPTAI_BASE_URL"] == "https://api.genai.vnpt.vn/llm/v1"
    assert "v-pro" in env["VNPTAI_MODELS"]


def test_check_kit_layout_on_minimal_kit(tmp_path: Path) -> None:
    for fname in ("track2.json", "CHECKSUMS.json", "RELEASE", "IMAGES.txt"):
        (tmp_path / fname).write_text("ok", encoding="utf-8")
    task_dir = tmp_path / "tasks" / "public" / "d1.demo.s0001"
    task_dir.mkdir(parents=True)
    (task_dir / "task.toml").write_text("schema_version = '1.4'\n", encoding="utf-8")
    (tmp_path / ".env.team").write_text(
        "VNPTAI_API_KEY=dummy_key_99999\n"
        "VNPTAI_BASE_URL=https://api.genai.vnpt.vn/llm/v1\n"
        "VNPTAI_MODELS=vnptai-hackathon-2026/v-swift\n",
        encoding="utf-8",
    )
    rows = check_kit_layout(tmp_path)
    assert all(status == "OK" for _, status, _ in rows)


def test_inspect_trajectory_detects_loop_and_secret_leak(tmp_path: Path) -> None:
    trial = tmp_path / "d1.demo__abc"
    (trial / "agent").mkdir(parents=True)
    secret = "vnpt_live_secret_xyz987"

    call = {"id": "c1", "function": {"name": "run_shell", "arguments": '{"command":"ls"}'}}
    traj_path = trial / "agent" / "trajectory.json"
    traj_path.write_text(
        json.dumps(
            {
                "usage": {"total_tokens": 120000},
                "steps": [
                    {"step": 1, "tag": "s1", "model": "v-swift", "response_id": "id1", "finish_reason": "tool_calls", "tool_calls": [call], "usage": {"total_tokens": 40000}},
                    {"step": 2, "tag": "s2", "model": "v-swift", "response_id": "id2", "finish_reason": "tool_calls", "tool_calls": [call], "usage": {"total_tokens": 40000}},
                    {"step": 3, "tag": "s3", "model": "v-swift", "response_id": "", "finish_reason": "length", "tool_calls": [call], "usage": {"total_tokens": 40000}},
                ],
            }
        ),
        encoding="utf-8",
    )
    info = inspect_single_trajectory(traj_path)
    assert info["valid"] is True
    assert any("MISSING_RESPONSE_ID" in f for f in info["flags"])
    assert any("LENGTH_CUT" in f for f in info["flags"])
    assert any("HIGH_TOKENS" in f for f in info["flags"])
    assert any("POSSIBLE_LOOP" in f for f in info["flags"])

    (trial / "leaked.log").write_text(f"Authorization: Bearer {secret}", encoding="utf-8")
    leaks = scan_job_for_secret_leaks(tmp_path, [secret])
    assert leaks == ["d1.demo__abc\\leaked.log"] or leaks == ["d1.demo__abc/leaked.log"]
