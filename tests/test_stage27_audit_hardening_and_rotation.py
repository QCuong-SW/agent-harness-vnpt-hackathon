"""Stage 27 unit tests: Audit P0/P1 hardening (R-01..R-05, R-07) & Tri-Model CLI rotation (R-06)."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from conflict_roi.config import HarnessConfig
from conflict_roi.context import ContextManager
from conflict_roi.loop import HarnessOrchestrator
from conflict_roi.models import (
    LLMResult,
    ModelTier,
    ReconReport,
    TaskMode,
    TokenUsage,
    ToolResult,
    VerificationReport,
)
from conflict_roi.prompts import build_system_prompt
from conflict_roi.tools import (
    ToolRegistry,
    register_core_shell_tools,
    register_document_and_vision_tools,
    register_gui_tools,
)
from conflict_roi.tools.document import DocumentTools
from conflict_roi.tools.gui_http import HttpGuiTools
from conflict_roi.tools.gui_x11 import X11GuiTools
from conflict_roi.tools.helpers import SessionHTTP
from conflict_roi.tools.shell import ShellTools
from conflict_roi.tools.vision import VisionTools
from conflict_roi.verifier import GateAndOutputVerifier


@dataclass
class _ExecRes:
    return_code: int = 0
    stdout: str = ""
    stderr: str = ""


class _DeadlineRecEnv:
    def __init__(self, stdout: str = '{"ok": true, "logs": [], "screenshot_b64": ""}') -> None:
        self.stdout = stdout
        self.timeouts: list[int] = []

    async def exec(self, cmd: str, timeout_sec: int = 30) -> _ExecRes:
        self.timeouts.append(timeout_sec)
        return _ExecRes(0, self.stdout, "")


@pytest.mark.asyncio
async def test_r01_all_tool_adapters_clamp_timeouts_to_task_deadline() -> None:
    env = _DeadlineRecEnv()
    reg = ToolRegistry()
    sh = ShellTools(env)  # type: ignore[arg-type]
    vt = VisionTools(env, None)  # type: ignore[arg-type]
    dt = DocumentTools(env, vt)  # type: ignore[arg-type]
    gh = HttpGuiTools(env)  # type: ignore[arg-type]
    gx = X11GuiTools(env)  # type: ignore[arg-type]

    register_core_shell_tools(reg, sh)
    register_document_and_vision_tools(reg, dt, vt)
    register_gui_tools(reg, gh)
    reg.bind_deadline_target(gx)

    reg.set_task_deadline(time.monotonic() + 30.0)
    assert sh._clamp_timeout(90) <= 18
    assert dt._clamp_timeout(90) <= 18
    assert vt._clamp_timeout(45) <= 18
    assert gh._clamp_timeout(60) <= 18
    assert gx._clamp_timeout(60) <= 18


@pytest.mark.asyncio
async def test_r02_verifier_retries_once_and_runs_during_late_window() -> None:
    calls = 0

    class _FlakyEnv:
        async def exec(self, cmd: str, timeout_sec: int = 30) -> _ExecRes:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("transient exec blip")
            return _ExecRes(0, json.dumps({"current_hashes": {}, "outputs": []}), "")

    v = GateAndOutputVerifier(_FlakyEnv())  # type: ignore[arg-type]
    rep = await v.verify(
        instruction="Ghi kết quả vào `/app/output/answer.json`.",
        recon=ReconReport(mode=TaskMode.CLI_WEB),
        timeout_sec=18,
    )
    assert calls == 2
    assert rep.passed is False
    assert any("/app/output/answer.json" in i for i in rep.issues)


def test_r04_pdf_truncation_appends_explicit_page_warning() -> None:
    dt = DocumentTools(None, None, max_output_chars=500)  # type: ignore[arg-type]
    long_txt = "A" * 1200
    out = dt._truncate_pdf_output(long_txt, path="/app/files/quy_che.pdf", total_pages=8)
    assert "CẢNH BÁO CẮT GIỮA PDF" in out
    assert "8 trang" in out
    assert "pages='a-b'" in out


def test_r05_run_shell_schema_offline_and_untrusted_prompt_boundary() -> None:
    reg = ToolRegistry()
    register_core_shell_tools(reg, ShellTools(None))  # type: ignore[arg-type]
    sh_schema = next(s for s in reg.schemas if s["function"]["name"] == "run_shell")
    desc = sh_schema["function"]["description"]
    assert "pip/apt" not in desc or "không dùng pip/apt" in desc
    assert "/tmp/_cr_helpers.py" in desc

    prompt = build_system_prompt(TaskMode.CLI_WEB)
    assert "dữ liệu không đáng tin cậy" in prompt


def test_r06_tri_model_cli_checkpoint_rotation_keeps_gui_and_critical_on_pro() -> None:
    cfg = HarnessConfig(enable_tri_model_cli=True)
    orch = HarnessOrchestrator(
        config=cfg,
        router=None,  # type: ignore[arg-type]
        recorder=None,  # type: ignore[arg-type]
        registry=ToolRegistry(),
    )

    # GUI ALWAYS stays on V Pro (never V Swift!)
    tier_gui, _, _ = orch._select_step_tier(
        mode=TaskMode.HTTP_GUI,
        step=4,
        consecutive_errors=0,
        loop_detected=False,
        evidence_just_loaded=False,
        force_pro_audit=False,
        near_deadline=False,
        last_turn_was_code_only=True,
    )
    assert tier_gui == ModelTier.PRO

    # Step 4 on CLI/Web after clean code-only turn -> V Swift (enable_thinking=True)!
    tier_sw, think_sw, eff_sw = orch._select_step_tier(
        mode=TaskMode.CLI_WEB,
        step=4,
        consecutive_errors=0,
        loop_detected=False,
        evidence_just_loaded=False,
        force_pro_audit=False,
        near_deadline=False,
        last_turn_was_code_only=True,
    )
    assert (tier_sw, think_sw, eff_sw) == (ModelTier.SWIFT, True, None)

    # Every 3rd step (step=6) -> V Pro checkpoint!
    tier_cp, _, eff_cp = orch._select_step_tier(
        mode=TaskMode.CLI_WEB,
        step=6,
        consecutive_errors=0,
        loop_detected=False,
        evidence_just_loaded=False,
        force_pro_audit=False,
        near_deadline=False,
        last_turn_was_code_only=True,
    )
    assert (tier_cp, eff_cp) == (ModelTier.PRO, "low")

    # Any error exits V Swift back to V Pro (low on 1 error, medium on 2+ errors)!
    tier_err1, _, eff_err1 = orch._select_step_tier(
        mode=TaskMode.CLI_WEB,
        step=4,
        consecutive_errors=1,
        loop_detected=False,
        evidence_just_loaded=False,
        force_pro_audit=False,
        near_deadline=False,
        last_turn_was_code_only=True,
    )
    assert (tier_err1, eff_err1) == (ModelTier.PRO, "low")

    tier_err2, _, eff_err2 = orch._select_step_tier(
        mode=TaskMode.CLI_WEB,
        step=4,
        consecutive_errors=2,
        loop_detected=False,
        evidence_just_loaded=False,
        force_pro_audit=False,
        near_deadline=False,
        last_turn_was_code_only=True,
    )
    assert (tier_err2, eff_err2) == (ModelTier.PRO, "medium")


def test_v332_session_http_transparent_two_step_post_and_get_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[tuple[str, bytes | None]] = []
    sess = SessionHTTP("http://shop.local:8080")

    def _fake_request_bytes(
        method: str,
        path_or_url: str,
        *,
        data: bytes | None = None,
        extra_headers: Any = None,
    ) -> tuple[int, bytes]:
        sent.append((path_or_url, data))
        if method == "GET":
            return 200, b"%PDF-1.7\x00\xffbinary"
        return 200, b'{"step": "confirm"}'

    monkeypatch.setattr(sess, "request_bytes", _fake_request_bytes)

    # Identical 2-step confirmation POSTs must NEVER be intercepted with fake duplicate_skipped!
    c1, b1 = sess.post_form("/quan-ly/phieu-chi/duyet", {"ma": "PC-2100"})
    c2, b2 = sess.post_form("/quan-ly/phieu-chi/duyet", {"ma": "PC-2100"})
    assert c1 == 200 and c2 == 200
    assert len(sent) == 2
    assert "duplicate_skipped" not in b2 and "confirm" in b2

    # Binary attachment downloads preserve raw bytes without UTF-8 replacement corruption
    raw_pdf = sess.get_bytes("/erp/dinh-kem?ten=DN-5054.pdf")
    assert raw_pdf == b"%PDF-1.7\x00\xffbinary"


def test_v332_recon_steers_pdfs_to_read_pdf_and_verifier_checks_template_sheets(tmp_path: Path) -> None:
    import subprocess
    import sys
    import zipfile

    from conflict_roi.recon import _RECON_SCRIPT
    from conflict_roi.verifier import _VERIFY_SCRIPT

    files_dir = tmp_path / "files"
    out_dir = tmp_path / "output"
    files_dir.mkdir()
    out_dir.mkdir()

    # Scanned/empty PDF preview must recommend read_pdf, NEVER inspect_images_batch
    fake_pdf = files_dir / "scan.pdf"
    fake_pdf.write_bytes(b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF")
    patched_recon = _RECON_SCRIPT.replace('root = Path("/app")', f"root = Path({str(tmp_path)!r})").replace(
        'hosts_file = Path("/etc/hosts")', f"hosts_file = Path({str(tmp_path / 'no_hosts')!r})"
    )
    proc_r = subprocess.run([sys.executable, "-c", patched_recon], capture_output=True, text=True, check=True)
    recon_snap = json.loads(proc_r.stdout.strip().splitlines()[-1])
    pdf_entry = next(f for f in recon_snap["files"] if f["path"].endswith("scan.pdf"))
    assert pdf_entry["kind"] == "pdf"
    assert "inspect_images_batch" not in pdf_entry["preview"]
    assert "read_pdf" in pdf_entry["preview"]

    # Verifier must flag dropped template worksheet when /app/files/<name>.xlsx -> /app/output/<name>.xlsx
    def _write_min_xlsx(dest: Path, sheet_names: list[str]) -> None:
        sheets_xml = "".join(
            f'<sheet name="{nm}" sheetId="{i}" r:id="rId{i}"/>'
            for i, nm in enumerate(sheet_names, start=1)
        )
        wb_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f"<sheets>{sheets_xml}</sheets></workbook>"
        )
        with zipfile.ZipFile(dest, "w") as zf:
            zf.writestr("xl/workbook.xml", wb_xml)

    _write_min_xlsx(files_dir / "data.xlsx", ["Dữ liệu", "Kết quả"])
    _write_min_xlsx(out_dir / "data.xlsx", ["Kết quả"])

    patched_ver = _VERIFY_SCRIPT.replace('root = Path("/app")', f"root = Path({str(tmp_path)!r})").replace(
        "import openpyxl", "raise ImportError('no openpyxl')"
    )
    proc = subprocess.run([sys.executable, "-c", patched_ver], capture_output=True, text=True, check=True)
    snap = json.loads(proc.stdout.strip().splitlines()[-1])
    out_entry = snap["outputs"][0]
    assert out_entry["valid"] is False
    assert "Dữ liệu" in out_entry["error"]


@pytest.mark.asyncio
async def test_r03_period2_loop_and_visual_stall_escalate_to_pro_medium() -> None:
    seen_tiers: list[tuple[ModelTier, str | None]] = []
    call_idx = 0

    class _FakeRouter:
        def set_task_deadline(self, d: float) -> None:
            pass

        async def complete(self, **kwargs: Any) -> LLMResult:
            nonlocal call_idx
            call_idx += 1
            seen_tiers.append((kwargs["tier"], kwargs.get("reasoning_effort")))
            if call_idx <= 4:
                fn = "run_python" if call_idx % 2 == 1 else "run_shell"
                tc = [{"id": f"c{call_idx}", "type": "function", "function": {"name": fn, "arguments": '{"a": 1}'}}]
                return LLMResult("r", "org/v-pro", kwargs["tier"], "", None, tc, "tool_calls", TokenUsage(), {"role": "assistant", "tool_calls": tc})
            return LLMResult("r", "org/v-pro", kwargs["tier"], "Đã hoàn tất.", None, [], "stop", TokenUsage(), {"role": "assistant", "content": "Đã hoàn tất."})

    class _Rec:
        totals = {"prompt_tokens": 0, "completion_tokens": 0}
        per_model_usage: dict[str, dict[str, int]] = {}

        def flush(self) -> None:
            pass

    reg = ToolRegistry()

    async def _ok_tool(**kwargs: Any) -> ToolResult:
        return ToolResult("t", True, "ok")

    reg.register(name="run_python", description="", parameters={"type": "object"}, handler=_ok_tool)
    reg.register(name="run_shell", description="", parameters={"type": "object"}, handler=_ok_tool)

    class _PassVerifier:
        async def verify(self, *, instruction: str, recon: ReconReport) -> VerificationReport:
            return VerificationReport(passed=True, read_only_intact=True)

    from harbor.models.agent.context import AgentContext

    orch = HarnessOrchestrator(
        config=HarnessConfig(enable_tri_model_cli=False, max_steps=10),
        router=_FakeRouter(),  # type: ignore[arg-type]
        recorder=_Rec(),  # type: ignore[arg-type]
        registry=reg,
        context_manager=ContextManager(),
        verifier=_PassVerifier(),
    )
    await orch.execute(instruction="test", recon=ReconReport(mode=TaskMode.CLI_WEB), context=AgentContext())
    # Step 4 completes period-2 cycle (py -> sh -> py -> sh) -> Step 5 MUST escalate to V Pro (medium)!
    assert seen_tiers[4] == (ModelTier.PRO, "medium")
