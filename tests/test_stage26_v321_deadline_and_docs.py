"""Stage 26 (v3.2.1) unit tests: tool deadline clamping, hard-429 guard, offline XLSX dates & HTML EML."""

from __future__ import annotations

import asyncio
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from openai import RateLimitError

from conflict_roi.config import HarnessConfig
from conflict_roi.llm import TrajectoryRecorder, VNPTLLMRouter
from conflict_roi.models import ModelTier
from conflict_roi.tools import ToolRegistry, register_core_shell_tools
from conflict_roi.tools.document import _PDF_EXTRACT_SCRIPT
from conflict_roi.tools.helpers import _CONTAINER_HELPER_SOURCE, read_eml_full, read_xlsx_full
from conflict_roi.tools.shell import ShellTools


@dataclass
class _ExecRes:
    return_code: int = 0
    stdout: str = "ok"
    stderr: str = ""


class _RecordingEnv:
    def __init__(self) -> None:
        self.last_timeout: int | None = None

    async def exec(self, cmd: str, timeout_sec: int = 30) -> _ExecRes:
        self.last_timeout = timeout_sec
        return _ExecRes()


@pytest.mark.asyncio
async def test_shell_tools_clamps_timeout_to_task_deadline() -> None:
    env = _RecordingEnv()
    sh = ShellTools(env, shell_timeout_sec=60, python_timeout_sec=90)  # type: ignore[arg-type]
    reg = ToolRegistry()
    register_core_shell_tools(reg, sh)

    # With 38s left on the trial clock, a 180s python request clamps to ~24-25s (never crossing 600s!)
    reg.set_task_deadline(time.monotonic() + 38.0)
    res = await reg.dispatch("run_python", {"code": "print(1)", "timeout_sec": 180})
    assert res.ok
    assert env.last_timeout is not None and 20 <= env.last_timeout <= 26


@pytest.mark.asyncio
async def test_hard_quota_exhaustion_switches_fast_after_two_full_54s_cycles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sleeps: list[float] = []

    async def _rec_sleep(sec: float) -> None:
        sleeps.append(sec)

    monkeypatch.setattr(asyncio, "sleep", _rec_sleep)

    cfg = HarnessConfig(
        llm_timeout_sec=30.0,
        models={"v-pro": "org/v-pro", "v-swift": "org/v-swift", "v-flash": "org/v-flash"},
    )
    pro_attempts_this_turn = 0

    class _LockedProCompletions:
        async def create(self, **kwargs: Any) -> Any:
            nonlocal pro_attempts_this_turn
            m = kwargs["model"]
            if m == "org/v-pro":
                pro_attempts_this_turn += 1
                req = httpx.Request("POST", "http://localhost/v1/chat/completions")
                raise RateLimitError("daily cap", response=httpx.Response(429, request=req), body=None)

            class _M:
                content = "SWIFT_OK"
                reasoning_content = None

                def model_dump(self, exclude_none: bool = True) -> dict[str, Any]:
                    return {"role": "assistant", "content": "SWIFT_OK"}

            return SimpleNamespace(
                id="r-sw",
                model=m,
                choices=[SimpleNamespace(message=_M(), finish_reason="stop")],
                usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15),
            )

    client = SimpleNamespace(chat=SimpleNamespace(completions=_LockedProCompletions()))
    router = VNPTLLMRouter(
        base_url="http://localhost/v1",
        api_key="dummy_key_12345678",
        config=cfg,
        recorder=TrajectoryRecorder(tmp_path),
        client=client,  # type: ignore[arg-type]
    )
    router.set_task_deadline(time.monotonic() + 550.0)
    msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]

    # Turn 1 & Turn 2: full 6 attempts each on V Pro (preserving normal 1-min refill patience)
    for expected_count in (1, 2):
        pro_attempts_this_turn = 0
        r = await router.complete(tier=ModelTier.PRO, messages=msgs, reasoning_effort="low")
        assert r.tier == ModelTier.SWIFT
        assert pro_attempts_this_turn == 6
        assert router._pro_full_429_exhaustions == expected_count

    # Turn 3+: fast 2-attempt probe (~2.5s) then immediate spill to V Swift (thinking=True)!
    sleeps.clear()
    pro_attempts_this_turn = 0
    r3 = await router.complete(tier=ModelTier.PRO, messages=msgs, reasoning_effort="low")
    assert r3.tier == ModelTier.SWIFT
    assert pro_attempts_this_turn == 2
    assert len(sleeps) == 1 and sleeps[0] < 5.0


def test_offline_read_xlsx_full_converts_excel_serial_dates_and_keeps_numbers(tmp_path: Path) -> None:
    xlsx_path = tmp_path / "dates.xlsx"
    styles_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
      <numFmts count="1">
        <numFmt numFmtId="165" formatCode="dd/mm/yyyy"/>
      </numFmts>
      <cellXfs count="3">
        <xf numFmtId="0"/>
        <xf numFmtId="14"/>
        <xf numFmtId="165"/>
      </cellXfs>
    </styleSheet>"""
    workbook_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
      <sheets><sheet name="Data" sheetId="1" r:id="rId1" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"/></sheets>
    </workbook>"""
    sheet1_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
      <sheetData>
        <row r="1">
          <c r="A1" s="0"><v>46249</v></c>
          <c r="B1" s="1"><v>46249</v></c>
          <c r="C1" s="2"><v>46250</v></c>
        </row>
      </sheetData>
    </worksheet>"""
    with zipfile.ZipFile(xlsx_path, "w") as zf:
        zf.writestr("xl/styles.xml", styles_xml)
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/worksheets/sheet1.xml", sheet1_xml)

    # Host version
    parsed = read_xlsx_full(xlsx_path)
    assert parsed["Data"][0] == ["46249", "2026-08-15", "2026-08-16"]

    # Container helper source version
    ns: dict[str, Any] = {}
    exec(_CONTAINER_HELPER_SOURCE, ns)
    parsed_container = ns["read_xlsx_full"](xlsx_path)
    assert parsed_container["Data"][0] == ["46249", "2026-08-15", "2026-08-16"]


def test_html_only_eml_and_pdfinfo_page_fallback(tmp_path: Path) -> None:
    eml_path = tmp_path / "html_only.eml"
    eml_raw = (
        "From: hr@company.vn\r\n"
        "To: staff@company.vn\r\n"
        "Subject: Thong bao\r\n"
        "MIME-Version: 1.0\r\n"
        "Content-Type: text/html; charset=utf-8\r\n\r\n"
        "<html><body><style>.x{color:red}</style><p>Xin chào <b>Minh Anh</b>,</p>"
        "<p>Mã phiếu: PT-2026-09</p></body></html>"
    )
    eml_path.write_text(eml_raw, encoding="utf-8")

    res_host = read_eml_full(eml_path)
    assert "Xin chào Minh Anh" in res_host["body"]
    assert "PT-2026-09" in res_host["body"]
    assert "color:red" not in res_host["body"]

    ns: dict[str, Any] = {}
    exec(_CONTAINER_HELPER_SOURCE, ns)
    res_cont = ns["read_eml_full"](eml_path)
    assert "PT-2026-09" in res_cont["body"]

    assert 'shutil.which("pdfinfo")' in _PDF_EXTRACT_SCRIPT
