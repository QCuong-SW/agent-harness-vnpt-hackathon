"""Unit tests for Stage 15: Isolated V Flash 128K large-text analyzer & Private Test Office/VN kit."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from conflict_roi.models import LLMResult, ModelTier, TokenUsage
from conflict_roi.tools import ToolRegistry, register_document_and_vision_tools
from conflict_roi.tools.document import DocumentTools
from conflict_roi.tools.helpers import (
    decode_legacy_vn,
    read_docx_full,
    read_eml_full,
    read_pptx_full,
)
from conflict_roi.tools.vision import VisionTools


async def test_analyze_large_text_routes_to_isolated_v_flash_128k() -> None:
    called_tiers: list[ModelTier] = []

    class _FakeEnv:
        async def exec(self, command: str, timeout_sec: int | None = None, **kwargs: Any) -> Any:
            return SimpleNamespace(
                return_code=0,
                stdout=json.dumps({"ok": True, "chars": 95000, "truncated": False, "text": "ERROR 500 user=admin\n" * 20}),
                stderr="",
            )

    class _FakeRouter:
        async def complete(self, *, tier: ModelTier, messages: list[dict[str, Any]], **kwargs: Any) -> LLMResult:
            called_tiers.append(tier)
            assert kwargs.get("tag") == "flash_large_text"
            return LLMResult("rf", "org/v-flash", tier, "Found 20 ERROR 500 events.", None, [], "stop", TokenUsage(100, 12, 112), {"role": "assistant", "content": "Found 20 ERROR 500 events."})

    env = _FakeEnv()
    docs = DocumentTools(env, VisionTools(env, _FakeRouter()))  # type: ignore[arg-type]
    reg = ToolRegistry()
    register_document_and_vision_tools(reg, docs, docs.vision_tools)
    names = [s["function"]["name"] for s in reg.schemas]
    assert "analyze_large_text" in names

    res = await reg.dispatch("analyze_large_text", {"path": "/app/logs/huge.log", "question": "Đếm lỗi 500"})
    assert res.ok is True
    assert called_tiers == [ModelTier.FLASH]
    assert "Found 20 ERROR 500 events." in res.output


def test_read_docx_full_pptx_full_and_eml_full_stdlib(tmp_path: Path) -> None:
    # 1) Minimal valid .docx with paragraph + table
    docx_p = tmp_path / "sample.docx"
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body>"
        "<w:p><w:r><w:t>Quy chế chiết khấu 2026</w:t></w:r></w:p>"
        "<w:tbl><w:tr><w:tc><w:p><w:r><w:t>Hạng</w:t></w:r></w:p></w:tc>"
        "<w:tc><w:p><w:r><w:t>10%</w:t></w:r></w:p></w:tc></w:tr></w:tbl>"
        "</w:body></w:document>"
    )
    with zipfile.ZipFile(docx_p, "w") as zf:
        zf.writestr("word/document.xml", doc_xml)
    parsed_docx = read_docx_full(docx_p)
    assert parsed_docx["paragraphs"] == ["Quy chế chiết khấu 2026"]
    assert parsed_docx["tables"] == [[["Hạng", "10%"]]]

    # 2) Minimal valid .pptx
    pptx_p = tmp_path / "deck.pptx"
    s1_xml = '<p:sld xmlns:p="urn:p" xmlns:a="urn:a"><a:t>Báo cáo quý 4</a:t><a:t>Doanh thu 5 tỷ</a:t></p:sld>'
    with zipfile.ZipFile(pptx_p, "w") as zf:
        zf.writestr("ppt/slides/slide1.xml", s1_xml)
    slides = read_pptx_full(pptx_p)
    assert len(slides) == 1
    assert "Báo cáo quý 4" in slides[0]["text"]

    # 3) Valid .eml
    eml_p = tmp_path / "mail.eml"
    eml_p.write_text(
        "From: ketoan@congty.vn\nTo: giamdoc@congty.vn\nSubject: Duyet chi\nContent-Type: text/plain; charset=utf-8\n\nXin duyệt 50 triệu.\n",
        encoding="utf-8",
    )
    parsed_eml = read_eml_full(eml_p)
    assert parsed_eml["from"] == "ketoan@congty.vn"
    assert parsed_eml["subject"] == "Duyet chi"
    assert "50 triệu" in parsed_eml["body"]


def test_decode_legacy_vn_tcvn3_and_utf8() -> None:
    # TCVN3 bytes for "đồng" -> '\xae\xe5ng' (đ=\xae, ồ=\xe5)
    tcvn_sample = "\u00ae\u00e5ng b\u00b8o"  # đồng báo
    assert decode_legacy_vn(tcvn_sample) == "đồng báo"
    # Clean UTF-8 passes untouched
    assert decode_legacy_vn("Công ty cổ phần VNPT".encode()) == "Công ty cổ phần VNPT"
