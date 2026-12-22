# Conflict-Roi Agent Harness — VNPT AI Hackathon 2026 (Track 2: The Builder)

> **Team:** `conflict rồi` (Solo)
> **Author & IP Owner:** Quang Cường
> **Framework:** Harbor `0.27.0` (`BaseAgent` + `AsyncOpenAI`)
> **Target Models:** VNPT AI Gateway (`v-flash`, `v-swift`, `v-pro`)

## 1. Overview

`conflict_roi` is a general-purpose, modular **AI Agent Harness** engineered for **VNPT AI Hackathon 2026 — Sovereign Intelligence, NOW! (Track 2: The Builder)**. It orchestrates VNPT AI's three official models inside isolated Docker task environments across all enterprise domains (`d1`–`d6`), covering:

- **CLI / File / Web HTTP tasks** (Excel, CSV, PDF policies, XML e-invoices, rotated `.gz` logs, legacy Vietnamese encodings, internal web portals & mail).
- **HTTP Virtual Desktop GUI tasks** (`http://gui.local:8000` with `/app/.gui_token`, `1280x720`).
- **X11 Shared Display GUI tasks** (`DISPLAY=:99`, `1280x800`, `xdotool` + `import`).

## 2. Four-Layer Architecture

```text
Harbor 0.27.0 / track2 CLI
  └── ConflictRoiAgent (conflict_roi/agent.py)
        ├── Phase 0: Zero-Token Recon & Snapshot (conflict_roi/recon.py)
        ├── Phase 1: Tiered Execution Loop (conflict_roi/loop.py)
        │     ├── 3-Model Async Router & Trajectory Logger (conflict_roi/llm.py)
        │     ├── Context & Sliding Image Manager (conflict_roi/context.py)
        │     └── 5 Unified Tools (conflict_roi/tools/)
        │           ├── shell.py      (run_python, run_shell)
        │           ├── document.py   (read_pdf + doc helpers)
        │           ├── vision.py     (inspect_image sub-call)
        │           ├── gui_http.py   (gui.local:8000 adapter)
        │           └── gui_x11.py    (DISPLAY=:99 adapter)
        └── Phase 2: Gate Guardrail & Schema Verifier (conflict_roi/verifier.py)
```

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for full module contracts and scaling strategy (`70% Accuracy` / `20% Pass^3 Consistency` / `10% Token Efficiency`).

## 3. Compliance & Security Guarantees

- **Strict Model Compliance:** Uses only the 3 official VNPT AI models via `self.model_connection` and `VNPTAI_MODELS` (no hardcoded keys, URLs, or model names).
- **Async-First:** 100% `AsyncOpenAI` & non-blocking `asyncio` for safe parallel execution (`-n 4`).
- **Atomic Trajectory Logging:** Writes `self.logs_dir/trajectory.json` (with `response.id` and zero leaked secrets) after every model step.
- **Read-Only Data Protection:** Snapshots `/app/files/` & `/app/du_lieu_cu/` hashes at Phase 0 to prevent side-effect gate failures.
- **Open-Source Transparency:** All third-party dependencies and licenses are declared in [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md).

## 4. Quick Start (with Starter Kit)

```bash
# 1. Inside starter kit's Python >= 3.12 virtualenv (WSL / Linux)
pip install -e /path/to/agent-harness-vnpt-hackathon

# 2. Configure kit/.env.team from .env.example (NEVER commit .env.team)
track2 doctor

# 3. Run on examples (single run & 3-attempt stability check)
track2 run -p tasks/examples --agent-import-path conflict_roi.agent:ConflictRoiAgent -n 2
track2 run -p tasks/examples --agent-import-path conflict_roi.agent:ConflictRoiAgent -k 3 -n 2

# 4. Official Round 1 public batch & packaging
track2 batch run --batch-id b0001 --agent-import-path conflict_roi.agent:ConflictRoiAgent -n 4
track2 submit pack b0001
```
