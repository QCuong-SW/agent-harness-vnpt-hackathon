"""Multimodal PDF and enterprise document reader tool.

Extracts text + tables quickly using zero-vision Python libraries inside the
container (`pdfplumber` / `pypdf` / `pdftotext`), and automatically falls back
to page-to-PNG rendering + Vision sub-calls when the PDF is scanned or when
visual elements (red stamps, handwritten signatures, ✓/✗ marks) are requested.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from typing import Any

from harbor.environments.base import BaseEnvironment

from conflict_roi.models import ModelTier, ToolResult
from conflict_roi.tools.shell import truncate_output
from conflict_roi.tools.vision import VisionTools, is_cacheable_source_path

logger = logging.getLogger(__name__)

_MAX_VISION_PAGES = 8


def page_needs_vision(text: str, *, has_images: bool = False) -> bool:
    """Detect whether a single extracted PDF page is scanned, watermark-only, empty, or CID-garbled."""
    cleaned = (text or "").strip()
    if len(cleaned) < 55:
        return True
    if has_images and len(cleaned) < 250:
        return True
    if cleaned.count("(cid:") >= 3:
        return True
    bad_chars = sum(1 for ch in cleaned if ch == "\ufffd" or (ord(ch) < 32 and ch not in "\n\r\t"))
    return (bad_chars / max(1, len(cleaned))) > 0.08

_PDF_EXTRACT_SCRIPT = r"""
import json, shutil, subprocess, sys
from pathlib import Path

pdf_path = Path(sys.argv[1])
pages_spec = sys.argv[2]

if not pdf_path.is_file():
    print(json.dumps({"ok": False, "error": f"Không tìm thấy tệp PDF: {pdf_path}"}))
    sys.exit(0)

def parse_pages(spec: str, total: int) -> list[int]:
    spec = (spec or "all").strip().lower()
    if spec in ("", "all", "*"):
        return list(range(1, total + 1))
    out = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, _, b = part.partition("-")
            try:
                lo, hi = max(1, int(a)), min(total, int(b))
                out.extend(range(lo, hi + 1))
            except ValueError:
                pass
        else:
            try:
                p = int(part)
                if 1 <= p <= total:
                    out.append(p)
            except ValueError:
                pass
    return sorted(set(out)) or list(range(1, total + 1))

pages_out = []
total_pages = 0
engine = "none"

try:
    import pdfplumber
    engine = "pdfplumber"
    with pdfplumber.open(str(pdf_path)) as pdf:
        total_pages = len(pdf.pages)
        selected = parse_pages(pages_spec, total_pages)
        for pno in selected:
            page = pdf.pages[pno - 1]
            text = (page.extract_text() or "").strip()
            tables_txt = []
            try:
                for tbl in page.extract_tables() or []:
                    rows = [" | ".join((c or "").replace("\n", " ").strip() for c in row) for row in tbl if row]
                    if rows:
                        tables_txt.append("\n".join(rows))
            except Exception:
                pass
            combined = text
            if tables_txt:
                combined = (combined + "\n[BẢNG]\n" + "\n---\n".join(tables_txt)).strip()
            pages_out.append({"page": pno, "text": combined, "has_images": bool(getattr(page, "images", None))})
except Exception:
    try:
        import pypdf
        engine = "pypdf"
        reader = pypdf.PdfReader(str(pdf_path))
        total_pages = len(reader.pages)
        selected = parse_pages(pages_spec, total_pages)
        for pno in selected:
            txt = (reader.pages[pno - 1].extract_text() or "").strip()
            pages_out.append({"page": pno, "text": txt})
    except Exception:
        if shutil.which("pdftotext"):
            engine = "pdftotext"
            proc = subprocess.run(["pdftotext", "-layout", str(pdf_path), "-"], capture_output=True, text=True)
            raw_pages = proc.stdout.split("\x0c")
            if raw_pages and not raw_pages[-1].strip():
                raw_pages.pop()
            if shutil.which("pdfinfo"):
                import re as _re
                pinfo = subprocess.run(["pdfinfo", str(pdf_path)], capture_output=True, text=True)
                m_pg = _re.search(r"^Pages:\s+(\d+)", pinfo.stdout or "", flags=_re.M)
                if m_pg and int(m_pg.group(1)) > len(raw_pages):
                    raw_pages.extend([""] * (int(m_pg.group(1)) - len(raw_pages)))
            total_pages = len(raw_pages)
            selected = parse_pages(pages_spec, max(1, total_pages))
            for pno in selected:
                txt = raw_pages[pno - 1].strip() if pno <= len(raw_pages) else ""
                pages_out.append({"page": pno, "text": txt})

