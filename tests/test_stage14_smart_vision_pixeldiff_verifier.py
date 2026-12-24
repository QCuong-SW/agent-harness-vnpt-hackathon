"""Unit tests for Stage 14: Regression fixes, smart bulk Vision packing, Pixel-Diff, xhigh & Verifier."""

from __future__ import annotations

import asyncio
import base64
import io
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from PIL import Image

from conflict_roi.config import HarnessConfig
from conflict_roi.context import ContextManager
from conflict_roi.llm import TrajectoryRecorder
from conflict_roi.loop import HarnessOrchestrator
from conflict_roi.models import LLMResult, ModelTier, TaskMode, TokenUsage
from conflict_roi.tools import ToolRegistry
from conflict_roi.tools.gui_http import HttpGuiTools
from conflict_roi.tools.gui_x11 import X11GuiTools
from conflict_roi.tools.vision import VisionTools, compute_visual_diff_ratio
from conflict_roi.verifier import _VERIFY_SCRIPT


def _solid_png(rgb: tuple[int, int, int], size: tuple[int, int] = (320, 180)) -> bytes:
    im = Image.new("RGB", size, color=rgb)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def test_context_manager_defaults_prevent_22k_amnesia() -> None:
    cm = ContextManager()
    assert cm.proactive_shrink_budget == 44000
    assert cm.old_tool_output_cap == 2400
    assert cm.protect_initial_turns == 1


def test_visual_pixel_diff_ratio_detects_unchanged_and_changed_screens() -> None:
    white = _solid_png((255, 255, 255))
    same_white = _solid_png((255, 255, 255))
    blue = _solid_png((20, 80, 220))
    assert compute_visual_diff_ratio(white, same_white) == 0.0
    assert compute_visual_diff_ratio(white, blue) == 1.0


async def test_gui_pixel_diff_warns_when_click_produces_no_screen_change() -> None:
    same_b64 = base64.b64encode(_solid_png((240, 240, 240))).decode("ascii")

    class _StaticGuiEnv:
        async def exec(self, command: str, timeout_sec: int | None = None, **kwargs: Any) -> Any:
            return SimpleNamespace(
                return_code=0,
                stdout=json.dumps({"ok": True, "logs": ["#1: click OK"], "last_click": [290, 602], "screenshot_b64": same_b64, "screenshot_error": ""}),
                stderr="",
            )

    for tool in (HttpGuiTools(_StaticGuiEnv()), X11GuiTools(_StaticGuiEnv())):  # type: ignore[arg-type]
        obs = await tool.gui_observe()
        assert obs.ok is True
        act = await tool.gui_act([{"type": "click", "x": 290, "y": 602}])
        assert act.ok is True
        assert "KHÔNG ĐỔI" in act.output
        assert "lần #1" in act.output


async def test_inspect_images_batch_packs_per_item_questions_and_bulk_high_precision_and_json_string() -> None:
    raw_png = _solid_png((255, 255, 255))

    class _Env:
        async def download_file(self, src: str, dst: Path) -> None:
            await asyncio.to_thread(dst.write_bytes, raw_png)

        async def exec(self, command: str, timeout_sec: int | None = None, **kwargs: Any) -> Any:
            return SimpleNamespace(return_code=0, stdout=base64.b64encode(raw_png).decode("ascii"), stderr="")

    calls: list[dict[str, Any]] = []

    class _Router:
        async def complete(self, *, tier: ModelTier, messages: list[dict[str, Any]], **kwargs: Any) -> LLMResult:
            calls.append({"tier": tier, "effort": kwargs.get("reasoning_effort"), "max_tokens": kwargs.get("max_tokens")})
            return LLMResult("r", "org/v-pro", tier, "OK", None, [], "stop", TokenUsage(10, 5, 15), {"role": "assistant", "content": "OK"})

    vt = VisionTools(_Env(), _Router())  # type: ignore[arg-type]

    # 1) Bulk high_precision=True (9 uncropped scanned pages) with per-item questions + JSON string input
    items_payload = json.dumps([{"path": f"/tmp/p_{i}.png", "question": f"Đọc trang {i}"} for i in range(9)])
    res = await vt.inspect_images_batch(items=items_payload, question="Đọc tài liệu", high_precision=True)
    assert res.ok is True
    assert res.metadata["count"] == 9
    assert res.metadata["api_calls"] == 3
    assert all(c["effort"] == "low" and c["max_tokens"] == 8192 for c in calls)

    # 2) Small high_precision=True (4 invoices) stays 1 image/call for maximum crispness
    calls.clear()
    res_small = await vt.inspect_images_batch(
        items=[{"path": f"/tmp/po_{i}.png"} for i in range(4)],
        question="Đọc PO",
        high_precision=True,
    )
    assert res_small.ok is True
    assert res_small.metadata["api_calls"] == 4


def test_loop_xhigh_escalation_and_restored_low_default(tmp_path: Path) -> None:
    orch = HarnessOrchestrator(
        config=HarnessConfig(),
        router=SimpleNamespace(),  # type: ignore[arg-type]
        recorder=TrajectoryRecorder(tmp_path),
        registry=ToolRegistry(),
    )
    # 1 error stays on fast V Pro (low); 2 consecutive errors escalates to medium
    assert orch._select_step_tier(
        mode=TaskMode.CLI_WEB, step=3, consecutive_errors=1, loop_detected=False,
        evidence_just_loaded=False, force_pro_audit=False, near_deadline=False,
    ) == (ModelTier.PRO, False, "low")
    assert orch._select_step_tier(
        mode=TaskMode.CLI_WEB, step=3, consecutive_errors=2, loop_detected=False,
        evidence_just_loaded=False, force_pro_audit=False, near_deadline=False,
    ) == (ModelTier.PRO, False, "medium")
    # Conditional 1-shot xhigh works when triggered
    assert orch._select_step_tier(
        mode=TaskMode.CLI_WEB, step=10, consecutive_errors=0, loop_detected=False,
        evidence_just_loaded=False, force_pro_audit=False, force_xhigh=True, near_deadline=False,
    ) == (ModelTier.PRO, False, "xhigh")


def test_verifier_script_flags_empty_dict_and_vnd_currency_strings() -> None:
    assert "Trường tiền tệ dạng chuỗi chứa đơn vị VND" in _VERIFY_SCRIPT
    assert "JSON là object rỗng" in _VERIFY_SCRIPT
