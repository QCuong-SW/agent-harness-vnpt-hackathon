# Architecture Blueprint — `conflict_roi` Harness

## 1. Design Goals (Aligned with Round 2 Scoring)

| Objective | Weight | Architectural Mechanism |
|---|---|---|
| **Accuracy** | 70% | Code-first deterministic execution (`run_python`), Read-All-Before-Write discipline, dedicated PDF/Vision sub-calls, Phase 2 output & gate verification. |
| **Stability (`pass^3`)** | 20% | Low-temperature non-thinking execution (`temperature=0.0`), Python-verified calculations, idempotent tool dispatching, self-healing JSON error recovery. |
| **Token & Speed Efficiency** | 10% | Phase 0 Zero-Token Recon, 3-tier model routing (`v-flash` / `v-swift` / `v-pro`), stdout truncation, isolated Vision sub-calls, Sliding Image Window (≤ 2 GUI frames). |

## 2. Execution Lifecycle (`ConflictRoiAgent.run`)

1. **Phase 0 (`recon.py`):**
   - Executes a single container inspection command (0 LLM tokens).
   - Detects runtime modality: `cli_web`, `http_gui` (`/app/.gui_token` + `gui.local:8000`), or `x11_gui` (`DISPLAY=:99`).
   - Captures baseline SHA-256 hashes of read-only directories (`/app/files/`, `/app/du_lieu_cu/`).
2. **Phase 1 (`loop.py` + `llm.py` + `context.py` + `tools/`):**
   - Builds modality-specific system prompt (`prompts.py`) + recon summary.
   - Runs bounded async tool-calling loop with soft deadline (`520s / 600s`).
   - Flushes `self.logs_dir/trajectory.json` atomically after every LLM response (recording `response.id`, `model`, `usage`, `content`, `tool_calls`).
   - Routes requests across `v-flash`, `v-swift`, and `v-pro` with automatic error handling & fallback.
3. **Phase 2 (`verifier.py`):**
   - Verifies baseline hashes of read-only inputs remain intact.
   - Verifies expected artifacts exist in `/app/output/` with valid encoding and non-empty structure.
   - Confirms `trajectory.json` is valid and free of secrets.

## 3. Module Responsibilities

- `conflict_roi/agent.py`: Harbor `BaseAgent` subclass (`MODEL_CONNECTION`, `capabilities = AgentCapabilities(base_url=True)`).
- `conflict_roi/config.py`: Typed runtime configuration loaded from environment variables.
- `conflict_roi/models.py`: Shared dataclasses and enums (`TaskMode`, `ModelTier`, `ReconReport`, `ToolResult`, `TrajectoryEntry`, `VerificationReport`).
- `conflict_roi/llm.py`: `VNPTLLMRouter` (`AsyncOpenAI`) + `TrajectoryRecorder`.
- `conflict_roi/recon.py`: Zero-token container reconnaissance & baseline hash snapshot.
- `conflict_roi/context.py`: Message history management, stdout truncation, emergency context compression, Sliding Image Window.
- `conflict_roi/prompts.py`: Single-system-message prompt builder per modality.
- `conflict_roi/loop.py`: Orchestrator loop (`Observe -> Think -> Act -> Verify`) + loop detection + soft-deadline enforcement.
- `conflict_roi/verifier.py`: Read-only gate checker & output contract validator.
- `conflict_roi/tools/`: Tool registry & 5 adapters (`shell.py`, `document.py`, `vision.py`, `gui_http.py`, `gui_x11.py`).
