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

- **Status:** Verified (mock Ollama & OpenAI-compatible HTTP servers verified; live local runtime smoke check recommended when Ollama/vLLM/LM Studio/llama.cpp is running)
- **Objectives:**
  - Create a unified local-only provider registry and runtime abstraction (`ollama`, `llamacpp`, `vllm`, `lmstudio`, local OpenAI-compatible, `null`).
  - Enforce Local-Only security mode blocking public cloud AI endpoints by default while allowing loopback, private LAN IPs, and explicitly allowlisted private hosts.
  - Add model discovery, health checks, connection diagnostics, streaming inference, JSON Schema validation, structured tool calls, configurable generation parameters, bounded retries, and error classification.
  - Remove hardcoded external model endpoint defaults from Studio Settings and backend DB defaults.
- **Implemented Changes:**
  - Added `src/tracecase/ai/runtime.py` (`LOCAL_PROVIDER_REGISTRY`, `is_local_or_private_host`, `validate_endpoint_policy`, `ProviderRuntimeError`, `ModelCapabilities`, `ModelInfo`, `GenerationConfig`, `RuntimeHealthStatus`, `infer_model_capabilities`, `validate_json_schema`, `classify_http_error`, `discover_models`, `check_runtime_health`).
  - Upgraded `src/tracecase/ai/provider.py` to default to local Ollama (`http://127.0.0.1:11434`, `llama3`), enforce Local-Only policy, and add `chat_raw`, `chat_stream`, `health_check`, `list_models`, `get_capabilities`, and `llamacpp` support while keeping legacy `chat()` backward-compatible.
  - Updated default settings in `src/tracecase/ui/db.py` (`ai_provider="ollama"`, `ai_model="llama3"`, `ai_api_base="http://127.0.0.1:11434"`, `ai_local_only="true"`, `ai_context_length="4096"`, `ai_temperature="0.2"`).
  - Updated `src/tracecase/ui/api.py` with `PUT /api/settings` Local-Only enforcement plus `GET /api/ai/runtime/providers`, `GET /api/ai/runtime/health`, and `GET /api/ai/runtime/models`.
  - Updated `frontend/src/services/api.js` and `frontend/src/pages/Settings.jsx` (removed hardcoded `https://chatbot.infospica.in/v1` and `gemma-4-12b-it`, added Local-Only toggle, runtime dropdown, context length, temperature, live health check, and discovered model selector).
  - Rebuilt frontend bundle in `src/tracecase/ui/static/`.
- **Files Modified / Added:**
  - `src/tracecase/ai/runtime.py` (new)
  - `src/tracecase/ai/provider.py`
  - `src/tracecase/ui/db.py`
  - `src/tracecase/ui/api.py`
  - `frontend/src/services/api.js`
  - `frontend/src/pages/Settings.jsx`
  - `src/tracecase/ui/static/index.html` and hashed bundle assets
  - `tests/test_local_model_runtime.py` (new)
  - `docs/QA_AGENT_IMPLEMENTATION_ROADMAP.md`
- **Tests Added:**
  - `test_local_only_endpoint_policy`
  - `test_provider_registry_and_capabilities`
  - `test_validate_json_schema`
  - `test_ollama_discovery_health_chat_and_stream`
  - `test_openai_compat_tool_calls_stream_and_error_classification`
  - `test_runtime_api_endpoints_and_local_only_settings_guard`
- **Tests Executed & Results:**
  - `.venv/bin/ruff check src/tracecase/ai/runtime.py src/tracecase/ai/provider.py tests/test_local_model_runtime.py` → All checks passed (after `UP012` bytes literal fix)
  - `.venv/bin/pytest tests/test_local_model_runtime.py tests/test_devices_and_agents.py -v` → 14/14 passed (4.03s)
  - `cd frontend && npm run build` → Built in 1.48s
- **Known Limitations:**
  - Verified against local mock HTTP servers; live verification against an actual running Ollama / vLLM / LM Studio / llama.cpp process is still recommended.
  - Capability detection is conservative/heuristic-based until runtime metadata endpoints expose explicit flags.
- **Remaining Work:**
  - Live runtime smoke check when a local model server is running.

## PHASE 3 — Build the QA Tool Registry

