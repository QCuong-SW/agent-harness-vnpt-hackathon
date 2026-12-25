"""Unit tests for Stage 20 (v2.4.0): Tri-Model 1:2:4 & 6:5:4 Orchestration, V Flash state compaction & calm deadline."""

from __future__ import annotations

import asyncio
import base64
import io
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from PIL import Image

from conflict_roi.context import ContextManager
from conflict_roi.models import LLMResult, ModelTier, TokenUsage
from conflict_roi.tools.vision import VisionTools
from scripts.analyze_job import analyze_job_dir


def _png_bytes() -> bytes:
    im = Image.new("RGB", (600, 400), color=(255, 255, 255))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


async def test_tri_model_vision_routes_routine_to_v_swift_and_high_precision_to_v_pro() -> None:
    raw_png = _png_bytes()

    class _Env:
        async def download_file(self, src: str, dst: Path) -> None:
            await asyncio.to_thread(dst.write_bytes, raw_png)

        async def exec(self, command: str, timeout_sec: int | None = None, **kwargs: Any) -> Any:
            return SimpleNamespace(return_code=0, stdout=base64.b64encode(raw_png).decode("ascii"), stderr="")

    tiers: list[tuple[ModelTier, str | None]] = []

    class _Router:
        async def complete(self, *, tier: ModelTier, messages: list[dict[str, Any]], **kwargs: Any) -> LLMResult:
            tiers.append((tier, kwargs.get("reasoning_effort")))
            return LLMResult("r", f"org/{tier.value}", tier, "TEXT", None, [], "stop", TokenUsage(10, 5, 15), {"role": "assistant", "content": "TEXT"})

    vt = VisionTools(_Env(), _Router())  # type: ignore[arg-type]

    # 1) Routine bulk printed OCR -> V Swift (x2 cost, 66.7K/100K TPM bucket)
    await vt.inspect_images_batch(items=[{"path": f"/tmp/p{i}.png"} for i in range(6)], high_precision=False)
    assert tiers == [(ModelTier.SWIFT, None), (ModelTier.SWIFT, None)]

    # 2) Any crop= even with high_precision=False -> V Pro (medium) for crisp zoomed reading
    tiers.clear()
    await vt.inspect_image("/tmp/p0.png", "Zoom digit", crop=[10, 10, 200, 100], high_precision=False)
    assert tiers == [(ModelTier.PRO, "medium")]

    # 3) High-precision bulk -> V Pro (low)
    tiers.clear()
    await vt.inspect_images_batch(items=[{"path": f"/tmp/p{i}.png"} for i in range(6)], high_precision=True)
    assert tiers == [(ModelTier.PRO, "low"), (ModelTier.PRO, "low")]


async def test_v_flash_middle_history_compaction_preserves_initial_rules_and_recent_tool_pairs() -> None:
    cm = ContextManager(protect_initial_turns=1)
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "SYS"},
        {"role": "user", "content": "TASK"},
    ]
    # Build 9 atomic tool turns (turn 0 = regulation PDF, turns 1..4 = middle heavy outputs, turns 5..8 = recent 4 turns)
    for idx in range(9):
        messages.append(
            {
                "role": "assistant",
                "content": f"step {idx}",
                "tool_calls": [{"id": f"tc_{idx}", "type": "function", "function": {"name": "run_python", "arguments": "{}"}}],
            }
        )
        payload = ("RULE_TURN_0_" if idx == 0 else f"MIDDLE_DATA_{idx}_") + ("A" * 12000)
        messages.append({"role": "tool", "tool_call_id": f"tc_{idx}", "content": payload})

    called_tiers: list[ModelTier] = []

    class _FlashRouter:
        async def complete(self, *, tier: ModelTier, messages: list[dict[str, Any]], **kwargs: Any) -> LLMResult:
            called_tiers.append(tier)
            digest = "1. Quy tắc: VAT 8%\n2. Số liệu: DH-101=15.000.000, DH-102=22.500.000\n3. Đã POST: chưa\n4. Lưu ý: không"
            return LLMResult("rf", "org/v-flash", tier, digest, None, [], "stop", TokenUsage(500, 80, 580), {"role": "assistant", "content": digest})

    before_tok = cm.estimate_total_tokens(messages)
    compacted, did_compact = await cm.compress_middle_with_flash(
        messages,
        _FlashRouter(),
        token_threshold=15000,
        keep_recent_turns=4,
    )
    after_tok = cm.estimate_total_tokens(compacted)

    assert did_compact is True
    assert called_tiers == [ModelTier.FLASH]
    assert after_tok < before_tok * 0.65
    # Initial regulation turn 0 is preserved verbatim!
    assert any("RULE_TURN_0_" in str(m.get("content") or "") for m in compacted)
    # Working-state digest is injected cleanly
    assert any("<working_state>" in str(m.get("content") or "") for m in compacted)
    # All kept assistant tool_calls remain strictly paired with their tool responses!
    for i, msg in enumerate(compacted):
        if msg.get("role") == "assistant" and msg.get("tool_calls"):
            tc_id = msg["tool_calls"][0]["id"]
            assert compacted[i + 1]["role"] == "tool"
            assert compacted[i + 1]["tool_call_id"] == tc_id


def test_analyze_job_computes_124_weighted_tokens_and_strict_pass_k(tmp_path: Path) -> None:
    # Create 2 tasks x 2 attempts: taskA passes 2/2 (R=1), taskB passes 1/2 (R=0)
    specs = [
        ("taskA__1", "taskA", 1.0, {"org/v-flash": 1000, "org/v-swift": 500, "org/v-pro": 250}),
        ("taskA__2", "taskA", 1.0, {"org/v-flash": 1000, "org/v-swift": 500, "org/v-pro": 250}),
        ("taskB__1", "taskB", 1.0, {"org/v-flash": 0, "org/v-swift": 0, "org/v-pro": 1000}),
        ("taskB__2", "taskB", 0.0, {"org/v-flash": 0, "org/v-swift": 0, "org/v-pro": 1000}),
    ]
    for dname, tname, rew, pmu in specs:
        d = tmp_path / dname
        (d / "agent").mkdir(parents=True)
        (d / "result.json").write_text(
            json.dumps({"task_name": tname, "verifier_result": {"rewards": {"reward": rew}}}),
            encoding="utf-8",
        )
        (d / "agent" / "trajectory.json").write_text(
            json.dumps(
                {
                    "steps": [{}],
                    "usage": {"total_tokens": sum(pmu.values())},
                    "per_model_usage": {k: {"total_tokens": v, "calls": 1} for k, v in pmu.items()},
                }
            ),
            encoding="utf-8",
        )

    summary = analyze_job_dir(tmp_path)
    # taskA each: 1000*1 + 500*2 + 250*4 = 3000 (x2 = 6000); taskB each: 1000*4 = 4000 (x2 = 8000) -> total = 14000
    assert summary["weighted_tokens_124"] == 14000
    assert summary["pass_k_tasks"] == 2
    assert summary["pass_k_perfect"] == 1  # Only taskA passed all attempts!
    assert summary["perfect_count"] == 3
    assert abs(summary["c_weighted_per_perfect"] - (14000 / 3)) < 0.01
