"""Async VNPT AI 3-model router and atomic trajectory recorder.

Strictly complies with VNPT-AI-Hackathon-2026_LLM-API-Integration_v1.0.pdf:
- Uses AsyncOpenAI with runtime base_url and api_key from Harbor model_connection.
- V Flash / V Swift thinking controlled via extra_body={"chat_template_kwargs": {"enable_thinking": bool}}.
- V Pro reasoning controlled via reasoning_effort in {"low", "medium", "xhigh"} or omitted (NEVER minimal/high/max).
- Enforces max_tokens >= 8192 whenever thinking/reasoning is enabled.
- Atomically writes self.logs_dir/trajectory.json (with response.id) after every call, redacting API keys.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from openai import (
    APIConnectionError,
    APIError,
    AsyncOpenAI,
    BadRequestError,
    InternalServerError,
    RateLimitError,
)

from conflict_roi.config import HarnessConfig
from conflict_roi.models import LLMResult, ModelTier, TokenUsage

logger = logging.getLogger(__name__)

VALID_PRO_EFFORTS = frozenset({"low", "medium", "xhigh"})
INFRA_ERROR_NAMES = frozenset(
    {"ServiceUnavailableError", "InternalServerError", "APIConnectionError", "RateLimitError"}
)


class ContextLengthError(RuntimeError):
    """Raised when the gateway rejects a request due to context length overflow."""


class TrajectoryRecorder:
    """Atomic, secret-redacting writer for Harbor's required agent/trajectory.json."""

    def __init__(self, logs_dir: Path, secrets: list[str] | None = None) -> None:
        self.logs_dir = Path(logs_dir)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.trajectory_path = self.logs_dir / "trajectory.json"
        self._secrets = [s for s in (secrets or []) if s and len(s) >= 8]
        self._steps: list[dict[str, Any]] = []
        self._totals: dict[str, int] = {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
        }
        self._per_model: dict[str, dict[str, int]] = {}
        self._metadata: dict[str, Any] = {}

    def set_metadata(self, **kwargs: Any) -> None:
        self._metadata.update(kwargs)

    @property
    def totals(self) -> dict[str, int]:
        return dict(self._totals)

    @property
    def per_model_usage(self) -> dict[str, dict[str, int]]:
        return {k: dict(v) for k, v in self._per_model.items()}

    def _scrub(self, value: Any) -> Any:
        if not self._secrets:
            return value
        if isinstance(value, str):
            out = value
            for secret in self._secrets:
                if secret in out:
                    out = out.replace(secret, "[REDACTED]")
            return out
        if isinstance(value, list):
            return [self._scrub(v) for v in value]
        if isinstance(value, dict):
            return {k: self._scrub(v) for k, v in value.items()}
        return value

    def record(self, result: LLMResult, *, tag: str = "main") -> None:
        """Append one LLM turn and atomically persist trajectory.json."""
        step_idx = len(self._steps) + 1
        entry = {
            "step": step_idx,
            "timestamp": datetime.now(UTC).isoformat(timespec="seconds"),
            "tag": tag,
            "tier": result.tier.value,
            "model": result.model,
            "response_id": result.response_id,
            "finish_reason": result.finish_reason,
            "usage": {
                "prompt_tokens": result.usage.prompt_tokens,
                "completion_tokens": result.usage.completion_tokens,
                "total_tokens": result.usage.total_tokens,
            },
            "content": self._scrub(result.content),
            "reasoning_content": self._scrub(result.reasoning_content),
            "tool_calls": self._scrub(result.tool_calls),
        }
        self._steps.append(entry)

        self._totals["prompt_tokens"] += result.usage.prompt_tokens
        self._totals["completion_tokens"] += result.usage.completion_tokens
        self._totals["total_tokens"] += result.usage.total_tokens

        model_stats = self._per_model.setdefault(
            result.model,
            {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "calls": 0},
        )
        model_stats["prompt_tokens"] += result.usage.prompt_tokens
        model_stats["completion_tokens"] += result.usage.completion_tokens
        model_stats["total_tokens"] += result.usage.total_tokens
        model_stats["calls"] += 1

        self.flush()

    def flush(self) -> None:
        """Atomically write trajectory.json so timeouts never corrupt the file."""
        payload = {
            "schema_version": 1,
            "agent": "conflict_roi",
            "metadata": self._scrub(self._metadata),
            "usage": self._totals,
            "per_model_usage": self._per_model,
            "steps": self._steps,
        }
        tmp_path = self.logs_dir / "trajectory.json.tmp"
        serialized = json.dumps(payload, ensure_ascii=False, indent=2)
        for secret in self._secrets:
            if secret in serialized:
                serialized = serialized.replace(secret, "[REDACTED]")
        tmp_path.write_text(serialized, encoding="utf-8")
        os.replace(tmp_path, self.trajectory_path)


