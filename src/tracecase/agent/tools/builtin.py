"""Built-in typed QA tools wrapping Tracecase's existing engines.

All tools use strict Pydantic input/output schemas, explicit permissions, and
zero unrestricted shell execution. Browser/page/API outputs are tagged as
``untrusted_output=True`` so downstream agent prompts treat them as data only.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from typing import Any, Literal

import httpx
from pydantic import BaseModel, Field

from tracecase.agent.tools.models import ToolExecutionContext, ToolPermission
from tracecase.agent.tools.registry import QATool, QAToolRegistry

# ---------------------------------------------------------------------------
# Generic & Shared Schemas
# ---------------------------------------------------------------------------


class GenericStatusOutput(BaseModel):
    ok: bool = True
    message: str = ""
    data: dict[str, Any] = Field(default_factory=dict)


# 1. Inspect Application
class InspectApplicationInput(BaseModel):
    target_url: str | None = None
    include_engines: bool = True


class InspectApplicationOutput(BaseModel):
    project_id: str
    engines: dict[str, Any] = Field(default_factory=dict)
    corpus_summary: dict[str, Any] = Field(default_factory=dict)
    target_url: str | None = None


async def _inspect_application(inp: BaseModel, ctx: ToolExecutionContext) -> BaseModel:
    assert isinstance(inp, InspectApplicationInput)
    engines: dict[str, Any] = {}
    if inp.include_engines:
        from tracecase.engines.registry import get_engine_registry

        host_caps = await get_engine_registry().get_host_capabilities()
        engines = {
            eid: {"operational": prof.is_operational, "roadmap_phase": prof.roadmap_phase}
            for eid, prof in host_caps.engines.items()
        }
    corpus_summary: dict[str, Any] = {}
    try:
        from tracecase.index.search import get_coverage_report
        from tracecase.index.store import DEFAULT_DB_PATH

        db_path = Path(ctx.metadata.get("corpus_db", DEFAULT_DB_PATH))
        if db_path.exists():
            corpus_summary = get_coverage_report(db_path)
    except Exception as exc:
        corpus_summary = {"error": str(exc)}
    return InspectApplicationOutput(
        project_id=ctx.project_id,
        engines=engines,
        corpus_summary=corpus_summary,
        target_url=inp.target_url,
    )


# 2. Start Browser Exploration
class StartExplorationInput(BaseModel):
    start_url: str
    max_depth: int = Field(default=2, ge=1, le=5)
    max_pages: int = Field(default=5, ge=1, le=50)
    headless: bool = True


class StartExplorationOutput(BaseModel):
    exploration_id: str | None = None
    status: str
    pages_discovered: int = 0
    routes: list[str] = Field(default_factory=list)


async def _start_browser_exploration(inp: BaseModel, ctx: ToolExecutionContext) -> BaseModel:
    assert isinstance(inp, StartExplorationInput)
    explorer = ctx.metadata.get("explorer")
    if explorer is not None:
        res = await explorer(inp)
        return StartExplorationOutput.model_validate(res)
    from tracecase.exploration.models import ExplorationConfig
    from tracecase.exploration.worker import ExplorationWorker

    out_dir = Path(ctx.metadata.get("artifact_dir", "./recordings/agent_exploration"))
    out_dir.mkdir(parents=True, exist_ok=True)
    cfg = ExplorationConfig(
        start_url=inp.start_url,
        max_depth=inp.max_depth,
        max_pages=inp.max_pages,
        headless=inp.headless,
    )
    worker = ExplorationWorker(exploration_id=f"exp_{ctx.run_id}", config=cfg, artifact_dir=out_dir)
    graph = await worker.run()
    return StartExplorationOutput(
        exploration_id=graph.exploration_id,
        status="completed",
        pages_discovered=len(graph.nodes),
        routes=list(graph.nodes.keys()),
    )


# 3. Inspect Current Page
class InspectPageInput(BaseModel):
    include_dom_summary: bool = True


class InspectPageOutput(BaseModel):
    url: str = ""
    title: str = ""
    dom_summary: str = ""


async def _inspect_current_page(inp: BaseModel, ctx: ToolExecutionContext) -> BaseModel:
    assert isinstance(inp, InspectPageInput)
    session = ctx.metadata.get("active_session")
    if session is None:
        raise RuntimeError("No active browser session attached to tool context.")
    url = await session.get_url() if hasattr(session, "get_url") else ""
    title = await session.get_title() if hasattr(session, "get_title") else ""
    dom_summary = ""
    if inp.include_dom_summary and hasattr(session, "execute_script"):
        dom_summary = str(await session.execute_script("return document.body?.innerText?.slice(0, 2000) || '';"))
    return InspectPageOutput(url=url, title=title, dom_summary=dom_summary)


# 4. Find UI Elements
class FindElementsInput(BaseModel):
    selector: str
    limit: int = Field(default=10, ge=1, le=50)


class FindElementsOutput(BaseModel):
    selector: str
    count: int = 0
    elements: list[dict[str, Any]] = Field(default_factory=list)


async def _find_ui_elements(inp: BaseModel, ctx: ToolExecutionContext) -> BaseModel:
    assert isinstance(inp, FindElementsInput)
    session = ctx.metadata.get("active_session")
    if session is None:
        raise RuntimeError("No active browser session attached to tool context.")
    finder = ctx.metadata.get("element_finder")
    if finder is not None:
        elements = await finder(inp.selector, inp.limit)
        return FindElementsOutput(selector=inp.selector, count=len(elements), elements=elements)
    return FindElementsOutput(selector=inp.selector, count=0, elements=[])


# 5. Capture Screenshot
class CaptureScreenshotInput(BaseModel):
    label: str = "agent_step"


class CaptureScreenshotOutput(BaseModel):
    path: str
    bytes_size: int = 0


async def _capture_screenshot(inp: BaseModel, ctx: ToolExecutionContext) -> BaseModel:
    assert isinstance(inp, CaptureScreenshotInput)
    session = ctx.metadata.get("active_session")
    if session is None:
        raise RuntimeError("No active browser session attached to tool context.")
    out_dir = Path(ctx.metadata.get("artifact_dir", "./recordings/agent_artifacts"))
    safe_label = re.sub(r"[^a-zA-Z0-9_-]+", "_", inp.label).strip("_") or "step"
    shot_path = out_dir / f"{safe_label}.png"
    raw = await session.take_screenshot(shot_path)
    return CaptureScreenshotOutput(path=str(shot_path), bytes_size=len(raw))


# 6. Execute Browser Action
class BrowserActionInput(BaseModel):
    action: Literal["navigate", "click", "fill", "press", "select", "wait"]
    selector: str | None = None
    value: str | None = None
    url: str | None = None


class BrowserActionOutput(BaseModel):
    action: str
    succeeded: bool
    detail: str = ""


async def _execute_browser_action(inp: BaseModel, ctx: ToolExecutionContext) -> BaseModel:
    assert isinstance(inp, BrowserActionInput)
    runner = ctx.metadata.get("browser_action_runner")
    if runner is not None:
        res = await runner(inp)
        return BrowserActionOutput.model_validate(res)
    session = ctx.metadata.get("active_session")
    if session is None:
        raise RuntimeError("No active browser session attached to tool context.")
    if inp.action == "navigate" and inp.url:
        await session.navigate(inp.url)
        return BrowserActionOutput(action=inp.action, succeeded=True, detail=f"Navigated to {inp.url}")
    raise RuntimeError(f"Browser action '{inp.action}' requires an attached browser_action_runner.")


# 7. Run Existing Testcase
class RunTestcaseInput(BaseModel):
    testcase_id: str
    browser: str = "chromium"
    headless: bool = True
    heal: bool = True


class RunTestcaseOutput(BaseModel):
    testcase_id: str
    status: str
    exit_code: int
    summary: dict[str, Any] = Field(default_factory=dict)


async def _run_existing_testcase(inp: BaseModel, ctx: ToolExecutionContext) -> BaseModel:
    assert isinstance(inp, RunTestcaseInput)
    runner = ctx.metadata.get("testcase_runner")
    if runner is not None:
        res = await runner(inp)
        return RunTestcaseOutput.model_validate(res)
    from tracecase.replay.engine import ReplayEngine
    from tracecase.ui.service import resolve_testcase_file

    path, testcase = resolve_testcase_file(inp.testcase_id)
    if testcase is None:
        raise FileNotFoundError(f"Test case '{inp.testcase_id}' not found.")
    engine = ReplayEngine(testcase, browser_type=inp.browser, headless=inp.headless, heal=inp.heal)
    result = await engine.run()
    return RunTestcaseOutput(
        testcase_id=testcase.id,
        status=result.status,
        exit_code=result.exit_code,
        summary={"path": str(path) if path else None, "steps": len(result.steps)},
    )


# 8. Generate Test Draft
class GenerateTestDraftInput(BaseModel):
    name: str
    start_url: str
    steps: list[dict[str, Any]] = Field(default_factory=list)


class GenerateTestDraftOutput(BaseModel):
    name: str
    start_url: str
    step_count: int
    draft: dict[str, Any] = Field(default_factory=dict)


async def _generate_test_draft(inp: BaseModel, _ctx: ToolExecutionContext) -> BaseModel:
    assert isinstance(inp, GenerateTestDraftInput)
    draft = {
        "name": inp.name,
        "start_url": inp.start_url,
        "steps": inp.steps,
        "requires_review": True,
    }
    return GenerateTestDraftOutput(
        name=inp.name,
        start_url=inp.start_url,
        step_count=len(inp.steps),
        draft=draft,
    )


# 9. Validate Test Draft
class ValidateTestDraftInput(BaseModel):
    draft: dict[str, Any]


class ValidateTestDraftOutput(BaseModel):
    valid: bool
    issues: list[str] = Field(default_factory=list)


async def _validate_test_draft(inp: BaseModel, _ctx: ToolExecutionContext) -> BaseModel:
    assert isinstance(inp, ValidateTestDraftInput)
    issues: list[str] = []
    if not inp.draft.get("name"):
        issues.append("Draft is missing 'name'.")
    if not str(inp.draft.get("start_url") or "").startswith(("http://", "https://")):
        issues.append("Draft 'start_url' must start with http:// or https://.")
    steps = inp.draft.get("steps")
    if not isinstance(steps, list) or not steps:
        issues.append("Draft must contain at least one step.")
    return ValidateTestDraftOutput(valid=len(issues) == 0, issues=issues)


# 10. Inspect Network Activity
class InspectNetworkInput(BaseModel):
    url_contains: str | None = None
    limit: int = Field(default=25, ge=1, le=200)


class InspectNetworkOutput(BaseModel):
    entries: list[dict[str, Any]] = Field(default_factory=list)
    total: int = 0


async def _inspect_network_activity(inp: BaseModel, ctx: ToolExecutionContext) -> BaseModel:
    assert isinstance(inp, InspectNetworkInput)
    raw_entries = ctx.metadata.get("network_entries") or []
    filtered = [
        e for e in raw_entries if not inp.url_contains or inp.url_contains in str(e.get("url", ""))
    ]
    return InspectNetworkOutput(entries=filtered[: inp.limit], total=len(filtered))


# 11. Execute API Request
class APIRequestInput(BaseModel):
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"] = "GET"
    url: str
    headers: dict[str, str] = Field(default_factory=dict)
    json_body: dict[str, Any] | list[Any] | None = None
    timeout_s: float = Field(default=15.0, gt=0.0, le=60.0)


class APIRequestOutput(BaseModel):
    status_code: int
    headers: dict[str, str] = Field(default_factory=dict)
    body_text: str = ""
    json_body: Any = None


async def _execute_api_request(inp: BaseModel, _ctx: ToolExecutionContext) -> BaseModel:
    assert isinstance(inp, APIRequestInput)
    if not inp.url.startswith(("http://", "https://")):
        raise ValueError("API request URL must start with http:// or https://.")
    async with httpx.AsyncClient(timeout=inp.timeout_s) as client:
        resp = await client.request(
            inp.method,
            inp.url,
            headers=inp.headers,
            json=inp.json_body,
        )
    parsed_json: Any = None
    try:
        parsed_json = resp.json()
    except Exception:
        parsed_json = None
    return APIRequestOutput(
        status_code=resp.status_code,
        headers=dict(resp.headers),
        body_text=resp.text[:4000],
        json_body=parsed_json,
    )


# 12. Validate API Response
class ValidateAPIResponseInput(BaseModel):
    status_code: int
    expected_status: int
    json_body: dict[str, Any] | None = None
    required_keys: list[str] = Field(default_factory=list)


class ValidateAPIResponseOutput(BaseModel):
    passed: bool
    failures: list[str] = Field(default_factory=list)


async def _validate_api_response(inp: BaseModel, _ctx: ToolExecutionContext) -> BaseModel:
    assert isinstance(inp, ValidateAPIResponseInput)
    failures: list[str] = []
    if inp.status_code != inp.expected_status:
        failures.append(f"Expected status {inp.expected_status}, got {inp.status_code}.")
    if inp.required_keys:
        if not isinstance(inp.json_body, dict):
            failures.append("Expected JSON object body to verify required_keys.")
        else:
            for key in inp.required_keys:
                if key not in inp.json_body:
                    failures.append(f"Missing required JSON key: '{key}'.")
    return ValidateAPIResponseOutput(passed=len(failures) == 0, failures=failures)


# 13. Execute Approved Read-Only Database Assertion (SQLite built-in)
_SENSITIVE_SQL_RE = re.compile(
    r"\b(password|passwd|pwd|secret|token|api_?key|credential|ssn|credit_?card|card_?number|cvv|billing|auth_?token|session_?token|private_?key|password_?hash)\b",
    re.IGNORECASE,
)

_DESTRUCTIVE_BROWSER_RE = re.compile(
    r"\b(delete|remove|destroy|drop|reset|submit|pay|checkout|purchase|confirm|admin|role|password|secret)\b",
    re.IGNORECASE,
)


def _browser_action_requires_approval(args: dict[str, Any]) -> bool:
    action = str(args.get("action") or "").lower()
    if action in ("wait", "navigate"):
        return False
    blob = f"{args.get('selector') or ''} {args.get('value') or ''}"
    return bool(_DESTRUCTIVE_BROWSER_RE.search(blob))


def _db_assertion_requires_approval(args: dict[str, Any]) -> bool:
    return bool(_SENSITIVE_SQL_RE.search(str(args.get("sql") or "")))
_FORBIDDEN_SQL_RE = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|TRUNCATE|ATTACH|DETACH|PRAGMA|REPLACE|VACUUM)\b",
    re.IGNORECASE,
)


class DBAssertionInput(BaseModel):
    db_path: str
    sql: str
    max_rows: int = Field(default=20, ge=1, le=200)


class DBAssertionOutput(BaseModel):
    row_count: int
    rows: list[dict[str, Any]] = Field(default_factory=list)


async def _execute_db_assertion(inp: BaseModel, _ctx: ToolExecutionContext) -> BaseModel:
    assert isinstance(inp, DBAssertionInput)
    from tracecase.agent.engines.db_engine import validate_readonly_sql

    query = validate_readonly_sql(inp.sql)

    db_file = Path(inp.db_path).resolve()
    if not db_file.exists():
        raise FileNotFoundError(f"SQLite database not found: {db_file}")

    conn = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(query).fetchmany(inp.max_rows)
        return DBAssertionOutput(
            row_count=len(rows),
            rows=[dict(r) for r in rows],
        )
    finally:
        conn.close()


# 14. Search Test Corpus
class SearchCorpusInput(BaseModel):
    query: str
    limit: int = Field(default=10, ge=1, le=50)


class SearchCorpusOutput(BaseModel):
    query: str
    hits: list[dict[str, Any]] = Field(default_factory=list)


async def _search_test_corpus(inp: BaseModel, ctx: ToolExecutionContext) -> BaseModel:
    assert isinstance(inp, SearchCorpusInput)
    from tracecase.index.search import search_testcases
    from tracecase.index.store import DEFAULT_DB_PATH

    db_path = Path(ctx.metadata.get("corpus_db", DEFAULT_DB_PATH))
    if not db_path.exists():
        return SearchCorpusOutput(query=inp.query, hits=[])
    hits = search_testcases(inp.query, limit=inp.limit, db_path=db_path)
    return SearchCorpusOutput(query=inp.query, hits=hits)


# 15. Retrieve Execution Report
class RetrieveReportInput(BaseModel):
    run_id: str


class RetrieveReportOutput(BaseModel):
    found: bool
    run_id: str
    report: dict[str, Any] | None = None


async def _retrieve_execution_report(inp: BaseModel, ctx: ToolExecutionContext) -> BaseModel:
    assert isinstance(inp, RetrieveReportInput)
    from tracecase.ui.db import get_execution_run

    db_path = ctx.metadata.get("studio_db")
    report = get_execution_run(inp.run_id, db_path=db_path)
    return RetrieveReportOutput(found=report is not None, run_id=inp.run_id, report=report)


# 16. Analyze Failed Execution
class AnalyzeFailureInput(BaseModel):
    error_message: str
    step_description: str = ""
    selector: str | None = None


class AnalyzeFailureOutput(BaseModel):
    category: str
    likely_cause: str
    recommended_action: str


async def _analyze_failed_execution(inp: BaseModel, _ctx: ToolExecutionContext) -> BaseModel:
    assert isinstance(inp, AnalyzeFailureInput)
    err_lower = inp.error_message.lower()
    if any(k in err_lower for k in ("timeout", "locator", "not found", "unable to locate", "strict mode")):
        return AnalyzeFailureOutput(
            category="selector_drift",
            likely_cause="Target element selector may have changed or took longer to appear.",
            recommended_action="Run self-healing locator candidates and verify DOM snapshot.",
        )
    if any(k in err_lower for k in ("500", "502", "503", "connection refused", "net::err")):
        return AnalyzeFailureOutput(
            category="environment_or_backend",
            likely_cause="Application server or network dependency returned an error.",
            recommended_action="Inspect network logs and confirm target environment health.",
        )
    if any(k in err_lower for k in ("assert", "expected", "mismatch")):
        return AnalyzeFailureOutput(
            category="assertion_failure",
            likely_cause="Observed application state did not match expected criteria.",
            recommended_action="Compare actual vs expected values before proposing any repair.",
        )
    return AnalyzeFailureOutput(
        category="unknown",
        likely_cause="Failure did not match a known deterministic signature.",
        recommended_action="Inspect execution screenshot, console logs, and network trace.",
    )


def create_default_tool_registry() -> QAToolRegistry:
    """Instantiate a QAToolRegistry populated with Tracecase's typed QA tools."""
    registry = QAToolRegistry()
    tools = [
        QATool(
            name="inspect_application",
            description="Inspect project engines, readiness, and existing corpus coverage.",
            input_schema=InspectApplicationInput,
            output_schema=InspectApplicationOutput,
            handler=_inspect_application,
            permission=ToolPermission.READ_ONLY,
        ),
        QATool(
            name="start_browser_exploration",
            description="Crawl an application URL and build a navigation graph.",
            input_schema=StartExplorationInput,
            output_schema=StartExplorationOutput,
            handler=_start_browser_exploration,
            permission=ToolPermission.BROWSER_ACTION,
            timeout_s=120.0,
            untrusted_output=True,
        ),
        QATool(
            name="inspect_current_page",
            description="Read URL, title, and bounded text summary of the active browser page.",
            input_schema=InspectPageInput,
            output_schema=InspectPageOutput,
            handler=_inspect_current_page,
            permission=ToolPermission.READ_ONLY,
            untrusted_output=True,
        ),
        QATool(
            name="find_ui_elements",
            description="Locate UI elements matching a CSS selector on the active page.",
            input_schema=FindElementsInput,
            output_schema=FindElementsOutput,
            handler=_find_ui_elements,
            permission=ToolPermission.READ_ONLY,
            untrusted_output=True,
        ),
        QATool(
            name="capture_screenshot",
            description="Capture a screenshot of the active browser viewport.",
            input_schema=CaptureScreenshotInput,
            output_schema=CaptureScreenshotOutput,
            handler=_capture_screenshot,
            permission=ToolPermission.WRITE_ARTIFACT,
        ),
        QATool(
            name="execute_browser_action",
            description="Execute a deterministic browser action (navigate, click, fill, press, select, wait).",
            input_schema=BrowserActionInput,
            output_schema=BrowserActionOutput,
            handler=_execute_browser_action,
            permission=ToolPermission.BROWSER_ACTION,
            untrusted_output=True,
            requires_approval_when=_browser_action_requires_approval,
        ),
        QATool(
            name="run_existing_testcase",
            description="Replay an existing recorded Tracecase test case.",
            input_schema=RunTestcaseInput,
            output_schema=RunTestcaseOutput,
            handler=_run_existing_testcase,
            permission=ToolPermission.BROWSER_ACTION,
            timeout_s=120.0,
            untrusted_output=True,
        ),
        QATool(
            name="generate_test_draft",
            description="Construct a structured test case draft requiring human/validation review.",
            input_schema=GenerateTestDraftInput,
            output_schema=GenerateTestDraftOutput,
            handler=_generate_test_draft,
            permission=ToolPermission.WRITE_ARTIFACT,
        ),
        QATool(
            name="validate_test_draft",
            description="Validate structure and required fields of a generated test draft.",
            input_schema=ValidateTestDraftInput,
            output_schema=ValidateTestDraftOutput,
            handler=_validate_test_draft,
            permission=ToolPermission.READ_ONLY,
        ),
        QATool(
            name="inspect_network_activity",
            description="Inspect captured HTTP requests and responses from the session.",
            input_schema=InspectNetworkInput,
            output_schema=InspectNetworkOutput,
            handler=_inspect_network_activity,
            permission=ToolPermission.READ_ONLY,
            untrusted_output=True,
        ),
        QATool(
            name="execute_api_request",
            description="Execute an HTTP API request against the application under test.",
            input_schema=APIRequestInput,
            output_schema=APIRequestOutput,
            handler=_execute_api_request,
            permission=ToolPermission.NETWORK_REQUEST,
            untrusted_output=True,
            requires_approval_when=lambda args: str(args.get("method", "GET")).upper()
            in ("POST", "PUT", "PATCH", "DELETE"),
        ),
        QATool(
            name="validate_api_response",
            description="Verify HTTP status code and required JSON keys on an API response.",
            input_schema=ValidateAPIResponseInput,
            output_schema=ValidateAPIResponseOutput,
            handler=_validate_api_response,
            permission=ToolPermission.READ_ONLY,
        ),
        QATool(
            name="execute_db_assertion",
            description="Execute a strictly read-only SQLite SELECT/WITH/EXPLAIN assertion query.",
            input_schema=DBAssertionInput,
            output_schema=DBAssertionOutput,
            handler=_execute_db_assertion,
            permission=ToolPermission.DATABASE_READ,
            untrusted_output=True,
            requires_approval_when=_db_assertion_requires_approval,
        ),
        QATool(
            name="search_test_corpus",
            description="Search indexed Tracecase test cases using SQLite FTS5 / BM25.",
            input_schema=SearchCorpusInput,
            output_schema=SearchCorpusOutput,
            handler=_search_test_corpus,
            permission=ToolPermission.READ_ONLY,
        ),
        QATool(
            name="retrieve_execution_report",
            description="Retrieve a persisted execution run report from Tracecase Studio DB.",
            input_schema=RetrieveReportInput,
            output_schema=RetrieveReportOutput,
            handler=_retrieve_execution_report,
            permission=ToolPermission.READ_ONLY,
        ),
        QATool(
            name="analyze_failed_execution",
            description="Classify a test failure and suggest next diagnostic steps.",
            input_schema=AnalyzeFailureInput,
            output_schema=AnalyzeFailureOutput,
            handler=_analyze_failed_execution,
            permission=ToolPermission.READ_ONLY,
        ),
    ]
    for tool in tools:
        registry.register(tool)
    return registry
