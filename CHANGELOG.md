# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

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
