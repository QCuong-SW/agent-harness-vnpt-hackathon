"""Stage 25 unit tests: Zero-token rich recon & zero-amnesia selective stdout aging."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from conflict_roi.context import ContextManager
from conflict_roi.models import FileSummary, ReconReport, TaskMode
from conflict_roi.recon import _RECON_SCRIPT


def _make_tool_turn(call_id: str, fn_name: str, out_text: str) -> list[dict[str, Any]]:
    return [
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": fn_name, "arguments": "{}"},
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": call_id,
            "content": out_text,
        },
    ]


def test_selective_aging_trims_only_stale_shell_and_python_keeps_pdf_and_recent() -> None:
    cm = ContextManager(max_gui_images=2, proactive_shrink_budget=44000)
    big_turn0 = "T0_INIT_" + ("X" * 3000)
    big_pdf = "REG_PDF_RULES_" + ("R" * 4000)
    big_ocr = "OCR_INVOICE_" + ("V" * 4000)
    big_old_py = "OLD_PY_HEAD_" + ("P" * 3500) + "_OLD_PY_TAIL"
    big_old_sh = "OLD_SH_HEAD_" + ("S" * 3500) + "_OLD_SH_TAIL"
    big_recent_py = "RECENT_PY_" + ("N" * 3500)

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "task"},
        *_make_tool_turn("c0", "run_python", big_turn0),  # Turn 0 -> protected
        *_make_tool_turn("c1", "read_pdf", big_pdf),  # Stale PDF -> MUST STAY VERBATIM
        *_make_tool_turn("c2", "inspect_images_batch", big_ocr),  # Stale OCR -> MUST STAY VERBATIM
        *_make_tool_turn("c3", "run_python", big_old_py),  # Stale run_python -> TRIMMED
        *_make_tool_turn("c4", "run_shell", big_old_sh),  # Stale run_shell -> TRIMMED
        # 4 recent turns (indices -4..-1) -> ALL STAY VERBATIM
        *_make_tool_turn("c5", "run_python", big_recent_py),
        *_make_tool_turn("c6", "run_shell", "short6"),
        *_make_tool_turn("c7", "run_python", "short7"),
        *_make_tool_turn("c8", "run_python", "short8"),
    ]

    out = cm.prepare(messages)
    by_id = {m["tool_call_id"]: m["content"] for m in out if m.get("role") == "tool"}

    assert by_id["c0"] == big_turn0
    assert by_id["c1"] == big_pdf
    assert by_id["c2"] == big_ocr
    assert by_id["c5"] == big_recent_py

    assert len(by_id["c3"]) < 1400
    assert "OLD_PY_HEAD_" in by_id["c3"]
    assert "_OLD_PY_TAIL" in by_id["c3"]
    assert "rút gọn stdout `run_python`" in by_id["c3"]

    assert len(by_id["c4"]) < 1400
    assert "OLD_SH_HEAD_" in by_id["c4"]
    assert "_OLD_SH_TAIL" in by_id["c4"]
    assert "rút gọn stdout `run_shell`" in by_id["c4"]


def test_recon_report_renders_web_overviews() -> None:
    rep = ReconReport(
        mode=TaskMode.CLI_WEB,
        has_session_cookie=True,
        internal_hosts=["erp.local"],
        web_overviews={"http://erp.local:8080/": "title='ERP'; links=[/orders(Đơn hàng), /refunds(Hoàn tiền)]"},
        files=[FileSummary(path="/app/files/data.csv", size_bytes=120, kind="csv", preview="5 dòng; header: a,b; mẫu1: 1,2")],
    )
    txt = rep.to_prompt_text()
    assert "Khảo sát nhanh trang chủ Web nội bộ" in txt
    assert "http://erp.local:8080/" in txt
    assert "/orders(Đơn hàng)" in txt
    assert "mẫu1: 1,2" in txt


def test_recon_script_csv_sample_row_preview(tmp_path: Path) -> None:
    files_dir = tmp_path / "files"
    files_dir.mkdir()
    (files_dir / "orders.csv").write_text(
        "ma_don,ngay_lap,so_tien\nDH-001,2026-08-15,1500000\nDH-002,2026-08-16,2500000\n",
        encoding="utf-8",
    )
    patched = _RECON_SCRIPT.replace('root = Path("/app")', f"root = Path({str(tmp_path)!r})").replace(
        'hosts_file = Path("/etc/hosts")', f"hosts_file = Path({str(tmp_path / 'no_hosts')!r})"
    )
    proc = subprocess.run([sys.executable, "-c", patched], capture_output=True, text=True, check=True)
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    csv_entry = next(f for f in payload["files"] if f["path"].endswith("orders.csv"))
    assert "header: ma_don,ngay_lap,so_tien" in csv_entry["preview"]
    assert "mẫu1: DH-001,2026-08-15,1500000" in csv_entry["preview"]
    assert payload["web_overviews"] == {}
