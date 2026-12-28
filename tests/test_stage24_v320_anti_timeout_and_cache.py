"""Stage 24 (v3.2.0) unit tests: GUI anti-timeout, session PDF/Vision cache, Pass^3 temp & deep Verifier."""

from __future__ import annotations

import base64
import io
import json
import subprocess
import sys
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from conflict_roi.config import HarnessConfig
from conflict_roi.context import ContextManager
from conflict_roi.llm import build_vnpt_request_kwargs
from conflict_roi.models import LLMResult, ModelTier, TaskMode, TokenUsage
from conflict_roi.prompts import build_system_prompt
from conflict_roi.tools.document import DocumentTools
from conflict_roi.tools.vision import VisionTools, is_cacheable_source_path
from conflict_roi.verifier import _VERIFY_SCRIPT


@dataclass
class _FakeExecRes:
    return_code: int = 0
    stdout: str = ""
    stderr: str = ""


class _FakeEnv:
    def __init__(self, img_bytes: bytes, pdf_extract_payload: dict[str, Any] | None = None) -> None:
        self.img_bytes = img_bytes
        self.pdf_extract_payload = pdf_extract_payload or {
            "ok": True,
            "engine": "pdfplumber",
            "total_pages": 1,
            "pages": [{"page": 1, "text": "Noi dung quy che day du tren 60 ky tu de khong can vision fallback o day.", "has_images": False}],
        }
        self.download_calls: int = 0
        self.exec_calls: int = 0

    async def download_file(self, src: str, dst: Path) -> None:
        self.download_calls += 1
        with open(dst, "wb") as fh:  # noqa: ASYNC230
            fh.write(self.img_bytes)

    async def exec(self, cmd: str, timeout_sec: int = 30) -> _FakeExecRes:
        self.exec_calls += 1
        if "pages_out" in cmd or "pdftoppm" in cmd or "base64" in cmd:
            # Decode inline script to distinguish PDF extract vs contact sheet render
            if "pdf_extract" in cmd or "parse_pages" in base64.b64decode(cmd.split("'")[1]).decode("utf-8", errors="ignore"):
                return _FakeExecRes(0, json.dumps(self.pdf_extract_payload), "")
            b64_img = base64.b64encode(self.img_bytes).decode("ascii")
            return _FakeExecRes(
                0,
                json.dumps({"ok": True, "total_pages": 1, "pages": [{"page": 1, "b64": b64_img}]}),
                "",
            )
        return _FakeExecRes(0, "{}", "")


class _FakeRouter:
    def __init__(self, answer: str = "PO-2100: Tong 50,000,000 VND") -> None:
        self.answer = answer
        self.calls: int = 0

    async def complete(self, **kwargs: Any) -> LLMResult:
        self.calls += 1
        return LLMResult(
            response_id=f"chatcmpl-{self.calls}",
            model="vnptai-hackathon-2026/v-swift",
            tier=kwargs.get("tier", ModelTier.SWIFT),
            content=f"{self.answer} (call #{self.calls})",
            reasoning_content=None,
            tool_calls=[],
            finish_reason="stop",
            usage=TokenUsage(prompt_tokens=100, completion_tokens=20, total_tokens=120),
            raw_message={"role": "assistant", "content": self.answer},
        )


def _make_png() -> bytes:
    im = Image.new("RGB", (600, 400), color=(240, 240, 240))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def test_gui_default_window_is_four_images_and_prompts_updated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CONFLICT_ROI_MAX_GUI_IMAGES", raising=False)
    cfg = HarnessConfig.from_env()
    assert cfg.max_gui_images == 4
    cm = ContextManager()
    assert cm.max_gui_images == 4

    http_prompt = build_system_prompt(TaskMode.HTTP_GUI)
    assert "bước 1–2" in http_prompt
    assert "GỘP" in http_prompt

    x11_prompt = build_system_prompt(TaskMode.X11_GUI)
    assert "Escape" in x11_prompt


def test_is_cacheable_source_path() -> None:
    assert is_cacheable_source_path("/app/files/quy_che.pdf") is True
    assert is_cacheable_source_path("/app/du_lieu_cu/hd.png") is True
    assert is_cacheable_source_path("/tmp/_cr_pdf_renders/p1.png") is False
    assert is_cacheable_source_path("/app/output/result.json") is False
    assert is_cacheable_source_path("") is False


@pytest.mark.asyncio
async def test_vision_session_cache_and_render_reuse() -> None:
    env = _FakeEnv(_make_png())
    router = _FakeRouter()
    vt = VisionTools(env, router)  # type: ignore[arg-type]

    r1 = await vt.inspect_image("/app/files/inv1.png", "Doc tong tien")
    assert r1.ok and router.calls == 1 and env.download_calls == 1

    # Exact duplicate call hits cache (0 extra router calls, 0 downloads)
    r2 = await vt.inspect_image("/app/files/inv1.png", "  doc   tong tien  ")
    assert r2.ok and r2.metadata.get("cached") is True
    assert router.calls == 1 and env.download_calls == 1

    # Zoomed crop misses vision cache (runs fresh Vision) BUT reuses _render_cache (0 extra downloads!)
    r3 = await vt.inspect_image("/app/files/inv1.png", "Doc tong tien", crop=[0, 0, 300, 200])
    assert r3.ok and not r3.metadata.get("cached")
    assert router.calls == 2 and env.download_calls == 1

    # Upgrading high_precision=False -> True runs fresh; subsequent False reuses True cache
    r4 = await vt.inspect_image("/app/files/inv1.png", "Doc tong tien", high_precision=True)
    assert r4.ok and router.calls == 3
    r5 = await vt.inspect_image("/app/files/inv1.png", "Doc tong tien", high_precision=False)
    assert r5.ok and r5.metadata.get("cached") is True and router.calls == 3

    # /tmp/ paths are NEVER cached
    t1 = await vt.inspect_image("/tmp/scratch.png", "Doc tong tien")
    t2 = await vt.inspect_image("/tmp/scratch.png", "Doc tong tien")
    assert t1.ok and t2.ok and not t2.metadata.get("cached")
    assert router.calls == 5