def extract_working_memory_note(reasoning: str | None, *, max_chars: int = 460) -> str:
    """Distill factual observations from reasoning_content when assistant.content is empty.

    Prevents multi-tab / multi-page amnesia on tool-calling turns where the model records
    OCR rows or table observations inside `reasoning_content` and leaves `content` empty,
    without replaying raw multi-kilobyte chain-of-thought back into the prompt.
    """
    if not reasoning:
        return ""
    lines = [ln.strip() for ln in reasoning.splitlines() if ln.strip()]
    if not lines:
        return ""

    # Prioritize structured factual lines (bullets, numbered rows, table pipes, key: value)
    factual = [
        ln
        for ln in lines
        if (
            ln.startswith(("-", "*", "•", "|"))
            or (len(ln) > 2 and ln[0].isdigit() and ln[1] in (".", ")"))
            or (":" in ln and any(ch.isdigit() for ch in ln))
        )
    ]
    selected = factual[-8:] if factual else lines[-4:]
    joined = "\n".join(selected).strip()
    if not joined:
        return ""
    if len(joined) > max_chars:
        joined = joined[-max_chars:]
    return f"[Ghi chú quan sát]:\n{joined}"


def build_vnpt_request_kwargs(
    *,
    model: str,
    tier: ModelTier,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
    tool_choice: str | dict[str, Any] | None = None,
    thinking: bool = False,
    reasoning_effort: str | None = None,
    max_tokens: int | None = None,
    temperature: float | None = None,
) -> dict[str, Any]:
    """Build VNPT-compliant Chat Completions kwargs for AsyncOpenAI."""
    is_pro = tier == ModelTier.PRO or model.endswith("/v-pro") or model == "v-pro"

    eff_max_tokens = max_tokens
    kwargs: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "stream": False,
    }

    if is_pro:
        if reasoning_effort is not None:
            effort = reasoning_effort.strip().lower()
            if effort not in VALID_PRO_EFFORTS:
                raise ValueError(
                    f"Unsupported V Pro reasoning_effort={reasoning_effort!r}; "
                    f"must be one of {sorted(VALID_PRO_EFFORTS)} or None"
                )
            kwargs["reasoning_effort"] = effort
            eff_max_tokens = max(eff_max_tokens or 8192, 8192)
            # Lower sampling variance for Pass^3 reproducibility while keeping CoT fluent
            default_temp = 0.4 if effort == "low" else 0.6
            kwargs["temperature"] = default_temp if temperature is None else temperature
        else:
            eff_max_tokens = eff_max_tokens or 8192
            kwargs["temperature"] = 0.0 if temperature is None else temperature
    else:
        if thinking:
            kwargs["extra_body"] = {"chat_template_kwargs": {"enable_thinking": True}}
            eff_max_tokens = max(eff_max_tokens or 8192, 8192)
            kwargs["temperature"] = 0.5 if temperature is None else temperature
        else:
            eff_max_tokens = eff_max_tokens or 8192
            kwargs["temperature"] = 0.0 if temperature is None else temperature

    kwargs["max_tokens"] = eff_max_tokens

    if tools:
        kwargs["tools"] = tools
        kwargs["tool_choice"] = tool_choice or "auto"

    return kwargs


