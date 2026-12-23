"""Unit tests for Stage 8: Parallel batch vision (`inspect_images_batch`) and Hybrid PDF engine."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from PIL import Image

from conflict_roi.models import LLMResult, ModelTier, TokenUsage
from conflict_roi.tools import ToolRegistry, register_document_and_vision_tools
from conflict_roi.tools.document import DocumentTools
from conflict_roi.tools.vision import VisionTools


def _png_bytes() -> bytes:
    im = Image.new("RGB", (400, 300), color=(255, 255, 255))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


class _FakeVisionEnv:
    def __init__(self, pdf_extract: dict[str, Any] | None = None, rendered: list[dict[str, Any]] | None = None) -> None:
        self._png_b64 = base64.b64encode(_png_bytes()).decode("ascii")
        self.pdf_extract = pdf_extract or {}
        self.rendered = rendered or []

    async def download_file(self, src: str, dst: Path) -> None:
        await asyncio.to_thread(dst.write_bytes, _png_bytes())

    async def exec(self, command: str, timeout_sec: int | None = None, **kwargs: Any) -> Any:
        # Distinguish extract vs render script by arguments
        if "," in command or command.rstrip().endswith('"1"') or "_cr_pdf_renders" in command:
            # Check decoded base64 script inside command
            pass
        import re

        m = re.search(r"b64decode\('([A-Za-z0-9+/=]+)'\)", command)
        if m:
            decoded = base64.b64decode(m.group(1)).decode("utf-8", errors="ignore")
            if "_cr_pdf_renders" in decoded:
                return SimpleNamespace(
                    return_code=0,
                    stdout=json.dumps({"ok": True, "rendered": self.rendered}),
                    stderr="",
                )
            if "pdfplumber" in decoded:
                return SimpleNamespace(
                    return_code=0,
                    stdout=json.dumps(self.pdf_extract),
                    stderr="",
                )
        return SimpleNamespace(return_code=0, stdout=self._png_b64, stderr="")


class _SlowVisionRouter:
    def __init__(self) -> None:
        self.efforts: list[str | None] = []
        self.calls = 0

    async def complete(self, *, tier: ModelTier, messages: list[dict[str, Any]], **kwargs: Any) -> LLMResult:
        self.calls += 1
        self.efforts.append(kwargs.get("reasoning_effort"))
        await asyncio.sleep(0.10)
        return LLMResult(
            response_id=f"v-{self.calls}",
            model="org/v-pro" if tier == ModelTier.PRO else "org/v-swift",
            tier=tier,
            content=f"OCR_OK_{self.calls}",
            reasoning_content=None,
            tool_calls=[],
            finish_reason="stop",
            usage=TokenUsage(50, 10, 60),
            raw_message={"role": "assistant", "content": f"OCR_OK_{self.calls}"},
        )


async def test_inspect_images_batch_runs_concurrently_with_pro_low() -> None:
    env = _FakeVisionEnv()
    router = _SlowVisionRouter()
    vision = VisionTools(env, router)  # type: ignore[arg-type]

    t0 = time.monotonic()
    res = await vision.inspect_images_batch(
        items=[{"path": f"/app/files/hd_{i}.png"} for i in range(4)],
        question="Đọc tổng tiền",
        high_precision=True,
    )
    elapsed = time.monotonic() - t0

    assert res.ok is True
    assert res.metadata["count"] == 4
    # 4 x 0.10s concurrent calls under Semaphore(4) must complete well under 0.30s (vs 0.40s+ sequential)
    assert elapsed < 0.30
    assert router.efforts == ["low", "low", "low", "low"]
    assert "hd_0.png" in res.output and "hd_3.png" in res.output


async def test_hybrid_read_pdf_preserves_digital_text_and_parallel_vision() -> None:
    digital_text = "CỘNG HÒA XÃ HỘI CHỦ NGHĨA VIỆT NAM - Số CCCD: 079199001234 - Tổng tiền: 15.000.000 đồng."
    env = _FakeVisionEnv(
        pdf_extract={
            "ok": True,
            "engine": "pdfplumber",
            "total_pages": 2,
            "pages": [
                {"page": 1, "text": digital_text},
                {"page": 2, "text": "Trang 2 có chữ ký giám đốc và đóng dấu đỏ."},
            ],
        },
        rendered=[
            {"page": 1, "path": "/tmp/_cr_pdf_renders/p1.png"},
            {"page": 2, "path": "/tmp/_cr_pdf_renders/p2.png"},
        ],
    )
    router = _SlowVisionRouter()
    vision = VisionTools(env, router)  # type: ignore[arg-type]
    docs = DocumentTools(env, vision)  # type: ignore[arg-type]

    reg = ToolRegistry()
    register_document_and_vision_tools(reg, docs, vision)
    assert "inspect_images_batch" in [s["function"]["name"] for s in reg.schemas]

    res = await docs.read_pdf("/app/files/hop_dong.pdf", use_vision=True)
    assert res.ok is True
    assert res.metadata["mode"] == "hybrid"
    assert "079199001234" in res.output
    assert "KIỂM TRA THỊ GIÁC" in res.output
    assert "OCR_OK_" in res.output
