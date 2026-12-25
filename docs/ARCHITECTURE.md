# Architecture Blueprint — `conflict_roi` Harness (v3.0.0)

## 1. Design Goals (Aligned with Round 2 70/20/10 Scoring)

| Objective | Weight | Architectural Mechanism |
|---|---|---|
| **Accuracy** | 70% | Code-first deterministic execution (`run_python` + `SessionHTTP` + Office/VN kit `read_docx_full`/`read_pptx_full`/`read_eml_full`/`decode_legacy_vn`), Read-All-Before-Write discipline, Hybrid Digital+Vision PDF reader (3 pages/call @ `1350px`, `8192` tok), LANCZOS zoomed crop `v-pro (medium)`, HTTP-GUI wire normalizer (`scroll dy in [-10,10]`) + X11 Tkinter `clear_and_type` + 0-token Visual Pixel-Diff Detector, 3-round Phase 2 deep structural/VND-type/gate verifier, conditional 1-shot `v-pro (xhigh)` deadlock recovery. |
| **Stability (`pass^3`)** | 20% | Working-memory anti-amnesia note preservation + rule-protected `44K` context window (first turn never truncated), mid-work text-only turn guard, resilient 3-attempt jittered `429` retention on `v-pro`, early soft-deadline (`470s`) & 3-step-left budget finalization warning, deterministic container helpers (`/tmp/_cr_helpers.py`). |
| **Token & Speed Efficiency** | 10% | Phase 0 Dynamic Zero-Token Recon (all `/app` subdirs, `/etc/hosts`, SQLite/ZIP/TAR/DOCX/PPTX/EML previews), isolated 128K `v-flash` `analyze_large_text` tool, parallel read-only tool dispatch + unified `Semaphore(6)`, smart 3-image/call bulk `inspect_images_batch` (even with per-item questions or bulk `n>=6` high-precision), Sliding Image Window (`max_gui_images=4`), fail-fast `0.01s` modality network guardrails. |

## 2. Execution Lifecycle (`ConflictRoiAgent.run`)

1. **Phase 0 (`recon.py` — 0 LLM Tokens):**
   - Executes a single container inspection script inside the sandbox.
   - Detects runtime modality: `cli_web`, `http_gui` (`/app/.gui_token` + `gui.local:8000`), or `x11_gui` (`/tmp/.X11-unix/X99`).
   - Dynamically inventories all non-hidden `/app` subdirectories, `/etc/hosts` internal services, CSV/XLSX headers, PDF page counts, image dimensions, SQLite table names, and ZIP/TAR archives.
   - Captures baseline SHA-256 hashes of read-only directories (`/app/files/`, `/app/du_lieu_cu/`, `/app/logs/`, `/app/chia_se/`).
2. **Phase 1 (`loop.py` + `llm.py` + `context.py` + `tools/`):**
   - Builds modality-specific system prompt (`prompts.py`) + recon summary.
   - Runs bounded async tool-calling loop (`max_steps=36` CLI/Web, `max_gui_steps=50` GUI) with soft deadline (`470s / 600s`) and explicit 3-step-remaining flush alert.
   - Preserves distilled factual observations in `assistant.content` whenever tool-calling turns emit thoughts only in `reasoning_content` (preventing multi-tab GUI amnesia).
   - Executes contiguous read-only multimodal calls (`read_pdf`, `inspect_image`, `inspect_images_batch`) concurrently under `Semaphore(4)`.
   - Atomically flushes `self.logs_dir/trajectory.json` after every LLM completion (`response.id`, `model`, `usage`, `content`, `reasoning_content`, `tool_calls`) with strict API-key redaction.
3. **Phase 2 (`verifier.py` — 0 LLM Tokens, up to 2 self-healing rounds):**
   - Verifies baseline SHA-256 hashes of read-only input directories remain 100% intact.
   - Validates expected `/app/output/` files for strict UTF-8 (no BOM in JSON), no `NaN`/`Infinity`, no leftover `.tmp`/`.bak` files, consistent CSV column counts without uncleaned `'None'`/`'NaN'` cells, and valid XLSX workbooks.

## 3. Module Responsibilities

- `conflict_roi/agent.py`: Harbor `BaseAgent` entrypoint (`MODEL_CONNECTION = Terminus2.MODEL_CONNECTION`, `capabilities = AgentCapabilities(base_url=True)`).
- `conflict_roi/config.py`: Environment-driven runtime configuration (`HarnessConfig.from_env()`).
- `conflict_roi/models.py`: Typed dataclasses & enums (`TaskMode`, `ModelTier`, `ReconReport`, `ToolResult`, `LLMResult`, `VerificationReport`).
- `conflict_roi/llm.py`: `VNPTLLMRouter` (`AsyncOpenAI`) + working-memory distiller + `TrajectoryRecorder`.
- `conflict_roi/recon.py`: Zero-token dynamic container reconnaissance & read-only baseline snapshotting.
- `conflict_roi/context.py`: Sliding Image Window (`max_gui_images=4`) & atomic turn-pair context compression.
- `conflict_roi/prompts.py`: Modality-tailored system prompt & Gate/Idempotency enforcement.
- `conflict_roi/loop.py`: Async `Observe -> Think -> Act -> Verify` orchestrator with parallel read-only dispatch, step/time budget guards, and anti-loop escalation.
- `conflict_roi/verifier.py`: Deterministic read-only hash guardrail & deep structural output contract verifier.
- `conflict_roi/tools/`:
  - `shell.py`: `run_python` (base64 `/tmp` execution), `run_shell`, and fail-fast GUI network-isolation guardrails.
  - `document.py`: `read_pdf` (fast `pdfplumber` text+tables + Hybrid Digital/Parallel-Vision mode).
  - `vision.py`: `inspect_image`, `inspect_images_batch` (concurrent `Semaphore(4)` Vision sub-agent), and `100px`/`50px` coordinate grid overlay.
  - `gui_http.py`: `http://gui.local:8000` adapter with `scroll`/`key`/`drag` wire-protocol normalizer & `clear_and_type`.
  - `gui_x11.py`: `DISPLAY=:99` X11 adapter with Linux Tkinter-safe `clear_and_type` & UTF-8 clipboard typing.
  - `helpers.py`: Pre-installed `/tmp/_cr_helpers.py` (`parse_vnd`, `parse_date_vn`, `SessionHTTP`, `extract_html_overview`, `write_json_utf8`, `write_csv_utf8`).