class VNPTLLMRouter:
    """Async OpenAI client wrapper managing 3-tier routing, retries, fallbacks & logging."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        config: HarnessConfig,
        recorder: TrajectoryRecorder,
        client: AsyncOpenAI | None = None,
    ) -> None:
        self.base_url = base_url
        self.api_key = api_key
        self.config = config
        self.recorder = recorder
        self.client = client or AsyncOpenAI(
            base_url=base_url,
            api_key=api_key,
            timeout=config.llm_timeout_sec,
            max_retries=config.llm_max_retries,
        )
        # Single unified concurrency limiter per trial prevents nested-semaphore 429 storms
        self._semaphore = asyncio.Semaphore(max(1, config.max_concurrent_llm_calls))
        # Adaptive V Pro Circuit Breaker & task deadline awareness (Stage 17 Zero-Timeout)
        self._pro_unhealthy_until: float = 0.0
        self._pro_consecutive_infra_fails: int = 0
        self._pro_timeout_count: int = 0
        self._pro_full_429_exhaustions: int = 0
        self._task_deadline_monotonic: float | None = None

    def set_task_deadline(self, deadline_monotonic: float | None) -> None:
        """Bind router per-request timeouts to the active trial's hard 600s deadline."""
        self._task_deadline_monotonic = deadline_monotonic

    def _remaining_sec(self) -> float | None:
        if self._task_deadline_monotonic is None:
            return None
        return max(0.0, self._task_deadline_monotonic - time.monotonic())

    def _compute_request_timeout(
        self,
        *,
        candidate_tier: ModelTier,
        eff_reasoning: str | None,
        remaining: float | None,
        eff_thinking: bool = False,
        timeout_override: float | None = None,
    ) -> float:
        if timeout_override is not None:
            base = float(timeout_override)
        elif candidate_tier == ModelTier.PRO:
            if eff_reasoning in ("medium", "high", "xhigh"):
                base = max(self.config.llm_timeout_sec + 8.0, 40.0)
            else:
                base = self.config.llm_timeout_sec
        elif eff_thinking:
            base = max(32.0, self.config.llm_timeout_sec - 2.0)
        else:
            base = min(28.0, self.config.llm_timeout_sec)

        if remaining is not None:
            if 55.0 < remaining <= 120.0:
                base = min(base, max(18.0, (remaining - 12.0) * 0.60))
            base = min(base, max(6.0, remaining - 10.0))
        return max(6.0, base)

    async def close(self) -> None:
        await self.client.close()

    @staticmethod
    def _is_context_error(exc: Exception) -> bool:
        msg = str(exc).lower()
        return any(
            token in msg
            for token in (
                "context length",
                "maximum context",
                "too many tokens",
                "token limit",
                "bad_request",
                "context_length_exceeded",
            )
        )

    @staticmethod
    def _is_infra_error(exc: Exception) -> bool:
        return (
            isinstance(exc, (RateLimitError, InternalServerError, APIConnectionError))
            or type(exc).__name__ in INFRA_ERROR_NAMES
            or getattr(exc, "status_code", None) in (429, 502, 503, 504)
        )

    @staticmethod
    def _fallback_tiers(tier: ModelTier) -> list[ModelTier]:
        if tier == ModelTier.PRO:
            return [ModelTier.PRO, ModelTier.SWIFT, ModelTier.FLASH]
        if tier == ModelTier.SWIFT:
            return [ModelTier.SWIFT, ModelTier.FLASH, ModelTier.PRO]
        return [ModelTier.FLASH, ModelTier.SWIFT]

    def _parse_response(self, response: Any, tier: ModelTier, model: str) -> LLMResult:
        choice = response.choices[0]
        msg = choice.message
        raw_dump = msg.model_dump(exclude_none=True)
        tool_calls: list[dict[str, Any]] = list(raw_dump.get("tool_calls") or [])
        reasoning = getattr(msg, "reasoning_content", None) or raw_dump.get("reasoning_content")

        # Keep assistant message valid for OpenAI replay (remove non-standard fields if needed)
        replay_msg: dict[str, Any] = {"role": "assistant"}
        raw_content = raw_dump.get("content")
        if raw_content is not None and str(raw_content).strip():
            replay_msg["content"] = raw_content
        elif tool_calls and reasoning:
            note = extract_working_memory_note(str(reasoning))
            if note:
                replay_msg["content"] = self.recorder._scrub(note)
        elif raw_content is not None and not tool_calls:
            replay_msg["content"] = raw_content

        if tool_calls:
            replay_msg["tool_calls"] = tool_calls
        if "content" not in replay_msg and "tool_calls" not in replay_msg:
            replay_msg["content"] = ""

        usage_obj = getattr(response, "usage", None)
        usage = TokenUsage(
            prompt_tokens=int(getattr(usage_obj, "prompt_tokens", 0) or 0),
            completion_tokens=int(getattr(usage_obj, "completion_tokens", 0) or 0),
            total_tokens=int(getattr(usage_obj, "total_tokens", 0) or 0),
        )
        return LLMResult(
            response_id=str(getattr(response, "id", "") or ""),
            model=str(getattr(response, "model", None) or model),
            tier=tier,
            content=msg.content,
            reasoning_content=reasoning,
            tool_calls=tool_calls,
            finish_reason=getattr(choice, "finish_reason", None),
            usage=usage,
            raw_message=replay_msg,
        )

    async def complete(
        self,
        *,
        tier: ModelTier,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        thinking: bool = False,
        reasoning_effort: str | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        tag: str = "main",
        allow_pro_bypass: bool = False,
        timeout_override: float | None = None,
    ) -> LLMResult:
        """Execute an async completion keeping V Pro quality with resilient 429 recovery & deadline-clamped timeout."""
        last_infra_exc: Exception | None = None
        seen_models: set[str] = set()
        _ = allow_pro_bypass  # Preserved for API compatibility; v2.3.0 always prioritizes V Pro quality.

        tiers = self._fallback_tiers(tier)

        for candidate_tier in tiers:
            model_id = self.config.resolve_model(candidate_tier.value)
            if model_id in seen_models:
                continue
            seen_models.add(model_id)

            remaining = self._remaining_sec()
            eff_thinking = thinking if candidate_tier != ModelTier.PRO else False
            eff_reasoning = reasoning_effort if candidate_tier == ModelTier.PRO else None
            # When V Pro spills over to V Swift on a reasoning/tool turn with ample time, enable V Swift thinking!
            if (
                tier == ModelTier.PRO
                and candidate_tier != ModelTier.PRO
                and (reasoning_effort in ("low", "medium", "high", "xhigh") or tools is not None)
                and (remaining is None or remaining > 120.0)
            ):
                eff_thinking = True

            req_kwargs = build_vnpt_request_kwargs(
                model=model_id,
                tier=candidate_tier,
                messages=messages,
                tools=tools,
                tool_choice=tool_choice,
                thinking=eff_thinking,
                reasoning_effort=eff_reasoning,
                max_tokens=max_tokens,
                temperature=temperature,
            )

            # Resilient per-key 429 refill schedule on V Pro (3+6+10+15+20 = 54s > VNPT bucket window -> 0 crashes!).
            # If V Pro already exhausted ALL 6/6 attempts (~54s) TWICE in this trial (hard daily quota lock / outage),
            # cap further V Pro 429 retries to 2 attempts (~2.5s) so the task spills cleanly to V Swift (thinking=True)
            # instead of sleeping 54s x 10 steps to death!
            if candidate_tier == ModelTier.PRO and self._pro_full_429_exhaustions >= 2:
                rate_limit_schedule: tuple[float, ...] = (2.5,)
                max_rate_limit_attempts = 2
            else:
                rate_limit_schedule = (3.0, 6.0, 10.0, 15.0, 20.0)
                max_rate_limit_attempts = 6 if candidate_tier == ModelTier.PRO else 3
            max_timeout_attempts = (
                1
                if (
                    (remaining is not None and remaining <= 300.0)
                    or (candidate_tier == ModelTier.PRO and self._pro_timeout_count >= 1)
                )
                else 2
            )
            timeout_failures = 0
            rate_limit_failures = 0

            while True:
                cur_rem = self._remaining_sec()
                req_timeout = self._compute_request_timeout(
                    candidate_tier=candidate_tier,
                    eff_reasoning=eff_reasoning,
                    remaining=cur_rem,
                    eff_thinking=eff_thinking,
                    timeout_override=timeout_override,
                )
                try:
                    async with self._semaphore:
                        response = await self.client.chat.completions.create(
                            **req_kwargs,
                            timeout=req_timeout,
                        )
                    if candidate_tier == ModelTier.PRO:
                        self._pro_full_429_exhaustions = 0
                    result = self._parse_response(response, candidate_tier, model_id)
                    self.recorder.record(result, tag=tag)

                    # Recover from reasoning exhausting max_tokens (PDF section 3.3 note)
                    if (
                        result.finish_reason == "length"
                        and not result.content
                        and not result.tool_calls
                    ):
                        logger.warning(
                            "Model %s exhausted max_tokens=%s in reasoning; retrying without thinking",
                            model_id,
                            req_kwargs["max_tokens"],
                        )
                        retry_kwargs = build_vnpt_request_kwargs(
                            model=model_id,
                            tier=candidate_tier,
                            messages=messages,
                            tools=tools,
                            tool_choice=tool_choice,
                            thinking=False,
                            reasoning_effort="low" if candidate_tier == ModelTier.PRO else None,
                            max_tokens=max(req_kwargs["max_tokens"], 12288),
                            temperature=0.0,
                        )
                        retry_timeout = self._compute_request_timeout(
                            candidate_tier=candidate_tier,
                            eff_reasoning="low" if candidate_tier == ModelTier.PRO else None,
                            remaining=self._remaining_sec(),
                        )
                        async with self._semaphore:
                            response2 = await self.client.chat.completions.create(
                                **retry_kwargs,
                                timeout=retry_timeout,
                            )
                        result2 = self._parse_response(response2, candidate_tier, model_id)
                        self.recorder.record(result2, tag=f"{tag}_length_retry")
                        return result2

                    return result

                except BadRequestError as exc:
                    if self._is_context_error(exc):
                        raise ContextLengthError(str(exc)) from exc
                    raise
                except APIError as exc:
                    if self._is_context_error(exc):
                        raise ContextLengthError(str(exc)) from exc
                    if self._is_infra_error(exc):
                        last_infra_exc = exc
                        is_rate_limit = isinstance(exc, RateLimitError) or getattr(exc, "status_code", None) == 429
                        rem_now = self._remaining_sec()

                        if is_rate_limit:
                            rate_limit_failures += 1
                            base_wait = rate_limit_schedule[min(rate_limit_failures - 1, len(rate_limit_schedule) - 1)]
                            delay = base_wait + random.uniform(0.3, 1.5)
                            has_time = rem_now is None or (rem_now - delay) > 22.0
                            if rate_limit_failures < max_rate_limit_attempts and has_time:
                                logger.warning(
                                    "Rate limit 429 on %s (attempt %d/%d); waiting %.1fs for key bucket refill",
                                    model_id,
                                    rate_limit_failures,
                                    max_rate_limit_attempts,
                                    delay,
                                )
                                await asyncio.sleep(delay)
                                continue
                            if (
                                candidate_tier == ModelTier.PRO
                                and rate_limit_failures >= max_rate_limit_attempts
                                and max_rate_limit_attempts >= 6
                            ):
                                self._pro_full_429_exhaustions += 1
                            logger.warning(
                                "Rate limit 429 exhausted on %s (%d attempts); switching tier immediately",
                                model_id,
                                rate_limit_failures,
                            )
                            break

                        timeout_failures += 1
                        if candidate_tier == ModelTier.PRO:
                            self._pro_timeout_count += 1
                        delay = 1.2 + random.uniform(0.2, 0.6)
                        has_time = rem_now is None or (rem_now - delay) > 35.0
                        if timeout_failures < max_timeout_attempts and has_time:
                            logger.warning(
                                "Gateway error on %s (%s, attempt %d/%d, timeout=%.0fs); retrying in %.1fs",
                                model_id,
                                type(exc).__name__,
                                timeout_failures,
                                max_timeout_attempts,
                                req_timeout,
                                delay,
                            )
                            await asyncio.sleep(delay)
                            continue
                        logger.warning(
                            "Gateway error on %s (%s, attempt %d/%d); switching tier immediately",
                            model_id,
                            type(exc).__name__,
                            timeout_failures,
                            max_timeout_attempts,
                        )
                        break
                    raise

        if last_infra_exc is not None:
            raise last_infra_exc
        raise RuntimeError("No VNPT AI models available to serve request")
