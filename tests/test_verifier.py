"""Unit tests for GateAndOutputVerifier pure evaluation logic."""

from __future__ import annotations

from conflict_roi.models import ReconReport, TaskMode
from conflict_roi.verifier import evaluate_verification_snapshot, extract_expected_output_paths


def test_extract_expected_output_paths() -> None:
    instr = (
        "Ghi kết quả vào `/app/output/data_import.csv` và `/app/output/answer.json`. "
        "Sao chép tệp vào `/app/output/han_che/<đường dẫn>`."
    )
    paths = extract_expected_output_paths(instr)
    assert paths == ["/app/output/data_import.csv", "/app/output/answer.json"]


def test_verifier_passes_clean_state() -> None:
    recon = ReconReport(
        mode=TaskMode.CLI_WEB,
        baseline_hashes={"/app/files/policy.pdf": "abc123"},
    )
    report = evaluate_verification_snapshot(
        instruction="Ghi kết quả vào `/app/output/answer.json`.",
        recon=recon,
        current_hashes={"/app/files/policy.pdf": "abc123"},
        outputs=[{"path": "/app/output/answer.json", "size": 42, "valid": True, "error": ""}],
    )
    assert report.passed is True
    assert report.read_only_intact is True
    assert not report.issues


def test_verifier_catches_tampered_file_and_missing_output() -> None:
    recon = ReconReport(
        mode=TaskMode.CLI_WEB,
        baseline_hashes={"/app/files/policy.pdf": "abc123"},
    )
    report = evaluate_verification_snapshot(
        instruction="Ghi kết quả vào `/app/output/answer.json` và `/app/output/ket_qua.csv`.",
        recon=recon,
        current_hashes={
            "/app/files/policy.pdf": "MODIFIED",
            "/app/files/extra.tmp": "xyz",
        },
        outputs=[{"path": "/app/output/answer.json", "size": 10, "valid": False, "error": "JSONDecodeError"}],
    )
    assert report.passed is False
    assert report.read_only_intact is False
    assert len(report.tampered_files) == 2
    assert any("ket_qua.csv" in issue for issue in report.issues)
    assert any("JSONDecodeError" in issue for issue in report.issues)
