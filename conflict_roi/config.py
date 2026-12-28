"""Typed runtime configuration for the Conflict-Roi Harness."""

from __future__ import annotations

import os
from dataclasses import dataclass, field


def _env_int(name: str, default: int, *, minimum: int = 1) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(minimum, int(raw))
    except ValueError:
        return default


def _env_float(name: str, default: float, *, minimum: float = 1.0) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(minimum, float(raw))
    except ValueError:
        return default


def parse_vnpt_models(raw_models: str | None, fallback_model: str | None = None) -> dict[str, str]:
    """Parse comma-separated VNPTAI_MODELS into short-name -> full-id mapping.

    Supports canonical short keys: ``v-flash``, ``v-swift``, ``v-pro``.
    Falls back cleanly to the first configured model if a specific tier is absent.
    """
    ordered: list[str] = []
    if raw_models:
        for item in raw_models.split(","):
            cleaned = item.strip()
            if cleaned and cleaned not in ordered:
                ordered.append(cleaned)
    if fallback_model:
        cleaned = fallback_model.strip()
        if cleaned.startswith("openai/"):
            cleaned = cleaned.removeprefix("openai/")
        if cleaned and cleaned not in ordered:
            ordered.append(cleaned)

    mapping: dict[str, str] = {}
    for full_id in ordered:
        short = full_id.split("/")[-1].lower()
        mapping[short] = full_id

    if ordered:
        default_id = ordered[0]
        for expected in ("v-swift", "v-flash", "v-pro"):
            mapping.setdefault(expected, default_id)

    return mapping


@dataclass(slots=True)
class HarnessConfig:
    """All tunable runtime knobs for ConflictRoiAgent (loaded from environment)."""

    task_timeout_sec: float = 600.0
    soft_deadline_sec: float = 465.0
    llm_timeout_sec: float = 34.0
    llm_max_retries: int = 0
    pro_cooldown_sec: float = 45.0
    max_concurrent_llm_calls: int = 3
    flash_compress_token_threshold: int = 44000
    max_steps: int = 55
    max_gui_steps: int = 65
    max_gui_images: int = 4
    max_stdout_chars: int = 5000
    shell_timeout_sec: int = 60
    python_timeout_sec: int = 90
    enable_tri_model_cli: bool = False
    log_level: str = "INFO"
    models: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_env(cls, fallback_model: str | None = None) -> HarnessConfig:
        task_timeout = _env_float("CONFLICT_ROI_TASK_TIMEOUT_SEC", 600.0, minimum=30.0)
        soft_deadline = _env_float("CONFLICT_ROI_SOFT_DEADLINE_SEC", 465.0, minimum=20.0)
        soft_deadline = min(soft_deadline, max(20.0, task_timeout - 20.0))

        return cls(
            task_timeout_sec=task_timeout,
            soft_deadline_sec=soft_deadline,
            llm_timeout_sec=_env_float("CONFLICT_ROI_LLM_TIMEOUT_SEC", 34.0, minimum=10.0),
            llm_max_retries=_env_int("CONFLICT_ROI_LLM_MAX_RETRIES", 0, minimum=0),
            pro_cooldown_sec=_env_float("CONFLICT_ROI_PRO_COOLDOWN_SEC", 45.0, minimum=5.0),
            max_concurrent_llm_calls=_env_int("CONFLICT_ROI_MAX_CONCURRENT_LLM", 3, minimum=1),
            flash_compress_token_threshold=_env_int("CONFLICT_ROI_FLASH_COMPRESS_TOKENS", 44000, minimum=8000),
            max_steps=_env_int("CONFLICT_ROI_MAX_STEPS", 55, minimum=1),
            max_gui_steps=_env_int("CONFLICT_ROI_MAX_GUI_STEPS", 65, minimum=1),
            max_gui_images=_env_int("CONFLICT_ROI_MAX_GUI_IMAGES", 4, minimum=1),
            max_stdout_chars=_env_int("CONFLICT_ROI_MAX_STDOUT_CHARS", 5000, minimum=500),
            shell_timeout_sec=_env_int("CONFLICT_ROI_SHELL_TIMEOUT_SEC", 60, minimum=5),
            python_timeout_sec=_env_int("CONFLICT_ROI_PYTHON_TIMEOUT_SEC", 90, minimum=5),
            enable_tri_model_cli=os.environ.get("CONFLICT_ROI_TRI_MODEL_CLI", "0").strip().lower()
            in ("1", "true", "yes", "on"),
            log_level=os.environ.get("CONFLICT_ROI_LOG_LEVEL", "INFO").strip().upper() or "INFO",
            models=parse_vnpt_models(
                os.environ.get("VNPTAI_MODELS"),
                fallback_model=fallback_model,
            ),
        )

    def resolve_model(self, tier: str) -> str:
        """Resolve tier alias ('flash'|'swift'|'pro' or full key) to official model ID."""
        key = tier.lower().strip()
        aliases = {
            "flash": "v-flash",
            "swift": "v-swift",
            "pro": "v-pro",
        }
        canonical = aliases.get(key, key)
        if canonical in self.models:
            return self.models[canonical]
        if self.models:
            return next(iter(self.models.values()))
        raise ValueError("VNPTAI_MODELS is empty and no fallback model was supplied")
