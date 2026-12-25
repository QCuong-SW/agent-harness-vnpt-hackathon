"""Unit tests for Stage 17/18 (v2.3.0): V Pro retention, zero-crash 429 refill & deadline-clamped timeout."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from openai import APITimeoutError, RateLimitError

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


def test_config_v230_defaults() -> None:
    cfg = HarnessConfig()
    assert cfg.soft_deadline_sec == 465.0
    assert cfg.llm_timeout_sec == 38.0
    assert cfg.max_concurrent_llm_calls == 3
    assert cfg.flash_compress_token_threshold == 28000


def test_router_dynamic_timeout_clamps_to_remaining_deadline(tmp_path: Path) -> None:
    cfg = HarnessConfig(
        llm_timeout_sec=30.0,
        models={"v-pro": "org/v-pro", "v-swift": "org/v-swift", "v-flash": "org/v-flash"},
    )
    router = VNPTLLMRouter(
        base_url="http://localhost/v1",
        api_key="dummy_key_12345678",
        config=cfg,
        recorder=TrajectoryRecorder(tmp_path),
        client=SimpleNamespace(),  # type: ignore[arg-type]
    )
    assert router._compute_request_timeout(candidate_tier=ModelTier.PRO, eff_reasoning="low", remaining=500.0) == 30.0
    assert router._compute_request_timeout(candidate_tier=ModelTier.PRO, eff_reasoning="medium", remaining=500.0) == 40.0
    assert router._compute_request_timeout(candidate_tier=ModelTier.SWIFT, eff_reasoning=None, remaining=500.0) == 30.0
    t_urgent = router._compute_request_timeout(candidate_tier=ModelTier.PRO, eff_reasoning="medium", remaining=40.0)
    assert 6.0 <= t_urgent <= 30.0


async def test_router_survives_5_consecutive_429s_without_crash_and_stays_on_v_pro(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sleeps: list[float] = []

    async def _record_sleep(sec: float) -> None:
        sleeps.append(sec)

    monkeypatch.setattr(asyncio, "sleep", _record_sleep)

    cfg = HarnessConfig(
        llm_timeout_sec=30.0,
        models={"v-pro": "org/v-pro", "v-swift": "org/v-swift", "v-flash": "org/v-flash"},
    )
    called_models: list[str] = []

    class _RateLimitedCompletions:
        async def create(self, **kwargs: Any) -> Any:
            m = kwargs["model"]
            called_models.append(m)
            if len(called_models) <= 5:
                req = httpx.Request("POST", "http://localhost/v1/chat/completions")
                resp = httpx.Response(429, request=req)
                raise RateLimitError("IDG_00000429 Rate limit exceeded", response=resp, body=None)
            return _ok_response(m, "PRO_SURVIVED")

    client = SimpleNamespace(chat=SimpleNamespace(completions=_RateLimitedCompletions()))
    router = VNPTLLMRouter(
        base_url="http://localhost/v1",
        api_key="dummy_key_12345678",
        config=cfg,
        recorder=TrajectoryRecorder(tmp_path),
        client=client,  # type: ignore[arg-type]
    )
    router.set_task_deadline(time.monotonic() + 500.0)
    msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]

    res = await router.complete(tier=ModelTier.PRO, messages=msgs, reasoning_effort="low", tag="step_1")
    assert res.tier == ModelTier.PRO
    assert res.content == "PRO_SURVIVED"
    assert called_models == ["org/v-pro"] * 6
    # Total sleep easily covers VNPT 15-30s per-key refill window!
    assert sum(sleeps) >= 40.0


async def test_router_never_circuit_breaks_v_pro_into_v_swift_on_subsequent_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _fast_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", _fast_sleep)

    cfg = HarnessConfig(
        llm_timeout_sec=30.0,
        models={"v-pro": "org/v-pro", "v-swift": "org/v-swift", "v-flash": "org/v-flash"},
    )
    called_models: list[str] = []
    fail_pro = True

    class _RecoveringCompletions:
        async def create(self, **kwargs: Any) -> Any:
            m = kwargs["model"]
            called_models.append(m)
            if m == "org/v-pro" and fail_pro:
                req = httpx.Request("POST", "http://localhost/v1/chat/completions")
                raise APITimeoutError(request=req)
            return _ok_response(m, "OK")

    client = SimpleNamespace(chat=SimpleNamespace(completions=_RecoveringCompletions()))
    router = VNPTLLMRouter(
        base_url="http://localhost/v1",
        api_key="dummy_key_12345678",
        config=cfg,
        recorder=TrajectoryRecorder(tmp_path),
        client=client,  # type: ignore[arg-type]
    )
    router.set_task_deadline(time.monotonic() + 80.0)
    msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]

    r1 = await router.complete(tier=ModelTier.PRO, messages=msgs, reasoning_effort="low", tag="step_1")
    assert r1.tier == ModelTier.SWIFT
    assert called_models == ["org/v-pro", "org/v-swift"]

    # Next call MUST still try V Pro first (NO sticky downgrade to V Swift!)
    fail_pro = False
    called_models.clear()
    r2 = await router.complete(tier=ModelTier.PRO, messages=msgs, allow_pro_bypass=True, tag="vision_subcall")
    assert r2.tier == ModelTier.PRO
    assert called_models == ["org/v-pro"]
