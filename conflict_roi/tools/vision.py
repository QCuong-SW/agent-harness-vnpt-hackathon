"""Context-isolated Vision sub-agent tool for inspecting images inside the container.

Key token-efficiency principle (VNPT PDF section 3.4):
- Images cost ~1 token per 1,024 pixels (~2,000 tokens for 1920x1080).
- By inspecting images in a separate 2-message Vision sub-call and returning only
  the extracted text/JSON answer to the main loop, base64 image payloads never
  accumulate O(N^2) across subsequent turns.
- Images are ALWAYS placed in `user` messages (never in `system` messages).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import logging
import tempfile
from pathlib import Path
from typing import Any

from harbor.environments.base import BaseEnvironment
from PIL import Image, ImageDraw

from conflict_roi.llm import VNPTLLMRouter
from conflict_roi.models import ModelTier, ToolResult

logger = logging.getLogger(__name__)

_VISION_SYSTEM_PROMPT = (
    "Bạn là chuyên gia OCR và phân tích chứng từ/hình ảnh chính xác tuyệt đối. "
    "Trả lời trực tiếp, ngắn gọn, không chào hỏi. "
    "Giữ nguyên dấu tiếng Việt, giữ nguyên số 0 ở đầu mã/số phiếu, "
    "phân biệt rõ con dấu đỏ, chữ ký, dấu tích (✓), dấu gạch chéo (✗) hoặc gạch ngang hủy bỏ. "
    "Nếu vùng nào bị mờ hoặc không có thông tin, nói rõ thay vì đoán bừa."
)


def prepare_image_data_url(
    raw_bytes: bytes,
    *,
    crop: list[int] | list[float] | None = None,
    max_side: int = 1280,
) -> tuple[str, tuple[int, int]]:
    """Optionally crop and resize image bytes, returning (data_url, (width, height))."""
    with Image.open(io.BytesIO(raw_bytes)) as img:
        rgb = img.convert("RGB") if img.mode not in ("RGB", "L") else img.copy()
        w, h = rgb.size

        if crop and len(crop) == 4:
            x1, y1, x2, y2 = crop
            # Support normalized [0..1] coordinates as well as pixel coordinates
            if all(0.0 <= float(v) <= 1.0 for v in (x1, y1, x2, y2)) and float(x2) <= 1.0 and float(y2) <= 1.0:
                px1, py1 = int(float(x1) * w), int(float(y1) * h)
                px2, py2 = int(float(x2) * w), int(float(y2) * h)
            else:
                px1, py1, px2, py2 = int(x1), int(y1), int(x2), int(y2)
            px1 = max(0, min(px1, w - 1))
            py1 = max(0, min(py1, h - 1))
            px2 = max(px1 + 1, min(px2, w))
            py2 = max(py1 + 1, min(py2, h))
            rgb = rgb.crop((px1, py1, px2, py2))
            w, h = rgb.size
            # Upscale tiny cropped handwriting/stamp regions for crisp VLM OCR
            if max(w, h) < 640:
                up_scale = min(2.5, 640.0 / float(max(1, max(w, h))))
                rgb = rgb.resize(
                    (max(1, int(w * up_scale)), max(1, int(h * up_scale))),
                    Image.Resampling.LANCZOS,
                )
                w, h = rgb.size

        longest = max(w, h)
        if longest > max_side:
            scale = max_side / float(longest)
            rgb = rgb.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.LANCZOS)
            w, h = rgb.size

        buf = io.BytesIO()
        rgb.save(buf, format="PNG", optimize=True)
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        return f"data:image/png;base64,{b64}", (w, h)


def draw_coordinate_grid(
    raw_bytes: bytes,
    *,
    step: int = 100,
    last_click: tuple[int, int] | None = None,
    crop: list[int] | list[float] | None = None,
    show_grid: bool = True,
) -> tuple[str, tuple[int, int]]:
    """Overlay a labeled 100px coordinate grid (and optional red crosshair) onto a GUI screenshot.

    Coordinates on labels always match the original desktop pixel space so the VLM
    can read exact `(x, y)` click targets directly off the axes.
    """
    with Image.open(io.BytesIO(raw_bytes)) as img:
        base = img.convert("RGBA")
        orig_w, orig_h = base.size

        if show_grid:
            overlay = Image.new("RGBA", (orig_w, orig_h), (0, 0, 0, 0))
            draw = ImageDraw.Draw(overlay)
            grid_color = (255, 0, 0, 80)
            sub_grid_color = (0, 140, 255, 45)
            label_bg = (0, 0, 0, 175)
            label_fg = (255, 255, 0, 240)

            half_step = max(25, step // 2)
            for x in range(half_step, orig_w, step):
                draw.line([(x, 0), (x, orig_h)], fill=sub_grid_color, width=1)
            for y in range(half_step, orig_h, step):
                draw.line([(0, y), (orig_w, y)], fill=sub_grid_color, width=1)

            for x in range(0, orig_w, step):
                draw.line([(x, 0), (x, orig_h)], fill=grid_color, width=1)
                if x > 0:
                    tag = str(x)
                    draw.rectangle([(x + 2, 2), (x + 2 + len(tag) * 7 + 4, 15)], fill=label_bg)
                    draw.text((x + 4, 3), tag, fill=label_fg)

            for y in range(0, orig_h, step):
                draw.line([(0, y), (orig_w, y)], fill=grid_color, width=1)
                if y > 0:
                    tag = str(y)
                    draw.rectangle([(2, y + 2), (2 + len(tag) * 7 + 4, y + 15)], fill=label_bg)
                    draw.text((4, y + 3), tag, fill=label_fg)

            if last_click is not None:
                cx, cy = int(last_click[0]), int(last_click[1])
                r = 10
                marker = (255, 30, 30, 230)
                draw.ellipse([(cx - r, cy - r), (cx + r, cy + r)], outline=marker, width=2)
                draw.line([(cx - 14, cy), (cx + 14, cy)], fill=marker, width=2)
                draw.line([(cx, cy - 14), (cx, cy + 14)], fill=marker, width=2)

            base = Image.alpha_composite(base, overlay)

        rgb = base.convert("RGB")
        if crop and len(crop) == 4:
            x1, y1, x2, y2 = crop
            if all(0.0 <= float(v) <= 1.0 for v in (x1, y1, x2, y2)) and float(x2) <= 1.0 and float(y2) <= 1.0:
                px1, py1 = int(float(x1) * orig_w), int(float(y1) * orig_h)
                px2, py2 = int(float(x2) * orig_w), int(float(y2) * orig_h)
            else:
                px1, py1, px2, py2 = int(x1), int(y1), int(x2), int(y2)
            px1 = max(0, min(px1, orig_w - 1))
            py1 = max(0, min(py1, orig_h - 1))
            px2 = max(px1 + 1, min(px2, orig_w))
            py2 = max(py1 + 1, min(py2, orig_h))
            rgb = rgb.crop((px1, py1, px2, py2))

        buf = io.BytesIO()
        rgb.save(buf, format="PNG", optimize=True)
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        return f"data:image/png;base64,{b64}", (orig_w, orig_h)


class VisionTools:
    """Isolated Vision inspection tool powered by VNPT AI multimodal models."""

    def __init__(self, environment: BaseEnvironment, router: VNPTLLMRouter) -> None:
        self.environment = environment
        self.router = router

    async def _read_container_bytes(self, container_path: str) -> bytes:
        """Download image bytes via Harbor environment.download_file (with exec base64 fallback)."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            local_target = Path(tmp_dir) / "img.bin"
            try:
                await self.environment.download_file(container_path, local_target)
                if local_target.is_file() and local_target.stat().st_size > 0:
                    return local_target.read_bytes()
            except Exception as exc:
                logger.debug("download_file fallback for %s: %s", container_path, exc)

        # Fallback: base64 dump via python inside container
        safe_path = container_path.replace("\\", "\\\\").replace("'", "\\'")
        res = await self.environment.exec(
            f"python3 -c \"import base64, pathlib; "
            f"print(base64.b64encode(pathlib.Path('{safe_path}').read_bytes()).decode())\"",
            timeout_sec=30,
        )
        if res.return_code != 0 or not (res.stdout or "").strip():
            raise FileNotFoundError(
                f"Không đọc được ảnh `{container_path}`: {(res.stderr or res.stdout or '').strip()[:200]}"
            )
        return base64.b64decode("".join((res.stdout or "").split()))

    async def inspect_image(
        self,
        path: str,
        question: str,
        crop: list[int] | list[float] | None = None,
        high_precision: bool = False,
    ) -> ToolResult:
        """Inspect an image inside the container using an isolated Vision LLM call."""
        if not path or not path.strip():
            return ToolResult(tool_name="inspect_image", ok=False, output="Lỗi: thiếu đường dẫn ảnh `path`.")
        if not question or not question.strip():
            return ToolResult(tool_name="inspect_image", ok=False, output="Lỗi: thiếu câu hỏi `question`.")

        clean_path = path.strip()
        try:
            # Gracefully handle accidental .pdf paths passed to inspect_image / inspect_images_batch
            if clean_path.lower().endswith(".pdf"):
                digest = hashlib.sha1(clean_path.encode("utf-8")).hexdigest()[:10]
                out_prefix = f"/tmp/_cr_pdf_img_{digest}"
                safe_pdf = clean_path.replace("\\", "\\\\").replace("'", "\\'")
                render_cmd = (
                    f"python3 -c \"import subprocess; "
                    f"subprocess.run(['pdftoppm','-png','-r','150','-f','1','-l','1','-singlefile','{safe_pdf}','{out_prefix}'], check=True)\""
                )
                r = await self.environment.exec(render_cmd, timeout_sec=30)
                if r.return_code != 0:
                    raise RuntimeError(f"Không render được trang 1 của PDF `{clean_path}`")
                clean_path = f"{out_prefix}.png"

            raw_bytes = await self._read_container_bytes(clean_path)
            max_side = 1600 if high_precision else 1440
            data_url, (w, h) = prepare_image_data_url(raw_bytes, crop=crop, max_side=max_side)
        except Exception as exc:
            return ToolResult(
                tool_name="inspect_image",
                ok=False,
                output=f"Lỗi đọc/xử lý ảnh `{path}`: {exc}",
            )

        messages: list[dict[str, Any]] = [
            {"role": "system", "content": _VISION_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": data_url}},
                    {"type": "text", "text": question.strip()},
                ],
            },
        ]

        # Flagship V Pro multimodal encoder everywhere:
        # - Routine OCR: V Pro non-thinking (reasoning_effort=None, temp=0.0, 4096 tokens) -> fast & accurate
        # - High-precision full image: V Pro (low)
        # - High-precision zoomed crop (handwriting/stamps): V Pro (medium) -> decisive in 1 shot
        tier = ModelTier.PRO
        if high_precision:
            effort: str | None = "medium" if crop is not None else "low"
            max_tok = 8192
        else:
            effort = None
            max_tok = 4096
        result = await self.router.complete(
            tier=tier,
            messages=messages,
            thinking=False,
            reasoning_effort=effort,
            max_tokens=max_tok,
            temperature=0.0 if effort is None else None,
            tag="vision_subcall",
        )
        answer = (result.content or "").strip() or "(mô hình không trả về nội dung văn bản)"
        header = f"[inspect_image: {path} ({w}x{h}) via {result.model}]"
        return ToolResult(
            tool_name="inspect_image",
            ok=True,
            output=f"{header}\n{answer}",
            metadata={"model": result.model, "width": w, "height": h},
        )

    async def inspect_images_batch(
        self,
        items: list[dict[str, Any] | str],
        question: str | None = None,
        high_precision: bool = False,
    ) -> ToolResult:
        """Inspect up to 16 container images concurrently (Semaphore(4)) in a single tool turn."""
        if not items or not isinstance(items, list):
            return ToolResult(
                tool_name="inspect_images_batch",
                ok=False,
                output="Lỗi: `items` phải là danh sách khác rỗng gồm các đường dẫn ảnh hoặc object `{path, question?, crop?}`.",
            )

        max_batch = 16
        capped = items[:max_batch]
        default_q = (question or "").strip() or (
            "Trích xuất đầy đủ, chính xác mọi nội dung văn bản, bảng số liệu, mã chứng từ, "
            "ngày tháng, số tiền, con dấu đỏ, chữ ký và dấu ✓/✗."
        )

        sem = asyncio.Semaphore(4)

        async def _one(idx: int, entry: dict[str, Any] | str) -> tuple[int, str, ToolResult]:
            if isinstance(entry, str):
                img_path = entry.strip()
                item_q = default_q
                crop = None
                item_hp = high_precision
            elif isinstance(entry, dict):
                img_path = str(entry.get("path") or "").strip()
                item_q = str(entry.get("question") or "").strip() or default_q
                crop = entry.get("crop")
                item_hp = bool(entry.get("high_precision", high_precision))
            else:
                return (
                    idx,
                    f"item_{idx}",
                    ToolResult(tool_name="inspect_image", ok=False, output="Mục không hợp lệ"),
                )

            async with sem:
                res = await self.inspect_image(
                    path=img_path,
                    question=item_q,
                    crop=crop,
                    high_precision=item_hp,
                )
                return (idx, img_path or f"item_{idx}", res)

        results = await asyncio.gather(*(_one(i + 1, item) for i, item in enumerate(capped)))

        blocks: list[str] = [f"[inspect_images_batch: {len(results)}/{len(items)} ảnh xử lý song song]"]
        any_ok = False
        for idx, img_path, res in results:
            if res.ok:
                any_ok = True
            blocks.append(f"=== [{idx}/{len(results)}] {img_path} ===\n{res.output}")

        if len(items) > max_batch:
            blocks.append(
                f"(Đã xử lý {max_batch}/{len(items)} ảnh đầu tiên; hãy gọi tiếp `inspect_images_batch` cho {len(items) - max_batch} ảnh còn lại.)"
            )

        return ToolResult(
            tool_name="inspect_images_batch",
            ok=any_ok,
            output="\n\n".join(blocks),
            metadata={"count": len(results), "total_requested": len(items)},
        )
