"""Unit tests for VNPT API request parameters, TrajectoryRecorder, and Vision helpers."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
from PIL import Image

from conflict_roi.llm import TrajectoryRecorder, build_vnpt_request_kwargs
from conflict_roi.models import LLMResult, ModelTier, TokenUsage
from conflict_roi.tools.vision import prepare_image_data_url


def test_build_vnpt_kwargs_pro_valid_and_invalid_effort() -> None:
    msgs = [{"role": "system", "content": "ok"}, {"role": "user", "content": "hi"}]
    req = build_vnpt_request_kwargs(
        model="vnptai-hackathon-2026/v-pro",
        tier=ModelTier.PRO,
        messages=msgs,
        reasoning_effort="medium",
        max_tokens=2048,
    )
    assert req["reasoning_effort"] == "medium"
    assert req["max_tokens"] >= 8192
    assert "extra_body" not in req

    for bad in ("minimal", "high", "max"):
        with pytest.raises(ValueError):
            build_vnpt_request_kwargs(
                model="vnptai-hackathon-2026/v-pro",
                tier=ModelTier.PRO,
                messages=msgs,
                reasoning_effort=bad,
            )


def test_build_vnpt_kwargs_swift_thinking_uses_extra_body() -> None:
    msgs = [{"role": "system", "content": "ok"}, {"role": "user", "content": "hi"}]
    req = build_vnpt_request_kwargs(
        model="vnptai-hackathon-2026/v-swift",
        tier=ModelTier.SWIFT,
        messages=msgs,
        thinking=True,
        max_tokens=1024,
    )
    assert req["extra_body"] == {"chat_template_kwargs": {"enable_thinking": True}}
    assert req["max_tokens"] >= 8192
    assert "reasoning_effort" not in req


def test_trajectory_recorder_atomic_and_redacts_secret(tmp_path: Path) -> None:
    secret = "vnpt_super_secret_key_123456"
    rec = TrajectoryRecorder(tmp_path, secrets=[secret])
    rec.set_metadata(note=f"header Bearer {secret}")

    res = LLMResult(
        response_id="chatcmpl-test-001",
        model="vnptai-hackathon-2026/v-swift",
        tier=ModelTier.SWIFT,
        content=f"echo {secret}",
        reasoning_content=None,
        tool_calls=[],
        finish_reason="stop",
        usage=TokenUsage(prompt_tokens=100, completion_tokens=20, total_tokens=120),
        raw_message={"role": "assistant", "content": f"echo {secret}"},
    )
    rec.record(res, tag="step_1")

    traj_file = tmp_path / "trajectory.json"
    assert traj_file.is_file()
    raw = traj_file.read_text(encoding="utf-8")
    assert secret not in raw
    data = json.loads(raw)
    assert data["steps"][0]["response_id"] == "chatcmpl-test-001"
    assert data["usage"]["total_tokens"] == 120


def test_prepare_image_data_url_crops_and_resizes() -> None:
    img = Image.new("RGB", (2400, 1200), color=(255, 0, 0))
    buf = io.BytesIO()
    img.save(buf, format="PNG")

    url, (w, h) = prepare_image_data_url(buf.getvalue(), max_side=1280)
    assert url.startswith("data:image/png;base64,")
    assert max(w, h) == 1280

    url2, (cw, ch) = prepare_image_data_url(buf.getvalue(), crop=[0.0, 0.0, 0.5, 0.5], max_side=1280)
    assert url2.startswith("data:image/png;base64,")
    assert (cw, ch) == (1200, 600)
