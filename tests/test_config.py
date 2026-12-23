"""Unit tests for conflict_roi.config."""

from __future__ import annotations

import pytest

from conflict_roi.config import HarnessConfig, parse_vnpt_models


def test_parse_vnpt_models_standard_list() -> None:
    raw = "vnptai-hackathon-2026/v-swift,vnptai-hackathon-2026/v-flash,vnptai-hackathon-2026/v-pro"
    mapping = parse_vnpt_models(raw)
    assert mapping["v-swift"] == "vnptai-hackathon-2026/v-swift"
    assert mapping["v-flash"] == "vnptai-hackathon-2026/v-flash"
    assert mapping["v-pro"] == "vnptai-hackathon-2026/v-pro"


def test_parse_vnpt_models_single_fallback() -> None:
    mapping = parse_vnpt_models("", fallback_model="openai/vnptai-hackathon-2026/v-swift")
    assert mapping["v-swift"] == "vnptai-hackathon-2026/v-swift"
    assert mapping["v-flash"] == "vnptai-hackathon-2026/v-swift"
    assert mapping["v-pro"] == "vnptai-hackathon-2026/v-swift"


def test_harness_config_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "VNPTAI_MODELS",
        "vnptai-hackathon-2026/v-swift,vnptai-hackathon-2026/v-flash,vnptai-hackathon-2026/v-pro",
    )
    monkeypatch.setenv("CONFLICT_ROI_SOFT_DEADLINE_SEC", "500")
    monkeypatch.setenv("CONFLICT_ROI_MAX_STEPS", "18")

    cfg = HarnessConfig.from_env()
    assert cfg.soft_deadline_sec == 500.0
    assert cfg.max_steps == 18
    assert cfg.resolve_model("pro") == "vnptai-hackathon-2026/v-pro"
    assert cfg.resolve_model("flash") == "vnptai-hackathon-2026/v-flash"
    assert cfg.resolve_model("swift") == "vnptai-hackathon-2026/v-swift"
