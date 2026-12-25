"""Unit tests for Stage 21 (v2.4.1): cross-period cut-off accounting invariant & thinking-aware V Swift timeout."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from conflict_roi.config import HarnessConfig
from conflict_roi.llm import TrajectoryRecorder, VNPTLLMRouter
from conflict_roi.models import ModelTier, TaskMode
from conflict_roi.prompts import build_system_prompt
from conflict_roi.tools.helpers import extract_html_overview, parse_html_tables


def test_thinking_aware_v_swift_and_v_pro_timeouts(tmp_path: Path) -> None:
    cfg = HarnessConfig(
        models={"v-pro": "org/v-pro", "v-swift": "org/v-swift", "v-flash": "org/v-flash"},
    )
    router = VNPTLLMRouter(
        base_url="http://localhost/v1",
        api_key="dummy_key_12345678",
        config=cfg,
        recorder=TrajectoryRecorder(tmp_path),
        client=SimpleNamespace(),  # type: ignore[arg-type]
    )
    # V Pro (low) gets 38s (avoids aborting 32-36s 2500-token code generation turns)
    assert (
        router._compute_request_timeout(
            candidate_tier=ModelTier.PRO, eff_reasoning="low", remaining=500.0
        )
        == 38.0
    )
    # V Pro (medium) gets 45s
    assert (
        router._compute_request_timeout(
            candidate_tier=ModelTier.PRO, eff_reasoning="medium", remaining=500.0
        )
        == 45.0
    )
    # Non-thinking V Swift (routine 3-image / contact-sheet OCR) gets 30s
    assert (
        router._compute_request_timeout(
            candidate_tier=ModelTier.SWIFT, eff_reasoning=None, remaining=500.0, eff_thinking=False
        )
        == 30.0
    )
    # Thinking V Swift fallback gets 36s so chain-of-thought is never clipped at 24s
    assert (
        router._compute_request_timeout(
            candidate_tier=ModelTier.SWIFT, eff_reasoning=None, remaining=500.0, eff_thinking=True
        )
        == 36.0
    )


def test_system_prompt_enforces_cross_period_cutoff_event_attribution() -> None:
    prompt = build_system_prompt(TaskMode.CLI_WEB)
    assert "kỳ hạch toán hiệu lực" in prompt
    assert "TUYỆT ĐỐI KHÔNG lọc trước tập đơn/chứng từ gốc theo kỳ M" in prompt
    assert "get_tables" in prompt


def test_parse_html_tables_handles_selected_option_and_overview_summary() -> None:
    html = """
    <html><body>
      <table>
        <tr><th>Mã đơn</th><th>Trạng thái</th><th>Số tiền</th></tr>
        <tr>
          <td>DH-101</td>
          <td><select name="st"><option>Mới</option><option selected>Đã giao</option><option>Đã hủy</option></select></td>
          <td>1.250.000 đ</td>
        </tr>
      </table>
    </body></html>
    """
    tbls = parse_html_tables(html)
    assert len(tbls) == 1
    assert tbls[0]["headers"] == ["Mã đơn", "Trạng thái", "Số tiền"]
    assert tbls[0]["rows"] == [{"Mã đơn": "DH-101", "Trạng thái": "Đã giao", "Số tiền": "1.250.000 đ"}]

    ov = extract_html_overview(html)
    assert ov["tables"] == [{"headers": ["Mã đơn", "Trạng thái", "Số tiền"], "row_count": 1}]

