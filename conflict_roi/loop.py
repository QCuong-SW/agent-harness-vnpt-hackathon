"""Main async Observe -> Think -> Act -> Verify orchestration loop."""

from __future__ import annotations

import hashlib
import json
import logging
import time
from typing import Any

from harbor.models.agent.context import AgentContext, ModelUsage

from conflict_roi.config import HarnessConfig
from conflict_roi.llm import ContextLengthError, TrajectoryRecorder, VNPTLLMRouter
from conflict_roi.models import ModelTier, ReconReport, TaskMode
from conflict_roi.prompts import build_initial_user_message, build_system_prompt
from conflict_roi.tools import ToolRegistry

logger = logging.getLogger(__name__)


def _sync_agent_context(
    context: AgentContext,
    recorder: TrajectoryRecorder,
    *,
    mode: str,
    steps: int,
) -> None:
    """Continuously sync live token usage into Harbor's AgentContext."""
    totals = recorder.totals
    context.n_input_tokens = totals["prompt_tokens"]
    context.n_output_tokens = totals["completion_tokens"]
    context.model_usage = {
        model_id: ModelUsage(
            n_input_tokens=stats["prompt_tokens"],
            n_output_tokens=stats["completion_tokens"],
        )
        for model_id, stats in recorder.per_model_usage.items()
    }
    meta = dict(context.metadata or {})
    meta.update({"mode": mode, "steps": steps})
    context.metadata = meta


def _trim_messages_simple(messages: list[dict[str, Any]], keep_tail: int = 10) -> list[dict[str, Any]]:
    """Emergency fallback trimmer keeping system + initial user message + recent complete turns."""
    if len(messages) <= keep_tail + 2:
        return messages
    head = messages[:2]
    tail = messages[-keep_tail:]
    # Never start tail with an orphaned 'tool' message
    while tail and tail[0].get("role") == "tool":
        tail = tail[1:]
    summary = {
        "role": "user",
        "content": (
            "[Hệ thống: Đã rút gọn các bước trung gian cũ để tránh vượt giới hạn ngữ cảnh. "
            "Hãy tiếp tục từ trạng thái hiện tại trong container và hoàn tất `/app/output/`.]"
        ),
    }
    return [*head, summary, *tail]


