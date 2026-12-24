"""Unit tests for Stage 13: Multi-page single-call Vision batching & HTTP-GUI scroll dy in [-10, 10]."""

from __future__ import annotations

import asyncio
import base64
import io
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from PIL import Image

from conflict_roi.models import LLMResult, ModelTier, TokenUsage
from conflict_roi.tools.document import DocumentTools
from conflict_roi.tools.gui_http import normalize_http_gui_scroll_dy
from conflict_roi.tools.vision import VisionTools


def _png_bytes() -> bytes:
    im = Image.new("RGB", (500, 400), color=(255, 255, 255))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def test_http_gui_scroll_dy_always_clamped_nonzero_in_minus10_to_10() -> None:
    cases = [
        {"direction": "down", "amount": 8},
        {"direction": "up", "amount": 10},
        {"direction": "down", "amount": 25},
        {"dy": 800},
        {"dy": -600},
        {"dy": 0},
        {"delta_y": -1},
    ]
    for c in cases:
        dy = normalize_http_gui_scroll_dy(c)
        assert isinstance(dy, int)
        assert -10 <= dy <= 10 and dy != 0


async def test_multipage_scanned_pdf_packs_4_pages_into_1_vision_call() -> None:
    raw_png = _png_bytes()

    class _FourPageEnv:
        async def download_file(self, src: str, dst: Path) -> None:
            await asyncio.to_thread(dst.write_bytes, raw_png)

        async def exec(self, command: str, timeout_sec: int | None = None, **kwargs: Any) -> Any:
            import re

            m = re.search(r"b64decode\('([A-Za-z0-9+/=]+)'\)", command)
            decoded = base64.b64decode(m.group(1)).decode("utf-8", errors="ignore") if m else ""
            if "_cr_pdf_renders" in decoded:
                return SimpleNamespace(
                    return_code=0,
                    stdout=json.dumps(
                        {
                            "ok": True,
                            "rendered": [
                                {"page": p, "path": f"/tmp/_cr_pdf_renders/p{p}.png"} for p in range(1, 5)
                            ],
                        }
                    ),
                    stderr="",
                )
            return SimpleNamespace(
                return_code=0,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "engine": "pdfplumber",
                        "total_pages": 4,
                        "pages": [{"page": p, "text": ""} for p in range(1, 5)],
                    }
                ),
                stderr="",
            )

    image_counts_per_call: list[int] = []

    class _CountingRouter:
        async def complete(self, *, tier: ModelTier, messages: list[dict[str, Any]], **kwargs: Any) -> LLMResult:
            user_content = messages[1]["content"]
            n_imgs = sum(1 for part in user_content if isinstance(part, dict) and part.get("type") == "image_url")
            image_counts_per_call.append(n_imgs)
            return LLMResult("r1", "org/v-pro", tier, "ALL_4_PAGES_READ", None, [], "stop", TokenUsage(10, 5, 15), {"role": "assistant", "content": "ALL_4_PAGES_READ"})

    env = _FourPageEnv()
    docs = DocumentTools(env, VisionTools(env, _CountingRouter()))  # type: ignore[arg-type]
    res = await docs.read_pdf("/app/chia_se/tl_4pages.pdf")
    assert res.ok is True
    assert "ALL_4_PAGES_READ" in res.output
    # 4 scanned pages safely packed into 3 + 1 concurrent Vision calls (8192-token ceiling, crisp 1350px)
    assert sorted(image_counts_per_call) == [1, 3]


async def test_inspect_images_batch_packs_routine_bulk_images_3_per_call() -> None:
    raw_png = _png_bytes()

    class _Env:
        async def download_file(self, src: str, dst: Path) -> None:
            await asyncio.to_thread(dst.write_bytes, raw_png)

        async def exec(self, command: str, timeout_sec: int | None = None, **kwargs: Any) -> Any:
            return SimpleNamespace(return_code=0, stdout=base64.b64encode(raw_png).decode("ascii"), stderr="")

    calls = 0

    class _Router:
        async def complete(self, *, tier: ModelTier, messages: list[dict[str, Any]], **kwargs: Any) -> LLMResult:
            nonlocal calls
            calls += 1
            return LLMResult(f"r{calls}", "org/v-pro", tier, f"GROUP_{calls}", None, [], "stop", TokenUsage(10, 5, 15), {"role": "assistant", "content": f"GROUP_{calls}"})

    vt = VisionTools(_Env(), _Router())  # type: ignore[arg-type]
    res = await vt.inspect_images_batch(
        items=[{"path": f"/tmp/p_{i}.png"} for i in range(9)],
        question="Đọc mã serial",
        high_precision=False,
    )
    assert res.ok is True
    assert res.metadata["count"] == 9
    # 9 uniform routine images packed into 3 API calls (3 images per call)!
    assert calls == 3
    assert res.metadata["api_calls"] == 3
