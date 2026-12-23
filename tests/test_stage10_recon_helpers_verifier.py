"""Unit tests for Stage 10: Dynamic Recon, 1-Turn Web Helpers, and Deep Structural Verifier."""

from __future__ import annotations

import math
from pathlib import Path

import pytest

from conflict_roi.models import FileSummary, ReconReport, TaskMode
from conflict_roi.tools.helpers import extract_html_overview, write_json_utf8
from conflict_roi.verifier import evaluate_verification_snapshot


def test_recon_report_renders_internal_hosts() -> None:
    rep = ReconReport(
        mode=TaskMode.CLI_WEB,
        has_session_cookie=True,
        internal_hosts=["shop.local", "mail.local"],
        files=[FileSummary(path="/app/inbox/data.sqlite", size_bytes=4096, kind="sqlite", preview="tables: ['orders']")],
    )
    txt = rep.to_prompt_text()
    assert "shop.local, mail.local" in txt
    assert "/app/inbox/data.sqlite" in txt


def test_extract_html_overview_finds_links_forms_scripts_and_api_routes() -> None:
    html = """
    <html>
      <body>
        <a href="/quan-ly/thanh-toan">Thanh toán</a>
        <a href="/quan-ly/nhan-su?page=1">Nhân sự</a>
        <form action="/quan-ly/duyet" method="post">
          <input type="hidden" name="ma_phieu" value="PC-01" />
          <select name="trang_thai"></select>
          <textarea name="ghi_chu"></textarea>
        </form>
        <script src="/assets/app.js"></script>
        <script>
          const u1 = "/api/v1/products";
          const u2 = '/api/v1/promotions';
        </script>
      </body>
    </html>
    """
    info = extract_html_overview(html)
    assert "/quan-ly/thanh-toan" in info["links"]
    assert "/assets/app.js" in info["scripts"]
    assert "/api/v1/products" in info["api_routes"]
    assert len(info["forms"]) == 1
    assert info["forms"][0]["action"] == "/quan-ly/duyet"
    assert info["forms"][0]["method"] == "POST"
    assert set(info["forms"][0]["fields"]) == {"ma_phieu", "trang_thai", "ghi_chu"}


def test_write_json_utf8_rejects_nan(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        write_json_utf8(tmp_path / "bad.json", {"score": math.nan})


def test_deep_verifier_flags_leftover_tmp_and_invalid_csv_json() -> None:
    recon = ReconReport(mode=TaskMode.CLI_WEB, baseline_hashes={"/app/files/a.txt": "h1"})
    rep = evaluate_verification_snapshot(
        instruction="Ghi kết quả vào `/app/output/answer.json` và `/app/output/report.csv`.",
        recon=recon,
        current_hashes={"/app/files/a.txt": "h1"},
        outputs=[
            {"path": "/app/output/answer.json", "rel": "answer.json", "size": 25, "valid": False, "error": "JSON chứa UTF-8 BOM"},
            {"path": "/app/output/answer.json.tmp", "rel": "answer.json.tmp", "size": 10, "valid": False, "error": "tmp"},
            {"path": "/app/output/report.csv", "rel": "report.csv", "size": 40, "valid": False, "error": "Dòng 2 chứa chuỗi lỗi 'None'/'NaN'"},
        ],
    )
    assert rep.passed is False
    assert any("UTF-8 BOM" in i for i in rep.issues)
    assert any("answer.json.tmp" in i for i in rep.issues)
    assert any("None" in i or "NaN" in i for i in rep.issues)