- **Status:** Verified
- **Objectives:**
  - Create a controlled, deterministic tool execution layer between local LLMs and Tracecase's existing engines (`src/tracecase/agent/tools/`).
  - Use strict Pydantic input/output schemas, allowlists, permission gates, approval gates, timeouts, call budgets, and immutable audit logs.
  - Never expose unrestricted shell execution.
  - Mark external page/API/DB outputs as `untrusted_content=True`.
- **Implemented Changes:**
  - Added `src/tracecase/agent/__init__.py`
  - Added `src/tracecase/agent/tools/models.py` (`ToolPermission`, `ToolBudget`, `ToolExecutionContext`, `ToolExecutionResult`, `ToolAuditRecord`).
  - Added `src/tracecase/agent/tools/registry.py` (`QATool`, `QAToolRegistry` with OpenAI-compatible schema export, allowlist, permission, approval, budget, timeout, Pydantic validation, and audit logging).
  - Added `src/tracecase/agent/tools/builtin.py` with 16 typed tools: `inspect_application`, `start_browser_exploration`, `inspect_current_page`, `find_ui_elements`, `capture_screenshot`, `execute_browser_action`, `run_existing_testcase`, `generate_test_draft`, `validate_test_draft`, `inspect_network_activity`, `execute_api_request`, `validate_api_response`, `execute_db_assertion` (read-only SQLite URI + strict SELECT/WITH/EXPLAIN validation), `search_test_corpus`, `retrieve_execution_report`, `analyze_failed_execution`.
  - Added `src/tracecase/agent/tools/__init__.py`.
- **Files Modified / Added:**
  - `src/tracecase/agent/__init__.py` (new)
  - `src/tracecase/agent/tools/__init__.py` (new)
  - `src/tracecase/agent/tools/models.py` (new)
  - `src/tracecase/agent/tools/registry.py` (new)
  - `src/tracecase/agent/tools/builtin.py` (new)
  - `tests/test_qa_tool_registry.py` (new)
  - `docs/QA_AGENT_IMPLEMENTATION_ROADMAP.md`
- **Tests Added:**
  - `test_default_registry_has_16_tools_and_no_shell`
  - `test_allowlist_permission_approval_and_audit`
  - `test_timeout_and_call_budget_enforcement`
  - `test_db_assertion_enforces_read_only_sql`
  - `test_builtin_draft_validation_api_validation_and_failure_analysis`
- **Tests Executed & Results:**
  - `.venv/bin/ruff check src/tracecase/agent/ tests/test_qa_tool_registry.py` → All checks passed
  - `.venv/bin/pytest tests/test_qa_tool_registry.py -v` → 5/5 passed (0.23s)
- **Known Limitations:**
  - Multi-DB adapters (PostgreSQL, MySQL, SQL Server) will be wired in Phase 6; Phase 3 provides the safe read-only SQLite assertion tool.
  - Browser action tools accept injected session/action runners so Phase 4 (Orchestrator) and Phase 6 (Execution Engines) can attach live Playwright/Selenium sessions cleanly.
- **Remaining Work:**
  - Connect the registry to the Phase 4 Local QA Agent Orchestrator loop.

## PHASE 4 — Implement the Local QA Agent Orchestrator

- **Status:** Verified (verified with scripted deterministic provider; live local LLM end-to-end run recommended when Ollama/vLLM/LM Studio is running)
- **Objectives:**
  - Implement the bounded `Understand → Plan → Select Tool → Execute → Observe → Verify → Replan → Complete` agent loop.
  - Persist agent task state, stream progress events, enforce iteration/replan limits, support cancellation/resume, and pause on human-approval gates.
  - Preserve a structured public audit trail without persisting private model chain-of-thought.
- **Implemented Changes:**
  - Added `src/tracecase/agent/models.py` (`AgentTaskStatus`, `AgentStage`, `PlanStep`, `AgentDecision`, `AgentObservation`, `AgentEvent`, `AgentAuditEntry`, `PendingApproval`, `AgentTaskState`).
  - Added `src/tracecase/agent/store.py` (`AgentTaskStore` JSON-backed local persistence for save/load/list/resume).
  - Added `src/tracecase/agent/orchestrator.py` (`LocalQAAgentOrchestrator` with `PLAN_JSON_SCHEMA`, `DECISION_JSON_SCHEMA`, `<untrusted_data>` wrapping for untrusted tool outputs, approval callback/pause-resume, cooperative cancellation, bounded iterations & replans, and structured event callbacks).
  - Updated `src/tracecase/agent/__init__.py` exports.