print(json.dumps({
    "ok": True,
    "engine": engine,
    "total_pages": total_pages,
    "pages": pages_out,
}, ensure_ascii=False))
"""

_PDF_RENDER_SCRIPT = r"""
import json, shutil, subprocess, sys
from pathlib import Path

pdf_path = Path(sys.argv[1])
pages_csv = sys.argv[2]
out_dir = Path("/tmp/_cr_pdf_renders")
out_dir.mkdir(parents=True, exist_ok=True)
stem = pdf_path.stem.replace(" ", "_")

page_nums = [int(x) for x in pages_csv.split(",") if x.strip().isdigit()]
rendered = []

if shutil.which("pdftoppm"):
    for pno in page_nums:
        prefix = out_dir / f"{stem}_p{pno}"
        proc = subprocess.run(
            ["pdftoppm", "-png", "-r", "150", "-f", str(pno), "-l", str(pno), "-singlefile", str(pdf_path), str(prefix)],
            capture_output=True,
            text=True,
        )
        img = Path(f"{prefix}.png")
        if proc.returncode == 0 and img.is_file():
            rendered.append({"page": pno, "path": str(img)})
else:
    try:
        import pypdfium2 as pdfium
        doc = pdfium.PdfDocument(str(pdf_path))
        for pno in page_nums:
            if 1 <= pno <= len(doc):
                bmp = doc[pno - 1].render(scale=2.0)
                img = out_dir / f"{stem}_p{pno}.png"
                bmp.to_pil().save(img)
                rendered.append({"page": pno, "path": str(img)})
    except Exception as e:
        print(json.dumps({"ok": False, "error": f"Không có pdftoppm/pypdfium2: {e}"}))
        sys.exit(0)

print(json.dumps({"ok": True, "rendered": rendered}, ensure_ascii=False))
"""


_LARGE_TEXT_READ_SCRIPT = r"""
import email, email.policy, gzip, json, sys, xml.etree.ElementTree as ET, zipfile
from pathlib import Path

p = Path(sys.argv[1])
max_chars = int(sys.argv[2])

if not p.is_file():
    print(json.dumps({"ok": False, "error": f"Không tìm thấy tệp: {p}"}, ensure_ascii=False))
    sys.exit(0)

