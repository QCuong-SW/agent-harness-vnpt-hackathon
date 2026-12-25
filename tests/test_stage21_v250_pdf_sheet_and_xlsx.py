"""Unit tests for Stage 21 (v2.5.0): Multi-Page Scanned PDF Contact-Sheet Auto-Stitch & offline stdlib XLSX reader."""

from __future__ import annotations

import base64
import io
import json
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from PIL import Image

from conflict_roi.models import LLMResult, ModelTier, TokenUsage
from conflict_roi.tools.helpers import read_xlsx_full
from conflict_roi.tools.vision import VisionTools, stitch_pdf_pages_contact_sheet


def _make_page_png(w: int = 800, h: int = 1130) -> bytes:
    im = Image.new("RGB", (w, h), (255, 255, 255))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def test_stitch_pdf_pages_contact_sheet_builds_high_res_grid() -> None:
    p = _make_page_png(900, 1270)
    sheet_5 = stitch_pdf_pages_contact_sheet([(i, p) for i in range(1, 6)], total_pages=5, max_side=2200)
    with Image.open(io.BytesIO(sheet_5)) as im:
        assert max(im.size) == 2200
        # 3x2 landscape grid preserves >700px width per page!
        assert im.width >= 2000
        assert im.height >= 1800


async def test_inspect_images_batch_stitches_multipage_pdfs_per_document() -> None:
    p = _make_page_png(600, 850)
    b64 = base64.b64encode(p).decode("ascii")
    payload = json.dumps(
        {"ok": True, "total_pages": 5, "pages": [{"page": i, "b64": b64} for i in range(1, 6)]}
    )

    class _Env:
        async def download_file(self, src: str, dst: Path) -> None:
            raise FileNotFoundError(src)

        async def exec(self, command: str, timeout_sec: int | None = None, **kwargs: Any) -> Any:
            return SimpleNamespace(return_code=0, stdout=payload, stderr="")

    calls: list[tuple[ModelTier, int]] = []

    class _Router:
        async def complete(self, *, tier: ModelTier, messages: list[dict[str, Any]], **kwargs: Any) -> LLMResult:
            calls.append((tier, int(kwargs.get("max_tokens") or 0)))
            return LLMResult("r", f"org/{tier.value}", tier, "ALL_5_PAGES_OK", None, [], "stop", TokenUsage(100, 20, 120), {"role": "assistant", "content": "ALL_5_PAGES_OK"})

    vt = VisionTools(_Env(), _Router())  # type: ignore[arg-type]
    res = await vt.inspect_images_batch(
        items=["/app/chia_se/doc1.pdf", "/app/chia_se/doc2.pdf", "/app/chia_se/doc3.pdf", "/app/chia_se/doc4.pdf"],
        high_precision=False,
    )
    assert res.ok is True
    assert "trang 1..5/5" in res.output
    # Each multi-page PDF sheet gets its own 6144-token V Swift Vision call (4 PDFs = 4 parallel calls, 20 pages total!)
    assert calls == [(ModelTier.SWIFT, 6144)] * 4


def test_read_xlsx_full_parses_sparse_columns_offline(tmp_path: Path) -> None:
    xlsx_path = tmp_path / "offline.xlsx"
    with zipfile.ZipFile(xlsx_path, "w") as z:
        z.writestr(
            "xl/workbook.xml",
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<sheets><sheet name="HopDong" sheetId="1" r:id="rId1"/></sheets></workbook>',
        )
        z.writestr(
            "xl/_rels/workbook.xml.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Target="worksheets/sheet1.xml"/></Relationships>',
        )
        z.writestr(
            "xl/sharedStrings.xml",
            '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            "<si><t>CCCD</t></si><si><t>012345678901</t></si></sst>",
        )
        z.writestr(
            "xl/worksheets/sheet1.xml",
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<sheetData><row r="1"><c r="A1" t="s"><v>0</v></c><c r="C1"><v>500</v></c></row>'
            '<row r="2"><c r="B2" t="s"><v>1</v></c></row></sheetData></worksheet>',
        )

    parsed = read_xlsx_full(xlsx_path)
    assert parsed == {"HopDong": [["CCCD", "", "500"], ["", "012345678901"]]}
