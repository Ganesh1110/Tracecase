# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.3.0-beta.2] - 2026-12-29

### Added
- **Phase 3 — Visual Testing & Smart Execution**:
  - SmartUI visual diff upgrades: rectangular ignore/mask regions, DOM-aware snapshot diffs, baseline approval workflow (`pending` / `approved` / `rejected`), and interactive side-by-side comparison slider in Studio (`src/tracecase/replay/visual.py`, `VisualRegression.jsx`).
  - HyperExecute-style smart sharding (`auto_split_shards` via LPT bin-packing), retry policies, and concurrent `MatrixOrchestrator` (`src/tracecase/ci/orchestrator.py`).
  - Integrations Hub with secret-redacted config and outbound connectors for Slack, Jira, Linear, GitHub PR checks, and GitLab commit statuses (`src/tracecase/integrations/`).
- **Phase 8 — Local Model QA Benchmark & Autonomous Agent Studio**:
  - Real local-model benchmark harness covering tool selection, argument schema validation, planning, evidence grounding, failure recovery, p50/p95 latency, and peak RSS (`src/tracecase/agent/benchmark.py`).
  - Integrated `/api/agent/*` endpoints (tasks, approval/resume, cancel, knowledge search/reindex, API/DB/journey engines, repair lifecycle, benchmarks) and **Autonomous Tasks** tab in `AgentTesting.jsx`.
  - Compact Pydantic tool parameter schemas with required markers and numeric `min`/`max` bounds injected into agent and benchmark prompts.
  - Workspace-scoped corpus reindexing endpoint (`POST /api/agent/knowledge/reindex`) with explicit `project_id` and `environment` provenance.
- **Internal QA Release Security & Stability**:
  - Scoped CORS defaults to loopback origins (configurable via `TRACECASE_ALLOWED_ORIGINS`) and added opt-in constant-time `TRACECASE_API_TOKEN` middleware for shared internal QA deployments.
  - Local-Only enforcement hardened across all inference entry points with redirect validation, DNS rebinding IP pinning, and cloud metadata endpoint blocking.
  - Conservative `legacy_unverified` classification for historical evaluations and legacy corpus migration quarantine.
  - Crash-safe approval execution state tracking (`approved -> executing -> succeeded/failed`) with `idempotency_key` propagation.
  - Operation-level approval policies for mutating HTTP requests (`POST`/`PUT`/`PATCH`/`DELETE`), sensitive SQL reads, and destructive browser actions.

### Fixed
- Missing `Download` icon import causing crash on `/testcases/:id` **Code (Export)** tab.
- Sidebar collapsed width (`w-18` -> `w-16`), auto-collapse below `1024px`, dynamic `aria-label`, and `Auto Exploration` label truncation.
- Responsive overflow fixes on Overview (`/`), Agent Assurance (`/agent-testing`), AI Assistant (`/ai-assistant`), Visual Diff (`/visual-diff`), Network Inspector (`/network`), and Settings (`/settings`).
- Guarded `import resource` in `src/tracecase/telemetry.py` for Windows compatibility.
- Updated default seed model tag from `llama3:8b` to `llama3.1:8b`.

### Verified
- **23/23 Studio routes** passed live interactive browser E2E (`0` console errors, `0` HTTP >= 400 errors).
- Live **Phase 8 benchmark** passed **7/7 (100.0%)** on real local Ollama `llama3.1:8b` (`P50: 5,124.9 ms`, `P95: 12,088.5 ms`, `RSS: 58.5 MB`).
- Live autonomous QA loop completed `inspect_application -> search_test_corpus -> complete` end-to-end.

## [0.3.0-beta.1] - 2026-12-28

### Added
- **Phase 1 — Core Browser & Page Testing**:
  - Geo-location, timezone, locale, and device emulation (`src/tracecase/emulation.py`).
  - Multi-locale localization matrix execution and language verification (`src/tracecase/localization.py`).
  - Offline `axe-core` accessibility audits (`src/tracecase/accessibility.py`, `src/tracecase/vendor/axe.min.js`).
  - Updated mobile/desktop device presets (incl. iPhone 18) and responsive breakpoints (`src/tracecase/device_presets.py`).
  - Web Vitals capture and performance budget evaluation (`src/tracecase/performance.py`).
  - DevTools snapshot and inspector (`src/tracecase/devtools.py`).
