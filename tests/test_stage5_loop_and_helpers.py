"""Unit tests for Stage 5 anti-loop detection and deterministic container helpers."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from harbor.models.agent.context import AgentContext

from conflict_roi.config import HarnessConfig
from conflict_roi.llm import TrajectoryRecorder
from conflict_roi.loop import HarnessOrchestrator
from conflict_roi.models import LLMResult, ModelTier, ReconReport, TaskMode, TokenUsage, ToolResult
from conflict_roi.tools import ToolRegistry
from conflict_roi.tools.helpers import (
    parse_date_vn,
    parse_vnd,
    read_session_cookie,
    write_csv_utf8,
    write_json_utf8,
)


def test_deterministic_helpers(tmp_path: Path) -> None:
    assert parse_vnd("1.250.000 đ") == 1250000
    assert parse_vnd("1,250,000 VND") == 1250000
    assert parse_vnd("-500.000") == -500000
    assert parse_date_vn("22/12/2026 14:30:00") == "2026-12-22"
    assert parse_date_vn("2026-08-09") == "2026-08-09"

    sess = tmp_path / ".session"
    sess.write_text("session=abc123\n", encoding="utf-8")
    assert read_session_cookie(str(sess)) == {"Cookie": "session=abc123"}

    out_json = write_json_utf8(tmp_path / "out" / "answer.json", {"tong": 1250000})
    assert json.loads(out_json.read_text(encoding="utf-8")) == {"tong": 1250000}

    out_csv = write_csv_utf8(
        tmp_path / "out" / "ket_qua.csv",
        ["truong", "gia_tri"],
        [{"truong": "tong_tien", "gia_tri": 1250000}],
    )
    lines = out_csv.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "truong,gia_tri"
    assert lines[1] == "tong_tien,1250000"


class _FakeRouter:
    def __init__(self) -> None:
        self.tiers_used: list[ModelTier] = []
        self.efforts_used: list[str | None] = []
        self.step = 0

    async def complete(self, *, tier: ModelTier, messages: list[dict[str, Any]], **kwargs: Any) -> LLMResult:
        self.tiers_used.append(tier)
        self.efforts_used.append(kwargs.get("reasoning_effort"))
        self.step += 1
        if self.step in (1, 2):
            call = {
                "id": f"c{self.step}",
                "type": "function",
                "function": {"name": "noop", "arguments": '{"x":1}'},
            }
            return LLMResult(
                response_id=f"resp-{self.step}",
                model="v-swift",
                tier=tier,
                content=None,
                reasoning_content=None,
                tool_calls=[call],
                finish_reason="tool_calls",
                usage=TokenUsage(10, 5, 15),
                raw_message={"role": "assistant", "tool_calls": [call]},
            )
        return LLMResult(
            response_id=f"resp-{self.step}",
            model="v-pro",
            tier=tier,
            content="done",
            reasoning_content=None,
            tool_calls=[],
            finish_reason="stop",
            usage=TokenUsage(10, 5, 15),
            raw_message={"role": "assistant", "content": "done"},
        )


async def test_loop_detector_escalates_to_pro(tmp_path: Path) -> None:
    cfg = HarnessConfig(max_steps=5)
    recorder = TrajectoryRecorder(tmp_path)
    router = _FakeRouter()
    registry = ToolRegistry()

    async def noop(x: int) -> ToolResult:
        return ToolResult(tool_name="noop", ok=True, output=f"ok {x}")

    registry.register(
        name="noop",
        description="noop",
        parameters={"type": "object", "properties": {"x": {"type": "integer"}}},
        handler=noop,
    )

    orch = HarnessOrchestrator(
        config=cfg,
        router=router,  # type: ignore[arg-type]
        recorder=recorder,
        registry=registry,
    )
    await orch.execute(
        instruction="test",
        recon=ReconReport(mode=TaskMode.HTTP_GUI),
        context=AgentContext(),
    )
    # Default routing uses PRO (low -> low -> medium on loop escalation)
    assert router.tiers_used == [ModelTier.PRO, ModelTier.PRO, ModelTier.PRO]
    assert router.efforts_used == ["low", "low", "medium"]
