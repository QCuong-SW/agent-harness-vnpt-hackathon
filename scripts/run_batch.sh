#!/usr/bin/env bash
# Stage 4/5 Production Batch Launcher (Linux / WSL) for Team `conflict rồi`.
# Usage:
#   ./scripts/run_batch.sh preflight
#   ./scripts/run_batch.sh examples b0001 2
#   ./scripts/run_batch.sh run b0001 4
#   ./scripts/run_batch.sh resume b0001
#   ./scripts/run_batch.sh pack b0001
set -euo pipefail

MODE="${1:?Usage: run_batch.sh <preflight|examples|examples-k3|run|resume|pack> [batch_id] [concurrent]}"
BATCH_ID="${2:-b0001}"
CONCURRENT="${3:-2}"
KIT_DIR="${KIT_DIR:-/mnt/d/VNPT HACKATHON/vnptai-track2-kit-public-100/kit}"
AGENT_PATH="${AGENT_PATH:-conflict_roi.agent:ConflictRoiAgent}"
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

PY_BIN="${KIT_DIR}/.venv/bin/python"
TRACK2_BIN="${KIT_DIR}/.venv/bin/track2"
export PYTHONPATH="${REPO_DIR}${PYTHONPATH:+:${PYTHONPATH}}"

cd "${KIT_DIR}"

case "${MODE}" in
  preflight)
    "${PY_BIN}" "${REPO_DIR}/scripts/preflight_check.py" --kit "${KIT_DIR}" --check-docker --live-llm
    "${TRACK2_BIN}" doctor
    ;;
  examples)
    "${TRACK2_BIN}" run -p tasks/examples --agent-import-path "${AGENT_PATH}" -n "${CONCURRENT}" --job-name "examples-${BATCH_ID}"
    "${PY_BIN}" "${REPO_DIR}/scripts/analyze_job.py" "${KIT_DIR}/jobs/examples-${BATCH_ID}"
    ;;
  examples-k3)
    "${TRACK2_BIN}" run -p tasks/examples --agent-import-path "${AGENT_PATH}" -k 3 -n "${CONCURRENT}" --job-name "examples-k3-${BATCH_ID}"
    "${PY_BIN}" "${REPO_DIR}/scripts/analyze_job.py" "${KIT_DIR}/jobs/examples-k3-${BATCH_ID}"
    ;;
  run)
    "${PY_BIN}" "${REPO_DIR}/scripts/preflight_check.py" --kit "${KIT_DIR}" --check-docker
    "${TRACK2_BIN}" batch run --batch-id "${BATCH_ID}" --agent-import-path "${AGENT_PATH}" -n "${CONCURRENT}"
    "${PY_BIN}" "${REPO_DIR}/scripts/analyze_job.py" "${KIT_DIR}/jobs/${BATCH_ID}"
    "${PY_BIN}" "${REPO_DIR}/scripts/inspect_trajectory.py" "${KIT_DIR}/jobs/${BATCH_ID}" --env-file "${KIT_DIR}/.env.team"
    ;;
  resume)
    "${TRACK2_BIN}" batch resume "${BATCH_ID}"
    "${PY_BIN}" "${REPO_DIR}/scripts/analyze_job.py" "${KIT_DIR}/jobs/${BATCH_ID}"
    "${PY_BIN}" "${REPO_DIR}/scripts/inspect_trajectory.py" "${KIT_DIR}/jobs/${BATCH_ID}" --env-file "${KIT_DIR}/.env.team"
    ;;
  pack)
    "${PY_BIN}" "${REPO_DIR}/scripts/analyze_job.py" "${KIT_DIR}/jobs/${BATCH_ID}"
    "${PY_BIN}" "${REPO_DIR}/scripts/inspect_trajectory.py" "${KIT_DIR}/jobs/${BATCH_ID}" --env-file "${KIT_DIR}/.env.team"
    "${TRACK2_BIN}" submit pack "${BATCH_ID}"
    ;;
  *)
    echo "Unknown mode: ${MODE}" >&2
    exit 1
    ;;
esac
