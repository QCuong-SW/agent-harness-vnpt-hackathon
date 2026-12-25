"""Unit tests for Stage 12: Flagship Vision VLM, per-page PDF scan detection, and defensive GUI parser."""

from __future__ import annotations

import base64
import io
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from PIL import Image

from conflict_roi.models import LLMResult, ModelTier, TokenUsage
from conflict_roi.tools.document import DocumentTools, page_needs_vision
from conflict_roi.tools.gui_http import normalize_gui_actions_input
from conflict_roi.tools.vision import VisionTools, prepare_image_data_url


def test_page_needs_vision_detects_scanned_and_cid_garbled_pages() -> None:
    assert page_needs_vision("") is True
    assert page_needs_vision("Trang 1/2") is True
    assert page_needs_vision("(cid:12)(cid:45)(cid:88) " * 10) is True
    assert page_needs_vision("Điều 1. Quy chế duyệt phiếu chi nội bộ áp dụng cho toàn bộ phòng ban năm 2026.") is False


def test_prepare_image_data_url_upscales_small_crop() -> None:
    im = Image.new("RGB", (1000, 680), color=(255, 255, 255))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    _, (w, h) = prepare_image_data_url(buf.getvalue(), crop=[100, 100, 320, 180], max_side=1600)
    # 220x80 crop upscaled cleanly so handwriting is legible
    assert w > 220 and h > 80


def test_normalize_gui_actions_input_recovers_malformed_llm_args() -> None:
    # Malformed stringified actions with trailing garbage (seen in b0002)
    raw_str = '[{"type": "click", "x": 352, "y": 365}], "wait_after_sec": 2.0}'
    parsed = normalize_gui_actions_input(raw_str)
    assert parsed == [{"type": "click", "x": 352, "y": 365}]

    # Coordinate packed inside "x": [1170, 200]
    parsed2 = normalize_gui_actions_input([{"type": "click", "x": [1170, 200]}])
    assert parsed2 == [{"type": "click", "x": 1170, "y": 200}]

    # Coordinate inside "pos": [500, 400]
    parsed3 = normalize_gui_actions_input([{"type": "click", "pos": [500, 400]}])
    assert parsed3 == [{"type": "click", "x": 500, "y": 400}]


async def test_vision_uses_flagship_pro_default_and_medium_on_zoomed_crop() -> None:
    im = Image.new("RGB", (800, 600), color=(250, 250, 250))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    png_raw = buf.getvalue()

    class _Env:
        async def download_file(self, src: str, dst: Path) -> None:
            import asyncio

            await asyncio.to_thread(dst.write_bytes, png_raw)

        async def exec(self, command: str, timeout_sec: int | None = None, **kwargs: Any) -> Any:
            return SimpleNamespace(return_code=0, stdout=base64.b64encode(png_raw).decode("ascii"), stderr="")

    recorded: list[tuple[ModelTier, str | None, int | None]] = []

    class _Router:
        async def complete(self, *, tier: ModelTier, messages: list[dict[str, Any]], **kwargs: Any) -> LLMResult:
            recorded.append((tier, kwargs.get("reasoning_effort"), kwargs.get("max_tokens")))
            return LLMResult("r", "org/v-pro", tier, "OK", None, [], "stop", TokenUsage(1, 1, 2), {"role": "assistant", "content": "OK"})

    vt = VisionTools(_Env(), _Router())  # type: ignore[arg-type]
    await vt.inspect_image("/app/files/a.png", "Read text", high_precision=False)
    await vt.inspect_image("/app/files/a.png", "Read handwriting", high_precision=True, crop=[0.1, 0.1, 0.5, 0.3])

    assert recorded[0] == (ModelTier.SWIFT, None, 4096)
    assert recorded[1] == (ModelTier.PRO, "medium", 8192)


async def test_mixed_pdf_only_vision_ocrs_scanned_pages() -> None:
    im = Image.new("RGB", (400, 300), color=(255, 255, 255))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    png_raw = buf.getvalue()
    rendered_pages_requested: list[str] = []

    class _MixedEnv:
        async def download_file(self, src: str, dst: Path) -> None:
            import asyncio

            await asyncio.to_thread(dst.write_bytes, png_raw)

        async def exec(self, command: str, timeout_sec: int | None = None, **kwargs: Any) -> Any:
            import re

            m = re.search(r"b64decode\('([A-Za-z0-9+/=]+)'\)", command)
            decoded = base64.b64decode(m.group(1)).decode("utf-8", errors="ignore") if m else ""
            if "_cr_pdf_renders" in decoded:
                rendered_pages_requested.append(command)
                return SimpleNamespace(
                    return_code=0,
                    stdout=json.dumps({"ok": True, "rendered": [{"page": 2, "path": "/tmp/_cr_pdf_renders/p2.png"}]}),
                    stderr="",
                )
            return SimpleNamespace(
                return_code=0,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "engine": "pdfplumber",
                        "total_pages": 2,
                        "pages": [
                            {"page": 1, "text": "Trang 1 là văn bản số rất dài và rõ nét với đầy đủ điều khoản hợp đồng số 99/2026."},
                            {"page": 2, "text": "Trang 2"},
                        ],
                    }
                ),
                stderr="",
            )

    class _Router:
        async def complete(self, *, tier: ModelTier, messages: list[dict[str, Any]], **kwargs: Any) -> LLMResult:
            return LLMResult("r", "org/v-pro", tier, "SCAN_PAGE_2_CONTENT", None, [], "stop", TokenUsage(1, 1, 2), {"role": "assistant", "content": "SCAN_PAGE_2_CONTENT"})

    env = _MixedEnv()
    docs = DocumentTools(env, VisionTools(env, _Router()))  # type: ignore[arg-type]
    res = await docs.read_pdf("/app/files/mixed.pdf", use_vision=False)
    assert res.ok is True
    assert "điều khoản hợp đồng số 99/2026" in res.output
    assert "SCAN_PAGE_2_CONTENT" in res.output
    # Only page 2 (the scanned page) was sent to pdftoppm!
    assert '"2"' in rendered_pages_requested[0]
