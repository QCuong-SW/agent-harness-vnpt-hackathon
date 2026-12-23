"""Unit tests for scripts/analyze_job.py telemetry aggregator."""

from __future__ import annotations

import json
from pathlib import Path

from scripts.analyze_job import analyze_job_dir, format_report


def test_analyze_job_dir_aggregates_scores_and_tokens(tmp_path: Path) -> None:
    t1 = tmp_path / "d1.sample__aaa"
    (t1 / "agent").mkdir(parents=True)
    (t1 / "result.json").write_text(
        json.dumps(
            {
                "task_name": "btc/d1.sample",
                "started_at": "2026-12-23T10:00:00Z",
                "finished_at": "2026-12-23T10:01:00Z",
                "verifier_result": {"rewards": {"reward": 1.0}},
            }
        ),
        encoding="utf-8",
    )
    (t1 / "agent" / "trajectory.json").write_text(
        json.dumps(
            {
                "usage": {"prompt_tokens": 2000, "completion_tokens": 500, "total_tokens": 2500},
                "per_model_usage": {
                    "vnptai-hackathon-2026/v-swift": {
                        "prompt_tokens": 2000,
                        "completion_tokens": 500,
                        "total_tokens": 2500,
                        "calls": 3,
                    }
                },
                "steps": [{"step": 1}, {"step": 2}, {"step": 3}],
            }
        ),
        encoding="utf-8",
    )

    t2 = tmp_path / "d2.fail__bbb"
    t2.mkdir(parents=True)
    (t2 / "result.json").write_text(
        json.dumps(
            {
                "task_name": "btc/d2.fail",
                "exception_info": {"exception_type": "TimeoutError"},
                "verifier_result": {"rewards": {"reward": 0.0}},
            }
        ),
        encoding="utf-8",
    )

    summary = analyze_job_dir(tmp_path)
    assert summary["trial_count"] == 2
    assert summary["perfect_count"] == 1
    assert summary["exception_count"] == 1
    assert summary["missing_trajectory_count"] == 1
    assert summary["total_tokens"] == 2500

    report = format_report(summary)
    assert "d2.fail" in report
    assert "vnptai-hackathon-2026/v-swift" in report