class HarnessOrchestrator:
    """Tiered Observe -> Think -> Act -> Verify loop with soft-deadline & escalation."""

    def __init__(
        self,
        *,
        config: HarnessConfig,
        router: VNPTLLMRouter,
        recorder: TrajectoryRecorder,
        registry: ToolRegistry,
        context_manager: Any | None = None,
        verifier: Any | None = None,
    ) -> None:
        self.config = config
        self.router = router
        self.recorder = recorder
        self.registry = registry
        self.context_manager = context_manager
        self.verifier = verifier

    def _select_step_tier(
        self,
        *,
        mode: TaskMode,
        step: int,
        consecutive_errors: int,
        loop_detected: bool,
        evidence_just_loaded: bool,
        force_pro_audit: bool,
        near_deadline: bool,
    ) -> tuple[ModelTier, bool, str | None]:
        """Choose (tier, thinking, reasoning_effort) for the current turn.

        Data-driven routing:
        - CLI/Web tasks run primarily on V Pro (low for fast execution, medium when
          synthesizing PDF/image policies or recovering from errors) -> fewer steps,
          higher accuracy, zero premature wrong writes, and lower total tokens.
        - GUI tasks run fast visual loops on V Swift (escalating to V Pro medium
          on PDF policy synthesis, repeated errors, or loops).
        """
        if near_deadline:
            return ModelTier.SWIFT, False, None
        if force_pro_audit or evidence_just_loaded or consecutive_errors >= 2 or loop_detected:
            return ModelTier.PRO, False, "medium"
        if mode == TaskMode.CLI_WEB:
            return ModelTier.PRO, False, "low"
        return ModelTier.SWIFT, False, None

    @staticmethod
    def _calls_signature(tool_calls: list[dict[str, Any]]) -> str:
        normalized = [
            (
                str((c.get("function") or {}).get("name") or ""),
                str((c.get("function") or {}).get("arguments") or ""),
            )
            for c in tool_calls
        ]
        raw = json.dumps(normalized, sort_keys=True, ensure_ascii=False).encode("utf-8")
        return hashlib.sha1(raw).hexdigest()

    async def execute(
        self,
        *,
        instruction: str,
        recon: ReconReport,
        context: AgentContext,
    ) -> None:
        start_time = time.monotonic()
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": build_system_prompt(recon.mode)},
            {"role": "user", "content": build_initial_user_message(instruction, recon)},
        ]

        consecutive_errors = 0
        deadline_warned = False
        verifier_rounds = 0
        force_pro_audit = False
        evidence_just_loaded = False
        pro_evidence_budget = 3
        last_call_sig = ""
        repeat_call_count = 0
        loop_detected = False
        effective_max_steps = (
            max(self.config.max_steps, 40)
            if recon.mode != TaskMode.CLI_WEB
            else self.config.max_steps
        )

        for step in range(1, effective_max_steps + 1):
            elapsed = time.monotonic() - start_time
            remaining = self.config.task_timeout_sec - elapsed
            if remaining <= 25.0:
                logger.warning("Hard timeout imminent (%.1fs left); stopping cleanly", remaining)
                break

            near_deadline = elapsed >= self.config.soft_deadline_sec
            if near_deadline and not deadline_warned:
                deadline_warned = True
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "CẢNH BÁO THỜI GIAN: Chỉ còn dưới 80 giây trước giới hạn 10 phút! "
                            "Hãy ngừng khám phá thêm, lập tức hoàn tất và ghi kết quả tốt nhất vào "
                            "`/app/output/` (và lưu thao tác Web/GUI nếu có), sau đó kết thúc ngay."
                        ),
                    }
                )

            if self.context_manager is not None:
                messages = self.context_manager.prepare(messages)

            tier, thinking, effort = self._select_step_tier(
                mode=recon.mode,
                step=step,
                consecutive_errors=consecutive_errors,
                loop_detected=loop_detected,
                evidence_just_loaded=evidence_just_loaded,
                force_pro_audit=force_pro_audit,
                near_deadline=near_deadline,
            )
            loop_detected = False
            evidence_just_loaded = False
            force_pro_audit = False

            try:
                result = await self.router.complete(
                    tier=tier,
                    messages=messages,
                    tools=self.registry.schemas,
                    tool_choice="auto",
                    thinking=thinking,
                    reasoning_effort=effort,
                    tag=f"step_{step}",
                )
            except ContextLengthError:
                logger.warning("Context overflow at step %d; compressing history", step)
                if self.context_manager is not None:
                    messages = self.context_manager.compress_emergency(messages)
                else:
                    messages = _trim_messages_simple(messages)
                result = await self.router.complete(
                    tier=ModelTier.FLASH,
                    messages=messages,
                    tools=self.registry.schemas,
                    tool_choice="auto",
                    thinking=False,
                    tag=f"step_{step}_compressed",
                )

            _sync_agent_context(context, self.recorder, mode=recon.mode.value, steps=step)
            messages.append(result.raw_message)

            if not result.tool_calls:
                # Phase 2: Deterministic Gate & Output Contract Verifier (0 LLM tokens)
                if self.verifier is not None and verifier_rounds < 1 and not near_deadline:
                    verifier_rounds += 1
                    report = await self.verifier.verify(instruction=instruction, recon=recon)
                    if not report.passed:
                        force_pro_audit = True
                        messages.append(
                            {
                                "role": "user",
                                "content": (
                                    report.to_feedback_text()
                                    + "\nHãy khắc phục toàn bộ vấn đề trên bằng công cụ "
                                    "(KHÔNG gửi lại email/POST đã thực hiện) rồi xác nhận lại."
                                ),
                            }
                        )
                        continue
                break

            step_had_error = False
            called_evidence_tool = False
            for call in result.tool_calls:
                call_id = str(call.get("id") or "")
                fn = call.get("function") or {}
                fn_name = str(fn.get("name") or "")
                raw_args = fn.get("arguments", "{}")
                if fn_name in ("read_pdf", "inspect_image"):
                    called_evidence_tool = True

                tool_res = await self.registry.dispatch(fn_name, raw_args)
                if not tool_res.ok:
                    step_had_error = True

                if tool_res.image_data_url:
                    tool_content: Any = [
                        {"type": "text", "text": tool_res.output},
                        {"type": "image_url", "image_url": {"url": tool_res.image_data_url}},
                    ]
                else:
                    tool_content = tool_res.output

                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "content": tool_content,
                    }
                )

            if called_evidence_tool and pro_evidence_budget > 0:
                evidence_just_loaded = True
                pro_evidence_budget -= 1

            consecutive_errors = consecutive_errors + 1 if step_had_error else 0

            # Anti-loop detection: identical tool calls repeated consecutively -> escalate & nudge
            sig = self._calls_signature(result.tool_calls)
            if sig == last_call_sig:
                repeat_call_count += 1
            else:
                last_call_sig = sig
                repeat_call_count = 0

            if repeat_call_count >= 1:
                loop_detected = True
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "CẢNH BÁO VÒNG LẶP: Bạn vừa gọi lại thao tác giống hệt bước trước. "
                            "Hãy phân tích nguyên nhân, đổi chiến lược khác (hoặc dùng `run_python` kiểm tra trực tiếp) "
                            "thay vì lặp lại lệnh cũ."
                        ),
                    }
                )

        # Ensure trajectory.json always exists even if loop exited early
        self.recorder.flush()