ext = p.suffix.lower()
try:
    if ext == ".gz":
        with gzip.open(p, "rt", encoding="utf-8", errors="replace") as f:
            text = f.read(max_chars + 1)
    elif ext == ".docx":
        parts = []
        with zipfile.ZipFile(p, "r") as zf:
            if "word/document.xml" in zf.namelist():
                root = ET.fromstring(zf.read("word/document.xml"))
                for elem in root.iter():
                    if elem.tag.endswith("}p"):
                        line = "".join(t.text or "" for t in elem.iter() if t.tag.endswith("}t")).strip()
                        if line:
                            parts.append(line)
        text = "\n".join(parts)
    elif ext == ".pptx":
        parts = []
        with zipfile.ZipFile(p, "r") as zf:
            slides = sorted(n for n in zf.namelist() if n.startswith("ppt/slides/slide") and n.endswith(".xml"))
            for idx, sn in enumerate(slides, 1):
                root = ET.fromstring(zf.read(sn))
                lines = [t.text.strip() for t in root.iter() if t.tag.endswith("}t") and t.text and t.text.strip()]
                parts.append(f"=== Slide {idx} ===\n" + "\n".join(lines))
        text = "\n\n".join(parts)
    elif ext == ".xlsx":
        def _col_idx(ref):
            lets = "".join(c for c in ref if c.isalpha()).upper()
            n = 0
            for ch in lets:
                n = n * 26 + (ord(ch) - 64)
            return max(0, n - 1)
        parts = []
        with zipfile.ZipFile(p, "r") as zf:
            names = set(zf.namelist())
            shared = []
            if "xl/sharedStrings.xml" in names:
                sr = ET.fromstring(zf.read("xl/sharedStrings.xml"))
                for si in sr:
                    if si.tag.endswith("}si"):
                        shared.append("".join(t.text or "" for t in si.iter() if t.tag.endswith("}t")))
            for sn in sorted(x for x in names if x.startswith("xl/worksheets/sheet") and x.endswith(".xml")):
                xr = ET.fromstring(zf.read(sn))
                lines = [f"=== {sn} ==="]
                for r_el in xr.iter():
                    if not r_el.tag.endswith("}row"):
                        continue
                    cmap, mcol, scol = {}, -1, 0
                    for c_el in r_el:
                        if not c_el.tag.endswith("}c"):
                            continue
                        ref = c_el.attrib.get("r", "")
                        ci = _col_idx(ref) if any(ch.isalpha() for ch in ref) else scol
                        scol, mcol = ci + 1, max(mcol, ci)
                        ct = c_el.attrib.get("t", "")
                        if ct == "inlineStr":
                            val = "".join(t.text or "" for t in c_el.iter() if t.tag.endswith("}t"))
                        else:
                            vel = next((x for x in c_el if x.tag.endswith("}v")), None)
                            rv = (vel.text or "") if vel is not None else ""
                            val = shared[int(rv)] if (ct == "s" and rv.isdigit() and int(rv) < len(shared)) else rv
                        cmap[ci] = val
                    if mcol >= 0:
                        lines.append(" | ".join(cmap.get(i, "") for i in range(mcol + 1)))
                parts.append("\n".join(lines))
        text = "\n\n".join(parts)
    elif ext == ".eml":
        import html as _html, re as _re
        msg = email.message_from_bytes(p.read_bytes(), policy=email.policy.default)
        hdr = f"From: {msg.get('From','')}\nTo: {msg.get('To','')}\nDate: {msg.get('Date','')}\nSubject: {msg.get('Subject','')}\n\n"
        body_parts, html_parts = [], []
        if msg.is_multipart():
            for part in msg.walk():
                if not part.get_filename():
                    if part.get_content_type() == "text/plain":
                        body_parts.append(str(part.get_content()))
                    elif part.get_content_type() == "text/html":
                        html_parts.append(str(part.get_content()))
        else:
            if msg.get_content_type() == "text/html":
                html_parts.append(str(msg.get_content()))
            else:
                body_parts.append(str(msg.get_content()))
        btxt = "\n".join(body_parts).strip()
        if not btxt and html_parts:
            btxt = "\n".join(_html.unescape(_re.sub(r"<[^>]+>", " ", h)) for h in html_parts).strip()
        text = hdr + btxt
    else:
        text = p.read_text(encoding="utf-8", errors="replace")
    truncated = len(text) > max_chars
    if truncated:
        half = max_chars // 2
        text = text[:half] + f"\n\n... [ĐÃ CẮT BỚT GIỮA TỆP — tổng {len(text)} ký tự] ...\n\n" + text[-half:]
    print(json.dumps({"ok": True, "chars": len(text), "truncated": truncated, "text": text}, ensure_ascii=False))
except Exception as e:
    print(json.dumps({"ok": False, "error": f"{type(e).__name__}: {e}"}, ensure_ascii=False))
