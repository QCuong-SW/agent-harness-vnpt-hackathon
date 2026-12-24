"""Unit tests for Stage 17 (v2.2.0): Zero-Timeout dynamic bounds, fail-fast retry & V Pro circuit breaker."""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
from openai import APITimeoutError

from conflict_roi.config import HarnessConfig
from conflict_roi.llm import TrajectoryRecorder, VNPTLLMRouter
from conflict_roi.models import ModelTier


def _ok_response(model: str, text: str = "OK") -> Any:
    class _M:
        content = text
        reasoning_content = None

        def model_dump(self, exclude_none: bool = True) -> dict[str, Any]:
            return {"role": "assistant", "content": text}

    return SimpleNamespace(
        id="r-ok",
        model=model,
        choices=[SimpleNamespace(message=_M(), finish_reason="stop")],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15),
    )


def test_config_zero_timeout_defaults() -> None:
    cfg = HarnessConfig()
    assert cfg.soft_deadline_sec == 420.0
    assert cfg.llm_timeout_sec == 28.0
    assert cfg.pro_cooldown_sec == 45.0


def test_router_dynamic_timeout_clamps_to_remaining_deadline(tmp_path: Path) -> None:
    cfg = HarnessConfig(
        llm_timeout_sec=28.0,
        models={"v-pro": "org/v-pro", "v-swift": "org/v-swift", "v-flash": "org/v-flash"},
    )
    router = VNPTLLMRouter(
        base_url="http://localhost/v1",
        api_key="dummy_key_12345678",
        config=cfg,
        recorder=TrajectoryRecorder(tmp_path),
        client=SimpleNamespace(),  # type: ignore[arg-type]
    )
    # Ample time: low=28s, medium=38s, swift=22s
    assert router._compute_request_timeout(candidate_tier=ModelTier.PRO, eff_reasoning="low", remaining=500.0) == 28.0
    assert router._compute_request_timeout(candidate_tier=ModelTier.PRO, eff_reasoning="medium", remaining=500.0) == 38.0
    assert router._compute_request_timeout(candidate_tier=ModelTier.SWIFT, eff_reasoning=None, remaining=500.0) == 22.0
    # Near deadline (40s left): clamped tightly so AgentTimeoutError cannot occur
    t_urgent = router._compute_request_timeout(candidate_tier=ModelTier.PRO, eff_reasoning="medium", remaining=40.0)
    assert 6.0 <= t_urgent <= 11.0


async def test_router_circuit_breaker_opens_and_bypasses_hung_v_pro(tmp_path: Path) -> None:
    cfg = HarnessConfig(
        llm_timeout_sec=28.0,
        pro_cooldown_sec=45.0,
        models={"v-pro": "org/v-pro", "v-swift": "org/v-swift", "v-flash": "org/v-flash"},
    )
    called_models: list[str] = []

    class _FlakyCompletions:
        async def create(self, **kwargs: Any) -> Any:
            m = kwargs["model"]
            called_models.append(m)
            if m == "org/v-pro":
                req = httpx.Request("POST", "http://localhost/v1/chat/completions")
                raise APITimeoutError(request=req)
            return _ok_response(m, "FAST_SWIFT")

    client = SimpleNamespace(chat=SimpleNamespace(completions=_FlakyCompletions()))
    router = VNPTLLMRouter(
        base_url="http://localhost/v1",
        api_key="dummy_key_12345678",
        config=cfg,
        recorder=TrajectoryRecorder(tmp_path),
        client=client,  # type: ignore[arg-type]
    )
    # Near deadline (<120s): 0 retries on APITimeoutError -> immediate zero-sleep fallback to v-swift AND opens circuit breaker!
    router.set_task_deadline(time.monotonic() + 80.0)
    msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]

    r1 = await router.complete(tier=ModelTier.PRO, messages=msgs, reasoning_effort="low", tag="step_1")
    assert r1.tier == ModelTier.SWIFT
    assert r1.content == "FAST_SWIFT"
    assert called_models == ["org/v-pro", "org/v-swift"]

    # Next routine call MUST bypass V Pro directly and hit V Swift on the very first request!
    called_models.clear()
    r2 = await router.complete(tier=ModelTier.PRO, messages=msgs, allow_pro_bypass=True, tag="vision_subcall")
    assert r2.tier == ModelTier.SWIFT
    assert called_models == ["org/v-swift"]
