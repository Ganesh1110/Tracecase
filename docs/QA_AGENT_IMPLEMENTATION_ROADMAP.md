# Tracecase Local AI QA Agent — Implementation Roadmap

This document tracks progress for transforming Tracecase into a self-hosted, local-only AI QA testing agent.
Only one phase is implemented and verified per execution.

---

## PHASE 1 — Fix Agent Assurance and Evaluation Correctness

- **Status:** Verified (mock HTTP + offline/error cases verified; live Ollama/local LLM test still recommended when a model server is running)
- **Objectives:**
  - Eliminate silent fallback to synthetic responses when local models are unavailable.
  - Connect the Agent Testing playground to the real configured local model endpoint.
  - Strictly separate `live`, `mock`, and `simulated` execution modes.
  - Verify actual structured tool invocations instead of crediting plain text claiming a tool call.
  - Add explicit run and case statuses: `evaluation_completed`, `evaluation_failed`, `model_unavailable`, `request_failed`.
  - Measure real wall-clock inference latency.
- **Implemented Changes:**
  - Added dedicated helper module `src/tracecase/agent_eval.py` with:
    - `call_local_agent_endpoint` supporting Ollama `/api/generate`, Ollama `/api/chat`, and OpenAI-compatible `/v1/chat/completions`.
    - `extract_response_text` and `extract_tool_calls` (parses structured `tool_calls` payloads).
    - `evaluate_agent_case` (never fabricates PASS on failure; rejects text-only tool-call claims).
    - `simulate_agent_response` (explicitly isolated for `execution_mode="simulated"` only).
    - `compute_run_status` deriving explicit run statuses.
  - Added idempotent schema migrations in `src/tracecase/ui/db.py` for `agent_eval_runs` (`execution_mode`, `endpoint_url`, `model_name`, `error_cases`, `error_message`) and `agent_eval_results` (`case_status`, `execution_mode`, `tool_calls_verified`, `invoked_tools_json`, `error_message`).
  - Updated `run_agent_suite_evaluation`, `list_agent_eval_runs` (mode filter), and `get_agent_eval_run_details` (parses `invoked_tools`).
  - Added `POST /api/agents/playground` and `execution_mode` support to `POST /api/agents/suites/{suite_id}/run` and `GET /api/agents/runs` in `src/tracecase/ui/api.py`.
  - Updated `frontend/src/services/api.js` and `frontend/src/pages/AgentTesting.jsx`:
    - Removed hardcoded `setTimeout` playground simulation.
    - Added `Live Local Model` vs `Simulated Demo` mode selector and clear simulated banner.
    - Replaced hardcoded KPI defaults (`100%`, `0.0%`, `210 ms`) with live-only metrics (`—` when unavailable).
    - Added run mode filter, status badges, and error banners.
  - Rebuilt frontend bundle in `src/tracecase/ui/static/`.
- **Files Modified / Added:**
  - `src/tracecase/agent_eval.py` (new)
  - `src/tracecase/ui/db.py`
  - `src/tracecase/ui/api.py`
  - `frontend/src/services/api.js`
  - `frontend/src/pages/AgentTesting.jsx`
  - `src/tracecase/ui/static/index.html` and hashed bundle assets
  - `tests/test_devices_and_agents.py`
  - `docs/QA_AGENT_IMPLEMENTATION_ROADMAP.md` (new)
- **Tests Added / Updated:**
  - `test_live_unavailable_model_never_manufactures_pass`
  - `test_simulated_runs_strictly_separated_from_live`
  - `test_tool_calling_distinguishes_real_invocation_from_text_claim`
  - `test_http_500_reported_as_request_failed`
  - `test_playground_endpoint_live_and_simulated`
- **Tests Executed & Results:**
  - `.venv/bin/ruff check src/tracecase/agent_eval.py tests/test_devices_and_agents.py` → All checks passed
  - `.venv/bin/pytest tests/test_devices_and_agents.py -v` → 8/8 passed (2.34s)
  - `.venv/bin/pytest tests/test_ui_phase4.py tests/test_phase1_studio.py -v` → 13/13 passed (1.86s)
  - `cd frontend && npm run build` → Built in 1.45s
- **Known Limitations:**
  - Verified with deterministic local mock HTTP servers; not yet verified against a live running Ollama/vLLM/LM Studio instance in this environment.
  - OpenAI-compatible `tools` schema parameter passing during tool-calling benchmarks will be expanded in Phase 2 (Local Model Runtime) and Phase 3 (QA Tool Registry).
- **Remaining Work:**
  - Live smoke check against a real local Ollama/vLLM/LM Studio server when running locally.

---

## PHASE 2 — Build a Reliable Local Model Runtime
- **Status:** Not Started

## PHASE 3 — Build the QA Tool Registry
- **Status:** Not Started

## PHASE 4 — Implement the Local QA Agent Orchestrator
- **Status:** Not Started

## PHASE 5 — Improve QA Knowledge and Evidence Retrieval
- **Status:** Not Started

## PHASE 6 — Integrate the QA Execution Engines
- **Status:** Not Started

## PHASE 7 — Intelligent Healing and Failure Analysis
- **Status:** Not Started

## PHASE 8 — Build a Genuine Local Model Evaluation System
- **Status:** Not Started

## PHASE 9 — Production Hardening
- **Status:** Not Started