@pytest.mark.asyncio
async def test_document_read_pdf_cache_and_cross_vision_reuse() -> None:
    # 1) Digital PDF cached on repeat read_pdf
    env1 = _FakeEnv(_make_png())
    router1 = _FakeRouter()
    vt1 = VisionTools(env1, router1)  # type: ignore[arg-type]
    dt1 = DocumentTools(env1, vt1)  # type: ignore[arg-type]

    p1 = await dt1.read_pdf("/app/files/quy_che.pdf")
    assert p1.ok and env1.exec_calls == 1
    p2 = await dt1.read_pdf("/app/files/quy_che.pdf")
    assert p2.ok and p2.metadata.get("cached") is True and env1.exec_calls == 1

    # 2) Scanned PDF already OCR'd by VisionTools -> read_pdf reuses without re-rendering or extra Vision call!
    scanned_payload = {
        "ok": True,
        "engine": "pdfplumber",
        "total_pages": 1,
        "pages": [{"page": 1, "text": "", "has_images": True}],
    }
    env2 = _FakeEnv(_make_png(), pdf_extract_payload=scanned_payload)
    router2 = _FakeRouter("PO-2100 full OCR text")
    vt2 = VisionTools(env2, router2)  # type: ignore[arg-type]
    dt2 = DocumentTools(env2, vt2)  # type: ignore[arg-type]

    v_res = await vt2.inspect_image("/app/files/don_mua/PO-2100.pdf", "Trich xuat toan bo")
    assert v_res.ok and router2.calls == 1

    d_res = await dt2.read_pdf("/app/files/don_mua/PO-2100.pdf")
    assert d_res.ok and d_res.metadata.get("cached") is True
    assert "PO-2100 full OCR text" in d_res.output
    assert router2.calls == 1  # Zero extra Vision LLM calls!


def test_pass3_stability_temperatures_and_max_tokens() -> None:
    msgs = [{"role": "system", "content": "ok"}, {"role": "user", "content": "hi"}]
    req_low = build_vnpt_request_kwargs(
        model="vnptai-hackathon-2026/v-pro",
        tier=ModelTier.PRO,
        messages=msgs,
        reasoning_effort="low",
    )
    assert req_low["temperature"] == 1.0
    assert req_low["max_tokens"] >= 8192

    req_med = build_vnpt_request_kwargs(
        model="vnptai-hackathon-2026/v-pro",
        tier=ModelTier.PRO,
        messages=msgs,
        reasoning_effort="medium",
    )
    assert req_med["temperature"] == 1.0
    assert req_med["max_tokens"] >= 8192

    req_swift = build_vnpt_request_kwargs(
        model="vnptai-hackathon-2026/v-swift",
        tier=ModelTier.SWIFT,
        messages=msgs,
        thinking=True,
    )
    assert req_swift["temperature"] == 0.7
    assert req_swift["max_tokens"] >= 8192


def test_verifier_script_catches_placeholders_grouped_currency_and_bad_xlsx(tmp_path: Path) -> None:
    out_dir = tmp_path / "output"
    out_dir.mkdir()
    (out_dir / "bad_grouped.json").write_text(
        json.dumps({"tong_tien": "1,250,000"}), encoding="utf-8"
    )
    (out_dir / "bad_todo.json").write_text(
        json.dumps({"tong_tien": 100, "note": "TODO"}), encoding="utf-8"
    )
    (out_dir / "bad_null.json").write_text(
        json.dumps({"tong_cong": None}), encoding="utf-8"
    )
    (out_dir / "good.json").write_text(
        json.dumps({"tong_tien": 1250000, "ma_phieu": "HD-001", "items": []}), encoding="utf-8"
    )
    (out_dir / "bad.xlsx").write_bytes(b"not a zip file")
    with zipfile.ZipFile(out_dir / "good.xlsx", "w") as zf:
        zf.writestr("xl/workbook.xml", "<workbook/>")

    # Run _VERIFY_SCRIPT pointed at tmp_path instead of /app, simulating no openpyxl
    patched = _VERIFY_SCRIPT.replace('root = Path("/app")', f"root = Path({str(tmp_path)!r})").replace(
        "import openpyxl", "raise ImportError('no openpyxl')"
    )
    proc = subprocess.run([sys.executable, "-c", patched], capture_output=True, text=True, check=True)
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    by_rel = {item["rel"]: item for item in payload["outputs"]}

    assert by_rel["bad_grouped.json"]["valid"] is False
    assert by_rel["bad_todo.json"]["valid"] is False
    assert by_rel["bad_null.json"]["valid"] is False
    assert by_rel["good.json"]["valid"] is True
    assert by_rel["bad.xlsx"]["valid"] is False
    assert by_rel["good.xlsx"]["valid"] is True