- **Files Modified / Added:**
  - `src/tracecase/agent/models.py` (new)
  - `src/tracecase/agent/store.py` (new)
  - `src/tracecase/agent/orchestrator.py` (new)
  - `src/tracecase/agent/__init__.py`
  - `tests/test_qa_agent_orchestrator.py` (new)
  - `docs/QA_AGENT_IMPLEMENTATION_ROADMAP.md`
- **Tests Added:**
  - `test_full_agent_loop_plan_execute_replan_complete`
  - `test_human_approval_pause_and_resume`
  - `test_cancellation_and_iteration_limit`
- **Tests Executed & Results:**
  - `.venv/bin/ruff check src/tracecase/agent/ tests/test_qa_agent_orchestrator.py tests/test_qa_tool_registry.py` → All checks passed
  - `.venv/bin/pytest tests/test_qa_agent_orchestrator.py tests/test_qa_tool_registry.py -v` → 8/8 passed (0.29s)
- **Known Limitations:**
  - Verified with deterministic scripted provider; live multi-step planning with an actual local model should be smoke-tested when Ollama/vLLM/LM Studio is running.
  - Studio REST/WebSocket endpoint wiring for live agent task streaming will connect cleanly in a subsequent integration step.
- **Remaining Work:**
  - Phase 5 knowledge/evidence retrieval integration into planner context.

## PHASE 5 — Improve QA Knowledge and Evidence Retrieval

- **Status:** Verified
- **Objectives:**
  - Unify local-first retrieval across existing SQLite FTS5/BM25 corpus, Studio execution history/known failures, observed DOM/route evidence catalogs, requirements, API definitions, DB assertions, healing decisions, and test data.
  - Preserve provenance, support optional local embeddings, detect ambiguity, enforce project/environment isolation, and redact secrets before model injection.
- **Implemented Changes:**
  - Added `src/tracecase/agent/knowledge.py`:
    - `KnowledgeSourceType`, `KnowledgeItem`, `KnowledgeBundle` (with `to_prompt_context()`).
    - `redact_secrets()` (masks passwords, bearer tokens, API keys, AWS keys).
    - `LocalQAKnowledgeRetriever` with project/environment scoping, `ingest_evidence_catalog()`, FTS5 corpus DB lookup, Studio `execution_runs` lookup, hybrid lexical + optional local embedding cosine scoring, and close-score ambiguity detection.
- **Files Modified / Added:**
  - `src/tracecase/agent/knowledge.py` (new)
  - `tests/test_qa_knowledge_retriever.py` (new)
  - `docs/QA_AGENT_IMPLEMENTATION_ROADMAP.md`
- **Tests Added:**
  - `test_secret_redaction_strips_credentials`
  - `test_project_and_environment_isolation_with_provenance`
  - `test_ambiguity_detection_and_optional_local_embeddings`
- **Tests Executed & Results:**
  - `.venv/bin/ruff check src/tracecase/agent/knowledge.py tests/test_qa_knowledge_retriever.py` → All checks passed
  - `.venv/bin/pytest tests/test_qa_knowledge_retriever.py -v` → 3/3 passed (0.10s)
- **Known Limitations:**
  - Uses deterministic lexical/BM25 scoring by default; pluggable local embedding models (e.g., Ollama embeddings) can be passed via `embedding_fn`.
- **Remaining Work:**
  - Connect `LocalQAKnowledgeRetriever` into Phase 6 unified UI → API → DB journeys.

## PHASE 6 — Integrate the QA Execution Engines

- **Status:** Verified (REST/GraphQL/OpenAPI/SQLite/unified journey verified; PostgreSQL/MySQL/SQL Server verified to report honest `driver_not_installed` when drivers are absent)
- **Objectives:**
  - Provide unified REST, GraphQL, and OpenAPI API testing with auth, JSON Schema validation, latency budgets, and chained variable extraction.
  - Provide independent read-only database adapters for SQLite, PostgreSQL, MySQL, and SQL Server without faking missing driver results.
  - Enable single unified `UI Action → API Request → Database Change → UI Confirmation` journeys.
