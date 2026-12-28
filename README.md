<p align="center">
  <img src="docs/assets/banner.jpg" alt="Tracecase — Record once, test everywhere." width="100%" />
</p>

<h1 align="center">Tracecase</h1>

<p align="center">
  <strong>Record once, test everywhere.</strong><br/>
  Turn real browser interactions into structured, replayable QA assets — with screenshots, network logs, accessibility audits, Web Vitals, AI analysis, and multi-framework code generation.
</p>

<p align="center">
  <a href="https://github.com/Ganesh1110/Tracecase/actions/workflows/ci.yml"><img src="https://github.com/Ganesh1110/Tracecase/actions/workflows/ci.yml/badge.svg" alt="CI" /></a>
  <a href="https://github.com/Ganesh1110/Tracecase/releases"><img src="https://img.shields.io/badge/release-v0.3.0--beta.1-indigo.svg" alt="Release v0.3.0-beta.1" /></a>
  <img src="https://img.shields.io/badge/python-3.13%2B-blue.svg" alt="Python 3.13+" />
  <img src="https://img.shields.io/badge/license-MIT-yellow.svg" alt="License: MIT" />
</p>

---

Tracecase comes in two forms:

- **Tracecase Studio** — a local-first web application for recording, replaying, auditing, and managing tests.
- **Tracecase CLI** — a scriptable command-line tool for automation, code generation, MCP integrations, and CI pipelines.

<p align="center">
  <img src="docs/assets/studio-preview.jpg" alt="Tracecase Studio UI Preview" width="100%" />
</p>

---

## Table of Contents

