"""Deep trajectory debugger & pre-pack secret leak scanner for Stage 4/5.

Usage:
    python scripts/inspect_trajectory.py path/to/jobs/b0001
    python scripts/inspect_trajectory.py path/to/trial/agent/trajectory.json
    python scripts/inspect_trajectory.py path/to/jobs/b0001 --env-file path/to/kit/.env.team
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from scripts.preflight_check import load_env_file


def inspect_single_trajectory(traj_path: Path) -> dict[str, Any]:
    """Analyze a single trajectory.json for missing response_ids, loops, and token spikes."""
    try:
        data = json.loads(traj_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"path": str(traj_path), "valid": False, "error": str(exc), "flags": ["CORRUPT_JSON"]}

    steps: list[dict[str, Any]] = list(data.get("steps") or [])
    usage = data.get("usage") or {}
    total_tokens = int(usage.get("total_tokens", 0) or 0)

    flags: list[str] = []
    if not steps:
        flags.append("EMPTY_STEPS")

    missing_ids = [s.get("step") for s in steps if not s.get("response_id")]
    if missing_ids:
        flags.append(f"MISSING_RESPONSE_ID({len(missing_ids)})")

    length_cuts = [s.get("step") for s in steps if s.get("finish_reason") == "length"]
    if length_cuts:
        flags.append(f"LENGTH_CUT({len(length_cuts)})")

    if total_tokens > 100_000:
        flags.append(f"HIGH_TOKENS({total_tokens:,})")

    # Detect repeated identical tool calls (stuck-loop heuristic)
    prev_sig = ""
    repeats = 0
    for s in steps:
        calls = s.get("tool_calls") or []
        sig = json.dumps(
            [(c.get("function", {}).get("name"), c.get("function", {}).get("arguments")) for c in calls],
            sort_keys=True,
            ensure_ascii=False,
        )
        if calls and sig == prev_sig:
            repeats += 1
        prev_sig = sig
    if repeats >= 2:
        flags.append(f"POSSIBLE_LOOP({repeats}x)")

    step_summaries = []
    for s in steps:
        calls = [c.get("function", {}).get("name", "?") for c in (s.get("tool_calls") or [])]
        step_tok = int((s.get("usage") or {}).get("total_tokens", 0) or 0)
        step_summaries.append(
            f"step={s.get('step')} tag={s.get('tag')} model={str(s.get('model','')).split('/')[-1]} "
            f"tok={step_tok:,} finish={s.get('finish_reason')} tools={calls}"
        )

    return {
        "path": str(traj_path),
        "valid": True,
        "steps_count": len(steps),
        "total_tokens": total_tokens,
        "flags": flags,
        "step_summaries": step_summaries,
    }


def scan_job_for_secret_leaks(job_dir: Path, secrets: list[str]) -> list[str]:
    """Mirror track2's pack.find_secret check before packing to guarantee zero API key leaks."""
    needles = [s.encode("utf-8") for s in secrets if s and len(s) >= 8]
    if not needles:
        return []
    leaks: list[str] = []
    for path in sorted(p for p in job_dir.rglob("*") if p.is_file()):
        try:
            raw = path.read_bytes()
        except OSError:
            continue
        if any(needle in raw for needle in needles):
            leaks.append(str(path.relative_to(job_dir)))
    return leaks


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Inspect trajectory.json or scan a batch job directory.")
    ap.add_argument("target", type=Path, help="Path to a trajectory.json file or jobs/<batch_id> directory")
    ap.add_argument("--env-file", type=Path, help="Optional .env.team path to scan for leaked API keys")
    ap.add_argument("--verbose", action="store_true", help="Print every step of each trajectory")
    args = ap.parse_args(argv)

    target = args.target.resolve()
    if target.is_file():
        info = inspect_single_trajectory(target)
        print(f"File: {info['path']}")
        print(f"Valid: {info['valid']} | Steps: {info.get('steps_count', 0)} | Tokens: {info.get('total_tokens', 0):,}")
        print(f"Flags: {', '.join(info['flags']) if info['flags'] else 'NONE'}")
        for line in info.get("step_summaries", []):
            print(f"  {line}")
        return 0 if info["valid"] else 1

    if not target.is_dir():
        raise SystemExit(f"Target not found: {target}")

    secrets: list[str] = []
    if args.env_file and args.env_file.is_file():
        env = load_env_file(args.env_file)
        if env.get("VNPTAI_API_KEY"):
            secrets.append(env["VNPTAI_API_KEY"])

    leaks = scan_job_for_secret_leaks(target, secrets)
    if leaks:
        print(f"CRITICAL: SECRET KEY LEAKED IN {len(leaks)} FILE(S): {', '.join(leaks[:5])}")
        return 2

    trajs = sorted(target.glob("*/agent/trajectory.json"))
    print(f"=== TRAJECTORY AUDIT: {target.name} ({len(trajs)} trajectories, 0 leaked keys) ===")
    flagged = 0
    for tp in trajs:
        info = inspect_single_trajectory(tp)
        trial_name = tp.parent.parent.name
        if info["flags"] or args.verbose:
            if info["flags"]:
                flagged += 1
            print(
                f"  * {trial_name}: steps={info.get('steps_count', 0)} "
                f"tok={info.get('total_tokens', 0):,} flags={info['flags']}"
            )
            if args.verbose:
                for line in info.get("step_summaries", []):
                    print(f"      {line}")
    print(f"Flagged trajectories: {flagged}/{len(trajs)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
