"""Unit tests for Stage 7: Working memory anti-amnesia, step-budget warning, parallel tools & v-pro retry."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from harbor.models.agent.context import AgentContext
from openai import RateLimitError

from conflict_roi.config import HarnessConfig
from conflict_roi.llm import TrajectoryRecorder, VNPTLLMRouter, extract_working_memory_note
from conflict_roi.loop import HarnessOrchestrator
from conflict_roi.models import LLMResult, ModelTier, ReconReport, TaskMode, TokenUsage, ToolResult
from conflict_roi.tools import ToolRegistry


def test_extract_working_memory_note_preserves_tabular_facts() -> None:
    reasoning = (
        "Let me inspect the leave requests on screen.\n"
        "- Row 1: Vũ Mỹ Nga | Mua hàng | 30/12/2026 | TR -> TRUNG_CA_TRUC\n"
        "- Row 2: Đặng Tuấn Nam | Mua hàng | 31/12/2026 | Phép còn 8\n"
        "Now I will switch to the attendance tab."
    )
    note = extract_working_memory_note(reasoning)
    assert "[Ghi chú quan sát]:" in note
    assert "Vũ Mỹ Nga" in note
    assert "TRUNG_CA_TRUC" in note


def test_parse_response_injects_working_note_when_content_empty(tmp_path: Path) -> None:
    cfg = HarnessConfig(models={"v-pro": "org/v-pro", "v-swift": "org/v-swift", "v-flash": "org/v-flash"})
    rec = TrajectoryRecorder(tmp_path, secrets=["super_secret_token_999"])
    router = VNPTLLMRouter(
        base_url="http://localhost/v1",
        api_key="super_secret_token_999",
        config=cfg,
        recorder=rec,
    )

    class _FakeMsg:
        content = None
        reasoning_content = "- Hóa đơn 1: 171.000đ, key super_secret_token_999"

        def model_dump(self, exclude_none: bool = True) -> dict[str, Any]:
            return {
                "role": "assistant",
                "tool_calls": [
                    {"id": "tc1", "type": "function", "function": {"name": "gui_act", "arguments": "{}"}}
                ],
            }

    fake_resp = SimpleNamespace(
        id="resp-1",
        model="org/v-pro",
        choices=[SimpleNamespace(message=_FakeMsg(), finish_reason="tool_calls")],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15),
    )
    parsed = router._parse_response(fake_resp, ModelTier.PRO, "org/v-pro")
    assert "[Ghi chú quan sát]:" in parsed.raw_message["content"]
    assert "171.000đ" in parsed.raw_message["content"]
    assert "super_secret_token_999" not in parsed.raw_message["content"]


async def test_router_keeps_v_pro_across_two_transient_429s(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _fast_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", _fast_sleep)

    cfg = HarnessConfig(models={"v-pro": "org/v-pro", "v-swift": "org/v-swift", "v-flash": "org/v-flash"})
    rec = TrajectoryRecorder(tmp_path)
    calls: list[str] = []

    class _FakeCompletions:
        async def create(self, **kwargs: Any) -> Any:
            calls.append(kwargs["model"])
            if len(calls) <= 2:
                req = httpx.Request("POST", "http://localhost/v1/chat/completions")
                resp = httpx.Response(429, request=req)
                raise RateLimitError("rate limited", response=resp, body=None)

            class _M:
                content = "ok"
                reasoning_content = None

                def model_dump(self, exclude_none: bool = True) -> dict[str, Any]:
                    return {"role": "assistant", "content": "ok"}

            return SimpleNamespace(
                id="resp-ok",
                model=kwargs["model"],
                choices=[SimpleNamespace(message=_M(), finish_reason="stop")],
                usage=SimpleNamespace(prompt_tokens=10, completion_tokens=2, total_tokens=12),
            )

    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=_FakeCompletions()))
    router = VNPTLLMRouter(
        base_url="http://localhost/v1",
        api_key="dummy_key_12345678",
        config=cfg,
        recorder=rec,
        client=fake_client,  # type: ignore[arg-type]
    )

    res = await router.complete(
        tier=ModelTier.PRO,
        messages=[{"role": "system", "content": "s"}, {"role": "user", "content": "u"}],
        reasoning_effort="low",
    )
    assert res.model == "org/v-pro"
    assert calls == ["org/v-pro", "org/v-pro", "org/v-pro"]


async def test_parallel_readonly_tools_and_step_budget_warning(tmp_path: Path) -> None:
    cfg = HarnessConfig(max_steps=8)
    rec = TrajectoryRecorder(tmp_path)
    registry = ToolRegistry()

    async def slow_inspect(path: str) -> ToolResult:
        await asyncio.sleep(0.12)
        return ToolResult(tool_name="inspect_image", ok=True, output=f"read {path}")

    registry.register(
        name="inspect_image",
        description="inspect",
        parameters={"type": "object", "properties": {"path": {"type": "string"}}},
        handler=slow_inspect,
    )

    seen_warnings: list[str] = []

    class _StepRouter:
        def __init__(self) -> None:
            self.turn = 0

        async def complete(self, *, tier: ModelTier, messages: list[dict[str, Any]], **kwargs: Any) -> LLMResult:
            self.turn += 1
            for m in messages:
                if m.get("role") == "user" and "CẢNH BÁO NGÂN SÁCH BƯỚC" in str(m.get("content", "")):
                    seen_warnings.append(str(m["content"]))
            if self.turn == 1:
                tcs = [
                    {
                        "id": f"i{k}",
                        "type": "function",
                        "function": {"name": "inspect_image", "arguments": f'{{"path":"p{k}.png"}}'},
                    }
                    for k in range(4)
                ]
                return LLMResult(
                    "r1",
                    "v-pro",
                    tier,
                    None,
                    None,
                    tcs,
                    "tool_calls",
                    TokenUsage(1, 1, 2),
                    {"role": "assistant", "tool_calls": tcs},
                )
            if self.turn < 6:
                tc = [
                    {
                        "id": f"s{self.turn}",
                        "type": "function",
                        "function": {"name": "inspect_image", "arguments": f'{{"path":"step{self.turn}.png"}}'},
                    }
                ]
                return LLMResult(
                    f"r{self.turn}",
                    "v-pro",
                    tier,
                    None,
                    None,
                    tc,
                    "tool_calls",
                    TokenUsage(1, 1, 2),
                    {"role": "assistant", "tool_calls": tc},
                )
            return LLMResult(
                "r6",
                "v-pro",
                tier,
                "done",
                None,
                [],
                "stop",
                TokenUsage(1, 1, 2),
                {"role": "assistant", "content": "done"},
            )

    orch = HarnessOrchestrator(
        config=cfg,
        router=_StepRouter(),  # type: ignore[arg-type]
        recorder=rec,
        registry=registry,
    )

    t0 = time.monotonic()
    four_calls = [
        {"id": f"c{k}", "type": "function", "function": {"name": "inspect_image", "arguments": f'{{"path":"{k}.png"}}'}}
        for k in range(4)
    ]
    out = await orch._execute_tool_calls(four_calls)
    elapsed = time.monotonic() - t0
    assert len(out) == 4
    assert [cid for cid, _, _ in out] == ["c0", "c1", "c2", "c3"]
    assert elapsed < 0.35

    await orch.execute(instruction="test", recon=ReconReport(mode=TaskMode.CLI_WEB), context=AgentContext())
    assert len(seen_warnings) >= 1