- [Architecture](#architecture)
- [Feature Highlights](#feature-highlights)
  - [Core Recording & Replay](#core-recording--replay)
  - [Quality Audits & Emulation (Phase 1)](#quality-audits--emulation-phase-1)
  - [Multi-Engine & Code Generation (Phase 2)](#multi-engine--code-generation-phase-2)
  - [AI Intelligence, Corpus & MCP](#ai-intelligence-corpus--mcp)
  - [CI Quality Gate & Regression Intelligence](#ci-quality-gate--regression-intelligence)
- [Requirements](#requirements)
- [Installation](#installation)
- [Quick Start: Tracecase Studio](#quick-start-tracecase-studio)
- [Quick Start: CLI](#quick-start-cli)
- [Multi-Engine & Grid APIs](#multi-engine--grid-apis)
- [AI Configuration](#ai-configuration)
- [Output Artifacts](#output-artifacts)
- [Project Structure](#project-structure)
- [Development](#development)
- [Documentation](#documentation)
- [License](#license)

---

## Architecture

<p align="center">
  <img src="docs/assets/architecture.jpg" alt="Tracecase Architecture Diagram" width="100%" />
</p>

---

## Feature Highlights

### Core Recording & Replay
- **Embedded Studio Recorder** — Headless browser streaming directly into Tracecase Studio via low-latency CDP screencast with live URL bar, back/forward/reload, multi-tab support, and JS dialog handling.
- **CLI Headed Recording** — `tracecase record <url>` opens an interactive headed browser with an injected Start/Stop control panel.
- **Strict Password Protection** — Password fields (`type="password"`) are masked (`********`) at capture and never written in plaintext to JSON, Markdown, HTML, or HAR exports.
- **Deterministic Replay & Self-Healing** — Playwright replay with derived DOM/HTTP/console assertions and multi-tier self-healing locators (ID → name → CSS → text → XPath).
- **Visual Regression Diffing** — Pixel-accurate screenshot comparison (`tracecase diff`, `replay --diff`) with threshold gating and diff overlays.
- **Offline Network Mocking** — Export recorded traffic to HAR and replay offline (`--from-har`).

### Quality Audits & Emulation (Phase 1)
- **Geo-Location & Context Emulation** — Override latitude/longitude, accuracy, timezone, locale, user-agent, permissions, and extra headers during recording, replay, exploration, and Studio runs (`src/tracecase/emulation.py`).
- **Localization Matrix Testing** — Execute flows across multiple locales (`en-US`, `fr-FR`, `es-ES`, `de-DE`, `ar-SA`, etc.), capture per-locale screenshots, and verify language switching (`src/tracecase/localization.py`).
- **Offline Accessibility Audits (`axe-core`)** — Bundled `axe.min.js` runs completely offline during replay and autonomous exploration with WCAG violation summaries and severity filtering (`src/tracecase/accessibility.py`).
- **Updated Device & Responsive Presets** — Modern mobile/tablet presets (including **iPhone 18**, **iPhone 16 Pro Max**, **Pixel 8 Pro**, **Galaxy S24 Ultra**, **iPad Pro 11**) and responsive breakpoint matrices (`src/tracecase/device_presets.py`).
- **Web Vitals & Performance Budgets** — Capture LCP, CLS, INP, FCP, TTFB, and resource timings per page/step with pass/fail budget enforcement (`src/tracecase/performance.py`).
- **DevTools Inspector** — Structured snapshots for DOM, cookies, local/session storage, console logs, and filtered network requests (`src/tracecase/devtools.py`).

### Multi-Engine & Code Generation (Phase 2)
- **Selenium WebDriver Adapter (`tracecase[selenium]`)** — Optional adapter supporting local Chrome, Firefox, Microsoft Edge, native macOS Safari (`safaridriver`), and remote WebDriver URLs (`src/tracecase/engines/selenium/adapter.py`).
- **Selenium 4 Grid Support** — Hub `/status` probing (nodes, slots, active sessions), Docker Compose YAML generator, and parallel browser-matrix execution (`src/tracecase/engines/selenium/grid.py`).
- **Playwright Cloud–style Distributed Worker Pool** — Register remote/local `playwright run-server` WebSocket nodes (`ws://` / `wss://`), balance sessions across least-loaded workers, and run parallel matrices (`src/tracecase/engines/playwright/cloud.py`).
- **Extended Browser Channels** — Host discovery and launch profiles for **Opera**, **Yandex**, **macOS Golden Gate** (Safari/WebKit), and **Internet Explorer** (honestly mapped to Edge IE Mode on Windows remote grid nodes) (`src/tracecase/engines/channels.py`).
- **Multi-Framework Code Generation & Runners** (`src/tracecase/codegen/`):
  - **Pytest + Playwright** (`pytest_exporter.py`)
  - **Puppeteer** ESM/CJS + Node.js runner (`puppeteer_exporter.py`)
  - **Cypress** E2E spec (`.cy.js`) + `npx cypress run` runner (`cypress_exporter.py`)
  - **Vitest Browser Mode** (`.browser.test.ts`) + runner (`vitest_exporter.py`)
  - **Taiko** script + `npx taiko` runner (`taiko_exporter.py`)

### AI Intelligence, Corpus & MCP
- **AI QA Analysis** — Assertion suggestions, selector fragility audits, coverage gap insights, workflow risk audits, and failure diagnosis (`src/tracecase/ai/`).
- **Negative Test Mutation** — Generate boundary inputs, SQLi/XSS probes, skipped/repeated actions, and simulated network faults (`src/tracecase/mutation/`).
- **Autonomous Exploration** — Crawl a site, map a navigation graph, collect accessibility & Web Vitals signals, and plan requirements (`src/tracecase/exploration/`).
- **Agent Testing & Assurance** — Evaluate local LLMs, tool-calling bots, guardrails, hallucination checks, and multi-turn flows inside Studio (`AgentTesting.jsx`).
- **SQLite FTS5 Corpus & BM25 Search** — Index and search recorded tests, selectors, URLs, and endpoints (`src/tracecase/index/`).
- **Stdio MCP Server** — Connect your test corpus to Claude Desktop, Cursor, or Antigravity via `tracecase mcp` (`search_testcases`, `get_testcase`, `coverage_report`).

### CI Quality Gate & Regression Intelligence
- Git diff change mapping, impact analysis, risk scoring, and time-budgeted smart regression selection (`src/tracecase/intelligence/`).
- CI quality gate with drift classification and reporters for **Markdown**, **JSON**, **JUnit**, and **SARIF 2.1.0** (`src/tracecase/ci/`).
- Storage inspection and artifact pruning (`tracecase storage`).

---

## Requirements

- **Python 3.13+**
- **Playwright** browser binaries (`playwright install chromium`)
- **Node.js 18+** (optional — only needed to rebuild the Studio UI or run Puppeteer/Cypress/Vitest/Taiko generated tests)
- **Selenium** (optional — `pip install "tracecase[selenium]"`)

---

## Installation

### From Source (Recommended)

```bash
git clone https://github.com/Ganesh1110/Tracecase.git
cd Tracecase

python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate

pip install -e ".[dev]"
playwright install chromium
```

### Optional Selenium Extra

```bash
pip install -e ".[selenium]"
```

### Verify Installation

```bash
tracecase check
tracecase version
tracecase devices
```

---

## Quick Start: Tracecase Studio

```bash
tracecase ui
```

Open **http://127.0.0.1:8000** in your browser.

```bash
tracecase ui --port 8080        # custom port
tracecase ui --no-browser       # do not open browser automatically
tracecase ui --host 0.0.0.0     # expose on local network
```

| Module | What it does |
|--------|--------------|
| **Overview** | Workspace dashboard for tests, runs, and quality signals |
| **Projects / Test Cases / Suites** | Organize, inspect, and replay recorded flows |
| **Browser Recorder** | Embedded live browser recording with device, geo & locale emulation |
| **Test Executions & History** | Run browser matrices and inspect historical outcomes |
| **Visual Regression** | Pixel diffing and baseline comparisons |
| **Autonomous Exploration** | Site crawl with navigation graph, a11y, and Web Vitals |
| **Agent Testing** | Guardrails, hallucination, and tool-calling eval suites |
| **AI Test Assistant & Analysis** | Repository chat, assertions, selector audit, risk analysis |
| **Negative Test Generation** | Boundary, injection, and network-fault variations |
| **Code Generator** | Export Pytest, Puppeteer, Cypress, Vitest, or Taiko tests |
| **CI Quality Gate & Smart Regression** | Drift classification, gate status, and prioritized selection |
| **Network & DevTools Inspector** | Inspect network, console, DOM, cookies, and storage |
| **MCP Integrations & Settings** | Corpus MCP setup, AI provider config, and themes |

---

## Quick Start: CLI

```bash
# Record a flow
tracecase record https://example.com -o ./recordings/demo

# Replay with self-healing and visual diff
tracecase replay ./recordings/demo/testcase.json --headed --heal --diff

# Generate standalone pytest + Playwright test
tracecase codegen ./recordings/demo/testcase.json -o ./tests/test_demo.py

# Analyze with heuristics (or add --ai for Ollama / OpenAI-compatible)
tracecase analyze ./recordings/demo/testcase.json

# Generate negative test mutations
tracecase mutate ./recordings/demo/testcase.json -o ./mutations/

# Index & search corpus
tracecase index ./recordings/
tracecase search "login"

# Start MCP server for AI coding agents
tracecase mcp

# Run CI quality gate
tracecase ci --base origin/main --budget 180s --gate standard
```

### Multi-Framework Codegen (Python API)

```python
from pathlib import Path
from tracecase.models import TestCase
from tracecase.codegen import (
    PytestExporter,
    PuppeteerExporter,
    CypressExporter,
    VitestBrowserExporter,
    TaikoExporter,
)

tc = TestCase.model_validate_json(Path("recordings/demo/testcase.json").read_text())

PytestExporter().export(tc, Path("out/test_demo.py"))
PuppeteerExporter().export(tc, Path("out/demo.mjs"))
CypressExporter().export(tc, Path("out/demo.cy.js"))
VitestBrowserExporter().export(tc, Path("out/demo.browser.test.ts"))
TaikoExporter().export(tc, Path("out/demo.js"))
```

---

## Multi-Engine & Grid APIs

When Tracecase Studio is running (`http://127.0.0.1:8000`):

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/api/engines/capabilities` | Host-verified readiness for Playwright, Selenium, and Appium |
| `GET` | `/api/engines/channels` | Extended browser channels (Opera, Yandex, Golden Gate, IE Mode) |
| `GET` | `/api/engines/selenium/grid/status?hub_url=...` | Probe Selenium 4 Grid hub nodes, slots & active sessions |
| `GET` | `/api/engines/selenium/grid/compose` | Generate Docker Compose YAML for a local Selenium Grid |
| `POST` | `/api/testcases/{id}/selenium-grid` | Run a TestCase across browsers on a Selenium Grid hub |
| `GET` | `/api/engines/playwright/cloud/nodes` | List registered Playwright WebSocket worker nodes |
| `POST` | `/api/engines/playwright/cloud/nodes` | Register a remote/local `playwright run-server` node |
| `DELETE` | `/api/engines/playwright/cloud/nodes/{node_id}` | Remove a Playwright worker node |
| `GET` | `/api/devices/presets` | Mobile/tablet emulation presets & responsive breakpoints |
| `GET` | `/api/locales/matrix` | Available localization matrix profiles |
| `POST` | `/api/testcases/{id}/accessibility` | Run offline `axe-core` audit |
| `POST` | `/api/testcases/{id}/performance` | Capture Web Vitals & check performance budgets |
| `POST` | `/api/testcases/{id}/locales` | Run multi-locale matrix & verify language switching |

---

## AI Configuration

AI features are optional. Heuristic analysis, replay, search, accessibility, Web Vitals, visual diffing, and code generation work fully offline.

Configure in **Settings → AI Intelligence Provider**:

| Provider | Use case | Default endpoint | Default model |
|----------|----------|------------------|---------------|
| `openai` | Hosted or local OpenAI-compatible (vLLM, LM Studio, llama.cpp) | `http://127.0.0.1:8000/v1` | `default` |
| `ollama` | Local Ollama server | `http://127.0.0.1:11434` | `llama3` |
| `null` | Deterministic heuristics only | — | — |

---

## Output Artifacts

```text
output/
├── screenshots/
│   ├── 001_click_login-button.png
│   └── 002_input_email-field.png
├── testcase.json    # Machine-readable test case
├── testcase.md      # Markdown documentation
├── testcase.html    # Self-contained visual report
└── devtools.json    # Optional DOM, storage, cookies, console & network snapshot
```

---

## Project Structure

```text
Tracecase/
├── src/tracecase/
│   ├── cli.py              # Typer CLI commands
│   ├── recorder.py         # Recording session orchestration
│   ├── emulation.py        # Geo, timezone, locale & device emulation
│   ├── localization.py     # Multi-locale matrix & language verification
│   ├── accessibility.py    # Offline axe-core audits
│   ├── performance.py      # Web Vitals & budget evaluation
│   ├── devtools.py         # DevTools inspector & snapshots
│   ├── device_presets.py   # Mobile/desktop & breakpoint presets
│   ├── vendor/axe.min.js   # Bundled axe-core runtime
│   ├── engines/
│   │   ├── playwright/     # Operational Playwright adapter & Cloud WS pool
│   │   ├── selenium/       # Selenium WebDriver adapter & Grid hub runner
│   │   ├── appium/         # Appium capability profile (planned)
│   │   └── channels.py     # Opera, Yandex, Golden Gate & Edge IE Mode
│   ├── codegen/            # Pytest, Puppeteer, Cypress, Vitest & Taiko exporters
│   ├── replay/             # Replay, assertions, self-healing, HAR & visual diff
│   ├── ai/                 # Heuristic & LLM flow analysis
│   ├── mutation/           # Negative & edge-case test synthesis
│   ├── exploration/        # Autonomous site crawling & navigation graph
│   ├── intelligence/       # Git change impact, risk scoring & selection
│   ├── ci/                 # Quality gate, drift & SARIF/JUnit/MD/JSON reporters
│   ├── index/              # SQLite FTS5 corpus store & BM25 search
│   ├── mcp/                # Stdio Model Context Protocol server
│   ├── streaming/          # CDP screencast & interactive Studio recorder
│   └── ui/                 # FastAPI backend & prebuilt Studio frontend
├── frontend/               # React + Vite source for Tracecase Studio
├── docs/                   # Guides, specs & README visual assets
└── tests/                  # Unit, Studio, and real-browser integration tests
```

---

## Development

```bash
# Run tests
.venv/bin/pytest tests/test_phase1_core.py tests/test_phase1_studio.py tests/test_phase1_browser_integration.py -v
.venv/bin/pytest tests/test_selenium_adapter.py tests/test_selenium_grid.py tests/test_engine_registry.py tests/test_playwright_cloud.py tests/test_extended_channels.py -v
.venv/bin/pytest tests/test_puppeteer_codegen.py tests/test_cypress_codegen.py tests/test_vitest_codegen.py tests/test_taiko_codegen.py -v

# Lint & format
.venv/bin/ruff check src/ tests/
.venv/bin/ruff format src/ tests/

# Frontend dev & build
cd frontend && npm install && npm run build
```

---

## Documentation

- [Comprehensive User Guide](docs/USER_GUIDE.md)
- [QA Demo Guide](docs/DEMO_GUIDE.md)
- [Studio End-to-End Flows](docs/STUDIO_END_TO_END_FLOWS.md)
- [Changelog](CHANGELOG.md)

---

## License

MIT License. See [LICENSE](LICENSE) for details.
