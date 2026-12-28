"""Main async Observe -> Think -> Act -> Verify orchestration loop."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import time
from typing import Any

from harbor.models.agent.context import AgentContext, ModelUsage

from conflict_roi.config import HarnessConfig
from conflict_roi.llm import ContextLengthError, TrajectoryRecorder, VNPTLLMRouter
from conflict_roi.models import ModelTier, ReconReport, TaskMode, ToolResult
from conflict_roi.prompts import build_initial_user_message, build_system_prompt
from conflict_roi.tools import ToolRegistry

logger = logging.getLogger(__name__)

_PARALLEL_READONLY_TOOLS = frozenset(
    {"read_pdf", "inspect_image", "inspect_images_batch", "analyze_large_text"}
)
_MAX_PARALLEL_TOOL_CALLS = 4

_COMPLETION_MARKERS = (
    "đã hoàn thành",
    "đã hoàn tất",
    "hoàn tất",
    "hoàn thành",
    "nhiệm vụ hoàn tất",
    "đã lưu đáp án",
    "task completed",
    "completed successfully",
)
_CONTINUATION_MARKERS = (
    "let me ",
    "let's ",
    "i will ",
    "i need to ",
    "tôi sẽ ",
    "hãy thử ",
    "tiếp theo",
    "retry",
    "missing in the listing",
)


def is_midwork_text_only_turn(content: str | None) -> bool:
    """Detect accidental mid-work text-only assistant turns that forgot to emit tool_calls."""
    text = (content or "").strip()
    if not text:
        return True
    low = text.lower()
    if any(m in low for m in _COMPLETION_MARKERS):
        return False
    if text.startswith("[Ghi chú quan sát]"):
        return True
    return any(m in low for m in _CONTINUATION_MARKERS)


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
        force_xhigh: bool = False,
        near_deadline: bool,
        urgent_flush: bool = False,
        last_turn_was_code_only: bool = False,
    ) -> tuple[ModelTier, bool, str | None]:
        """Choose (tier, thinking, reasoning_effort) for the current turn.

        Tri-Model Orchestration (6:5:4 TPM & 1:2:4 weighted-token aligned):
        - V Pro handles 100% of GUI tasks (pixel precision), Step 1-2 planning,
          every 3rd checkpoint step on CLI/Web, all PDF/OCR policy synthesis,
          all error recovery/loop breaks, Verifier fixes, and deadline finalization.
        - V Swift (enable_thinking=True, x2 cost, dedicated 66.7K/100K TPM & 50M/day bucket)
          handles intermediate routine `cli_web` code-execution turns between V Pro checkpoints
          when `config.enable_tri_model_cli` is enabled and zero errors/loops exist.
        - V Flash (128K, x1 cost) handles large-text extraction & middle-history compaction.
        """
        if urgent_flush:
            return ModelTier.PRO, False, None
        if near_deadline:
            return ModelTier.PRO, False, "low"
        if force_xhigh:
            return ModelTier.PRO, False, "xhigh"
        if force_pro_audit or evidence_just_loaded or consecutive_errors >= 2 or loop_detected:
            return ModelTier.PRO, False, "medium"
        if (
            self.config.enable_tri_model_cli
            and mode == TaskMode.CLI_WEB
            and step >= 3
            and step % 3 != 0
            and consecutive_errors == 0
            and last_turn_was_code_only
        ):
            return ModelTier.SWIFT, True, None
        return ModelTier.PRO, False, "low"

    async def _execute_tool_calls(
        self,
        tool_calls: list[dict[str, Any]],
    ) -> list[tuple[str, str, ToolResult]]:
        """Execute tool calls, running contiguous read-only calls concurrently (Semaphore(4))."""
        results: list[tuple[str, str, ToolResult]] = []
        sem = asyncio.Semaphore(_MAX_PARALLEL_TOOL_CALLS)
        idx = 0
        n = len(tool_calls)

        while idx < n:
            call = tool_calls[idx]
            fn = call.get("function") or {}
            fn_name = str(fn.get("name") or "")

            if fn_name in _PARALLEL_READONLY_TOOLS:
                batch: list[tuple[str, str, Any]] = []
                while idx < n:
                    c = tool_calls[idx]
                    cf = c.get("function") or {}
                    cname = str(cf.get("name") or "")
                    if cname not in _PARALLEL_READONLY_TOOLS:
                        break
                    batch.append((str(c.get("id") or ""), cname, cf.get("arguments", "{}")))
                    idx += 1

                if len(batch) == 1:
                    cid, cname, raw_args = batch[0]
                    res = await self.registry.dispatch(cname, raw_args)
                    results.append((cid, cname, res))
                else:
                    async def _run_one(cid: str, cname: str, raw_args: Any) -> tuple[str, str, ToolResult]:
                        async with sem:
                            r = await self.registry.dispatch(cname, raw_args)
                            return (cid, cname, r)

                    gathered = await asyncio.gather(*(_run_one(cid, cn, ra) for cid, cn, ra in batch))
                    results.extend(gathered)
            else:
                cid = str(call.get("id") or "")
                raw_args = fn.get("arguments", "{}")
                res = await self.registry.dispatch(fn_name, raw_args)
                results.append((cid, fn_name, res))
                idx += 1

        return results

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
        deadline = start_time + self.config.task_timeout_sec
        if hasattr(self.router, "set_task_deadline"):
            self.router.set_task_deadline(deadline)
        if hasattr(self.registry, "set_task_deadline"):
            self.registry.set_task_deadline(deadline)
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": build_system_prompt(recon.mode)},
            {"role": "user", "content": build_initial_user_message(instruction, recon)},
        ]

        consecutive_errors = 0
        deadline_warned = False
        urgent_flush_warned = False
        step_budget_warned = False
        flash_compactions = 0
        verifier_rounds = 0
        continuation_nudges = 0
        force_pro_audit = False
        force_xhigh = False
        xhigh_budget = 1
        evidence_just_loaded = False
        pro_evidence_budget = 3
        last_call_sig = ""
        recent_call_sigs: list[str] = []
        repeat_call_count = 0
        loop_detected = False
        last_turn_was_code_only = False
        effective_max_steps = (
            max(self.config.max_steps, self.config.max_gui_steps)
            if (recon.mode != TaskMode.CLI_WEB and self.config.max_steps >= 25)
            else self.config.max_steps
        )

        for step in range(1, effective_max_steps + 1):
            elapsed = time.monotonic() - start_time
            remaining = self.config.task_timeout_sec - elapsed
            if remaining <= 18.0:
                logger.warning("Hard timeout imminent (%.1fs left); stopping cleanly", remaining)
                break

            urgent_flush = remaining <= 60.0
            effective_soft_deadline = (
                min(self.config.soft_deadline_sec, self.config.task_timeout_sec - 190.0)
                if recon.mode != TaskMode.CLI_WEB and self.config.task_timeout_sec >= 300.0
                else self.config.soft_deadline_sec
            )
            near_deadline = elapsed >= effective_soft_deadline
            if urgent_flush and not urgent_flush_warned:
                urgent_flush_warned = True
                deadline_warned = True
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            f"KHẨN CẤP: Chỉ còn khoảng {int(remaining)} giây cuối! "
                            "Hãy lập tức ghi kết quả đầy đủ nhất hiện có vào `/app/output/` "
                            "(và bấm Lưu/Xác nhận cuối cùng trên Web/GUI nếu đang mở), rồi kết thúc ngay."
                        ),
                    }
                )
            elif near_deadline and not deadline_warned:
                deadline_warned = True
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            f"Lưu ý điều tiết thời gian: còn khoảng {int(remaining)} giây. "
                            "Hãy tập trung xử lý gọn toàn bộ các bản ghi/điều kiện bắt buộc còn lại bằng script Python gọn "
                            "(tránh mở nhánh thử nghiệm phụ không cần thiết) để kịp ghi kết quả đầy đủ vào `/app/output/` "
                            "và xác nhận hoàn tất thao tác Web/GUI."
                        ),
                    }
                )
            elif (
                not deadline_warned
                and not step_budget_warned
                and effective_max_steps >= 8
                and step >= effective_max_steps - 2
            ):
                step_budget_warned = True
                steps_left = effective_max_steps - step + 1
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            f"CẢNH BÁO NGÂN SÁCH BƯỚC: Chỉ còn {steps_left} bước thực thi cuối cùng "
                            f"(bước {step}/{effective_max_steps})! Hãy ngừng khám phá thêm, lập tức tổng hợp "
                            "dữ liệu hiện có để ghi tệp kết quả vào `/app/output/` (hoặc bấm Lưu/Duyệt hoàn tất "
                            "trên GUI), rồi kết thúc ngay."
                        ),
                    }
                )

            if self.context_manager is not None:
                if (
                    flash_compactions < 4
                    and step >= 10
                    and not urgent_flush
                    and remaining > 110.0
                    and hasattr(self.context_manager, "compress_middle_with_flash")
                ):
                    messages, did_compact = await self.context_manager.compress_middle_with_flash(
                        messages,
                        self.router,
                        token_threshold=self.config.flash_compress_token_threshold,
                    )
                    if did_compact:
                        flash_compactions += 1
                messages = self.context_manager.prepare(messages)

            tier, thinking, effort = self._select_step_tier(
                mode=recon.mode,
                step=step,
                consecutive_errors=consecutive_errors,
                loop_detected=loop_detected,
                evidence_just_loaded=evidence_just_loaded,
                force_pro_audit=force_pro_audit,
                force_xhigh=force_xhigh,
                near_deadline=near_deadline,
                urgent_flush=urgent_flush,
                last_turn_was_code_only=last_turn_was_code_only,
            )
            loop_detected = False
            evidence_just_loaded = False
            force_pro_audit = False
            force_xhigh = False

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
                    est_after = self.context_manager.estimate_total_tokens(messages)
                else:
                    messages = _trim_messages_simple(messages)
                    est_after = 60000
                retry_tier = ModelTier.PRO if est_after < 52000 else ModelTier.FLASH
                result = await self.router.complete(
                    tier=retry_tier,
                    messages=messages,
                    tools=self.registry.schemas,
                    tool_choice="auto",
                    thinking=(retry_tier == ModelTier.FLASH),
                    reasoning_effort="low" if retry_tier == ModelTier.PRO else None,
                    tag=f"step_{step}_compressed",
                )

            _sync_agent_context(context, self.recorder, mode=recon.mode.value, steps=step)
            messages.append(result.raw_message)

            if not result.tool_calls:
                # Guard against accidental mid-work text-only turns (do NOT burn verifier_rounds!)
                if (
                    is_midwork_text_only_turn(result.content)
                    and continuation_nudges < 5
                    and not urgent_flush
                ):
                    continuation_nudges += 1
                    logger.info("Mid-work text-only turn detected at step %d; nudging tool call", step)
                    messages.append(
                        {
                            "role": "user",
                            "content": (
                                "Bạn vừa phản hồi dạng văn bản mà chưa gọi công cụ nào. "
                                "Hãy lập tức gọi công cụ tiếp theo để hoàn tất nhiệm vụ; chỉ dừng lại "
                                "sau khi đã ghi đủ tệp `/app/output/` và xác nhận hoàn thành."
                            ),
                        }
                    )
                    continue

                # Phase 2: Deterministic Gate & Output Contract Verifier (0 LLM tokens, up to 3 rounds, active down to >24s)
                rem_now = self.config.task_timeout_sec - (time.monotonic() - start_time)
                if self.verifier is not None and verifier_rounds < 3 and rem_now > 24.0:
                    verifier_rounds += 1
                    verify_timeout = min(20, max(5, int(rem_now - 16.0)))
                    if "timeout_sec" in inspect.signature(self.verifier.verify).parameters:
                        report = await self.verifier.verify(
                            instruction=instruction,
                            recon=recon,
                            timeout_sec=verify_timeout,
                        )
                    else:
                        report = await self.verifier.verify(instruction=instruction, recon=recon)
                    if not report.passed:
                        force_pro_audit = True
                        if verifier_rounds >= 2 and xhigh_budget > 0 and rem_now > 180.0:
                            force_xhigh = True
                            xhigh_budget -= 1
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
            visual_stall_streak = 0
            executed_calls = await self._execute_tool_calls(result.tool_calls)
            executed_names: list[str] = []
            for call_id, fn_name, tool_res in executed_calls:
                executed_names.append(fn_name)
                if fn_name in _PARALLEL_READONLY_TOOLS:
                    called_evidence_tool = True
                if not tool_res.ok:
                    step_had_error = True
                vs = int((tool_res.metadata or {}).get("visual_stall_streak") or 0)
                if vs > visual_stall_streak:
                    visual_stall_streak = vs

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
            last_turn_was_code_only = (
                bool(executed_names)
                and not step_had_error
                and all(n in ("run_python", "run_shell") for n in executed_names)
            )

            # Anti-loop detection: consecutive exact repeats, period-2/3 cycles, or GUI visual stalls
            sig = self._calls_signature(result.tool_calls)
            period2_cycle = (
                len(recent_call_sigs) >= 3
                and sig == recent_call_sigs[-2]
                and last_call_sig == recent_call_sigs[-3]
                and sig != last_call_sig
            )
            if sig == last_call_sig or period2_cycle:
                repeat_call_count += 1
            else:
                repeat_call_count = 0
            last_call_sig = sig
            recent_call_sigs.append(sig)
            if len(recent_call_sigs) > 6:
                recent_call_sigs = recent_call_sigs[-6:]

            if repeat_call_count >= 1 or visual_stall_streak >= 2:
                loop_detected = True
                if (repeat_call_count >= 2 or visual_stall_streak >= 3) and xhigh_budget > 0 and remaining > 180.0:
                    force_xhigh = True
                    xhigh_budget -= 1
                if repeat_call_count >= 1:
                    messages.append(
                        {
                            "role": "user",
                            "content": (
                                "CẢNH BÁO VÒNG LẶP: Bạn vừa lặp lại chuỗi thao tác giống bước trước. "
                                "Hãy phân tích nguyên nhân, đổi chiến lược khác (hoặc dùng `run_python` kiểm tra trực tiếp) "
                                "thay vì lặp lại lệnh cũ."
                            ),
                        }
                    )

        # Ensure trajectory.json always exists even if loop exited early
        self.recorder.flush()
