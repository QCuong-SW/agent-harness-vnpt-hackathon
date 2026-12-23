"""Batch/job telemetry analyzer for Harbor / track2 runs.

Usage:
    python scripts/analyze_job.py path/to/kit/jobs/b0001
"""

from __future__ import annotations

import argparse
import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any


@dataclass(slots=True)
class TrialSummary:
    trial_dir: str
    task_name: str
    reward: float | None
    exception_type: str | None
    duration_sec: float | None
    has_trajectory: bool
    steps: int
    total_tokens: int
    size_bytes: int


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts or not isinstance(ts, str):
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def _extract_reward(res: dict[str, Any]) -> float | None:
    verifier = res.get("verifier_result")
    if isinstance(verifier, dict):
        rewards = verifier.get("rewards")
        if isinstance(rewards, dict) and rewards:
            if isinstance(rewards.get("reward"), (int, float)):
                return float(rewards["reward"])
            vals = [float(v) for v in rewards.values() if isinstance(v, (int, float))]
            if vals:
                return sum(vals) / len(vals)
    return None


def analyze_job_dir(job_dir: Path) -> dict[str, Any]:
    """Scan all trials under a Harbor job directory and return structured KPIs."""
    trials: list[TrialSummary] = []
    per_model_totals: dict[str, dict[str, int]] = {}

    for entry in sorted(p for p in job_dir.iterdir() if p.is_dir()):
        res = _read_json(entry / "result.json") or {}
        task_name = str(res.get("task_name") or entry.name.rpartition("__")[0] or entry.name).split("/")[-1]
        exc = (res.get("exception_info") or {}).get("exception_type")

        t0 = _parse_iso(res.get("started_at"))
        t1 = _parse_iso(res.get("finished_at"))
        duration = (t1 - t0).total_seconds() if (t0 and t1) else None

        traj_path = entry / "agent" / "trajectory.json"
        traj = _read_json(traj_path) if traj_path.is_file() else None
        steps = len(traj.get("steps") or []) if traj else 0
        total_tokens = int((traj.get("usage") or {}).get("total_tokens", 0)) if traj else 0

        if traj and isinstance(traj.get("per_model_usage"), dict):
            for model_id, stats in traj["per_model_usage"].items():
                if not isinstance(stats, dict):
                    continue
                agg = per_model_totals.setdefault(
                    model_id, {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "calls": 0}
                )
                for key in ("prompt_tokens", "completion_tokens", "total_tokens", "calls"):
                    agg[key] += int(stats.get(key, 0) or 0)

        size_bytes = sum(f.stat().st_size for f in entry.rglob("*") if f.is_file())
        trials.append(
            TrialSummary(
                trial_dir=entry.name,
                task_name=task_name,
                reward=_extract_reward(res),
                exception_type=str(exc) if exc else None,
                duration_sec=duration,
                has_trajectory=traj_path.is_file(),
                steps=steps,
                total_tokens=total_tokens,
                size_bytes=size_bytes,
            )
        )

    scored = [t for t in trials if t.reward is not None]
    avg_reward = sum(t.reward or 0.0 for t in scored) / len(scored) if scored else None
    durations = [t.duration_sec for t in trials if t.duration_sec is not None]
    total_tokens_all = sum(t.total_tokens for t in trials)
    total_size_mb = sum(t.size_bytes for t in trials) / 1e6

    return {
        "job_dir": str(job_dir),
        "trial_count": len(trials),
        "scored_count": len(scored),
        "avg_reward": avg_reward,
        "perfect_count": sum(1 for t in scored if (t.reward or 0.0) >= 0.999),
        "exception_count": sum(1 for t in trials if t.exception_type),
        "missing_trajectory_count": sum(1 for t in trials if not t.has_trajectory),
        "total_tokens": total_tokens_all,
        "avg_tokens_per_trial": (total_tokens_all / len(trials)) if trials else 0.0,
        "avg_duration_sec": (sum(durations) / len(durations)) if durations else 0.0,
        "raw_size_mb": total_size_mb,
        "per_model_usage": per_model_totals,
        "trials": trials,
    }


def format_report(summary: dict[str, Any]) -> str:
    trials: list[TrialSummary] = summary["trials"]
    lines = [
        f"=== ANALYZE JOB: {summary['job_dir']} ===",
        f"Trials: {summary['trial_count']} | Exceptions: {summary['exception_count']} | "
        f"Missing trajectory.json: {summary['missing_trajectory_count']}",
        f"Tokens: total={summary['total_tokens']:,} | avg={summary['avg_tokens_per_trial']:,.0f}/trial | "
        f"Avg time: {summary['avg_duration_sec']:.1f}s | Raw size: {summary['raw_size_mb']:.2f} MB",
    ]
    if summary["avg_reward"] is not None:
        lines.append(
            f"Score: {summary['avg_reward']:.4f} "
            f"(perfect {summary['perfect_count']}/{summary['scored_count']})"
        )
    if summary["per_model_usage"]:
        lines.append("Per-model usage:")
        for model_id, stats in sorted(summary["per_model_usage"].items()):
            lines.append(
                f"  - {model_id}: calls={stats['calls']}, total_tokens={stats['total_tokens']:,}"
            )

    failed = [t for t in trials if t.exception_type or not t.has_trajectory or (t.reward is not None and t.reward < 1.0)]
    if failed:
        lines.append("\nNeeds attention:")
        for t in failed[:20]:
            lines.append(
                f"  * {t.task_name}: reward={t.reward}, exc={t.exception_type}, "
                f"traj={t.has_trajectory}, steps={t.steps}, tok={t.total_tokens:,}"
            )

    top_tok = sorted(trials, key=lambda t: t.total_tokens, reverse=True)[:5]
    if top_tok and top_tok[0].total_tokens > 0:
        lines.append("\nTop token consumers:")
        for t in top_tok:
            lines.append(
                f"  * {t.task_name}: {t.total_tokens:,} tokens ({t.steps} steps, "
                f"{(t.duration_sec or 0.0):.1f}s)"
            )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Analyze Harbor/track2 job directory KPIs.")
    ap.add_argument("job_dir", type=Path, help="Path to jobs/<batch_id>")
    args = ap.parse_args(argv)
    if not args.job_dir.is_dir():
        raise SystemExit(f"Not a directory: {args.job_dir}")
    summary = analyze_job_dir(args.job_dir)
    print(format_report(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
