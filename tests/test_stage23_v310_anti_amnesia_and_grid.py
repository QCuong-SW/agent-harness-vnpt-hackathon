"""Unit tests for Stage 23 (v3.1.0): anti-amnesia regulation preservation, viewport-aware cropped GUI grid labels & PDF vision fallback."""

from __future__ import annotations

import base64
import io
from typing import Any

from PIL import Image

from conflict_roi.context import ContextManager
from conflict_roi.models import LLMResult, ModelTier, TokenUsage
from conflict_roi.tools.document import page_needs_vision
from conflict_roi.tools.vision import draw_coordinate_grid


def test_cropped_coordinate_grid_draws_labels_inside_crop_viewport() -> None:
    # Solid white 1280x800 screenshot; crop bottom-right [385, 575, 1280, 700]
    im = Image.new("RGB", (1280, 800), (255, 255, 255))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    data_url, (ow, oh) = draw_coordinate_grid(
        buf.getvalue(),
        crop=[385, 575, 1280, 700],
        show_grid=True,
    )
    assert (ow, oh) == (1280, 800)
    raw_out = base64.b64decode(data_url.split(",", 1)[1])
    with Image.open(io.BytesIO(raw_out)) as cropped:
        # Must contain dark label background pixels along the top/left edges of the cropped viewport!
        px = cropped.load()
        assert px is not None
        dark_top = sum(
            1
            for x in range(cropped.width)
            for y in range(min(20, cropped.height))
            if px[x, y][0] < 100 and px[x, y][1] < 100 and px[x, y][2] < 100
        )
        dark_left = sum(
            1
            for x in range(min(35, cropped.width))
            for y in range(cropped.height)
            if px[x, y][0] < 100 and px[x, y][1] < 100 and px[x, y][2] < 100
        )
        assert dark_top > 50, "Expected X-axis coordinate labels drawn along top edge of crop"
        assert dark_left > 50, "Expected Y-axis coordinate labels drawn along left edge of crop"


async def test_flash_compaction_preserves_mid_task_regulation_reads_verbatim() -> None:
    cm = ContextManager(protect_initial_turns=2)
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "SYS"},
        {"role": "user", "content": "TASK"},
    ]
    for idx in range(10):
        fn_name = "read_pdf" if idx == 3 else "run_python"
        fn_args = '{"path": "/app/files/quy_che_doi_chieu.pdf"}' if idx == 3 else "{}"
        messages.append(
            {
                "role": "assistant",
                "content": f"step {idx}",
                "tool_calls": [{"id": f"tc_{idx}", "type": "function", "function": {"name": fn_name, "arguments": fn_args}}],
            }
        )
        payload = (
            "REGULATION_CRITICAL_RULE_XYZ_" if idx == 3 else f"DATA_STEP_{idx}_"
        ) + ("B" * 10000)
        messages.append({"role": "tool", "tool_call_id": f"tc_{idx}", "content": payload})

    class _FlashRouter:
        async def complete(self, *, tier: ModelTier, messages: list[dict[str, Any]], **kwargs: Any) -> LLMResult:
            digest = "1. Quy tắc: đã đọc\n2. Dữ liệu: DH-1\n3. Đã xong: bước 2,4,5\n4. Lưu ý: không lặp"
            return LLMResult("rf", "org/v-flash", tier, digest, None, [], "stop", TokenUsage(200, 50, 250), {"role": "assistant", "content": digest})

    compacted, did_compact = await cm.compress_middle_with_flash(
        messages, _FlashRouter(), token_threshold=15000, keep_recent_turns=4
    )
    assert did_compact is True
    # Turn 3 regulation read under /app/files/quy_che_*.pdf MUST survive verbatim!
    assert any("REGULATION_CRITICAL_RULE_XYZ_" in str(m.get("content") or "") for m in compacted)
    assert any("TUYỆT ĐỐI KHÔNG ĐỌC LẠI PDF/ẢNH CŨ" in str(m.get("content") or "") for m in compacted)


def test_page_needs_vision_catches_watermark_only_and_image_pages() -> None:
    assert page_needs_vision("Trang 1 / 1  CÔNG TY AN PHÚ  QUY CHẾ ĐỐI CHIẾU") is True
    assert page_needs_vision("A" * 180, has_images=True) is True
    assert page_needs_vision("A" * 180, has_images=False) is False