"""


class DocumentTools:
    """PDF reading tool with automatic scanned-page Vision fallback."""

    def __init__(
        self,
        environment: BaseEnvironment,
        vision_tools: VisionTools,
        *,
        max_output_chars: int = 18000,
    ) -> None:
        self.environment = environment
        self.vision_tools = vision_tools
        self.max_output_chars = max_output_chars
        self._pdf_cache: dict[tuple[str, str, bool, str], ToolResult] = {}
        self._task_deadline_monotonic: float | None = None

    def set_task_deadline(self, deadline_monotonic: float | None) -> None:
        self._task_deadline_monotonic = deadline_monotonic

    def _clamp_timeout(self, requested: int) -> int:
        eff = max(5, int(requested))
        if self._task_deadline_monotonic is not None:
            rem = max(0.0, self._task_deadline_monotonic - time.monotonic())
            eff = min(eff, max(5, int(rem - 13.0)))
        return eff

    def _truncate_pdf_output(self, text: str, *, path: str, total_pages: int) -> str:
        if len(text) <= self.max_output_chars:
            return text
        truncated = truncate_output(text, self.max_output_chars)
        return (
            f"{truncated}\n"
            f"[CẢNH BÁO CẮT GIỮA PDF: `{path}` dài {len(text)} ký tự ({total_pages} trang) vượt ngưỡng "
            f"{self.max_output_chars} ký tự — hãy gọi `read_pdf(path={path!r}, pages='a-b')` cho các trang giữa nếu cần đủ điều khoản!]"
        )

    async def _run_inline_script(self, script: str, args: list[str], timeout_sec: int = 60) -> dict[str, Any]:
        encoded = base64.b64encode(script.encode("utf-8")).decode("ascii")
        quoted_args = " ".join(json.dumps(a) for a in args)
        cmd = (
            f"python3 -c \"import base64, sys; "
            f"exec(base64.b64decode('{encoded}').decode())\" {quoted_args}"
        )
        res = await self.environment.exec(cmd, timeout_sec=self._clamp_timeout(timeout_sec))
        if res.return_code != 0 or not (res.stdout or "").strip():
            return {"ok": False, "error": (res.stderr or res.stdout or f"exit={res.return_code}").strip()[:300]}
        lines = [line for line in (res.stdout or "").splitlines() if line.strip()]
        try:
            return dict(json.loads(lines[-1]))
        except ValueError as exc:
            return {"ok": False, "error": f"JSON parse error: {exc}"}

    async def read_pdf(
        self,
        path: str,
        pages: str = "all",
        use_vision: bool = False,
        question: str | None = None,
    ) -> ToolResult:
        """Read PDF text/tables, escalating to Vision rendering if scanned or visual check needed."""
        if not path or not path.strip():
            return ToolResult(tool_name="read_pdf", ok=False, output="Lỗi: thiếu đường dẫn `path`.")

        clean_path = path.strip()
        pages_norm = (pages or "all").strip().lower() or "all"
        q_norm = " ".join((question or "").strip().lower().split())
        cacheable = is_cacheable_source_path(clean_path)
        cache_key = (clean_path, pages_norm, bool(use_vision), q_norm)
        if cacheable:
            cached = self._pdf_cache.get(cache_key)
            if cached is None and not use_vision:
                cached = self._pdf_cache.get((clean_path, pages_norm, True, q_norm))
            if cached is not None:
                return ToolResult(
                    tool_name="read_pdf",
                    ok=True,
                    output=f"[Cache phiên — tệp PDF này đã được đọc trước đó, không cần đọc lặp]\n{cached.output}",
                    metadata={**cached.metadata, "cached": True},
                )

        data = await self._run_inline_script(_PDF_EXTRACT_SCRIPT, [clean_path, pages or "all"])
        if not data.get("ok"):
            return ToolResult(
                tool_name="read_pdf",
                ok=False,
                output=f"Lỗi đọc PDF `{path}`: {data.get('error', 'unknown')}",
            )

        extracted_pages: list[dict[str, Any]] = list(data.get("pages") or [])
        total_pages = int(data.get("total_pages") or len(extracted_pages))
        scanned_page_nums = [
            int(p["page"])
            for p in extracted_pages
            if page_needs_vision(str(p.get("text") or ""), has_images=bool(p.get("has_images")))
        ]
        digital_page_nums = [
            int(p["page"])
            for p in extracted_pages
            if not page_needs_vision(str(p.get("text") or ""), has_images=bool(p.get("has_images")))
        ]

        has_digital_text = len(digital_page_nums) > 0
        needs_vision = use_vision or len(scanned_page_nums) > 0 or len(extracted_pages) == 0
        if not needs_vision:
            formatted = [f"[PDF: {path} | {total_pages} trang | engine={data.get('engine')}]"]
            for p in extracted_pages:
                formatted.append(f"--- Trang {p['page']} ---\n{p.get('text') or '(trống)'}")
            text_res = ToolResult(
                tool_name="read_pdf",
                ok=True,
                output=self._truncate_pdf_output("\n".join(formatted), path=path, total_pages=total_pages),
                metadata={"total_pages": total_pages, "mode": "text"},
            )
            if cacheable:
                self._pdf_cache[cache_key] = text_res
            return text_res

        # Reuse full-document Vision OCR if inspect_images_batch / inspect_image already extracted all pages
        if (
            cacheable
            and not has_digital_text
            and not use_vision
            and pages_norm in ("all", "*")
            and not q_norm
            and clean_path in getattr(self.vision_tools, "_full_pdf_ocr_cache", {})
        ):
            prior = self.vision_tools._full_pdf_ocr_cache[clean_path]
            reused = ToolResult(
                tool_name="read_pdf",
                ok=True,
                output=f"[Cache phiên — tệp PDF scan này đã được OCR đầy đủ qua Vision trước đó]\n{prior.output}",
                metadata={"total_pages": total_pages, "mode": "vision", "cached": True},
            )
            self._pdf_cache[cache_key] = reused
            return reused

        # Select pages for Vision rendering:
        # - If use_vision=False and only some pages are scanned/garbled, Vision-OCR ONLY those pages!
        # - If use_vision=True on a long digital PDF with 'all', prioritize first 2 + last 2 pages.
        all_requested_nums = [int(p["page"]) for p in extracted_pages]
        if not all_requested_nums:
            all_requested_nums = list(range(1, max(1, total_pages) + 1))

        if not use_vision and scanned_page_nums:
            selected_nums = scanned_page_nums[:_MAX_VISION_PAGES]
        elif has_digital_text and use_vision and (pages or "all").strip().lower() in ("", "all", "*") and len(all_requested_nums) > 4:
            selected_nums = sorted(set(all_requested_nums[:2] + all_requested_nums[-2:]))
        else:
            selected_nums = all_requested_nums[:_MAX_VISION_PAGES]

        render_data = await self._run_inline_script(
            _PDF_RENDER_SCRIPT,
            [path.strip(), ",".join(str(n) for n in selected_nums)],
            timeout_sec=90,
        )
        if not render_data.get("ok") or not render_data.get("rendered"):
            if has_digital_text:
                formatted = [
                    f"[PDF (chỉ văn bản số, không render được ảnh): {path} | {total_pages} trang | engine={data.get('engine')}]"
                ]
                for p in extracted_pages:
                    formatted.append(f"--- Trang {p['page']} ---\n{p.get('text') or '(trống)'}")
                return ToolResult(
                    tool_name="read_pdf",
                    ok=True,
                    output=truncate_output("\n".join(formatted), self.max_output_chars),
                    metadata={"total_pages": total_pages, "mode": "text_fallback"},
                )
            return ToolResult(
                tool_name="read_pdf",
                ok=False,
                output=(
                    f"PDF `{path}` là file ảnh/scan hoặc cần Vision nhưng không render được trang: "
                    f"{render_data.get('error', 'no pages rendered')}"
                ),
            )

        if question and question.strip():
            vision_q = question.strip()
        elif has_digital_text and use_vision:
            vision_q = (
                "Kiểm tra thị giác trang tài liệu này: xác nhận có con dấu đỏ (tên đơn vị trên dấu), "
                "chữ ký tay, dấu tích (✓), dấu gạch chéo/gạch ngang hủy bỏ (✗), hoặc chữ viết tay bổ sung nào không."
            )
        else:
            vision_q = (
                "Trích xuất đầy đủ và chính xác toàn bộ nội dung chữ, bảng biểu, số liệu, "
                "điều khoản quy chế, con dấu đỏ, chữ ký và dấu ✓/✗ có trên trang tài liệu này."
            )

        sections: list[str] = []
        if has_digital_text:
            sections.append(
                f"[PDF (Hybrid Text + Vision): {path} | {total_pages} trang | engine={data.get('engine')}]"
            )
            for p in extracted_pages:
                if int(p["page"]) in digital_page_nums:
                    sections.append(f"--- Trang {p['page']} (Văn bản số) ---\n{p.get('text') or '(trống)'}")
            sections.append("=== KIỂM TRA THỊ GIÁC (TRANG SCAN / CON DẤU / CHỮ KÝ) ===")
        else:
            sections.append(
                f"[PDF (Vision): {path} | hiển thị {len(render_data['rendered'])}/{total_pages} trang]"
            )

        rendered_items: list[dict[str, Any]] = list(render_data["rendered"])
        if len(rendered_items) == 1:
            only = rendered_items[0]
            v_res = await self.vision_tools.inspect_image(
                path=only["path"],
                question=f"Trang {only['page']} của {path}: {vision_q}",
                high_precision=use_vision,
            )
            sections.append(f"--- Trang {only['page']} (Vision) ---\n{v_res.output}")
        else:
            # Pack up to 4 rendered PDF pages per Vision call at crisp 1350px & 8192-token ceiling (1 call per 4-page PDF!)
            page_chunks = [rendered_items[i : i + 4] for i in range(0, len(rendered_items), 4)]

            async def _inspect_page_chunk(chunk: list[dict[str, Any]]) -> tuple[str, str]:
                labeled = [(f"Trang {it['page']} ({path})", str(it["path"])) for it in chunk]
                g_res = await self.vision_tools.inspect_image_group(
                    labeled,
                    question=vision_q,
                    high_precision=use_vision,
                    max_side=1350,
                )
                label_range = ",".join(str(it["page"]) for it in chunk)
                return (label_range, g_res.output)

            vision_chunks = await asyncio.gather(*(_inspect_page_chunk(ch) for ch in page_chunks))
            for label_range, v_out in vision_chunks:
                sections.append(f"--- Trang {label_range} (Vision) ---\n{v_out}")

        if len(all_requested_nums) > len(selected_nums):
            sections.append(
                f"(Đã soi Vision trên các trang {selected_nums}; truyền `pages='...'` cụ thể nếu cần soi thêm trang khác.)"
            )

        final_res = ToolResult(
            tool_name="read_pdf",
            ok=True,
            output=self._truncate_pdf_output("\n".join(sections), path=path, total_pages=total_pages),
            metadata={"total_pages": total_pages, "mode": "hybrid" if has_digital_text else "vision"},
        )
        if cacheable:
            self._pdf_cache[cache_key] = final_res
        return final_res

    async def analyze_large_text(
        self,
        path: str,
        question: str,
        max_chars: int = 240000,
    ) -> ToolResult:
        """Analyze a huge text/log/HTML/CSV/JSON/GZ/DOCX/PPTX/EML file using isolated 128K V Flash."""
        if not path or not path.strip():
            return ToolResult(tool_name="analyze_large_text", ok=False, output="Lỗi: thiếu đường dẫn `path`.")
        if not question or not question.strip():
            return ToolResult(tool_name="analyze_large_text", ok=False, output="Lỗi: thiếu câu hỏi `question`.")

        capped_chars = max(4000, min(int(max_chars), 280000))
        data = await self._run_inline_script(_LARGE_TEXT_READ_SCRIPT, [path.strip(), str(capped_chars)], timeout_sec=45)
        if not data.get("ok"):
            return ToolResult(
                tool_name="analyze_large_text",
                ok=False,
                output=f"Lỗi đọc tệp lớn `{path}`: {data.get('error', 'unknown')}",
            )

        text = str(data.get("text") or "")
        if not text.strip():
            return ToolResult(tool_name="analyze_large_text", ok=True, output=f"[Tệp `{path}` rỗng]")

        messages = [
            {
                "role": "system",
                "content": (
                    "Bạn là chuyên gia phân tích log và tài liệu văn bản lớn chính xác tuyệt đối. "
                    "Trả lời trực tiếp, ngắn gọn, có cấu trúc rõ ràng (JSON/bảng), giữ nguyên mọi mã số, "
                    "mốc thời gian, IP, số tiền và giá trị chính xác từ tài liệu gốc. Không bịa thêm dữ liệu."
                ),
            },
            {
                "role": "user",
                "content": (
                    f"TỆP: `{path}` ({len(text)} ký tự)\n"
                    f"YÊU CẦU: {question.strip()}\n\n"
                    f"--- NỘI DUNG TỆP ---\n{text}"
                ),
            },
        ]
        result = await self.vision_tools.router.complete(
            tier=ModelTier.FLASH,
            messages=messages,
            thinking=False,
            reasoning_effort=None,
            max_tokens=4096,
            temperature=0.0,
            tag="flash_large_text",
        )
        answer = (result.content or "").strip() or "(mô hình không trả về nội dung)"
        return ToolResult(
            tool_name="analyze_large_text",
            ok=True,
            output=f"[analyze_large_text: `{path}` ({len(text)} ký tự) via {result.model}]\n{answer}",
            metadata={"model": result.model, "chars": len(text), "truncated": bool(data.get("truncated"))},
        )
