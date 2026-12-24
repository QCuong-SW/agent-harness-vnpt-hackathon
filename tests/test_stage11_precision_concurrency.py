"""Unit tests for Stage 11: Mid-work stop guard, router semaphore, and proactive context shrinking."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from harbor.models.agent.context import AgentContext

from conflict_roi.config import HarnessConfig
from conflict_roi.context import ContextManager
from conflict_roi.llm import TrajectoryRecorder, VNPTLLMRouter
from conflict_roi.loop import HarnessOrchestrator, is_midwork_text_only_turn
from conflict_roi.models import (
    LLMResult,
    ModelTier,
    ReconReport,
    TaskMode,
    TokenUsage,
    VerificationReport,
)
from conflict_roi.tools import ToolRegistry


def test_is_midwork_text_only_turn_classification() -> None:
    assert is_midwork_text_only_turn("") is True
    assert is_midwork_text_only_turn(None) is True
    assert is_midwork_text_only_turn("[Ghi chú quan sát]: Full inbox has 30 emails. Let me check.") is True
    assert is_midwork_text_only_turn("The file is missing. Let me retry with pdftotext.") is True
    assert is_midwork_text_only_turn("Đã hoàn thành. Đã ghi `/app/output/answer.json`.") is False
    assert is_midwork_text_only_turn("Hoàn tất toàn bộ xử lý phiếu chi.") is False


async def test_midwork_text_only_turns_do_not_consume_verifier_rounds(tmp_path: Path) -> None:
    cfg = HarnessConfig(max_steps=10)
    rec = TrajectoryRecorder(tmp_path)
    reg = ToolRegistry()

    class _FakeVerifier:
        def __init__(self) -> None:
            self.calls = 0

        async def verify(self, *, instruction: str, recon: ReconReport) -> VerificationReport:
            self.calls += 1
            return VerificationReport(passed=True, read_only_intact=True, output_files=["/app/output/answer.json"])

    class _MidworkRouter:
        def __init__(self) -> None:
            self.turn = 0

        async def complete(self, *, tier: ModelTier, messages: list[dict[str, Any]], **kwargs: Any) -> LLMResult:
            self.turn += 1
            if self.turn == 1:
                txt = "[Ghi chú quan sát]: I have the price table. Now let me explore web."
            elif self.turn == 2:
                txt = ""
            elif self.turn == 3:
                txt = "File missing in listing. Let me retry."
            else:
                txt = "Đã hoàn thành nhiệm vụ và ghi /app/output/answer.json."
            return LLMResult(
                f"r{self.turn}",
                "v-pro",
                tier,
                txt,
                None,
                [],
                "stop",
                TokenUsage(10, 5, 15),
                {"role": "assistant", "content": txt},
            )

    verifier = _FakeVerifier()
    router = _MidworkRouter()
    orch = HarnessOrchestrator(
        config=cfg,
        router=router,  # type: ignore[arg-type]
        recorder=rec,
        registry=reg,
        verifier=verifier,
    )
    await orch.execute(instruction="test", recon=ReconReport(mode=TaskMode.CLI_WEB), context=AgentContext())
    assert router.turn == 4
    # Verifier must only run ONCE on the genuine completion stop, NOT on the 3 mid-work nudges!
    assert verifier.calls == 1


async def test_router_global_semaphore_limits_inflight_requests(tmp_path: Path) -> None:
    cfg = HarnessConfig(
        max_concurrent_llm_calls=2,
        models={"v-pro": "org/v-pro", "v-swift": "org/v-swift", "v-flash": "org/v-flash"},
    )
    rec = TrajectoryRecorder(tmp_path)
    inflight = 0
    peak_inflight = 0

    class _TrackedCompletions:
        async def create(self, **kwargs: Any) -> Any:
            nonlocal inflight, peak_inflight
            inflight += 1
            peak_inflight = max(peak_inflight, inflight)
            await asyncio.sleep(0.06)
            inflight -= 1

            class _M:
                content = "ok"
                reasoning_content = None

                def model_dump(self, exclude_none: bool = True) -> dict[str, Any]:
                    return {"role": "assistant", "content": "ok"}

            return SimpleNamespace(
                id="r-sem",
                model=kwargs["model"],
                choices=[SimpleNamespace(message=_M(), finish_reason="stop")],
                usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1, total_tokens=2),
            )

    client = SimpleNamespace(chat=SimpleNamespace(completions=_TrackedCompletions()))
    router = VNPTLLMRouter(
        base_url="http://localhost/v1",
        api_key="dummy_key_12345678",
        config=cfg,
        recorder=rec,
        client=client,  # type: ignore[arg-type]
    )

    msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]
    await asyncio.gather(*(router.complete(tier=ModelTier.PRO, messages=msgs) for _ in range(6)))
    assert peak_inflight <= 2


def test_context_manager_proactively_shrinks_old_tool_outputs_at_22k() -> None:
    cm = ContextManager(proactive_shrink_budget=4000, soft_token_budget=44000, old_tool_output_cap=400)
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "task"},
    ]
    for i in range(6):
        messages.append(
            {
                "role": "assistant",
                "tool_calls": [{"id": f"c{i}", "type": "function", "function": {"name": "run_python", "arguments": "{}"}}],
            }
        )
        messages.append({"role": "tool", "tool_call_id": f"c{i}", "content": "X" * 3500})

    prepared = cm.prepare(messages)
    # First tool turn (regulation/recon at index 3) is PROTECTED, middle tool turn (index 5) is compressed, newest stays full!
    assert len(prepared[3]["content"]) == 3500
    assert len(prepared[5]["content"]) < 600
    assert len(prepared[-1]["content"]) == 3500