- **Phase 2 — Multi-Engine & Codegen Expansion**:
  - Optional Selenium WebDriver adapter (`tracecase[selenium]`) supporting Chrome, Firefox, Edge, native macOS Safari (`safaridriver`), and remote Grid URLs.
  - Selenium 4 Grid status probing, Docker Compose generator, and parallel browser matrix runner + Studio API endpoints.
  - Puppeteer, Cypress, Vitest Browser Mode, and Taiko code generators & runners.
  - Playwright Cloud–style distributed WebSocket worker pool and Studio API endpoints.
  - Extended browser channel profiles (Opera, Yandex, macOS Golden Gate, IE Mode via Edge on Windows Grid).

## [0.2.0] - 2026-11-18

### Added
- **Replay & Self-Healing Engine (`tracecase replay`)**:
  - Deterministic replay of recorded browser test cases with Playwright.
  - Automatic assertion derivation from captured DOM state, HTTP statuses, and console output.
  - Multi-tier self-healing locators that automatically recover from UI selector drift (ID -> Name -> CSS -> Text -> XPath).
  - HAR network mocking and recording with `--mock-har` and `--update-har`.
  - Replay execution reports in JSON (`--json-out`) and formatted terminal tables.
- **Standalone Pytest Codegen (`tracecase codegen`)**:
  - Export recorded sessions directly into standalone `pytest-playwright` test scripts.
  - Clean async Python code generation with Playwright locators, actions, and assertions.
  - Configurable module headers, timeouts, and fixture setup.
- **Local AI & Heuristic Flow Analysis (`tracecase analyze`)**:
  - Offline heuristic rule engine detecting broken user flows, unasserted actions, and form validation gaps.
  - Local AI provider support for Ollama, LM Studio, and OpenAI-compatible local LLM endpoints.
  - Actionable recommendations and bug risk scoring for QA engineers.
- **Corpus Store, Search & Analytics (`tracecase index`, `search`, `coverage`)**:
  - SQLite FTS5-backed indexed corpus store for high-speed full-text search across all recorded sessions.
  - BM25 ranked search across selectors, actions, URLs, and text descriptions.
  - URL and selector coverage analytics to pinpoint untested user pathways.
- **Local Model Context Protocol Server (`tracecase mcp`)**:
  - Stdio-based JSON-RPC 2.0 MCP server for AI coding assistants (Claude Desktop, Cursor, Antigravity).
  - Tools exposed: `search_testcases` and `get_coverage`.
- **Visual Regression Testing (`tracecase diff`, `tracecase replay --diff`)**:
  - Pixel-by-pixel and threshold-based image comparison using Pillow.
  - Automated diff heatmap overlay generation highlighting UI shifts and regressions.
  - Native integration with replay via `--diff`, `--diff-threshold`, and `--diff-fail`.
- **Automated Negative Flow Generator (`tracecase mutate`)**:
  - Systematic mutation engine creating negative and edge-case test suites from recorded baseline sessions.
  - Strategies for boundary input injection (SQLi, XSS, Unicode, buffer overflows), action reordering/dropping, and network fault simulation (500, 403, 429 errors, artificial latency).
- **Multi-Tab & Pop-up Handling**:
  - Automatic tracking of multi-window and pop-up events during recording with `page_id`.
  - Seamless multi-page context management and popup synchronization in the replay engine.
  - Full backwards compatibility with single-page test cases (`page_id=None`).

### Changed
- Refactored `Step` model with optional `page_id` field.
- Refactored `BrowserManager` to expose underlying `BrowserContext` for multi-page event handling.
- Upgraded project CLI with Typer subcommands for replay, codegen, analysis, indexing, search, diffing, and mutations.

---

## [0.1.0] - 2026-11-18

### Added
- Initial release of Tracecase.
- Browser recording with Playwright (`tracecase record`).
- Automatic screenshot capture on user interactions.
- Network request and response monitoring.
- Console error and page error recording.
- Multi-format test case export (JSON, Markdown, HTML).
- Interactive element metadata extraction (ARIA, CSS, XPath, bounding box).
