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
import json
import logging
import tempfile
import time
from pathlib import Path
from typing import Any

from harbor.environments.base import BaseEnvironment
from PIL import Image, ImageChops, ImageDraw

from conflict_roi.llm import VNPTLLMRouter
from conflict_roi.models import ModelTier, ToolResult

logger = logging.getLogger(__name__)

_VISION_SYSTEM_PROMPT = (
    "Bạn là chuyên gia OCR và phân tích chứng từ/hình ảnh chính xác tuyệt đối. "
    "Trả lời trực tiếp, ngắn gọn, không chào hỏi. "
    "Giữ nguyên dấu tiếng Việt, giữ nguyên số 0 ở đầu mã/số phiếu, "
    "phân biệt rõ con dấu đỏ, chữ ký, dấu tích (✓), dấu gạch chéo (✗) hoặc gạch ngang hủy bỏ. "
    "Nếu ảnh là bảng ghép nhiều trang PDF (có thanh tiêu đề TRANG 1..N), hãy đọc kỹ ĐẦY ĐỦ TẤT CẢ các trang, không bỏ sót trang cuối. "
    "Nếu vùng nào bị mờ hoặc không có thông tin, nói rõ thay vì đoán bừa."
)

_PDF_CONTACT_RENDER_SCRIPT = r"""
import base64, glob, hashlib, json, re, shutil, subprocess, sys
from pathlib import Path

pdf_path = Path(sys.argv[1])
max_pages = int(sys.argv[2])
if not pdf_path.is_file():
    print(json.dumps({"ok": False, "error": f"Không tìm thấy PDF: {pdf_path}"}, ensure_ascii=False))
    sys.exit(0)

digest = hashlib.sha1(str(pdf_path).encode("utf-8")).hexdigest()[:10]
out_dir = Path("/tmp/_cr_pdf_sheets")
out_dir.mkdir(parents=True, exist_ok=True)
prefix = out_dir / f"doc_{digest}"
for old in glob.glob(f"{prefix}-*.png"):
    try:
        Path(old).unlink()
    except OSError:
        pass

total_pages = 0
if shutil.which("pdfinfo"):
    pinfo = subprocess.run(["pdfinfo", str(pdf_path)], capture_output=True, text=True)
    m = re.search(r"^Pages:\s+(\d+)", pinfo.stdout or "", flags=re.M)
    if m:
        total_pages = int(m.group(1))

pages_out = []
if shutil.which("pdftoppm"):
    proc = subprocess.run(
        ["pdftoppm", "-png", "-r", "125", "-f", "1", "-l", str(max_pages), str(pdf_path), str(prefix)],
        capture_output=True,
        text=True,
    )
    rendered_files = sorted(
        glob.glob(f"{prefix}-*.png"),
        key=lambda s: int(re.search(r"-(\d+)\.png$", s).group(1)) if re.search(r"-(\d+)\.png$", s) else 0,
    )
    for fp in rendered_files[:max_pages]:
        m = re.search(r"-(\d+)\.png$", fp)
        pno = int(m.group(1)) if m else (len(pages_out) + 1)
        raw = Path(fp).read_bytes()
        pages_out.append({"page": pno, "b64": base64.b64encode(raw).decode("ascii")})
        try:
            Path(fp).unlink()
        except OSError:
            pass
else:
    try:
        import io as _io
        import pypdfium2 as pdfium
        doc = pdfium.PdfDocument(str(pdf_path))
        total_pages = len(doc)
        for pno in range(1, min(total_pages, max_pages) + 1):
            bmp = doc[pno - 1].render(scale=1.7)
            buf = _io.BytesIO()
            bmp.to_pil().save(buf, format="PNG")
            pages_out.append({"page": pno, "b64": base64.b64encode(buf.getvalue()).decode("ascii")})
    except Exception as e:
        print(json.dumps({"ok": False, "error": f"Không render được PDF: {e}"}, ensure_ascii=False))
        sys.exit(0)

if not pages_out:
    print(json.dumps({"ok": False, "error": "Không có trang PNG nào được tạo"}, ensure_ascii=False))
    sys.exit(0)

if total_pages < len(pages_out):
    total_pages = len(pages_out)
print(json.dumps({"ok": True, "total_pages": total_pages, "pages": pages_out}, ensure_ascii=False))
"""