- **Implemented Changes:**
  - Added `src/tracecase/agent/engines/api_engine.py` (`APIRequestSpec`, `APIAssertion`, `APIExecutionResult`, `execute_api_spec`, `generate_api_checks_from_openapi`, `interpolate_vars`, `extract_dot_path`).
  - Added `src/tracecase/agent/engines/db_engine.py` (`validate_readonly_sql`, `SQLiteAdapter`, `PostgresAdapter`, `MySQLAdapter`, `SQLServerAdapter`, `get_database_adapter`, `list_database_adapter_status`).
  - Added `src/tracecase/agent/engines/journey.py` (`JourneyStep`, `JourneyStepResult`, `UnifiedJourneyResult`, `UnifiedJourneyRunner`).
  - Added `src/tracecase/agent/engines/__init__.py`.
- **Files Modified / Added:**
  - `src/tracecase/agent/engines/__init__.py` (new)
  - `src/tracecase/agent/engines/api_engine.py` (new)
  - `src/tracecase/agent/engines/db_engine.py` (new)
  - `src/tracecase/agent/engines/journey.py` (new)
  - `tests/test_qa_execution_engines.py` (new)
  - `docs/QA_AGENT_IMPLEMENTATION_ROADMAP.md`
- **Tests Added:**
  - `test_rest_and_graphql_execution_with_extraction_and_schema`
  - `test_openapi_check_generation`
  - `test_multi_db_adapters_sqlite_and_honest_missing_drivers`
  - `test_unified_ui_api_db_ui_journey`
- **Tests Executed & Results:**
  - `.venv/bin/ruff check src/tracecase/agent/engines/ tests/test_qa_execution_engines.py` → All checks passed
  - `.venv/bin/pytest tests/test_qa_execution_engines.py -v` → 4/4 passed (0.12s)
- **Known Limitations:**
  - Live PostgreSQL/MySQL/SQL Server testing requires installing their respective drivers (`psycopg`, `pymysql`, `pyodbc`) and pointing at a live database instance.
- **Remaining Work:**
  - Integrate Phase 7 intelligent healing, failure classification, and auditable repair workflows.

## PHASE 7 — Intelligent Healing and Failure Analysis

- **Status:** Verified
- **Objectives:**
  - Add semantic locator scoring on top of existing `replay.healing.candidate_selectors`.
  - Add failure classification + repair proposal workflow with versioned history, independent validation gating, approval tracking, and rollback.
  - Enforce the invariant that a test is never marked passed merely because a repair was proposed or applied.
- **Implemented Changes:**
  - Added `src/tracecase/agent/healing.py` (`ScoredLocatorCandidate`, `score_locator_candidates`, `RepairProposal`, `RepairHistoryStore`, `analyze_and_propose_repair`).
- **Files Modified / Added:**
  - `src/tracecase/agent/healing.py` (new)
  - `tests/test_qa_healing.py` (new)
  - `docs/QA_AGENT_IMPLEMENTATION_ROADMAP.md`
- **Tests Added:**
  - `test_semantic_locator_scoring_prefers_test_id_and_role`
  - `test_repair_cannot_be_approved_before_validation_and_supports_rollback`
  - `test_non_selector_failure_does_not_propose_selector_repair`
- **Tests Executed & Results:**
  - `.venv/bin/ruff check src/tracecase/agent/healing.py tests/test_qa_healing.py` → All checks passed
  - `.venv/bin/pytest tests/test_qa_healing.py -v` → 3/3 passed (0.12s)
- **Known Limitations:**
  - Screenshot-assisted diagnosis with a local vision-capable model (e.g., `llava`, `qwen2-vl`) can be layered on top once vision endpoints are active.
- **Remaining Work:**
  - Phase 8 reproducible local-model evaluation benchmark.

## PHASE 8 — Build a Genuine Local Model Evaluation System
- **Status:** Not Started

## PHASE 9 — Production Hardening
- **Status:** Not Started