def stitch_pdf_pages_contact_sheet(
    page_pngs: list[tuple[int, bytes]],
    *,
    total_pages: int,
    max_side: int = 2200,
) -> bytes:
    """Stitch 1..6 rendered PDF pages into a crisp labeled 2x2 / 3x2 contact sheet (~730x1030 px/page)."""
    if not page_pngs:
        raise ValueError("page_pngs must not be empty")
    if len(page_pngs) == 1:
        return page_pngs[0][1]

    opened: list[tuple[int, Image.Image]] = []
    for pno, raw in page_pngs:
        with Image.open(io.BytesIO(raw)) as im:
            opened.append((pno, im.convert("RGB")))

    n = len(opened)
    cols = 2 if n <= 4 else 3
    rows = (n + cols - 1) // cols
    tw = max(im.width for _, im in opened)
    th = max(im.height for _, im in opened)
    banner_h = max(28, th // 30)
    pad = 12
    cell_w = tw + pad
    cell_h = th + banner_h + pad

    canvas: Image.Image = Image.new("RGB", (cols * cell_w + pad, rows * cell_h + pad), (226, 232, 240))
    draw = ImageDraw.Draw(canvas)
    shown_total = max(total_pages, n)

    for idx, (pno, page_im) in enumerate(opened):
        r, c = divmod(idx, cols)
        x0 = pad + c * cell_w
        y0 = pad + r * cell_h
        draw.rectangle([(x0, y0), (x0 + tw, y0 + banner_h)], fill=(15, 23, 42))
        draw.text((x0 + 10, y0 + 6), f"=== TRANG {pno} / {shown_total} ===", fill=(255, 255, 0))
        canvas.paste(page_im, (x0, y0 + banner_h))

    longest = max(canvas.size)
    if longest > max_side:
        scale = max_side / float(longest)
        canvas = canvas.resize(
            (max(1, int(canvas.width * scale)), max(1, int(canvas.height * scale))),
            Image.Resampling.LANCZOS,
        )

    buf = io.BytesIO()
    canvas.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def compute_visual_diff_ratio(prev_png: bytes, curr_png: bytes, *, threshold: int = 8) -> float:
    """Zero-token 160x90 thumbnail pixel-diff ratio in [0.0, 1.0] for GUI stall detection."""
    try:
        with Image.open(io.BytesIO(prev_png)) as im1, Image.open(io.BytesIO(curr_png)) as im2:
            g1 = im1.convert("L").resize((160, 90), Image.Resampling.BILINEAR)
            g2 = im2.convert("L").resize((160, 90), Image.Resampling.BILINEAR)
            diff = ImageChops.difference(g1, g2)
            raw = diff.tobytes()
            if not raw:
                return 0.0
            changed = sum(1 for px in raw if px > threshold)
            return changed / float(len(raw))
    except Exception:
        return 1.0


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
            # Upscale tiny GUI crop regions (table IDs, PDF lines, buttons) for razor-sharp VLM reading
            cw, ch = rgb.size
            if max(cw, ch) < 720:
                up = min(2.5, 720.0 / float(max(1, max(cw, ch))))
                rgb = rgb.resize(
                    (max(1, int(cw * up)), max(1, int(ch * up))),
                    Image.Resampling.LANCZOS,
                )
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

        # Compute crop box upfront so X/Y coordinate labels are always drawn INSIDE the visible viewport!
        crop_box: tuple[int, int, int, int] | None = None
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
            crop_box = (px1, py1, px2, py2)

        if show_grid:
            overlay = Image.new("RGBA", (orig_w, orig_h), (0, 0, 0, 0))
            draw = ImageDraw.Draw(overlay)
            grid_color = (255, 0, 0, 55)
            sub_grid_color = (0, 140, 255, 35)
            label_bg = (0, 0, 0, 185)
            label_fg = (255, 255, 0, 245)
            sub_label_fg = (125, 211, 252, 240)

            vx1, vy1 = (crop_box[0], crop_box[1]) if crop_box else (0, 0)
            vx2, vy2 = (crop_box[2], crop_box[3]) if crop_box else (orig_w, orig_h)
            half_step = max(25, step // 2)

            for x in range(half_step, orig_w, step):
                draw.line([(x, 0), (x, orig_h)], fill=sub_grid_color, width=1)
                if crop_box and vx1 < x < vx2 - 20:
                    tag = str(x)
                    draw.rectangle([(x + 2, vy1 + 2), (x + 2 + len(tag) * 6 + 4, vy1 + 14)], fill=label_bg)
                    draw.text((x + 4, vy1 + 3), tag, fill=sub_label_fg)
            for y in range(half_step, orig_h, step):
                draw.line([(0, y), (orig_w, y)], fill=sub_grid_color, width=1)
                if crop_box and vy1 < y < vy2 - 14:
                    tag = str(y)
                    draw.rectangle([(vx1 + 2, y + 2), (vx1 + 2 + len(tag) * 6 + 4, y + 14)], fill=label_bg)
                    draw.text((vx1 + 4, y + 3), tag, fill=sub_label_fg)

            for x in range(0, orig_w, step):
                draw.line([(x, 0), (x, orig_h)], fill=grid_color, width=1)
                if x > vx1 and x < vx2 - 20:
                    tag = str(x)
                    draw.rectangle([(x + 2, vy1 + 2), (x + 2 + len(tag) * 7 + 4, vy1 + 15)], fill=label_bg)
                    draw.text((x + 4, vy1 + 3), tag, fill=label_fg)

            for y in range(0, orig_h, step):
                draw.line([(0, y), (orig_w, y)], fill=grid_color, width=1)
                if y > vy1 and y < vy2 - 14:
                    tag = str(y)
                    draw.rectangle([(vx1 + 2, y + 2), (vx1 + 2 + len(tag) * 7 + 4, y + 15)], fill=label_bg)
                    draw.text((vx1 + 4, y + 3), tag, fill=label_fg)

            if last_click is not None:
                cx, cy = int(last_click[0]), int(last_click[1])
                r = 10
                marker = (255, 30, 30, 230)
                draw.ellipse([(cx - r, cy - r), (cx + r, cy + r)], outline=marker, width=2)
                draw.line([(cx - 14, cy), (cx + 14, cy)], fill=marker, width=2)
                draw.line([(cx, cy - 14), (cx, cy + 14)], fill=marker, width=2)

            base = Image.alpha_composite(base, overlay)

        rgb = base.convert("RGB")
        if crop_box is not None:
            rgb = rgb.crop(crop_box)
            # Upscale tiny GUI crop regions (table IDs, PDF lines, buttons) for razor-sharp VLM reading
            cw, ch = rgb.size
            if max(cw, ch) < 720:
                up = min(2.5, 720.0 / float(max(1, max(cw, ch))))
                rgb = rgb.resize(
                    (max(1, int(cw * up)), max(1, int(ch * up))),
                    Image.Resampling.LANCZOS,
                )

        buf = io.BytesIO()
        rgb.save(buf, format="PNG", optimize=True)
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        return f"data:image/png;base64,{b64}", (orig_w, orig_h)


def is_cacheable_source_path(path: str) -> bool:
    """Return True for immutable container source files (never cache /tmp or /app/output)."""
    norm = (path or "").strip().replace("\\", "/")
    if not norm:
        return False
    return not norm.startswith(("/tmp/", "/var/tmp/", "/app/output/"))


class VisionTools:
    """Isolated Vision inspection tool powered by VNPT AI multimodal models."""

    def __init__(self, environment: BaseEnvironment, router: VNPTLLMRouter) -> None:
        self.environment = environment
        self.router = router
        self._render_cache: dict[tuple[str, int], tuple[bytes, int, int]] = {}
        self._vision_cache: dict[tuple[str, str, bool, str], ToolResult] = {}
        self._full_pdf_ocr_cache: dict[str, ToolResult] = {}
        self._task_deadline_monotonic: float | None = None

    def set_task_deadline(self, deadline_monotonic: float | None) -> None:
        self._task_deadline_monotonic = deadline_monotonic

    def _clamp_timeout(self, requested: int) -> int:
        eff = max(5, int(requested))
        if self._task_deadline_monotonic is not None:
            rem = max(0.0, self._task_deadline_monotonic - time.monotonic())
            eff = min(eff, max(5, int(rem - 13.0)))
        return eff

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
            timeout_sec=self._clamp_timeout(30),
        )
        if res.return_code != 0 or not (res.stdout or "").strip():
            raise FileNotFoundError(
                f"Không đọc được ảnh `{container_path}`: {(res.stderr or res.stdout or '').strip()[:200]}"
            )
        return base64.b64decode("".join((res.stdout or "").split()))

    async def _load_image_or_pdf_bytes(
        self,
        clean_path: str,
        *,
        max_pdf_pages: int = 6,
    ) -> tuple[bytes, int, int]:
        """Load raw image bytes, or render 1..max_pdf_pages of a PDF into a stitched contact sheet.

        Returns `(png_bytes, rendered_pages, total_pages)` where non-PDF images return `(bytes, 1, 1)`.
        """
        cacheable = is_cacheable_source_path(clean_path)
        render_key = (clean_path, max_pdf_pages)
        if cacheable and render_key in self._render_cache:
            return self._render_cache[render_key]

        if not clean_path.lower().endswith(".pdf"):
            raw = await self._read_container_bytes(clean_path)
            loaded = (raw, 1, 1)
            if cacheable:
                self._render_cache[render_key] = loaded
            return loaded

        encoded = base64.b64encode(_PDF_CONTACT_RENDER_SCRIPT.encode("utf-8")).decode("ascii")
        cmd = (
            f"python3 -c \"import base64, sys; "
            f"exec(base64.b64decode('{encoded}').decode())\" "
            f"{json.dumps(clean_path)} {max_pdf_pages}"
        )
        res = await self.environment.exec(cmd, timeout_sec=self._clamp_timeout(45))
        if res.return_code == 0 and (res.stdout or "").strip():
            lines = [ln for ln in (res.stdout or "").splitlines() if ln.strip()]
            try:
                payload = json.loads(lines[-1])
            except ValueError:
                payload = {"ok": False}
            if payload.get("ok") and payload.get("pages"):
                pages_raw = [
                    (int(it["page"]), base64.b64decode(it["b64"]))
                    for it in payload["pages"]
                ]
                total_pages = int(payload.get("total_pages") or len(pages_raw))
                sheet_bytes = stitch_pdf_pages_contact_sheet(
                    pages_raw,
                    total_pages=total_pages,
                    max_side=2200,
                )
                loaded = (sheet_bytes, len(pages_raw), total_pages)
                if cacheable:
                    self._render_cache[render_key] = loaded
                return loaded

        # Legacy single-page fallback if inline script failed unexpectedly
        digest = hashlib.sha1(clean_path.encode("utf-8")).hexdigest()[:10]
        out_prefix = f"/tmp/_cr_pdf_img_{digest}"
        safe_pdf = clean_path.replace("\\", "\\\\").replace("'", "\\'")
        render_cmd = (
            f"python3 -c \"import subprocess; "
            f"subprocess.run(['pdftoppm','-png','-r','150','-f','1','-l','1','-singlefile','{safe_pdf}','{out_prefix}'], check=True)\""
        )
        r = await self.environment.exec(render_cmd, timeout_sec=self._clamp_timeout(30))
        if r.return_code != 0:
            raise RuntimeError(f"Không render được PDF `{clean_path}`")
        raw_p1 = await self._read_container_bytes(f"{out_prefix}.png")
        return raw_p1, 1, 1

    async def inspect_image(
        self,
        path: str,
        question: str,
        crop: list[int] | list[float] | None = None,
        high_precision: bool = False,
    ) -> ToolResult:
        """Inspect an image (or 1..6 page scanned PDF contact sheet) using an isolated Vision LLM call."""
        if not path or not path.strip():
            return ToolResult(tool_name="inspect_image", ok=False, output="Lỗi: thiếu đường dẫn ảnh `path`.")
        if not question or not question.strip():
            return ToolResult(tool_name="inspect_image", ok=False, output="Lỗi: thiếu câu hỏi `question`.")

        clean_path = path.strip()
        cacheable = is_cacheable_source_path(clean_path)
        crop_key = json.dumps(crop) if crop is not None else ""
        q_norm = " ".join(question.strip().lower().split())
        cache_key = (clean_path, crop_key, bool(high_precision), q_norm)
        if cacheable:
            cached = self._vision_cache.get(cache_key)
            if cached is None and not high_precision:
                cached = self._vision_cache.get((clean_path, crop_key, True, q_norm))
            if cached is not None:
                return ToolResult(
                    tool_name="inspect_image",
                    ok=True,
                    output=f"[Cache phiên — đã trích xuất ảnh/PDF này trước đó, không cần gọi lại]\n{cached.output}",
                    metadata={**cached.metadata, "cached": True},
                )

        try:
            raw_bytes, rendered_pages, total_pages = await self._load_image_or_pdf_bytes(clean_path)
            if rendered_pages > 1 and crop is None:
                max_side = 2200
            else:
                max_side = 1600 if high_precision else 1440
            data_url, (w, h) = prepare_image_data_url(raw_bytes, crop=crop, max_side=max_side)
        except Exception as exc:
            return ToolResult(
                tool_name="inspect_image",
                ok=False,
                output=f"Lỗi đọc/xử lý ảnh `{path}`: {exc}",
            )

        q_text = question.strip()
        if rendered_pages > 1:
            q_text = (
                f"[Tài liệu PDF scan ghép {rendered_pages}/{total_pages} trang theo thứ tự TRANG 1..{rendered_pages} — "
                f"hãy đọc đầy đủ mọi trang]:\n{q_text}"
            )

        messages: list[dict[str, Any]] = [
            {"role": "system", "content": _VISION_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": data_url}},
                    {"type": "text", "text": q_text},
                ],
            },
        ]

        # Tri-Model 6:5:4 Quota & 1:2:4 Weighted-Token Optimal Vision Routing:
        # - Routine printed/scanned OCR (no crop, high_precision=False): V Swift (x2 cost, 66.7K/100K TPM bucket,
        #   auto-spills to V Flash x1 80K/120K TPM on 429) -> frees V Pro's 53.3K/80K TPM completely!
        # - High-precision OR zoomed crop (handwriting, blurry receipts, red stamps, ✓/✗): V Pro (low / medium).
        use_pro = bool(high_precision or crop is not None)
        if use_pro:
            tier = ModelTier.PRO
            effort: str | None = "medium" if crop is not None else "low"
            max_tok = 8192
        else:
            tier = ModelTier.SWIFT
            effort = None
            max_tok = 6144 if rendered_pages > 1 else 4096
        result = await self.router.complete(
            tier=tier,
            messages=messages,
            thinking=False,
            reasoning_effort=effort,
            max_tokens=max_tok,
            temperature=0.0 if effort is None else None,
            tag="vision_subcall",
            allow_pro_bypass=not high_precision,
        )
        answer = (result.content or "").strip() or "(mô hình không trả về nội dung văn bản)"
        pages_note = (
            f", trang 1..{rendered_pages}/{total_pages}"
            if rendered_pages > 1
            else ""
        )
        extra_pages_hint = (
            f"\n(Lưu ý: tệp có {total_pages} trang, đã hiển thị trang 1..{rendered_pages}; dùng `read_pdf(path=..., pages='{rendered_pages + 1}-{total_pages}')` nếu cần đọc tiếp.)"
            if total_pages > rendered_pages
            else ""
        )
        header = f"[inspect_image: {path} ({w}x{h}{pages_note}) via {result.model}]"
        tool_res = ToolResult(
            tool_name="inspect_image",
            ok=True,
            output=f"{header}\n{answer}{extra_pages_hint}",
            metadata={"model": result.model, "width": w, "height": h, "pages": rendered_pages},
        )
        if cacheable:
            self._vision_cache[cache_key] = tool_res
            if clean_path.lower().endswith(".pdf") and crop is None and rendered_pages >= total_pages:
                self._full_pdf_ocr_cache[clean_path] = tool_res
        return tool_res

    async def inspect_image_group(
        self,
        entries: list[tuple[str, str]] | list[tuple[str, str, str]],
        *,
        question: str,
        high_precision: bool = False,
        max_side: int = 1300,
    ) -> ToolResult:
        """Inspect 1..4 labeled images in a SINGLE multi-image Vision API call (supports per-item questions)."""
        if not entries:
            return ToolResult(tool_name="inspect_image_group", ok=False, output="Lỗi: danh sách ảnh rỗng.")

        content_parts: list[dict[str, Any]] = []
        loaded_labels: list[str] = []
        per_item_prompts: list[str] = []
        errors: list[str] = []

        for entry in entries:
            label = entry[0]
            raw_path = entry[1]
            item_q = entry[2].strip() if len(entry) >= 3 and entry[2] else ""
            clean_path = raw_path.strip()
            try:
                raw_bytes, rendered_pages, total_pages = await self._load_image_or_pdf_bytes(clean_path)
                eff_max_side = 1900 if rendered_pages > 1 else max_side
                data_url, (w, h) = prepare_image_data_url(raw_bytes, max_side=eff_max_side)
                p_tag = f", trang 1..{rendered_pages}/{total_pages}" if rendered_pages > 1 else ""
                q_suffix = f" | Câu hỏi riêng: {item_q}" if item_q and item_q != question.strip() else ""
                content_parts.append({"type": "text", "text": f"--- {label} ({w}x{h}{p_tag}){q_suffix} ---"})
                content_parts.append({"type": "image_url", "image_url": {"url": data_url}})
                loaded_labels.append(label)
                if q_suffix:
                    per_item_prompts.append(f"- {label}: {item_q}")
            except Exception as exc:
                errors.append(f"{label}: {exc}")

        if not loaded_labels:
            return ToolResult(
                tool_name="inspect_image_group",
                ok=False,
                output="Lỗi đọc nhóm ảnh: " + "; ".join(errors),
            )

        extra_q_block = ""
        if per_item_prompts:
            extra_q_block = "\nYêu cầu riêng cho từng mục:\n" + "\n".join(per_item_prompts) + "\n"

        content_parts.append(
            {
                "type": "text",
                "text": (
                    f"Yêu cầu áp dụng đầy đủ cho TỪNG mục ({', '.join(loaded_labels)}). "
                    "Hãy trình bày kết quả rõ ràng theo từng tiêu đề mục và KHÔNG bỏ sót mục hay con số nào:\n"
                    f"{question.strip()}{extra_q_block}"
                ),
            }
        )

        messages: list[dict[str, Any]] = [
            {"role": "system", "content": _VISION_SYSTEM_PROMPT},
            {"role": "user", "content": content_parts},
        ]

        # Tri-Model group OCR: V Pro (low) for high_precision batches; V Swift (x2 cost, 66.7K/100K TPM) for routine scans
        group_tier = ModelTier.PRO if high_precision else ModelTier.SWIFT
        effort = "low" if high_precision else None
        # Always allocate 8192 tokens for multi-image calls so dense tables/pages never truncate
        max_tok = 8192
        result = await self.router.complete(
            tier=group_tier,
            messages=messages,
            thinking=False,
            reasoning_effort=effort,
            max_tokens=max_tok,
            temperature=0.0 if effort is None else None,
            tag="vision_subcall",
            allow_pro_bypass=not high_precision,
        )
        answer = (result.content or "").strip() or "(mô hình không trả về nội dung văn bản)"
        err_note = f"\n[Lỗi không tải được: {'; '.join(errors)}]" if errors else ""
        header = f"[inspect_image_group: {len(loaded_labels)} ảnh ({', '.join(loaded_labels)}) via {result.model}]"
        return ToolResult(
            tool_name="inspect_image_group",
            ok=True,
            output=f"{header}\n{answer}{err_note}",
            metadata={"model": result.model, "count": len(loaded_labels)},
        )

    async def inspect_images_batch(
        self,
        items: list[dict[str, Any] | str] | str,
        question: str | None = None,
        high_precision: bool = False,
    ) -> ToolResult:
        """Inspect up to 16 container images concurrently; smartly packs 3 images/call for bulk batches."""
        raw_items: Any = items
        if isinstance(raw_items, str):
            try:
                parsed_json = json.loads(raw_items.strip())
                if isinstance(parsed_json, list):
                    raw_items = parsed_json
            except ValueError:
                raw_items = None

        if not raw_items or not isinstance(raw_items, list):
            return ToolResult(
                tool_name="inspect_images_batch",
                ok=False,
                output="Lỗi: `items` phải là danh sách khác rỗng gồm các đường dẫn ảnh hoặc object `{path, question?, crop?}`.",
            )

        max_batch = 16
        capped = raw_items[:max_batch]
        default_q = (question or "").strip() or (
            "Trích xuất đầy đủ, chính xác mọi nội dung văn bản, bảng số liệu, mã chứng từ, "
            "ngày tháng, số tiền, con dấu đỏ, chữ ký và dấu ✓/✗."
        )

        # Normalize entries first
        parsed_entries: list[tuple[int, str, str, Any, bool]] = []
        for i, entry in enumerate(capped, start=1):
            if isinstance(entry, str):
                parsed_entries.append((i, entry.strip(), default_q, None, high_precision))
            elif isinstance(entry, dict):
                img_path = str(entry.get("path") or "").strip()
                item_q = str(entry.get("question") or "").strip() or default_q
                crop = entry.get("crop")
                item_hp = bool(entry.get("high_precision", high_precision))
                parsed_entries.append((i, img_path, item_q, crop, item_hp))

        # Smart Multi-Image Packing (3 images/call) whenever:
        # 1) All entries are standard single images (not multi-page `.pdf` contact sheets, which already
        #    stitch up to 6 pages at 2200px into 1 image and deserve their own dedicated Vision call),
        # 2) No custom crop regions, AND either routine OCR (>= 4 images) or bulk high-precision (>= 6 images;
        #    small 2..5 handwritten invoice batches with high_precision=True stay 1600px 1-image/call).
        all_packable_paths = all(crop is None and bool(p) for _, p, _, crop, _ in parsed_entries)
        any_pdf = any(p.lower().endswith(".pdf") for _, p, _, _, _ in parsed_entries)
        any_hp = any(hp for _, _, _, _, hp in parsed_entries) or high_precision
        can_pack = (
            all_packable_paths
            and (not any_pdf)
            and ((len(parsed_entries) >= 4 and not any_hp) or (len(parsed_entries) >= 6))
        )

        if can_pack:
            group_size = 3
            chunks = [parsed_entries[i : i + group_size] for i in range(0, len(parsed_entries), group_size)]

            async def _run_chunk(chunk_idx: int, chunk: list[tuple[int, str, str, Any, bool]]) -> tuple[int, ToolResult]:
                labeled = [(f"[{idx}] {p}", p, item_q) for idx, p, item_q, _, _ in chunk]
                chunk_hp = any(hp for _, _, _, _, hp in chunk) or high_precision
                res = await self.inspect_image_group(
                    labeled,
                    question=default_q,
                    high_precision=chunk_hp,
                    max_side=1350 if chunk_hp else 1280,
                )
                return (chunk_idx, res)

            chunk_results = await asyncio.gather(*(_run_chunk(ci + 1, ch) for ci, ch in enumerate(chunks)))
            blocks = [
                f"[inspect_images_batch: {len(parsed_entries)}/{len(raw_items)} ảnh đóng gói thành {len(chunks)} lượt Vision song song]"
            ]
            any_ok = False
            for ci, res in chunk_results:
                if res.ok:
                    any_ok = True
                blocks.append(f"=== Nhóm {ci}/{len(chunks)} ===\n{res.output}")
            if len(raw_items) > max_batch:
                blocks.append(
                    f"(Đã xử lý {max_batch}/{len(raw_items)} ảnh đầu tiên; hãy gọi tiếp `inspect_images_batch` cho {len(raw_items) - max_batch} ảnh còn lại.)"
                )
            return ToolResult(
                tool_name="inspect_images_batch",
                ok=any_ok,
                output="\n\n".join(blocks),
                metadata={"count": len(parsed_entries), "total_requested": len(raw_items), "api_calls": len(chunks)},
            )

        sem = asyncio.Semaphore(6)

        async def _one(entry: tuple[int, str, str, Any, bool]) -> tuple[int, str, ToolResult]:
            idx, img_path, item_q, crop, item_hp = entry
            async with sem:
                res = await self.inspect_image(
                    path=img_path,
                    question=item_q,
                    crop=crop,
                    high_precision=item_hp,
                )
                return (idx, img_path or f"item_{idx}", res)

        results = await asyncio.gather(*(_one(e) for e in parsed_entries))

        blocks = [f"[inspect_images_batch: {len(results)}/{len(raw_items)} ảnh xử lý song song]"]
        any_ok = False
        for idx, img_path, res in results:
            if res.ok:
                any_ok = True
            blocks.append(f"=== [{idx}/{len(results)}] {img_path} ===\n{res.output}")

        if len(raw_items) > max_batch:
            blocks.append(
                f"(Đã xử lý {max_batch}/{len(raw_items)} ảnh đầu tiên; hãy gọi tiếp `inspect_images_batch` cho {len(raw_items) - max_batch} ảnh còn lại.)"
            )

        return ToolResult(
            tool_name="inspect_images_batch",
            ok=any_ok,
            output="\n\n".join(blocks),
            metadata={"count": len(results), "total_requested": len(raw_items), "api_calls": len(results)},
        )
