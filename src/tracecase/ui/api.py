"""Comprehensive REST API and WebSocket router for Tracecase Studio."""

from __future__ import annotations

from datetime import datetime
import json
import logging
import shutil
from pathlib import Path
from typing import Any, Literal, cast
from urllib.parse import urlparse

from fastapi import APIRouter, Header, HTTPException, Query, WebSocket, WebSocketDisconnect, status
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse
from pydantic import BaseModel, Field

from tracecase.ai.analyst import analyze_testcase
from tracecase.ai.assertion_generator import suggest_assertions
from tracecase.ai.coverage_analyst import analyze_corpus_coverage
from tracecase.ai.failure_analyst import analyze_execution_failure
from tracecase.ai.models import Message
from tracecase.ai.provider import get_provider
from tracecase.ai.selectors import audit_testcase_selectors
from tracecase.ai.variations import generate_smart_variations
from tracecase.exploration.controller import exploration_controller
from tracecase.exploration.models import AppNavigationGraph, ExplorationConfig
from tracecase.exploration.planner import plan_requirement_against_graph
from tracecase.exploration.regression import select_intelligent_regression_suite
from tracecase.exploration.synthesizer import synthesize_test_journeys
from tracecase.exporters.html_exporter import HTMLExporter
from tracecase.artifact_manager import (
    ArtifactManager,
    PrunePolicy,
    PruneRequest,
    PruneResult,
    RetentionPolicy,
    StorageSummary,
)
from tracecase.index.search import get_coverage_report, search_testcases
from tracecase.index.store import index_testcase
from tracecase.intelligence.code_mapper import TestToCodeMapper
from tracecase.intelligence.explainer import PrioritizationExplainer
from tracecase.intelligence.git_analyzer import GitChangeAnalyzer
from tracecase.intelligence.models import (
    CodeImpactReport,
    DecisionTraceRecord,
    GitChangeSet,
    ImpactedTestResult,
    PredictiveRiskReport,
    PrioritizationReport,
    RegressionSelectionResult,
    RiskScoringWeights,
    SelectedTestItem,
    SelectionStrategy,
    TestCodeMapping,
    TestPrioritizationExplanation,
    TestRiskScore,
)
from tracecase.intelligence.risk_scorer import PredictiveRiskScorer
from tracecase.intelligence.selector import IntelligentRegressionSelector
from tracecase.models import TestCase
from tracecase.mutation.engine import MutationEngine
from tracecase.replay.har import build_har
from tracecase.replay.visual import compare_images
from tracecase.streaming.models import StreamSessionConfig
from tracecase.ui.broadcaster import manager
from tracecase.ui.db import (
    add_testcase_to_suite,
    approve_synthesized_draft,
    create_project,
    create_suite,
    delete_project,
    delete_suite,
    diff_draft_snapshots,
    get_ai_analyses_for_testcase,
    get_ci_analytics,
    get_ci_drift_for_run,
    get_ci_run_by_id,
    get_ci_runs,
    get_dashboard_metrics,
    get_decision_traces,
    get_draft_snapshot,
    get_execution_attempts,
    get_execution_batch,
    get_execution_matrix,
    get_execution_run,
    get_project,
    get_regression_selection_by_id,
    get_regression_selections,
    get_risk_scores_snapshots,
    get_settings,
    get_suite,
    get_synthesized_draft,
    get_test_code_mappings,
    get_testcase_flakiness_stats,
    list_execution_batches,
    list_draft_snapshots,
    list_execution_matrices,
    list_execution_runs,
    list_projects,
    list_suites,
    list_synthesized_drafts,
    record_user_decision_override,
    reject_synthesized_draft,
    remove_testcase_from_suite,
    save_ai_analysis,
    save_ci_run,
    save_decision_traces,
    save_regression_selection,
    save_synthesized_draft,
    sync_all_testcases_from_disk,
    update_project,
    update_settings,
    update_suite,
    update_synthesized_draft,
    delete_database_connection,
    delete_response_schema,
    delete_variable,
    execute_db_query,
    generate_totp_code,
    interpolate_variables,
    list_database_connections,
    list_response_schemas,
    list_variables,
    save_database_connection,
    save_response_schema,
    save_variable,
)
from tracecase.ui.executor import orchestrator
from tracecase.ui.service import (
    add_custom_assertion,
    add_testcase_step,
    create_manual_testcase,
    delete_custom_assertion,
    delete_testcase,
    delete_testcase_step,
    execute_replay,
    export_pytest_code,
    find_testcase_files,
    get_screenshot_file,
    list_testcases,
    persist_generated_testcase,
    recording_manager,
    reorder_testcase_step,
    resolve_testcase_file,
    run_visual_diff_for_step,
    update_custom_assertion,
    update_testcase_metadata,
    update_testcase_step,
)

logger = logging.getLogger("tracecase.ui.api")
router = APIRouter(prefix="/api", tags=["Tracecase Studio"])


# ---------------------------------------------------------------------------
# Request Schemas
# ---------------------------------------------------------------------------

class RecordRequest(BaseModel):
    url: str = Field(description="Target URL to record")
    name: str | None = Field(default=None, description="Test case name")
    browser: str = Field(default="chromium", description="Browser type: chromium, firefox, webkit")
    headless: bool = Field(default=False, description="Run browser headless")
    timeout: int = Field(default=0, description="Action timeout in milliseconds (0 for unlimited)")
    project_id: str = Field(default="default_project", description="Target project ID")
    embedded: bool = Field(default=True, description="Run headless embedded in Studio UI with CDP screencast")
    device: str | None = Field(default=None, description="Device emulation preset ID")
    latitude: float | None = Field(default=None, description="Geolocation latitude")
    longitude: float | None = Field(default=None, description="Geolocation longitude")
    timezone_id: str | None = Field(default=None, description="IANA timezone ID")
    locale: str | None = Field(default=None, description="Browser locale")
    accept_language: str | None = Field(default=None, description="Accept-Language header")
    user_agent: str | None = Field(default=None, description="User agent override")
    emulation: dict[str, Any] | None = Field(default=None, description="Nested emulation config")

    def emulation_payload(self) -> dict[str, Any] | None:
        payload: dict[str, Any] = dict(self.emulation or {})
        for key in (
            "device",
            "latitude",
            "longitude",
            "timezone_id",
            "locale",
            "accept_language",
            "user_agent",
        ):
            value = getattr(self, key)
            if value is not None:
                payload[key] = value
        return payload or None


class TestCaseUpdateRequest(BaseModel):
    name: str | None = None
    description: str | None = None
    start_url: str | None = None


class AssertionUpdateRequest(BaseModel):
    kind: str | None = None
    target: str | None = None
    expected: Any = None
    step_number: int | None = None
    enforced: bool | None = None


class TestCaseCreateRequest(BaseModel):
    name: str = Field(description="Test case name")
    start_url: str = Field(description="Start URL")
    browser: str = Field(default="chromium", description="Browser engine")
    description: str = Field(default="", description="Description")
    project_id: str = Field(default="default_project", description="Target project ID")


class ReplayRequest(BaseModel):
    testcase_id: str | None = Field(default=None, description="ID, folder name, or path of the test case")
    project_id: str = Field(default="default_project", description="Target project ID")
    browser: str | None = Field(default=None, description="Override browser type")
    headed: bool = Field(default=False, description="Display browser window during replay")
    heal: bool = Field(default=True, description="Enable heuristic selector self-healing")
    assertions: bool = Field(default=True, description="Evaluate assertions")
    visual_diff: bool = Field(default=False, description="Perform screenshot visual comparison")
    diff_threshold: float = Field(default=0.1, description="Visual diff tolerance percentage")
    concurrency: int = Field(default=2, ge=1, le=8, description="Parallel worker count for batch/suite execution")
    retries: int = Field(default=2, ge=0, le=3, description="Number of retry attempts on failure (0 to 3)")
    device: str | None = Field(default=None, description="Device emulation preset ID")
    latitude: float | None = Field(default=None, description="Geolocation latitude")
    longitude: float | None = Field(default=None, description="Geolocation longitude")
    timezone_id: str | None = Field(default=None, description="IANA timezone ID")
    locale: str | None = Field(default=None, description="Browser locale")
    accept_language: str | None = Field(default=None, description="Accept-Language header")
    user_agent: str | None = Field(default=None, description="User agent override")
    emulation: dict[str, Any] | None = Field(default=None, description="Nested emulation config")
    accessibility: bool = Field(default=False, description="Run axe-core accessibility audits")
    a11y_fail: bool = Field(default=False, description="Fail on accessibility violations")
    a11y_severity_filter: list[str] | None = Field(default=None, description="Impact severities to include")
    a11y_min_severity: str | None = Field(default=None, description="Minimum impact severity")
    a11y_tags: list[str] | None = Field(default=None, description="WCAG tags to run")
    performance: bool = Field(default=False, description="Collect Web Vitals")
    budget: dict[str, Any] | None = Field(default=None, description="Performance budget thresholds")
    budget_fail: bool = Field(default=False, description="Fail when a performance budget is breached")
    devtools: bool = Field(default=False, description="Capture DevTools inspector snapshot")
    verify_language: bool = Field(default=False, description="Verify language/locale state")
    expected_locale_text: str | None = Field(default=None, description="Expected localized text")

    def emulation_payload(self) -> dict[str, Any] | None:
        payload: dict[str, Any] = dict(self.emulation or {})
        for key in (
            "device",
            "latitude",
            "longitude",
            "timezone_id",
            "locale",
            "accept_language",
            "user_agent",
        ):
            value = getattr(self, key)
            if value is not None:
                payload[key] = value
        return payload or None


class BatchExecutionRequest(BaseModel):
    testcase_ids: list[str] = Field(description="List of testcase IDs or paths to execute")
    project_id: str = Field(default="default_project", description="Target project ID")
    suite_id: str | None = Field(default=None, description="Optional associated suite ID")
    concurrency: int = Field(default=2, ge=1, le=8, description="Number of parallel workers (1 to 8)")
    browser: str = Field(default="chromium", description="Browser engine")
    headed: bool = Field(default=False, description="Display browser window during replay")
    heal: bool = Field(default=True, description="Enable selector self-healing")
    assertions: bool = Field(default=True, description="Evaluate assertions")
    visual_diff: bool = Field(default=False, description="Perform screenshot visual comparison")
    diff_threshold: float = Field(default=0.1, description="Visual diff tolerance percentage")
    retries: int = Field(default=2, ge=0, le=3, description="Number of retry attempts on failure (0 to 3)")


class MatrixExecutionRequest(BaseModel):
    testcase_ids: list[str] = Field(default_factory=list, description="List of testcase IDs or paths to execute")
    browsers: list[str] = Field(
        default=["chromium", "firefox", "webkit"],
        description="Target browser engines (e.g. ['chromium', 'firefox', 'webkit'])",
    )
    concurrency: int = Field(default=2, ge=1, le=8, description="Number of parallel workers (1 to 8)")
    project_id: str = Field(default="default_project", description="Target project ID")
    suite_id: str | None = Field(default=None, description="Optional associated suite ID")
    matrix_name: str | None = Field(default=None, description="Descriptive name for matrix execution")
    headed: bool = Field(default=False, description="Display browser window during replay")
    heal: bool = Field(default=True, description="Enable selector self-healing")
    assertions: bool = Field(default=True, description="Evaluate assertions")
    visual_diff: bool = Field(default=False, description="Perform screenshot visual comparison")
    diff_threshold: float = Field(default=0.1, description="Visual diff tolerance percentage")
    retries: int = Field(default=2, ge=0, le=3, description="Number of retry attempts on failure (0 to 3)")


class VisualDiffRequest(BaseModel):
    baseline: str = Field(description="Path to baseline screenshot")
    candidate: str = Field(description="Path to candidate screenshot")
    threshold: float = Field(default=0.1, description="Tolerance percentage")


class StepUpdateRequest(BaseModel):
    action_type: str | None = None
    input_value: str | None = None
    key: str | None = None
    url: str | None = None
    description_short: str | None = None
    description_detailed: str | None = None
    element: dict[str, Any] | None = None


class StepCreateRequest(BaseModel):
    action_type: str = "click"
    selector: str | None = None
    url: str | None = None
    input_value: str | None = None
    key: str | None = None
    description_short: str | None = None
    position: int | None = None


class StepReorderRequest(BaseModel):
    direction: Literal["up", "down"]


class AssertionCreateRequest(BaseModel):
    kind: Literal["visible", "text", "url", "status", "no_page_error"]
    target: str | None = None
    expected: str | int | None = None
    step_number: int = 1
    enforced: bool = True


class StepDiffRequest(BaseModel):
    candidate_filename: str | None = None
    threshold: float = 0.1


class ProjectCreateRequest(BaseModel):
    name: str = Field(description="Project workspace name")
    description: str = Field(default="", description="Project description")
    settings: dict[str, Any] = Field(default_factory=dict, description="Project settings")


class ProjectUpdateRequest(BaseModel):
    name: str | None = None
    description: str | None = None
    settings: dict[str, Any] | None = None


class SuiteCreateRequest(BaseModel):
    name: str = Field(description="Test suite name")
    project_id: str = Field(default="default_project", description="Parent project ID")
    description: str = Field(default="", description="Suite description")
    testcase_ids: list[str] = Field(default_factory=list, description="Included test case IDs")


class SuiteUpdateRequest(BaseModel):
    name: str | None = None
    description: str | None = None
    testcase_ids: list[str] | None = None


class AIChatRequest(BaseModel):
    prompt: str = Field(description="User prompt or question")
    testcase_id: str | None = Field(default=None, description="Optional focused testcase context")
    conversation_history: list[dict[str, str]] = Field(default_factory=list)


class MutationGenerateRequest(BaseModel):
    testcase_id: str
    strategies: list[str] = Field(default_factory=lambda: ["inputs", "actions", "network"])
    limit: int = 15


class SettingsUpdateRequest(BaseModel):
    settings: dict[str, str] | None = None
    ai_provider: str | None = None
    ai_model: str | None = None
    ai_api_base: str | None = None
    ai_api_key: str | None = None
    ai_local_only: str | None = None
    ai_context_length: str | None = None
    ai_temperature: str | None = None
    default_browser: str | None = None
    viewport_width: str | None = None
    viewport_height: str | None = None
    heal_default: str | None = None
    assertions_default: str | None = None
    visual_diff_threshold: str | None = None

    def get_dict(self) -> dict[str, str]:
        if self.settings is not None:
            return self.settings
        d = self.model_dump(exclude_none=True)
        d.pop("settings", None)
        return {k: str(v) for k, v in d.items()}


# ---------------------------------------------------------------------------
# Core & Health Endpoints
# ---------------------------------------------------------------------------

@router.get("/health")
async def health_check() -> dict[str, str]:
    return {"status": "ok", "service": "tracecase_studio"}


# ---------------------------------------------------------------------------
# Dashboard Metrics
# ---------------------------------------------------------------------------

@router.get("/dashboard/metrics")
@router.get("/metrics")
async def get_metrics(
    project_id: str | None = None,
    days: int = 7,
) -> dict[str, Any]:
    """Return aggregated live metrics for overview dashboard."""
    return get_dashboard_metrics(project_id=project_id, days=days)


# ---------------------------------------------------------------------------
# Project Management
# ---------------------------------------------------------------------------

@router.get("/projects")
async def get_projects() -> list[dict[str, Any]]:
    return list_projects()


@router.post("/projects")
async def add_project(req: ProjectCreateRequest) -> dict[str, Any]:
    return create_project(name=req.name, description=req.description, settings=req.settings)


@router.get("/projects/{project_id}")
async def get_project_details(project_id: str) -> dict[str, Any]:
    proj = get_project(project_id)
    if not proj:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found")
    return proj


@router.put("/projects/{project_id}")
async def edit_project(project_id: str, req: ProjectUpdateRequest) -> dict[str, Any]:
    updated = update_project(
        project_id=project_id,
        name=req.name,
        description=req.description,
        settings=req.settings,
    )
    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found")
    return updated


@router.delete("/projects/{project_id}")
async def remove_project(project_id: str, force: bool = False) -> dict[str, Any]:
    try:
        success = delete_project(project_id, force=force)
        if not success:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Project not found or cannot be deleted",
            )
        return {"success": True, "message": "Project deleted successfully"}
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# Test Suites
# ---------------------------------------------------------------------------

@router.get("/suites")
async def get_suites(project_id: str | None = None) -> list[dict[str, Any]]:
    return list_suites(project_id=project_id)


@router.post("/suites")
async def add_suite(req: SuiteCreateRequest) -> dict[str, Any]:
    return create_suite(
        name=req.name,
        project_id=req.project_id,
        description=req.description,
        testcase_ids=req.testcase_ids,
    )


@router.get("/suites/{suite_id}")
async def get_suite_details(suite_id: str) -> dict[str, Any]:
    suite = get_suite(suite_id)
    if not suite:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Suite not found")
    return suite


@router.put("/suites/{suite_id}")
async def edit_suite(suite_id: str, req: SuiteUpdateRequest) -> dict[str, Any]:
    updated = update_suite(
        suite_id=suite_id,
        name=req.name,
        description=req.description,
        testcase_ids=req.testcase_ids,
    )
    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Suite not found")
    return updated


@router.delete("/suites/{suite_id}")
async def remove_suite(suite_id: str) -> dict[str, bool]:
    success = delete_suite(suite_id)
    if not success:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Suite not found")
    return {"success": True}


@router.post("/suites/{suite_id}/testcases/{testcase_id}")
async def add_case_to_suite(suite_id: str, testcase_id: str) -> dict[str, Any]:
    suite = add_testcase_to_suite(suite_id, testcase_id)
    if not suite:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Suite not found")
    return suite


@router.delete("/suites/{suite_id}/testcases/{testcase_id}")
async def remove_case_from_suite(suite_id: str, testcase_id: str) -> dict[str, Any]:
    suite = remove_testcase_from_suite(suite_id, testcase_id)
    if not suite:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Suite not found")
    return suite


@router.get("/suites/{suite_id}/executions")
async def get_suite_executions(suite_id: str) -> list[dict[str, Any]]:
    return list_execution_runs(suite_id=suite_id)


@router.post("/suites/{suite_id}/run")
async def run_suite(suite_id: str, req: ReplayRequest | None = None) -> list[dict[str, Any]]:
    """Run all test cases in a suite asynchronously via the bounded worker pool."""
    suite = get_suite(suite_id)
    if not suite:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Suite not found")

    tc_ids = suite.get("testcase_ids", [])
    if not tc_ids:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Suite has no test cases")

    browser = (req.browser if req and req.browser else "chromium")
    headed = req.headed if req else False
    heal = req.heal if req else True
    assertions = req.assertions if req else True
    visual_diff = req.visual_diff if req else False
    diff_threshold = req.diff_threshold if req else 0.1
    concurrency = req.concurrency if req else 2
    retries = req.retries if req else 2

    try:
        batch = await orchestrator.start_batch_execution(
            testcase_ids=tc_ids,
            concurrency=concurrency,
            project_id=suite.get("project_id", "default_project"),
            suite_id=suite_id,
            browser=browser,
            headed=headed,
            heal=heal,
            assertions=assertions,
            visual_diff=visual_diff,
            diff_threshold=diff_threshold,
            retries=retries,
        )
        return batch.get("runs", [])
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Could not launch suite %s: %s", suite_id, exc)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)) from exc


@router.post("/suites/{suite_id}/run_matrix")
async def run_suite_matrix(suite_id: str, req: MatrixExecutionRequest | None = None) -> dict[str, Any]:
    """Run all test cases in a suite as a cross-browser execution matrix."""
    suite = get_suite(suite_id)
    if not suite:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Suite not found")

    tc_ids = (req.testcase_ids if req and req.testcase_ids else suite.get("testcase_ids", []))
    if not tc_ids:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Suite has no test cases")

    browsers = req.browsers if req and req.browsers else ["chromium", "firefox", "webkit"]
    concurrency = req.concurrency if req else 2
    retries = req.retries if req else 2
    matrix_name = req.matrix_name if req and req.matrix_name else f"Matrix Suite: {suite.get('name', suite_id)}"
    headed = req.headed if req else False
    heal = req.heal if req else True
    assertions = req.assertions if req else True
    visual_diff = req.visual_diff if req else False
    diff_threshold = req.diff_threshold if req else 0.1

    try:
        matrix = await orchestrator.start_matrix_execution(
            testcase_ids=tc_ids,
            browsers=browsers,
            concurrency=concurrency,
            project_id=suite.get("project_id", "default_project"),
            suite_id=suite_id,
            matrix_name=matrix_name,
            headed=headed,
            heal=heal,
            assertions=assertions,
            visual_diff=visual_diff,
            diff_threshold=diff_threshold,
            retries=retries,
        )
        return matrix
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Could not launch matrix for suite %s: %s", suite_id, exc)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# Test Cases & Operations
# ---------------------------------------------------------------------------

@router.get("/testcases")
async def get_testcases(project_id: str | None = None) -> list[dict[str, Any]]:
    return list_testcases(project_id=project_id)


@router.post("/testcases")
async def add_testcase(req: TestCaseCreateRequest) -> dict[str, Any]:
    """Manually create a testcase scaffold."""
    try:
        tc = create_manual_testcase(
            name=req.name,
            start_url=req.start_url,
            browser=req.browser,
            description=req.description,
            project_id=req.project_id,
        )
        return tc.model_dump(mode="json")
    except Exception as exc:
        logger.exception("Failed to create testcase: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)
        ) from exc


@router.delete("/testcases/{identifier}")
async def remove_testcase(identifier: str) -> dict[str, bool]:
    """Delete a testcase and clean up its filesystem artifacts."""
    try:
        success = delete_testcase(identifier)
        return {"success": success}
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Failed to delete testcase: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)
        ) from exc


@router.get("/testcases/{identifier}")
async def get_testcase_details(identifier: str) -> dict[str, Any]:
    try:
        tc_file, testcase = resolve_testcase_file(identifier)
        data = testcase.model_dump(mode="json")
        data["_folder"] = str(tc_file.parent)
        data["_file_path"] = str(tc_file)
        return data
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Error loading test case %s: %s", identifier, exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)
        ) from exc


@router.put("/testcases/{identifier}")
async def edit_testcase(identifier: str, req: TestCaseUpdateRequest) -> dict[str, Any]:
    try:
        updated_tc = update_testcase_metadata(
            identifier=identifier,
            name=req.name,
            description=req.description,
            start_url=req.start_url,
        )
        data = updated_tc.model_dump(mode="json")
        tc_file, _ = resolve_testcase_file(identifier)
        data["_folder"] = str(tc_file.parent)
        data["_file_path"] = str(tc_file)
        return data
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Failed to update testcase %s: %s", identifier, exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)
        ) from exc


@router.get("/testcases/{identifier}/screenshots/{filename:path}")
async def get_testcase_screenshot(identifier: str, filename: str) -> FileResponse:
    try:
        file_path = get_screenshot_file(identifier, filename)
        return FileResponse(file_path, media_type="image/png")
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("/testcases/{identifier}/html")
async def get_testcase_html(identifier: str) -> HTMLResponse:
    try:
        tc_file, testcase = resolve_testcase_file(identifier)
        html_file = tc_file.parent / "testcase.html"
        if html_file.exists():
            return HTMLResponse(content=html_file.read_text(encoding="utf-8"))

        exporter = HTMLExporter()
        exporter.export(testcase, tc_file.parent)
        return HTMLResponse(content=html_file.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/testcases/{identifier}/codegen")
async def generate_code(identifier: str) -> dict[str, str]:
    try:
        code = export_pytest_code(identifier)
        return {"code": code}
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)
        ) from exc


@router.get("/testcases/{identifier}/har")
async def get_testcase_har(identifier: str) -> dict[str, Any]:
    """Generate and return HAR data for recorded network traffic."""
    try:
        _, testcase = resolve_testcase_file(identifier)
        har_data = build_har(testcase)
        return har_data
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# Test Execution Management
# ---------------------------------------------------------------------------

@router.get("/executions")
async def get_executions(
    project_id: str | None = None,
    testcase_id: str | None = None,
    suite_id: str | None = None,
    status: str | None = None,
    batch_id: str | None = None,
    worker_id: str | None = None,
    matrix_id: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    return list_execution_runs(
        project_id=project_id,
        testcase_id=testcase_id,
        suite_id=suite_id,
        status=status,
        batch_id=batch_id,
        worker_id=worker_id,
        matrix_id=matrix_id,
        limit=limit,
    )


@router.post("/executions/batch")
async def start_batch_execution_endpoint(req: BatchExecutionRequest) -> dict[str, Any]:
    """Launch parallel or sequential execution of multiple test cases."""
    try:
        batch = await orchestrator.start_batch_execution(
            testcase_ids=req.testcase_ids,
            concurrency=req.concurrency,
            project_id=req.project_id,
            suite_id=req.suite_id,
            browser=req.browser,
            headed=req.headed,
            heal=req.heal,
            assertions=req.assertions,
            visual_diff=req.visual_diff,
            diff_threshold=req.diff_threshold,
            retries=req.retries,
        )
        return batch
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Failed to start batch execution: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)
        ) from exc


@router.get("/executions/batches")
async def get_execution_batches_endpoint(
    project_id: str | None = None,
    suite_id: str | None = None,
    status: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """List execution batches."""
    return list_execution_batches(
        project_id=project_id,
        suite_id=suite_id,
        status=status,
        limit=limit,
    )


@router.get("/executions/batches/{batch_id}")
async def get_execution_batch_endpoint(batch_id: str) -> dict[str, Any]:
    """Fetch batch execution status and child test runs."""
    batch = get_execution_batch(batch_id)
    if not batch:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Batch execution not found")
    return batch


@router.post("/executions/batches/{batch_id}/cancel")
async def cancel_batch_execution_endpoint(batch_id: str) -> dict[str, bool]:
    """Cancel a running batch execution and its workers."""
    cancelled = await orchestrator.cancel_batch_execution(batch_id)
    return {"cancelled": cancelled}


@router.post("/executions/matrix")
async def start_matrix_execution_endpoint(req: MatrixExecutionRequest) -> dict[str, Any]:
    """Launch cross-browser matrix execution of test cases across configured browsers."""
    try:
        matrix = await orchestrator.start_matrix_execution(
            testcase_ids=req.testcase_ids,
            browsers=req.browsers,
            concurrency=req.concurrency,
            project_id=req.project_id,
            suite_id=req.suite_id,
            matrix_name=req.matrix_name,
            headed=req.headed,
            heal=req.heal,
            assertions=req.assertions,
            visual_diff=req.visual_diff,
            diff_threshold=req.diff_threshold,
            retries=req.retries,
        )
        return matrix
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Failed to start matrix execution: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)
        ) from exc


@router.get("/executions/matrices")
async def get_execution_matrices_endpoint(
    project_id: str | None = None,
    suite_id: str | None = None,
    status: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """List cross-browser execution matrices."""
    return list_execution_matrices(
        project_id=project_id,
        suite_id=suite_id,
        status=status,
        limit=limit,
    )


@router.get("/executions/matrices/{matrix_id}")
async def get_execution_matrix_endpoint(matrix_id: str) -> dict[str, Any]:
    """Fetch matrix execution status, consolidated test case grid, and divergence metrics."""
    matrix = get_execution_matrix(matrix_id)
    if not matrix:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Matrix execution not found")
    return matrix


@router.post("/executions/matrices/{matrix_id}/cancel")
async def cancel_matrix_execution_endpoint(matrix_id: str) -> dict[str, bool]:
    """Cancel a running matrix execution and terminate its workers."""
    cancelled = await orchestrator.cancel_matrix_execution(matrix_id)
    return {"cancelled": cancelled}


@router.get("/executions/{execution_id}")
async def get_execution_details(execution_id: str) -> dict[str, Any]:
    run = get_execution_run(execution_id)
    if not run:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Execution not found")
    return run


@router.get("/executions/{execution_id}/attempts")
async def get_execution_attempts_endpoint(execution_id: str) -> list[dict[str, Any]]:
    """Fetch all recorded attempts for a specific execution run."""
    run = get_execution_run(execution_id)
    if not run:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Execution not found")
    return get_execution_attempts(execution_id)


@router.get("/testcases/{testcase_id}/flakiness")
async def get_testcase_flakiness_endpoint(
    testcase_id: str,
    limit: int = Query(default=30, ge=1, le=100),
) -> dict[str, Any]:
    """Calculate historical flakiness score, reliability rating, and per-browser breakdown."""
    return get_testcase_flakiness_stats(testcase_id, limit=limit)


@router.post("/executions")
async def start_new_execution(req: ReplayRequest) -> dict[str, Any]:
    """Launch asynchronous background test execution."""
    try:
        run = await orchestrator.start_execution(
            testcase_id=req.testcase_id or "",
            project_id=req.project_id,
            browser=req.browser or "chromium",
            headed=req.headed,
            heal=req.heal,
            assertions=req.assertions,
            visual_diff=req.visual_diff,
            diff_threshold=req.diff_threshold,
            retries=req.retries,
            emulation=req.emulation_payload(),
            accessibility=req.accessibility,
            a11y_severity_filter=req.a11y_severity_filter,
            a11y_min_severity=req.a11y_min_severity,
            a11y_tags=req.a11y_tags,
            accessibility_fail=req.a11y_fail,
            performance=req.performance or req.budget is not None,
            budget=req.budget,
            budget_fail=req.budget_fail,
            devtools=req.devtools,
            verify_language=req.verify_language,
            expected_locale_text=req.expected_locale_text,
        )
        return run
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Failed to start execution: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)
        ) from exc


@router.post("/executions/{execution_id}/cancel")
async def cancel_execution(execution_id: str) -> dict[str, bool]:
    cancelled = await orchestrator.cancel_execution(execution_id)
    return {"cancelled": cancelled}


@router.post("/replay")
async def run_replay(req: ReplayRequest) -> dict[str, Any]:
    """Synchronous replay (kept for compatibility with CLI and tests)."""
    try:
        result = await execute_replay(
            identifier=req.testcase_id or "",
            browser_type=req.browser,
            headed=req.headed,
            heal=req.heal,
            assertions_enabled=req.assertions,
            visual_diff=req.visual_diff,
            diff_threshold=req.diff_threshold,
            emulation=req.emulation_payload(),
            accessibility=req.accessibility,
            a11y_severity_filter=req.a11y_severity_filter,
            a11y_min_severity=req.a11y_min_severity,
            a11y_tags=req.a11y_tags,
            accessibility_fail=req.a11y_fail,
            performance=req.performance or req.budget is not None,
            budget=req.budget,
            budget_fail=req.budget_fail,
            devtools=req.devtools,
            verify_language=req.verify_language,
            expected_locale_text=req.expected_locale_text,
        )
        return result.model_dump(mode="json")
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Replay execution failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)
        ) from exc


# ---------------------------------------------------------------------------
# Multi-Engine Capabilities (Phase 9.1.4)
# ---------------------------------------------------------------------------

@router.get("/engines/capabilities")
async def get_engine_capabilities() -> dict[str, Any]:
    """
    Return system-level capabilities and verified status for all cataloged automation engines.
    
    Exposes explicit capability statuses:
    - SUPPORTED: Operational on current host
    - UNSUPPORTED: Architecturally unsupported by engine or platform
    - AVAILABLE_BUT_NOT_INSTALLED: Missing binary/driver on host
    - REQUIRES_EXTERNAL_INFRASTRUCTURE: Needs external setup (macOS/Xcode, Android SDK)
    - NOT_YET_IMPLEMENTED: Planned for future expansion phases
    """
    from tracecase.engines.registry import get_engine_registry

    registry = get_engine_registry()
    host_caps = await registry.get_host_capabilities()
    return host_caps.model_dump(mode="json")


class SeleniumGridRunRequest(BaseModel):
    hub_url: str = Field(..., description="Selenium Grid hub URL (e.g. http://127.0.0.1:4444)")
    browsers: list[str] = Field(default_factory=lambda: ["chrome", "firefox"])
    max_concurrency: int = Field(default=4, ge=1, le=32)
    headless: bool = True
    timeout_ms: int = Field(default=30000, ge=1000)


@router.get("/engines/selenium/grid/status")
async def get_selenium_grid_status(hub_url: str) -> dict[str, Any]:
    """Probe a Selenium 4 Grid hub ``/status`` endpoint."""
    from tracecase.engines.selenium.grid import probe_selenium_grid

    try:
        result = await probe_selenium_grid(hub_url)
        return result.model_dump(mode="json")
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get("/engines/selenium/grid/compose")
async def get_selenium_grid_compose(
    chrome_replicas: int = 2,
    firefox_replicas: int = 1,
    edge_replicas: int = 1,
    port: int = 4444,
) -> dict[str, Any]:
    """Generate a Docker Compose YAML config for a local Selenium 4 Grid."""
    from tracecase.engines.selenium.grid import generate_grid_compose

    yaml_text = generate_grid_compose(
        chrome_replicas=chrome_replicas,
        firefox_replicas=firefox_replicas,
        edge_replicas=edge_replicas,
        port=port,
    )
    return {
        "filename": "docker-compose.selenium-grid.yml",
        "hub_url": f"http://127.0.0.1:{port}",
        "yaml": yaml_text,
    }


@router.post("/testcases/{testcase_id}/selenium-grid")
async def run_testcase_on_selenium_grid(
    testcase_id: str,
    req: SeleniumGridRunRequest,
) -> dict[str, Any]:
    """Run a recorded TestCase in parallel across browsers on a Selenium Grid hub."""
    from tracecase.engines.selenium.grid import run_grid_matrix

    path, testcase = resolve_testcase_file(testcase_id)
    if testcase is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Test case '{testcase_id}' not found.",
        )

    try:
        return await run_grid_matrix(
            testcase,
            hub_url=req.hub_url,
            browsers=req.browsers,
            max_concurrency=req.max_concurrency,
            headless=req.headless,
            timeout_ms=req.timeout_ms,
            output_dir=(path.parent / "selenium_grid") if path else None,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


class PlaywrightNodeRegisterRequest(BaseModel):
    id: str
    ws_endpoint: str
    browsers: list[str] = Field(default_factory=lambda: ["chromium", "firefox", "webkit"])
    max_sessions: int = Field(default=4, ge=1)
    region: str = "local"


@router.get("/engines/playwright/cloud/nodes")
async def list_playwright_cloud_nodes() -> list[dict[str, Any]]:
    """List registered Playwright Cloud WebSocket worker nodes."""
    from tracecase.engines.playwright.cloud import playwright_cloud_pool

    return [n.model_dump(mode="json") for n in playwright_cloud_pool.list_nodes()]


@router.post("/engines/playwright/cloud/nodes")
async def register_playwright_cloud_node(req: PlaywrightNodeRegisterRequest) -> dict[str, Any]:
    """Register a remote or local Playwright ``run-server`` WebSocket node."""
    from tracecase.engines.playwright.cloud import PlaywrightWorkerNode, playwright_cloud_pool

    try:
        node = playwright_cloud_pool.register_node(PlaywrightWorkerNode(**req.model_dump()))
        return node.model_dump(mode="json")
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.delete("/engines/playwright/cloud/nodes/{node_id}")
async def delete_playwright_cloud_node(node_id: str) -> dict[str, bool]:
    """Remove a Playwright Cloud WebSocket worker node."""
    from tracecase.engines.playwright.cloud import playwright_cloud_pool

    removed = playwright_cloud_pool.remove_node(node_id)
    if not removed:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Worker node not found")
    return {"removed": True}


@router.get("/engines/channels")
async def get_extended_browser_channels() -> list[dict[str, Any]]:
    """Return extended browser channel profiles (Opera, Yandex, Golden Gate, IE Mode)."""
    from tracecase.engines.channels import list_extended_browser_channels

    return [p.model_dump(mode="json") for p in list_extended_browser_channels()]


@router.get("/engines/{engine_id}")
async def get_engine_profile_endpoint(engine_id: str) -> dict[str, Any]:
    """Retrieve capability profile for a single engine."""
    from tracecase.engines.registry import get_engine_registry

    registry = get_engine_registry()
    try:
        profile = await registry.get_engine_profile(engine_id)
        return profile.model_dump(mode="json")
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# Browser Recording
# ---------------------------------------------------------------------------

@router.post("/record/start")
async def start_recording(req: RecordRequest) -> dict[str, Any]:
    try:
        session = await recording_manager.start(
            url=req.url,
            name=req.name,
            browser_type=req.browser,
            headless=req.headless,
            timeout=req.timeout,
            project_id=req.project_id,
            embedded=req.embedded,
            emulation=req.emulation_payload(),
        )
        return session
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Failed to start recording: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)
        ) from exc


@router.get("/record/status")
async def get_recording_status() -> dict[str, Any]:
    return recording_manager.get_status()


@router.post("/record/pause")
async def pause_recording() -> dict[str, Any]:
    """Pause active recording session."""
    try:
        return await recording_manager.pause()
    except Exception as exc:
        logger.exception("Failed to pause recording: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)
        ) from exc


@router.post("/record/resume")
async def resume_recording() -> dict[str, Any]:
    """Resume active recording session."""
    try:
        return await recording_manager.resume()
    except Exception as exc:
        logger.exception("Failed to resume recording: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)
        ) from exc


@router.post("/record/stop")
async def stop_recording() -> dict[str, Any]:
    """Stop active recording session and finalize test case."""
    try:
        status_info = await recording_manager.stop()
        return status_info
    except Exception as exc:
        logger.exception("Failed to stop recording: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)
        ) from exc


# ---------------------------------------------------------------------------
# Visual Diff
# ---------------------------------------------------------------------------

@router.post("/diff")
async def compare_visual(req: VisualDiffRequest) -> dict[str, Any]:
    try:
        diff_res = compare_images(
            baseline=req.baseline,
            candidate=req.candidate,
            threshold_percent=req.threshold,
        )
        return diff_res.model_dump(mode="json")
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)
        ) from exc


@router.post("/testcases/{identifier}/steps/{step_number}/visual-diff")
async def step_visual_diff(
    identifier: str, step_number: int, req: StepDiffRequest
) -> dict[str, Any]:
    try:
        result = run_visual_diff_for_step(
            identifier=identifier,
            step_number=step_number,
            candidate_filename=req.candidate_filename,
            threshold=req.threshold,
        )
        return result.model_dump(mode="json")
    except (FileNotFoundError, ValueError) as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Visual diff failed for step %d in %s: %s", step_number, identifier, exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)
        ) from exc


@router.get("/diff/image")
async def get_diff_image(
    path: str = Query(..., description="Absolute or relative diff image path"),
) -> FileResponse:
    img_path = Path(path).resolve()
    if not img_path.exists() or not img_path.is_file():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Diff image not found")
    return FileResponse(img_path, media_type="image/png")


# ---------------------------------------------------------------------------
# Step Editing and Reordering
# ---------------------------------------------------------------------------

@router.put("/testcases/{identifier}/steps/{step_number}")
async def update_step(identifier: str, step_number: int, req: StepUpdateRequest) -> dict[str, Any]:
    try:
        updated_tc = update_testcase_step(
            identifier=identifier,
            step_number=step_number,
            update_data=req.model_dump(exclude_unset=True),
        )
        return updated_tc.model_dump(mode="json")
    except (FileNotFoundError, ValueError) as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Failed to update step %d in %s: %s", step_number, identifier, exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)
        ) from exc


@router.post("/testcases/{identifier}/steps")
async def create_step(identifier: str, req: StepCreateRequest) -> dict[str, Any]:
    try:
        updated_tc = add_testcase_step(
            identifier=identifier,
            step_data=req.model_dump(exclude_unset=True),
            position=req.position,
        )
        return updated_tc.model_dump(mode="json")
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Failed to add step to %s: %s", identifier, exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)
        ) from exc


@router.delete("/testcases/{identifier}/steps/{step_number}")
async def remove_step(identifier: str, step_number: int) -> dict[str, Any]:
    try:
        updated_tc = delete_testcase_step(identifier=identifier, step_number=step_number)
        return updated_tc.model_dump(mode="json")
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Failed to delete step %d from %s: %s", step_number, identifier, exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)
        ) from exc


@router.post("/testcases/{identifier}/steps/{step_number}/reorder")
async def reorder_step(
    identifier: str, step_number: int, req: StepReorderRequest
) -> dict[str, Any]:
    try:
        updated_tc = reorder_testcase_step(
            identifier=identifier, step_number=step_number, direction=req.direction
        )
        return updated_tc.model_dump(mode="json")
    except (FileNotFoundError, ValueError) as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Failed to reorder step %d in %s: %s", step_number, identifier, exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)
        ) from exc


@router.post("/testcases/{identifier}/assertions")
async def create_assertion(identifier: str, req: AssertionCreateRequest) -> dict[str, Any]:
    try:
        updated_tc = add_custom_assertion(
            identifier=identifier, assertion_data=req.model_dump(mode="json")
        )
        return updated_tc.model_dump(mode="json")
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Failed to add assertion to %s: %s", identifier, exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)
        ) from exc


@router.delete("/testcases/{identifier}/assertions/{index}")
async def remove_assertion(identifier: str, index: int) -> dict[str, Any]:
    try:
        updated_tc = delete_custom_assertion(identifier=identifier, index=index)
        return updated_tc.model_dump(mode="json")
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Failed to delete assertion %d from %s: %s", index, identifier, exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)
        ) from exc


@router.put("/testcases/{identifier}/assertions/{index}")
async def edit_assertion(
    identifier: str, index: int, req: AssertionUpdateRequest
) -> dict[str, Any]:
    try:
        updated_tc = update_custom_assertion(
            identifier=identifier,
            index=index,
            assertion_data=req.model_dump(exclude_unset=True),
        )
        return updated_tc.model_dump(mode="json")
    except (FileNotFoundError, IndexError) as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Failed to update assertion %d in %s: %s", index, identifier, exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)
        ) from exc


# ---------------------------------------------------------------------------
# AI Intelligence & Assistant
# ---------------------------------------------------------------------------

class AnalyzeRequest(BaseModel):
    testcase_id: str | None = None
    mode: str | None = "summary"


def _build_configured_provider(settings: dict[str, str] | None = None) -> Any:
    """Instantiate the configured AI provider while enforcing Local-Only policy and saved generation settings."""
    from tracecase.ai.runtime import GenerationConfig

    cfg = settings if settings is not None else get_settings()
    local_only = cfg.get("ai_local_only", "true").lower() != "false"
    gen_kwargs: dict[str, Any] = {}
    if cfg.get("ai_temperature"):
        try:
            gen_kwargs["temperature"] = float(cfg["ai_temperature"])
        except ValueError:
            pass
    if cfg.get("ai_max_tokens"):
        try:
            gen_kwargs["max_tokens"] = int(cfg["ai_max_tokens"])
        except ValueError:
            pass
    if cfg.get("ai_context_length"):
        try:
            gen_kwargs["context_length"] = int(cfg["ai_context_length"])
        except ValueError:
            pass
    if cfg.get("ai_timeout_s"):
        try:
            gen_kwargs["timeout_s"] = float(cfg["ai_timeout_s"])
        except ValueError:
            pass
    gen_config = GenerationConfig(**gen_kwargs) if gen_kwargs else None

    return get_provider(
        name=cfg.get("ai_provider", "ollama"),
        base_url=cfg.get("ai_api_base"),
        model=cfg.get("ai_model"),
        api_key=cfg.get("ai_api_key"),
        local_only=local_only,
        config=gen_config,
    )


@router.post("/ai/analyze")
async def analyze_case(
    testcase_id: str | None = None,
    body: AnalyzeRequest | None = None,
) -> dict[str, Any]:
    """Run AI and heuristic analysis on a test case."""
    target_id = (body.testcase_id if body and body.testcase_id else None) or testcase_id
    if not target_id:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="testcase_id is required",
        )
    try:
        _, testcase = resolve_testcase_file(target_id)
        settings = get_settings()
        provider = _build_configured_provider(settings)
        result = await analyze_testcase(testcase, provider)
        raw = result.model_dump(mode="json")
        risk_score = min(100, len(result.risks) * 25 + len(result.annotations) * 10)
        saved = save_ai_analysis(
            testcase_id=testcase.id,
            summary=result.summary,
            risk_score=risk_score,
            raw_analysis=raw,
            model_used=provider.name,
        )
        return saved
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Analysis failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)
        ) from exc


@router.get("/ai/analyses/{testcase_id}")
async def get_analyses_history(testcase_id: str) -> list[dict[str, Any]]:
    return get_ai_analyses_for_testcase(testcase_id)


@router.post("/ai/chat")
async def ai_chat(req: AIChatRequest) -> dict[str, Any]:
    """Conversational AI Assistant with context from the test repository."""
    from tracecase.ai.runtime import ProviderRuntimeError

    settings = get_settings()
    try:
        provider = _build_configured_provider(settings)
    except ProviderRuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    # Search corpus if query resembles a search or needs test context
    corpus_matches = []
    try:
        search_query = req.prompt.split("\n")[0][:60]
        corpus_matches = search_testcases(search_query, limit=3)
    except Exception:
        pass

    context_lines = []
    if req.testcase_id:
        try:
            _, tc = resolve_testcase_file(req.testcase_id)
            context_lines.append(f"Focused Test Case: {tc.name} ({tc.start_url})")
            context_lines.append(f"Steps: {[s.description_short for s in tc.steps]}")
        except Exception:
            pass

    if corpus_matches:
        context_lines.append("Relevant Indexed Test Cases:")
        for m in corpus_matches:
            context_lines.append(f"- {m['name']} (URL: {m['start_url']}): {m.get('match_snippet', '')}")

    system_instruction = (
        "You are Tracecase Assistant, an autonomous quality engineering intelligence expert. "
        "You help QA engineers analyze test coverage, suggest edge case assertions, troubleshoot test failures, "
        "and generate resilient automation strategies."
    )
    if context_lines:
        system_instruction += "\nContext:\n" + "\n".join(context_lines)

    messages = [Message(role="system", content=system_instruction)]
    for prev in req.conversation_history[-6:]:
        role = prev.get("role", "user")
        content = prev.get("content", "")
        if role in ("user", "assistant", "system"):
            messages.append(Message(role=cast(Literal["user", "assistant", "system"], role), content=content))
    messages.append(Message(role="user", content=req.prompt))

    reply_text = ""
    try:
        response_data = await provider.chat(messages)
        if isinstance(response_data, dict):
            reply_text = response_data.get("content") or response_data.get("response") or str(response_data)
        elif isinstance(response_data, str):
            reply_text = response_data
    except Exception as exc:
        logger.warning("Provider chat call failed: %s", exc)

    if not reply_text:
        # Fallback heuristic response if provider is offline
        reply_text = (
            "Here are testing recommendations based on your repository context:\n\n"
            "1. **Flow Verification**: Ensure all navigation actions have corresponding URL or DOM visibility assertions.\n"
            "2. **Negative Scenarios**: Test empty input submissions, boundary strings, and simulated network timeouts.\n"
            "3. **Self-Healing Selectors**: Use `data-testid` or accessible ARIA roles for high locator stability.\n\n"
            "*(Connect a local Ollama or OpenAI-compatible endpoint in Settings for deep LLM-powered responses.)*"
        )

    return {
        "reply": reply_text,
        "context_matches": corpus_matches,
        "model": provider.model or provider.name,
    }


# ---------------------------------------------------------------------------
# Phase 5: AI-Powered QA Intelligence
# ---------------------------------------------------------------------------

class SuggestAssertionsRequest(BaseModel):
    testcase_id: str


class ApplyAssertionsRequest(BaseModel):
    suggestions: list[dict[str, Any]]


class ApplySelectorFixRequest(BaseModel):
    step_number: int
    selector: str
    require_verification: bool = False
    target_url: str | None = None


class VerifySelectorRequest(BaseModel):
    step_number: int
    selector: str
    target_url: str | None = None


class FailureAnalysisRequest(BaseModel):
    execution_id: str


class GenerateVariationsRequest(BaseModel):
    testcase_id: str
    strategies: list[str] | None = None
    allow_security_probes: bool = False
    auto_save: bool = False


@router.post("/ai/suggest-assertions")
async def api_suggest_assertions(req: SuggestAssertionsRequest) -> dict[str, Any]:
    """Generate intelligent assertion recommendations for a test case."""
    try:
        _, testcase = resolve_testcase_file(req.testcase_id)
        settings = get_settings()
        provider = _build_configured_provider(settings)
        res = await suggest_assertions(testcase, provider)
        return res.model_dump(mode="json")
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Suggest assertions failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)
        ) from exc


@router.post("/testcases/{identifier}/assertions/apply-suggestions")
async def api_apply_suggested_assertions(
    identifier: str, req: ApplyAssertionsRequest
) -> dict[str, Any]:
    """Batch attach AI suggested assertions to a testcase."""
    try:
        updated_tc = None
        for suggestion in req.suggestions:
            updated_tc = add_custom_assertion(identifier, suggestion)
        if updated_tc is None:
            _, updated_tc = resolve_testcase_file(identifier)
        return updated_tc.model_dump(mode="json")
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Apply suggested assertions failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)
        ) from exc


@router.get("/testcases/{identifier}/selectors/audit")
async def api_audit_selectors(identifier: str) -> dict[str, Any]:
    """Audit all selectors in a testcase for fragility, dynamic IDs, and locators."""
    try:
        _, testcase = resolve_testcase_file(identifier)
        report = audit_testcase_selectors(testcase)
        return report.model_dump(mode="json")
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Selector audit failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)
        ) from exc


@router.post("/testcases/{identifier}/selectors/verify-live")
async def api_verify_selector_live(
    identifier: str, req: VerifySelectorRequest
) -> dict[str, Any]:
    """Probe candidate locator against live DOM, verifying it uniquely resolves to intended element."""
    try:
        _, testcase = resolve_testcase_file(identifier)
        target_step = next((s for s in testcase.steps if s.number == req.step_number), None)
        if target_step is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Step #{req.step_number} not found in testcase {identifier}",
            )

        target_url = req.target_url or target_step.url or testcase.start_url
        if not target_url:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="No target URL found for DOM verification",
            )

        # Enforce allowed hosts (loopback + testcase start_url host)
        allowed_hosts = ["localhost", "127.0.0.1", "::1", "0.0.0.0"]
        if testcase.start_url:
            parsed = urlparse(testcase.start_url)
            if parsed.hostname:
                allowed_hosts.append(parsed.hostname)

        expected_tag = target_step.element.tag_name if target_step.element else None
        expected_text = (target_step.element.text if target_step.element else None) or (
            target_step.element.placeholder if target_step.element else None
        )

        from tracecase.ai.selectors import verify_locator_in_live_dom

        result = await verify_locator_in_live_dom(
            target_url=target_url,
            candidate_selector=req.selector,
            step_number=req.step_number,
            expected_tag=expected_tag,
            expected_text=expected_text,
            allowed_hosts=allowed_hosts,
        )
        return result
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Live selector verification failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)
        ) from exc


@router.post("/testcases/{identifier}/selectors/apply-fix")
async def api_apply_selector_fix(
    identifier: str, req: ApplySelectorFixRequest
) -> dict[str, Any]:
    """Update a step's selector to a resilient locator with optional live DOM verification."""
    try:
        _, testcase = resolve_testcase_file(identifier)

        if req.require_verification:
            target_step = next((s for s in testcase.steps if s.number == req.step_number), None)
            if target_step is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Step #{req.step_number} not found",
                )
            target_url = req.target_url or target_step.url or testcase.start_url
            allowed_hosts = ["localhost", "127.0.0.1", "::1", "0.0.0.0"]
            if testcase.start_url:
                parsed = urlparse(testcase.start_url)
                if parsed.hostname:
                    allowed_hosts.append(parsed.hostname)

            from tracecase.ai.selectors import verify_locator_in_live_dom

            v_res = await verify_locator_in_live_dom(
                target_url=target_url,
                candidate_selector=req.selector,
                step_number=req.step_number,
                expected_tag=target_step.element.tag_name if target_step.element else None,
                expected_text=target_step.element.text if target_step.element else None,
                allowed_hosts=allowed_hosts,
            )
            if not v_res.get("verified"):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"Live DOM verification failed: {v_res.get('reason')}",
                )

        updated_tc = update_testcase_step(
            identifier,
            req.step_number,
            {"element": {"selector": req.selector}},
        )
        return updated_tc.model_dump(mode="json")
    except HTTPException:
        raise
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Apply selector fix failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)
        ) from exc


@router.post("/ai/failure-analysis")
async def api_failure_analysis(req: FailureAnalysisRequest) -> dict[str, Any]:
    """Analyze a failed execution run for root cause, category, and remediation."""
    run = get_execution_run(req.execution_id)
    if not run:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Execution run {req.execution_id} not found",
        )
    try:
        settings = get_settings()
        provider = _build_configured_provider(settings)
        result = await analyze_execution_failure(run, provider)
        return result.model_dump(mode="json")
    except Exception as exc:
        logger.exception("Failure analysis failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)
        ) from exc


@router.post("/ai/generate-variations")
async def api_generate_variations(req: GenerateVariationsRequest) -> list[dict[str, Any]]:
    """Synthesize boundary, security, and format test variations."""
    try:
        _, testcase = resolve_testcase_file(req.testcase_id)
        settings = get_settings()
        provider = _build_configured_provider(settings)
        variations = await generate_smart_variations(
            testcase,
            strategies=req.strategies,  # type: ignore
            provider=provider,
            allow_security_probes=req.allow_security_probes,
        )

        if req.auto_save:
            for v in variations:
                persist_generated_testcase(v.test_case)

        return [v.model_dump(mode="json") for v in variations]
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Generate variations failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)
        ) from exc


@router.get("/ai/coverage-insights")
async def api_coverage_insights(
    project_id: str | None = Query(default=None),
) -> dict[str, Any]:
    """Compute corpus coverage intelligence, untested routes, and test gaps."""
    try:
        testcase_summaries = list_testcases(project_id=project_id)
        testcases: list[TestCase] = []
        for s in testcase_summaries:
            try:
                _, tc = resolve_testcase_file(s["id"])
                testcases.append(tc)
            except Exception:
                continue

        result = analyze_corpus_coverage(testcases)
        return result.model_dump(mode="json")
    except Exception as exc:
        logger.exception("Coverage insights failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)
        ) from exc


# ---------------------------------------------------------------------------
# Negative Test Mutations
# ---------------------------------------------------------------------------

@router.post("/mutations/generate")
async def generate_mutations(req: MutationGenerateRequest) -> list[dict[str, Any]]:
    """Generate negative test mutations for a test case."""
    try:
        _, testcase = resolve_testcase_file(req.testcase_id)
        engine = MutationEngine()
        mutants = engine.generate(testcase, strategies=req.strategies, limit=req.limit)
        return [
            {
                "id": m.testcase.id,
                "name": m.testcase.name,
                "strategy": m.metadata.strategy,
                "description": m.metadata.description,
                "target_step": m.metadata.target_step,
                "mutation_type": m.metadata.mutation_type,
                "original_value": m.metadata.original_value,
                "mutated_value": m.metadata.mutated_value,
                "total_steps": len(m.testcase.steps),
            }
            for m in mutants
        ]
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Mutation generation failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)
        ) from exc


# ---------------------------------------------------------------------------
# Test Repository & Coverage
# ---------------------------------------------------------------------------

@router.get("/repository/search")
async def repo_search(
    query: str | None = None,
    q: str | None = None,
    limit: int = 15,
) -> list[dict[str, Any]]:
    """Full-text search indexed test cases."""
    search_term = query or q or ""
    if not search_term:
        return []
    try:
        return search_testcases(query=search_term, limit=limit)
    except Exception as exc:
        logger.exception("Corpus search failed: %s", exc)
        return []


@router.get("/repository/coverage")
async def repo_coverage() -> dict[str, Any]:
    """Return URL and action coverage statistics."""
    try:
        return get_coverage_report()
    except Exception as exc:
        logger.exception("Coverage report failed: %s", exc)
        return {"total_testcases": 0, "unique_domains": 0, "path_coverage": {}, "action_distribution": {}}


@router.post("/repository/reindex")
async def repo_reindex() -> dict[str, Any]:
    """Scan and index all test cases into FTS5 corpus store."""
    files = find_testcase_files()
    indexed_count = 0
    for f in files:
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
            from tracecase.models import TestCase
            tc = TestCase.model_validate(data)
            index_testcase(tc, f)
            indexed_count += 1
        except Exception:
            continue
    sync_all_testcases_from_disk()
    return {"indexed": indexed_count, "total_files": len(files)}


# ---------------------------------------------------------------------------
# Storage Management & Settings
# ---------------------------------------------------------------------------

@router.get("/storage/summary", response_model=StorageSummary)
async def get_storage_summary_endpoint() -> StorageSummary:
    """Detailed storage metrics across recordings, runs, diffs, explorations, and DB."""
    manager = ArtifactManager()
    return manager.get_storage_summary()


@router.post("/storage/prune", response_model=PruneResult)
async def prune_storage_endpoint(req: PruneRequest) -> PruneResult:
    """Execute fine-grained artifact pruning across age, runs, diffs, or quota."""
    manager = ArtifactManager()
    return manager.prune_artifacts(req)


@router.get("/storage/retention", response_model=RetentionPolicy)
async def get_retention_policy_endpoint() -> RetentionPolicy:
    """Retrieve active artifact retention policy."""
    manager = ArtifactManager()
    return manager.get_policy()


@router.put("/storage/retention", response_model=RetentionPolicy)
async def update_retention_policy_endpoint(policy: RetentionPolicy) -> RetentionPolicy:
    """Update active artifact retention policy."""
    manager = ArtifactManager()
    return manager.save_policy(policy)


@router.get("/storage/stats")
async def storage_stats() -> dict[str, Any]:
    """Calculate disk usage across recordings, screenshots, and databases."""
    manager = ArtifactManager()
    summary = manager.get_storage_summary()
    return {
        "recordings_count": summary.recordings_count,
        "total_size_mb": summary.total_size_mb,
        "screenshots_size_mb": summary.diffs_size_mb + summary.replay_runs_size_mb,
        "screenshots_count": summary.diffs_count + summary.replay_screenshots_count,
        "database_path": summary.database_path,
    }


@router.post("/storage/clean")
async def storage_clean(clean_diffs: bool = True, clean_old_runs: bool = False) -> dict[str, Any]:
    """Prune temporary diff images and replay runs."""
    manager = ArtifactManager()
    req = PruneRequest(clean_diffs=clean_diffs, clean_old_runs=clean_old_runs, dry_run=False)
    res = manager.prune_artifacts(req)
    return {
        "deleted_files": res.deleted_files,
        "freed_mb": res.freed_mb,
    }


@router.get("/ai/runtime/providers")
async def get_ai_runtime_providers() -> list[dict[str, Any]]:
    """List supported local/self-hosted model runtimes and their defaults."""
    from tracecase.ai.runtime import list_provider_specs

    return [spec.model_dump(mode="json") for spec in list_provider_specs()]


@router.get("/ai/runtime/health")
async def get_ai_runtime_health(
    provider: str | None = Query(None),
    base_url: str | None = Query(None),
    model: str | None = Query(None),
    local_only: bool | None = Query(None),
) -> dict[str, Any]:
    """Check connectivity, endpoint policy, latency, and models for the configured local runtime."""
    from tracecase.ai.runtime import check_runtime_health

    current = get_settings()
    eff_provider = provider or current.get("ai_provider", "ollama")
    eff_base = base_url if base_url is not None else current.get("ai_api_base", "http://127.0.0.1:11434")
    eff_model = model if model is not None else current.get("ai_model", "llama3")
    eff_local_only = (
        local_only
        if local_only is not None
        else current.get("ai_local_only", "true").lower() != "false"
    )
    status_obj = check_runtime_health(
        eff_provider,
        eff_base,
        model=eff_model,
        api_key=current.get("ai_api_key"),
        local_only=eff_local_only,
    )
    return status_obj.model_dump(mode="json")


@router.get("/ai/runtime/models")
async def get_ai_runtime_models(
    provider: str | None = Query(None),
    base_url: str | None = Query(None),
    local_only: bool | None = Query(None),
) -> dict[str, Any]:
    """Discover available models and their capability profiles from the local runtime."""
    from tracecase.ai.runtime import ProviderRuntimeError, discover_models

    current = get_settings()
    eff_provider = provider or current.get("ai_provider", "ollama")
    eff_base = base_url if base_url is not None else current.get("ai_api_base", "http://127.0.0.1:11434")
    eff_local_only = (
        local_only
        if local_only is not None
        else current.get("ai_local_only", "true").lower() != "false"
    )
    try:
        models = discover_models(
            eff_provider,
            eff_base,
            api_key=current.get("ai_api_key"),
            local_only=eff_local_only,
        )
        return {
            "provider": eff_provider,
            "base_url": eff_base,
            "local_only": eff_local_only,
            "models": [m.model_dump(mode="json") for m in models],
        }
    except ProviderRuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST
            if exc.kind == "endpoint_blocked"
            else status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"error_kind": exc.kind, "message": str(exc)},
        ) from exc


@router.get("/settings")
async def get_app_settings() -> dict[str, str]:
    return get_settings()


@router.put("/settings")
async def update_app_settings(req: SettingsUpdateRequest) -> dict[str, str]:
    from tracecase.ai.runtime import ProviderRuntimeError, validate_endpoint_policy

    updates = req.get_dict()
    current = get_settings()
    merged = {**current, **updates}
    eff_provider = (merged.get("ai_provider") or "ollama").lower().strip()
    eff_local_only = (merged.get("ai_local_only") or "true").lower() != "false"
    eff_base = merged.get("ai_api_base") or ""
    ai_policy_changed = (
        ("ai_api_base" in updates and updates["ai_api_base"] != current.get("ai_api_base"))
        or ("ai_local_only" in updates and updates["ai_local_only"] != current.get("ai_local_only"))
        or ("ai_provider" in updates and updates["ai_provider"] != current.get("ai_provider"))
    )
    if eff_provider != "null" and eff_local_only and ai_policy_changed:
        try:
            validate_endpoint_policy(eff_base, local_only=True, provider=eff_provider)
        except ProviderRuntimeError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc
    return update_settings(updates)


# ---------------------------------------------------------------------------
# Intelligence Endpoints (Phase 7.5)
# ---------------------------------------------------------------------------

@router.get("/intelligence/git-changes", response_model=GitChangeSet)
async def get_git_changes_endpoint(
    repo_path: str = Query(".", description="Path to repository directory"),
    base_ref: str | None = Query(None, description="Optional base git ref (e.g. main, HEAD~1)"),
    target_ref: str | None = Query(None, description="Optional target git ref (defaults to HEAD)"),
    staged_only: bool = Query(False, description="Whether to inspect only staged changes"),
) -> GitChangeSet:
    """Analyze git changes, diffs, changed selectors, routes, and symbols."""
    analyzer = GitChangeAnalyzer(repo_path)
    return analyzer.analyze_repo(base_ref=base_ref, target_ref=target_ref, staged_only=staged_only)


@router.post("/intelligence/map")
async def build_test_code_mappings_endpoint(
    repo_path: str = Query(".", description="Path to repository workspace"),
    project_id: str = Query("default_project", description="Project ID"),
) -> dict[str, Any]:
    """Scan codebase and testcases to build and persist bidirectional test-to-code mappings."""
    from tracecase.ui.service import find_testcase_files, resolve_testcase_file

    mapper = TestToCodeMapper(repo_path=repo_path, project_id=project_id)
    mapper.scan_codebase()

    tc_files = find_testcase_files()
    testcases: list[TestCase] = []
    for f in tc_files:
        try:
            _, tc = resolve_testcase_file(str(f))
            testcases.append(tc)
        except Exception:
            pass

    graph = mapper.build_graph(testcases, persist=True)
    return {
        "status": "success",
        "project_id": project_id,
        "scanned_code_files": len(mapper.file_indices),
        "total_testcases": len(testcases),
        "total_mappings": len(graph.mappings),
    }


@router.get("/intelligence/mappings", response_model=list[dict[str, Any]])
async def get_test_code_mappings_endpoint(
    testcase_id: str | None = Query(None, description="Filter by testcase ID"),
    file_path: str | None = Query(None, description="Filter by application code file"),
    relation_type: str | None = Query(None, description="Filter by relation type"),
    project_id: str | None = Query("default_project", description="Project ID"),
) -> list[dict[str, Any]]:
    """Retrieve indexed test-to-code mappings from SQLite."""
    return get_test_code_mappings(
        testcase_id=testcase_id,
        file_path=file_path,
        relation_type=relation_type,
        project_id=project_id,
    )


@router.post("/intelligence/impact", response_model=CodeImpactReport)
async def analyze_code_impact_endpoint(
    repo_path: str = Query(".", description="Path to repository workspace"),
    base_ref: str | None = Query(None, description="Optional base git ref (e.g. main, HEAD~1)"),
    target_ref: str | None = Query(None, description="Optional target git ref (defaults to HEAD)"),
    staged_only: bool = Query(False, description="Whether to inspect only staged changes"),
    project_id: str = Query("default_project", description="Project ID"),
) -> CodeImpactReport:
    """Detect git changes and identify impacted regression tests with ranked confidence and evidence."""
    from tracecase.ui.service import find_testcase_files, resolve_testcase_file

    analyzer = GitChangeAnalyzer(repo_path)
    changeset = analyzer.analyze_repo(base_ref=base_ref, target_ref=target_ref, staged_only=staged_only)

    mapper = TestToCodeMapper(repo_path=repo_path, project_id=project_id)
    mapper.scan_codebase()

    tc_files = find_testcase_files()
    testcases: list[TestCase] = []
    test_names: dict[str, str] = {}
    for f in tc_files:
        try:
            _, tc = resolve_testcase_file(str(f))
            testcases.append(tc)
            test_names[tc.id] = tc.name
        except Exception:
            pass

    graph = mapper.build_graph(testcases, persist=False)
    impacted = graph.get_impacted_tests(changeset.files, all_tests=test_names)

    return CodeImpactReport(
        repo_path=str(Path(repo_path).resolve()),
        changeset_summary=changeset.summary,
        impacted_tests=impacted,
        total_impacted_tests=len(impacted),
        total_coverage_mappings=len(graph.mappings),
    )


class EvaluateRiskRequest(BaseModel):
    repo_path: str = "."
    base_ref: str | None = None
    target_ref: str | None = None
    staged_only: bool = False
    project_id: str = "default_project"
    persist: bool = True


@router.post("/intelligence/risk", response_model=PredictiveRiskReport)
async def evaluate_predictive_risk_endpoint(
    request: EvaluateRiskRequest | None = None,
    repo_path: str = Query(".", description="Path to repository workspace"),
    base_ref: str | None = Query(None, description="Optional base git ref (e.g. main, HEAD~1)"),
    target_ref: str | None = Query(None, description="Optional target git ref (defaults to HEAD)"),
    staged_only: bool = Query(False, description="Whether to inspect only staged changes"),
    project_id: str = Query("default_project", description="Project ID"),
    persist: bool = Query(True, description="Whether to persist snapshot to SQLite"),
) -> PredictiveRiskReport:
    """Calculate predictive failure risk scores across all regression tests for current code changes."""
    from tracecase.ui.service import find_testcase_files, resolve_testcase_file

    r_path = request.repo_path if request and request.repo_path != "." else repo_path
    b_ref = (request.base_ref if request else None) or base_ref
    t_ref = (request.target_ref if request else None) or target_ref
    s_only = request.staged_only if request else staged_only
    p_id = request.project_id if request and request.project_id != "default_project" else project_id
    p_persist = request.persist if request is not None else persist

    analyzer = GitChangeAnalyzer(r_path)
    changeset = analyzer.analyze_repo(base_ref=b_ref, target_ref=t_ref, staged_only=s_only)

    mapper = TestToCodeMapper(repo_path=r_path, project_id=p_id)
    mapper.scan_codebase()

    tc_files = find_testcase_files()
    testcases: list[TestCase] = []
    for f in tc_files:
        try:
            _, tc = resolve_testcase_file(str(f))
            testcases.append(tc)
        except Exception:
            pass

    graph = mapper.build_graph(testcases, persist=False)
    scorer = PredictiveRiskScorer(project_id=p_id)
    report = scorer.evaluate_suite_risk(testcases, graph, changeset, persist=p_persist)
    return report


@router.get("/intelligence/risk/snapshots", response_model=list[dict[str, Any]])
async def get_risk_snapshots_endpoint(
    commit_hash: str | None = Query(None, description="Filter by commit hash"),
    testcase_id: str | None = Query(None, description="Filter by testcase ID"),
    project_id: str = Query("default_project", description="Project ID"),
    limit: int = Query(50, ge=1, le=500, description="Maximum snapshots to retrieve"),
) -> list[dict[str, Any]]:
    """Retrieve historical predictive risk calculation snapshots."""
    return get_risk_scores_snapshots(
        commit_hash=commit_hash,
        testcase_id=testcase_id,
        project_id=project_id,
        limit=limit,
    )


# ---------------------------------------------------------------------------
# Intelligent Regression Selection Endpoints (Phase 7.5.4)
# ---------------------------------------------------------------------------

class SelectRegressionRequest(BaseModel):
    repo_path: str = "."
    base_ref: str | None = None
    target_ref: str | None = None
    staged_only: bool = False
    project_id: str = "default_project"
    strategy: SelectionStrategy = "time_budget"
    time_budget: str | float | None = "120s"
    min_risk_tier: str | None = None
    min_risk_score: float | None = None
    top_k: int | None = None
    include_critical_exceptions: bool = False
    fallback_duration_s: float = 15.0
    persist: bool = True


class ExecuteSelectionRequest(BaseModel):
    include_budget_exceptions: bool = False
    concurrency: int = 2
    browser: str = "chromium"
    headed: bool = False
    heal: bool = True
    assertions: bool = True
    visual_diff: bool = False
    retries: int = 1


@router.post("/intelligence/select", response_model=RegressionSelectionResult)
async def select_regression_endpoint(
    request: SelectRegressionRequest | None = None,
    repo_path: str = Query(".", description="Path to repository workspace"),
    base_ref: str | None = Query(None, description="Optional base git ref (e.g. main, HEAD~1)"),
    target_ref: str | None = Query(None, description="Optional target git ref (defaults to HEAD)"),
    staged_only: bool = Query(False, description="Whether to inspect only staged changes"),
    project_id: str = Query("default_project", description="Project ID"),
    strategy: SelectionStrategy = Query("time_budget", description="Selection strategy: time_budget, risk_threshold, top_k, combined"),
    time_budget: str | None = Query("120s", description="Time budget (e.g. 120s, 2m)"),
    min_risk_tier: str | None = Query(None, description="Minimum risk tier (critical, high, medium, low)"),
    min_risk_score: float | None = Query(None, description="Minimum raw risk score (0-100)"),
    top_k: int | None = Query(None, description="Maximum test count for top_k strategy"),
    include_critical_exceptions: bool = Query(False, description="Whether to include critical tests exceeding time budget"),
    fallback_duration_s: float = Query(15.0, description="Fallback execution duration in seconds"),
    persist: bool = Query(True, description="Whether to persist selection snapshot to SQLite"),
) -> RegressionSelectionResult:
    """Select the highest-value regression tests given git changes, risk scores, and duration constraints."""
    from tracecase.ui.service import find_testcase_files, resolve_testcase_file

    r_path = request.repo_path if request and request.repo_path != "." else repo_path
    b_ref = (request.base_ref if request else None) or base_ref
    t_ref = (request.target_ref if request else None) or target_ref
    s_only = request.staged_only if request else staged_only
    p_id = request.project_id if request and request.project_id != "default_project" else project_id
    strat = request.strategy if request and request.strategy != "time_budget" else strategy
    t_budget = request.time_budget if request and request.time_budget != "120s" else time_budget
    m_tier = (request.min_risk_tier if request else None) or min_risk_tier
    m_score = (request.min_risk_score if request else None) or min_risk_score
    t_k = (request.top_k if request else None) or top_k
    inc_crit = request.include_critical_exceptions if request else include_critical_exceptions
    fb_dur = request.fallback_duration_s if request and request.fallback_duration_s != 15.0 else fallback_duration_s
    p_persist = request.persist if request is not None else persist

    # 1. Analyze git changes
    analyzer = GitChangeAnalyzer(r_path)
    changeset = analyzer.analyze_repo(base_ref=b_ref, target_ref=t_ref, staged_only=s_only)

    # 2. Build code mapping graph
    mapper = TestToCodeMapper(repo_path=r_path, project_id=p_id)
    mapper.scan_codebase()

    tc_files = find_testcase_files()
    testcases: list[TestCase] = []
    for f in tc_files:
        try:
            _, tc = resolve_testcase_file(str(f))
            testcases.append(tc)
        except Exception:
            pass

    graph = mapper.build_graph(testcases, persist=False)

    # 3. Calculate predictive risk scores
    scorer = PredictiveRiskScorer(project_id=p_id)
    risk_report = scorer.evaluate_suite_risk(testcases, graph, changeset, persist=False)

    # 4. Run intelligent selection
    selector = IntelligentRegressionSelector(
        project_id=p_id,
        fallback_duration_s=fb_dur,
    )
    result = selector.select(
        testcases=testcases,
        risk_report=risk_report,
        strategy=strat,
        time_budget=t_budget,
        min_risk_tier=m_tier,
        min_risk_score=m_score,
        top_k=t_k,
        include_critical_exceptions=inc_crit,
        persist=p_persist,
    )
    if p_persist:
        try:
            explainer = PrioritizationExplainer(project_id=p_id)
            explainer.build_report(
                selection=result,
                risk_report=risk_report,
                changeset=changeset,
                graph=graph,
                persist=True,
            )
        except Exception as exc:
            logger.warning("Failed to auto-generate decision traces for selection %s: %s", result.id, exc)
    return result


@router.get("/intelligence/selections", response_model=list[dict[str, Any]])
async def get_regression_selections_endpoint(
    project_id: str = Query("default_project", description="Project ID"),
    commit_hash: str | None = Query(None, description="Filter by commit hash"),
    limit: int = Query(50, ge=1, le=500, description="Maximum snapshots to retrieve"),
) -> list[dict[str, Any]]:
    """Retrieve historical regression selection summaries."""
    return get_regression_selections(
        project_id=project_id,
        commit_hash=commit_hash,
        limit=limit,
    )


@router.get("/intelligence/selections/{selection_id}", response_model=dict[str, Any])
async def get_regression_selection_detail_endpoint(selection_id: str) -> dict[str, Any]:
    """Retrieve a complete regression selection snapshot including per-test decisions."""
    sel = get_regression_selection_by_id(selection_id)
    if not sel:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Regression selection '{selection_id}' not found.",
        )
    return sel


@router.post("/intelligence/selections/{selection_id}/execute")
async def execute_regression_selection_endpoint(
    selection_id: str,
    req: ExecuteSelectionRequest | None = None,
) -> dict[str, Any]:
    """Launch execution for test cases chosen by an intelligent regression selection snapshot."""
    sel = get_regression_selection_by_id(selection_id)
    if not sel:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Regression selection '{selection_id}' not found.",
        )

    options = req or ExecuteSelectionRequest()
    test_ids = list(sel.get("selected_test_ids") or [])

    if options.include_budget_exceptions:
        budget_exceptions = sel.get("budget_exceptions") or []
        for be in budget_exceptions:
            if be not in test_ids:
                test_ids.append(be)

    if not test_ids:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No test cases to execute in this selection.",
        )

    try:
        batch = await orchestrator.start_batch_execution(
            testcase_ids=test_ids,
            concurrency=options.concurrency,
            project_id=sel.get("project_id", "default_project"),
            browser=options.browser,
            headed=options.headed,
            heal=options.heal,
            assertions=options.assertions,
            visual_diff=options.visual_diff,
            retries=options.retries,
        )
        return {
            "status": "launched",
            "selection_id": selection_id,
            "batch_id": batch.get("id"),
            "total_tests": len(test_ids),
            "testcase_ids": test_ids,
            "batch": batch,
        }
    except Exception as exc:
        logger.exception("Failed to launch batch execution for selection %s: %s", selection_id, exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Execution launch failed: {exc}",
        ) from exc


class DecisionOverrideRequest(BaseModel):
    testcase_id: str
    override_decision: str  # "selected" or "excluded"
    override_reason: str
    project_id: str | None = None


def _reconstruct_selection_obj(sel: dict[str, Any]) -> RegressionSelectionResult:
    """Helper to convert stored selection dict into RegressionSelectionResult."""
    tests_data = sel.get("tests") or []
    items = [SelectedTestItem(**t) for t in tests_data]
    return RegressionSelectionResult(
        id=sel["id"],
        project_id=sel.get("project_id", "default_project"),
        commit_hash=sel.get("commit_hash"),
        branch=sel.get("branch"),
        created_at=sel.get("created_at", ""),
        strategy=sel.get("strategy", "time_budget"),
        strategy_params=sel.get("strategy_params") or {},
        time_budget_s=sel.get("time_budget_s"),
        total_tests_considered=sel.get("total_tests_considered", len(items)),
        selected_count=sel.get("selected_count", len(sel.get("selected_test_ids") or [])),
        excluded_count=sel.get("excluded_count", len(sel.get("excluded_test_ids") or [])),
        budget_exception_count=sel.get("budget_exception_count", len(sel.get("budget_exceptions") or [])),
        estimated_total_duration_s=sel.get("estimated_total_duration_s", 0.0),
        risk_coverage_pct=sel.get("risk_coverage_pct", 0.0),
        critical_coverage_pct=sel.get("critical_coverage_pct", 0.0),
        selected_test_ids=sel.get("selected_test_ids") or [],
        excluded_test_ids=sel.get("excluded_test_ids") or [],
        budget_exceptions=sel.get("budget_exceptions") or [],
        tests=items,
    )


@router.get("/intelligence/selections/{selection_id}/explanations", response_model=list[dict[str, Any]])
async def get_regression_selection_explanations_endpoint(selection_id: str) -> list[dict[str, Any]]:
    """Retrieve auditable decision traces and evidence categorization for a selection."""
    sel = get_regression_selection_by_id(selection_id)
    if not sel:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Regression selection '{selection_id}' not found.",
        )
    traces = get_decision_traces(selection_id)
    if traces:
        return traces
    # Fallback: if traces weren't precomputed, reconstruct explanations from stored selection tests
    selection_obj = _reconstruct_selection_obj(sel)
    explainer = PrioritizationExplainer(project_id=sel.get("project_id", "default_project"))
    explainer.build_report(selection_obj, persist=True)
    return get_decision_traces(selection_id)


@router.get("/intelligence/selections/{selection_id}/report")
async def get_regression_selection_report_endpoint(
    selection_id: str,
    format: str = Query("markdown", description="Report format: markdown or json"),
) -> Any:
    """Generate or retrieve a publication-ready regression prioritization report."""
    sel = get_regression_selection_by_id(selection_id)
    if not sel:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Regression selection '{selection_id}' not found.",
        )
    selection_obj = _reconstruct_selection_obj(sel)
    explainer = PrioritizationExplainer(project_id=sel.get("project_id", "default_project"))
    report = explainer.build_report(selection_obj, persist=False)
    if format.lower() == "markdown":
        return PlainTextResponse(content=report.markdown_report, media_type="text/markdown")
    return report.model_dump()


@router.get("/intelligence/selections/{selection_id}/manifest", response_model=dict[str, Any])
async def get_regression_selection_manifest_endpoint(selection_id: str) -> dict[str, Any]:
    """Generate machine-readable JSON manifest for CI/PR pull request automation."""
    sel = get_regression_selection_by_id(selection_id)
    if not sel:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Regression selection '{selection_id}' not found.",
        )
    selection_obj = _reconstruct_selection_obj(sel)
    explainer = PrioritizationExplainer(project_id=sel.get("project_id", "default_project"))
    report = explainer.build_report(selection_obj, persist=False)
    return explainer.generate_json_manifest(report)


@router.post("/intelligence/selections/{selection_id}/override")
async def override_selection_decision_endpoint(
    selection_id: str,
    req: DecisionOverrideRequest,
) -> dict[str, Any]:
    """Record explicit user approval or exclusion override for a test with audit rationale."""
    sel = get_regression_selection_by_id(selection_id)
    if not sel:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Regression selection '{selection_id}' not found.",
        )
    # Project isolation check
    if req.project_id and req.project_id != sel.get("project_id", "default_project"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: Project ID mismatch. Cannot override selection belonging to another project.",
        )
    # Ensure testcase belongs to this selection candidates
    all_candidate_ids = set(
        (sel.get("selected_test_ids") or [])
        + (sel.get("excluded_test_ids") or [])
        + (sel.get("budget_exceptions") or [])
        + [t.get("testcase_id") for t in (sel.get("tests") or [])]
    )
    if all_candidate_ids and req.testcase_id not in all_candidate_ids:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Testcase '{req.testcase_id}' does not belong to selection '{selection_id}'.",
        )
    if req.override_decision not in ("selected", "excluded", "user_excluded"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="override_decision must be 'selected' or 'excluded'",
        )
    if not req.override_reason or not req.override_reason.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="override_reason is required for auditability.",
        )
    res = record_user_decision_override(
        selection_id=selection_id,
        testcase_id=req.testcase_id,
        override_decision=req.override_decision,
        override_reason=req.override_reason.strip(),
    )
    return {"status": "ok", "override": res}



# ---------------------------------------------------------------------------
# Autonomous Exploration Endpoints
# ---------------------------------------------------------------------------

@router.post("/autonomous/explore")
async def start_autonomous_exploration(config: ExplorationConfig) -> dict[str, Any]:
    """Start a new background autonomous exploration run."""
    try:
        run_record = await exploration_controller.start_exploration(config)
        return run_record
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to start exploration: {exc}",
        )


@router.get("/autonomous/runs")
async def list_exploration_runs_endpoint(
    project_id: str | None = Query(None, description="Optional project filter")
) -> list[dict[str, Any]]:
    """List historical and active autonomous exploration runs."""
    return exploration_controller.list_runs(project_id=project_id)


@router.get("/autonomous/runs/{exploration_id}")
async def get_exploration_run_endpoint(exploration_id: str) -> dict[str, Any]:
    """Get metadata and status of an exploration run."""
    run = exploration_controller.get_run(exploration_id)
    if not run:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Exploration run '{exploration_id}' not found",
        )
    return run


@router.get("/autonomous/runs/{exploration_id}/graph")
async def get_exploration_graph_endpoint(exploration_id: str) -> dict[str, Any]:
    """Get full navigation graph (pages, transitions, forms) of an exploration run."""
    run = exploration_controller.get_run(exploration_id)
    if not run:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Exploration run '{exploration_id}' not found",
        )
    return exploration_controller.get_graph(exploration_id)


@router.post("/autonomous/runs/{exploration_id}/cancel")
async def cancel_exploration_run_endpoint(exploration_id: str) -> dict[str, Any]:
    """Cancel a running autonomous exploration job."""
    success = await exploration_controller.cancel_exploration(exploration_id)
    return {"exploration_id": exploration_id, "cancelled": success}


@router.delete("/autonomous/runs/{exploration_id}")
async def delete_exploration_run_endpoint(exploration_id: str) -> dict[str, Any]:
    """Delete an exploration run and its persisted graph."""
    success = exploration_controller.delete_run(exploration_id)
    if not success:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Exploration run '{exploration_id}' not found",
        )
    return {"exploration_id": exploration_id, "deleted": True}


class SynthesizeRequest(BaseModel):
    project_id: str = "default_project"
    max_journeys: int = Field(default=6, ge=1, le=20)


class DraftApproveRequest(BaseModel):
    custom_name: str | None = None
    modifications: dict[str, Any] | None = None
    expected_version: int | None = None
    expected_content_hash: str | None = None
    suite_id: str | None = None
    reviewer: str | None = None
    notes: str | None = None
    require_validation: bool = False


class DraftRejectRequest(BaseModel):
    reason: str | None = None


@router.post("/autonomous/runs/{exploration_id}/synthesize")
async def synthesize_journeys_endpoint(
    exploration_id: str, req: SynthesizeRequest | None = None
) -> list[dict[str, Any]]:
    """Synthesize test journey drafts from an exploration graph."""
    run = exploration_controller.get_run(exploration_id)
    if not run:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Exploration run '{exploration_id}' not found",
        )

    graph_dict = exploration_controller.get_graph(exploration_id)
    if not graph_dict or not graph_dict.get("nodes"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot synthesize journeys: exploration graph has no discovered page nodes.",
        )

    # Convert graph dict into AppNavigationGraph model
    from tracecase.exploration.models import PageNode, PageTransition
    nodes = {url: PageNode(**n) for url, n in graph_dict.get("nodes", {}).items()}
    transitions = [PageTransition(**t) for t in graph_dict.get("transitions", [])]
    graph = AppNavigationGraph(
        exploration_id=exploration_id,
        start_url=graph_dict.get("start_url", run["start_url"]),
        nodes=nodes,
        transitions=transitions,
    )

    proj_id = req.project_id if req else "default_project"
    max_j = req.max_journeys if req else 6
    drafts = synthesize_test_journeys(graph=graph, project_id=proj_id, max_journeys=max_j)

    saved_drafts = []
    for d in drafts:
        saved = save_synthesized_draft(d.model_dump(mode="json"))
        saved_drafts.append(saved)

    return saved_drafts


@router.get("/autonomous/drafts")
async def list_drafts_endpoint(
    project_id: str | None = Query(None, description="Filter by project"),
    exploration_id: str | None = Query(None, description="Filter by exploration"),
    status: str | None = Query(None, description="Filter by status (pending, approved, rejected)"),
) -> list[dict[str, Any]]:
    """List synthesized test journey drafts."""
    return list_synthesized_drafts(
        project_id=project_id, exploration_id=exploration_id, status=status
    )


@router.get("/autonomous/drafts/{draft_id}")
async def get_draft_endpoint(draft_id: str) -> dict[str, Any]:
    """Get details of a synthesized test journey draft."""
    draft = get_synthesized_draft(draft_id)
    if not draft:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Draft '{draft_id}' not found",
        )
    return draft


@router.post("/autonomous/drafts/{draft_id}/approve")
async def approve_draft_endpoint(
    draft_id: str, req: DraftApproveRequest | None = None
) -> dict[str, Any]:
    """Approve a test journey draft and promote it into an executable TestCase."""
    try:
        custom_name = req.custom_name if req else None
        modifications = req.modifications if req else None
        expected_version = req.expected_version if req else None
        expected_content_hash = req.expected_content_hash if req else None
        suite_id = req.suite_id if req else None
        reviewer = req.reviewer if req else None
        notes = req.notes if req else None
        require_validation = req.require_validation if req else False

        result = approve_synthesized_draft(
            draft_id=draft_id,
            custom_name=custom_name,
            modifications=modifications,
            expected_version=expected_version,
            expected_content_hash=expected_content_hash,
            suite_id=suite_id,
            reviewer=reviewer,
            notes=notes,
            require_validation=require_validation,
        )
        return result
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Failed approving draft %s: %s", draft_id, exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed approving draft: {exc}",
        ) from exc


@router.get("/autonomous/drafts/{draft_id}/snapshots")
async def list_draft_snapshots_endpoint(draft_id: str) -> list[dict[str, Any]]:
    """List all historical immutable snapshots for a draft."""
    draft = get_synthesized_draft(draft_id)
    if not draft:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Draft '{draft_id}' not found",
        )
    return list_draft_snapshots(draft_id)


@router.get("/autonomous/drafts/{draft_id}/snapshots/{version}")
async def get_draft_snapshot_endpoint(draft_id: str, version: int) -> dict[str, Any]:
    """Get a specific immutable draft snapshot by version number."""
    snap = get_draft_snapshot(draft_id, version)
    if not snap:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Snapshot version {version} not found for draft '{draft_id}'",
        )
    return snap


@router.get("/autonomous/drafts/{draft_id}/diff")
async def diff_draft_snapshots_endpoint(
    draft_id: str,
    v1: int = Query(..., description="Base version"),
    v2: int = Query(..., description="Target version to compare against"),
) -> dict[str, Any]:
    """Compute structured step diff between two draft versions."""
    try:
        return diff_draft_snapshots(draft_id, v1, v2)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/autonomous/drafts/{draft_id}/reject")
async def reject_draft_endpoint(
    draft_id: str, req: DraftRejectRequest | None = None
) -> dict[str, Any]:
    """Reject a test journey draft with optional reason."""
    reason = req.reason if req else "Rejected by reviewer"
    success = reject_synthesized_draft(draft_id=draft_id, reason=reason)
    if not success:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Draft '{draft_id}' not found",
        )
    return {"draft_id": draft_id, "status": "rejected", "reason": reason}


class DraftUpdateRequest(BaseModel):
    name: str | None = None
    description: str | None = None
    steps: list[dict[str, Any]] | None = None


class RequirementsPlanRequest(BaseModel):
    requirement: str
    exploration_id: str
    project_id: str = "default_project"


class RegressionSelectRequest(BaseModel):
    changed_routes: list[str] = Field(default_factory=list)
    changed_selectors: list[str] = Field(default_factory=list)
    project_id: str = "default_project"
    max_recommendations: int = Field(default=15, ge=1, le=50)


@router.put("/autonomous/drafts/{draft_id}")
async def update_draft_endpoint(
    draft_id: str, req: DraftUpdateRequest
) -> dict[str, Any]:
    """
    Update a draft journey.
    
    Security Guardrail: If previously approved, content modifications reset
    approval status to 'pending' to prevent unreviewed test mutations.
    """
    updated = update_synthesized_draft(
        draft_id=draft_id,
        name=req.name,
        description=req.description,
        steps=req.steps,
    )
    if not updated:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Draft '{draft_id}' not found",
        )
    return updated


class DraftValidateRequest(BaseModel):
    browser: str = "chromium"
    headless: bool = True
    allow_destructive: bool = False
    action_timeout_ms: int = 10000


@router.post("/autonomous/drafts/{draft_id}/validate")
async def validate_draft_endpoint(
    draft_id: str,
    req: DraftValidateRequest = DraftValidateRequest(),
) -> dict[str, Any]:
    """
    Validate a synthesized draft journey inside an isolated Playwright sandbox.
    
    Guarantees:
    - Dedicated browser context per execution.
    - Deterministic pre-execution selector and visibility validation.
    - Safety boundaries block destructive actions unless explicitly authorized.
    - Traces, screenshots, and logs collected safely.
    - Never automatically approves or promotes the draft.
    """
    from tracecase.requirements.validation import (
        SandboxSafetyPolicy,
        get_validation_orchestrator,
    )

    draft = get_synthesized_draft(draft_id)
    if not draft:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Draft '{draft_id}' not found",
        )

    policy = SandboxSafetyPolicy(
        allow_destructive=req.allow_destructive,
        action_timeout_ms=req.action_timeout_ms,
    )
    orchestrator = get_validation_orchestrator()
    report = await orchestrator.validate_draft(
        draft_or_id=draft_id,
        policy=policy,
        browser=req.browser,
        headless=req.headless,
    )
    return report.model_dump(mode="json")


@router.get("/autonomous/drafts/{draft_id}/validation")
async def get_latest_draft_validation_endpoint(draft_id: str) -> dict[str, Any]:
    """Get the latest sandbox validation report for a draft."""
    from tracecase.ui.db import get_latest_draft_validation

    res = get_latest_draft_validation(draft_id)
    if not res:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No validation reports found for draft '{draft_id}'.",
        )
    return res


@router.get("/autonomous/drafts/{draft_id}/validations")
async def list_draft_validations_endpoint(draft_id: str) -> list[dict[str, Any]]:
    """List all historical validation reports for a draft."""
    from tracecase.ui.db import list_draft_validations

    return list_draft_validations(draft_id)


@router.post("/autonomous/drafts/{draft_id}/validation/cancel")
async def cancel_draft_validation_endpoint(draft_id: str) -> dict[str, Any]:
    """Cancel an active background sandbox validation for a draft."""
    from tracecase.requirements.validation import get_validation_orchestrator

    orchestrator = get_validation_orchestrator()
    cancelled = orchestrator.cancel_validation(draft_id)
    return {"draft_id": draft_id, "cancelled": cancelled}



@router.post("/autonomous/requirements/plan")
async def plan_requirement_endpoint(req: RequirementsPlanRequest) -> dict[str, Any]:
    """
    Map natural language user stories/requirements against an exploration graph.
    Computes coverage gaps and synthesizes an evidence-backed test journey draft.
    """
    graph_dict = exploration_controller.get_graph(req.exploration_id)
    if not graph_dict or not graph_dict.get("nodes"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Exploration '{req.exploration_id}' has no navigation graph nodes.",
        )

    from tracecase.exploration.models import PageNode, PageTransition
    nodes = {url: PageNode(**n) for url, n in graph_dict.get("nodes", {}).items()}
    transitions = [PageTransition(**t) for t in graph_dict.get("transitions", [])]
    graph = AppNavigationGraph(
        exploration_id=req.exploration_id,
        start_url=graph_dict.get("start_url", ""),
        nodes=nodes,
        transitions=transitions,
    )

    plan_result = plan_requirement_against_graph(
        requirement=req.requirement,
        graph=graph,
        project_id=req.project_id,
    )

    # If draft was synthesized, persist it into synthesized_drafts as pending review
    if plan_result.get("synthesized_draft"):
        saved = save_synthesized_draft(plan_result["synthesized_draft"])
        plan_result["synthesized_draft"] = saved

    return plan_result


@router.post("/autonomous/regression/select")
async def select_regression_endpoint(req: RegressionSelectRequest) -> dict[str, Any]:
    """
    Analyze code/DOM change impact and select an intelligent regression test subset.
    """
    return select_intelligent_regression_suite(
        changed_routes=req.changed_routes,
        changed_selectors=req.changed_selectors,
        project_id=req.project_id,
        max_recommendations=req.max_recommendations,
    )


# ---------------------------------------------------------------------------
# CI Quality Gate & Regression Drift Dashboard Endpoints (Phase 8.4)
# ---------------------------------------------------------------------------

@router.get("/ci/runs")
def list_ci_quality_gate_runs(
    project_id: str | None = None,
    branch: str | None = None,
    status: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """List CI quality gate execution runs with filtering."""
    return get_ci_runs(
        project_id=project_id,
        branch=branch,
        status=status,
        limit=limit,
        offset=offset,
    )


@router.get("/ci/runs/{run_id}")
def get_ci_quality_gate_run(run_id: str) -> dict[str, Any]:
    """Retrieve full details of a CI quality gate execution run."""
    run = get_ci_run_by_id(run_id)
    if not run:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"CI run '{run_id}' not found",
        )
    return run


@router.get("/ci/runs/{run_id}/drift")
def get_ci_run_regression_drift(run_id: str) -> dict[str, Any]:
    """Retrieve categorized regression drift items and summary for a CI run."""
    run = get_ci_run_by_id(run_id)
    if not run:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"CI run '{run_id}' not found",
        )

    drift_items = get_ci_drift_for_run(run_id)

    # Group items by classification
    grouped: dict[str, list[dict[str, Any]]] = {
        "new_regressions": [],
        "pre_existing_failures": [],
        "fixed_regressions": [],
        "newly_flaky": [],
        "persistent_flaky": [],
        "stable_passes": [],
        "unknown_baseline": [],
        "definition_drift": [],
    }

    for item in drift_items:
        cls_name = item.get("classification")
        if cls_name == "new_regression":
            grouped["new_regressions"].append(item)
        elif cls_name == "pre_existing_failure":
            grouped["pre_existing_failures"].append(item)
        elif cls_name == "fixed_regression":
            grouped["fixed_regressions"].append(item)
        elif cls_name == "partial_recovery":
            grouped.setdefault("partial_recovery", []).append(item)
        elif cls_name == "newly_flaky":
            grouped["newly_flaky"].append(item)
        elif cls_name == "persistent_flaky":
            grouped["persistent_flaky"].append(item)
        elif cls_name == "stable_pass":
            grouped["stable_passes"].append(item)
        elif cls_name in ("unknown_baseline_failure", "new_test_pass"):
            grouped["unknown_baseline"].append(item)

        if item.get("test_definition_drift"):
            grouped["definition_drift"].append(item)

    return {
        "run_id": run_id,
        "base_commit": run.get("base_ref"),
        "pr_commit": run.get("commit_hash"),
        "branch": run.get("branch"),
        "summary": run.get("drift_summary") or {},
        "grouped": grouped,
        "total_items": len(drift_items),
        "items": drift_items,
    }


@router.post("/ci/ingest")
def ingest_ci_run_manifest(
    payload: dict[str, Any],
    authorization: str | None = Header(default=None),
    x_tracecase_token: str | None = Header(default=None),
) -> dict[str, Any]:
    """Ingest a CI quality gate run manifest or result payload from hosted CI pipelines (GitHub/GitLab)."""
    # 1. Validate Token if configured
    settings = get_settings()
    configured_token = settings.get("ci_api_token")
    if configured_token:
        import secrets
        provided = ""
        if authorization and authorization.lower().startswith("bearer "):
            provided = authorization[7:].strip()
        elif x_tracecase_token:
            provided = x_tracecase_token.strip()

        if not secrets.compare_digest(provided, configured_token):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or missing Tracecase CI ingestion token",
            )

    # 2. Extract run metadata from payload (supports both manifest schema and CIRunResult)
    manifest = payload.get("manifest") or payload
    schema_ver = manifest.get("schema_version")
    if schema_ver and schema_ver not in ("1.0.0", "1.1.0"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Unsupported manifest schema version: '{schema_ver}'. Supported versions: 1.0.0, 1.1.0",
        )

    run_id = manifest.get("run_id") or manifest.get("id") or f"ci_ingest_{uuid.uuid4().hex[:10]}"
    project_id = manifest.get("project_id", "default_project")
    commit_hash = manifest.get("commit") or manifest.get("commit_hash", "HEAD")
    branch = manifest.get("branch")
    base_ref = manifest.get("base_ref") or manifest.get("baseline_commit")
    exit_code = int(manifest.get("exit_code", 0))

    gate = manifest.get("gate") or manifest.get("gate_result") or {}
    metrics = gate.get("metrics") or manifest.get("metrics") or {}
    drift = manifest.get("drift") or manifest.get("drift_summary") or {}
    test_results = manifest.get("tests") or manifest.get("test_results") or []

    run_record = {
        "run_id": run_id,
        "project_id": project_id,
        "commit_hash": commit_hash,
        "branch": branch,
        "base_ref": base_ref,
        "target_ref": manifest.get("target_ref"),
        "exit_code": exit_code,
        "duration_seconds": float(manifest.get("duration_seconds", 0.0)),
        "gate_result": gate,
        "total_considered": int(manifest.get("total_considered", len(test_results))),
        "selected_count": int(manifest.get("selected_count", len(test_results))),
        "executed_count": int(manifest.get("executed_count", len(test_results))),
        "test_results": test_results,
        "drift_summary": drift,
        "error_category": manifest.get("error_category"),
        "error_detail": manifest.get("error_detail"),
        "created_at": manifest.get("timestamp") or manifest.get("created_at") or datetime.now().isoformat(),
    }

    # 3. Persist into ci_runs
    save_ci_run(run_record)

    # 4. If drift items are present, persist into ci_drift_records
    from tracecase.ci.drift.analytics import DriftAnalytics
    from tracecase.ci.drift.models import DriftAnalysisResult, DriftClassification, TestDriftItem

    drift_items_raw = drift.get("items") or []
    if drift_items_raw:
        items = []
        for it in drift_items_raw:
            items.append(
                TestDriftItem(
                    testcase_id=it.get("testcase_id", ""),
                    testcase_name=it.get("testcase_name") or it.get("testcase_id", ""),
                    classification=DriftClassification(it.get("classification", "stable_pass")),
                    pr_status=it.get("pr_status", "passed"),
                    base_status=it.get("base_status"),
                    test_definition_drift=bool(it.get("test_definition_drift", False)),
                    base_duration_ms=it.get("base_duration_ms"),
                    pr_duration_ms=float(it.get("pr_duration_ms", 0.0)),
                    duration_delta_ms=it.get("duration_delta_ms"),
                    explanation=it.get("explanation", ""),
                )
            )

        analytics = DriftAnalytics()
        drift_res = DriftAnalysisResult(
            run_id=run_id,
            project_id=project_id,
            base_commit=base_ref,
            pr_commit=commit_hash,
            browser=manifest.get("browser", "chromium"),
            total_compared=len(items),
            new_regressions_count=int(drift.get("new_regressions_count", 0)),
            pre_existing_failures_count=int(drift.get("pre_existing_failures_count", 0)),
            fixed_regressions_count=int(drift.get("fixed_regressions_count", 0)),
            newly_flaky_count=int(drift.get("newly_flaky_count", 0)),
            items=items,
        )
        analytics.save_drift_result(drift_res)

    return {
        "status": "ingested",
        "run_id": run_id,
        "project_id": project_id,
        "gate_status": "PASSED" if gate.get("passed") else ("ERROR" if exit_code == 3 else "FAILED"),
        "total_tests": len(test_results),
        "drift_items_count": len(drift_items_raw),
    }


@router.get("/ci/runs/{run_id}/visual-diff/{testcase_id}")
def get_ci_visual_diff_evidence(
    run_id: str,
    testcase_id: str,
    project_id: str | None = None,
) -> dict[str, Any]:
    """Retrieve side-by-side execution evidence, screenshots, and logs for a testcase with security validation."""
    run = get_ci_run_by_id(run_id)
    if not run:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"CI run '{run_id}' not found",
        )

    # Project ownership validation
    if project_id and run.get("project_id") != project_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Run does not belong to requested project",
        )

    # Find PR test result
    test_results = run.get("test_results") or []
    pr_test = next((t for t in test_results if t.get("testcase_id") == testcase_id), None)

    # Find drift item
    drift_items = get_ci_drift_for_run(run_id)
    drift_item = next((d for d in drift_items if d.get("testcase_id") == testcase_id), None)

    tc_name = testcase_id
    if pr_test and pr_test.get("name"):
        tc_name = pr_test["name"]
    elif drift_item and drift_item.get("testcase_name"):
        tc_name = drift_item["testcase_name"]

    # Safe artifact path verification using canonical path resolution and containment checking
    def _safe_artifact_path(raw: str | None) -> str | None:
        if not raw:
            return None
        try:
            target = Path(raw).resolve()
            allowed_roots = [
                Path.cwd().resolve(),
                (Path.cwd() / ".tracecase").resolve(),
                (Path.cwd() / "tracecase-reports").resolve(),
            ]
            if not any(target.is_relative_to(root) for root in allowed_roots):
                return None
            return str(target) if (target.exists() and target.is_file()) else None
        except Exception:
            return None

    pr_raw_ss = pr_test.get("screenshot_path") if pr_test else None
    pr_safe_ss = _safe_artifact_path(pr_raw_ss)

    pr_raw_trace = pr_test.get("trace_path") if pr_test else None
    pr_safe_trace = _safe_artifact_path(pr_raw_trace)

    # PR evidence
    pr_evidence = {
        "status": pr_test.get("status") if pr_test else (drift_item.get("pr_status") if drift_item else "unknown"),
        "duration_ms": pr_test.get("duration_ms") if pr_test else (drift_item.get("pr_duration_ms", 0.0) if drift_item else 0.0),
        "error_message": pr_test.get("error_message") if pr_test else (drift_item.get("details", {}).get("pr_error_message") if drift_item else None),
        "screenshot_path": pr_safe_ss,
        "trace_path": pr_safe_trace,
        "failed_step": pr_test.get("failed_step") if pr_test else None,
        "has_screenshot": pr_safe_ss is not None,
    }

    # Base evidence
    base_raw_ss = drift_item.get("details", {}).get("base_screenshot_path") if drift_item else None
    base_safe_ss = _safe_artifact_path(base_raw_ss)

    base_evidence = {
        "status": drift_item.get("base_status") if drift_item else "unknown",
        "duration_ms": drift_item.get("base_duration_ms") if drift_item else 0.0,
        "error_message": drift_item.get("details", {}).get("base_error_message") if drift_item else None,
        "screenshot_path": base_safe_ss,
        "trace_path": None,
        "failed_step": None,
        "has_screenshot": base_safe_ss is not None,
    }

    # Distinguish unavailable evidence from identical
    if pr_safe_ss and base_safe_ss:
        diff_status = "available"
        similarity = 1.0 if pr_evidence["status"] == base_evidence["status"] else 0.0
    elif not pr_safe_ss and not base_safe_ss:
        diff_status = "unavailable"
        similarity = None
    else:
        diff_status = "partial"
        similarity = None

    return {
        "run_id": run_id,
        "testcase_id": testcase_id,
        "testcase_name": tc_name,
        "classification": drift_item.get("classification") if drift_item else "unknown",
        "duration_delta_ms": drift_item.get("duration_delta_ms") if drift_item else None,
        "test_definition_drift": bool(drift_item.get("test_definition_drift")) if drift_item else False,
        "visual_diff_status": diff_status,
        "pr_evidence": pr_evidence,
        "base_evidence": base_evidence,
        "visual_diff_available": diff_status == "available",
        "similarity_score": similarity,
        "environment_parity": {
            "browser": run.get("metrics", {}).get("browser", "chromium"),
            "viewport": run.get("metrics", {}).get("viewport", "1280x720"),
        },
    }


@router.get("/ci/analytics")
def get_ci_historical_analytics(
    project_id: str | None = None,
    days: int = 30,
) -> dict[str, Any]:
    """Retrieve historical CI analytics, pass rate trends, and flakiness leaderboards."""
    return get_ci_analytics(project_id=project_id, days=days)


# ---------------------------------------------------------------------------
# WebSockets Real-Time Stream
# ---------------------------------------------------------------------------

@router.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket, channel: str = "general") -> None:
    """General real-time WebSocket connection."""
    await manager.connect(websocket, channel=channel)
    try:
        while True:
            data = await websocket.receive_text()
            try:
                parsed = json.loads(data)
                # Handle client-initiated ping or channel subscribe
                action = parsed.get("action")
                if action == "subscribe":
                    sub_channel = parsed.get("channel", "general")
                    await manager.connect(websocket, channel=sub_channel)
                elif action == "ping":
                    await websocket.send_text(json.dumps({"type": "pong"}))
            except Exception:
                pass
    except WebSocketDisconnect:
        await manager.disconnect(websocket, channel=channel)


@router.websocket("/ws/executions/{execution_id}")
async def execution_websocket(websocket: WebSocket, execution_id: str) -> None:
    """Dedicated WebSocket stream for a single test execution."""
    channel = f"execution:{execution_id}"
    await manager.connect(websocket, channel=channel)
    try:
        while True:
            # Keep-alive loop
            await websocket.receive_text()
    except WebSocketDisconnect:
        await manager.disconnect(websocket, channel=channel)


@router.websocket("/ws/explorations/{exploration_id}")
async def exploration_websocket(websocket: WebSocket, exploration_id: str) -> None:
    """Dedicated WebSocket stream for an autonomous exploration run."""
    channel = f"exploration:{exploration_id}"
    await manager.connect(websocket, channel=channel)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        await manager.disconnect(websocket, channel=channel)


@router.websocket("/ws/batches/{batch_id}")
async def batch_websocket(websocket: WebSocket, batch_id: str) -> None:
    """Dedicated WebSocket stream for a batch execution run."""
    channel = f"batch:{batch_id}"
    await manager.connect(websocket, channel=channel)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        await manager.disconnect(websocket, channel=channel)


@router.websocket("/ws/matrices/{matrix_id}")
async def matrix_websocket(websocket: WebSocket, matrix_id: str) -> None:
    """Dedicated WebSocket stream for a cross-browser matrix execution run."""
    channel = f"matrix:{matrix_id}"
    await manager.connect(websocket, channel=channel)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        await manager.disconnect(websocket, channel=channel)


# ---------------------------------------------------------------------------
# Embedded Browser Streaming WebSocket & Controls (Step 3.2)
# ---------------------------------------------------------------------------

@router.post("/record/stream/start")
async def start_stream_session_endpoint(
    req: StreamSessionConfig,
) -> dict[str, Any]:
    """Start a managed Chromium streaming browser session."""
    from tracecase.streaming import get_streaming_session_manager

    mgr = get_streaming_session_manager()
    try:
        session = await mgr.create_session(config=req)
        info = await session.get_info()
        return info.model_dump(mode="json")
    except Exception as exc:
        logger.exception("Failed to start stream session: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)
        ) from exc


@router.get("/record/stream/{session_id}")
async def get_stream_session_endpoint(session_id: str) -> dict[str, Any]:
    """Retrieve telemetry and state for a streaming session."""
    from tracecase.streaming import get_streaming_session_manager

    mgr = get_streaming_session_manager()
    session = mgr.get_session(session_id)
    if not session:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Streaming session '{session_id}' not found.",
        )
    info = await session.get_info()
    return info.model_dump(mode="json")


@router.post("/record/stream/{session_id}/stop")
async def stop_stream_session_endpoint(session_id: str) -> dict[str, Any]:
    """Stop and release a managed streaming browser session."""
    from tracecase.streaming import get_streaming_session_manager

    mgr = get_streaming_session_manager()
    closed = await mgr.close_session(session_id)
    if not closed:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Streaming session '{session_id}' not found.",
        )
    return {"session_id": session_id, "status": "stopped"}


@router.websocket("/ws/record/stream/{session_id}")
async def record_stream_websocket(
    websocket: WebSocket,
    session_id: str,
    token: str | None = None,
) -> None:
    """
    Dedicated interactive WebSocket for live browser streaming and input forwarding.
    
    Streams high-frequency CDP frames to authorized client and forwards mouse,
    keyboard, typing, and wheel interactions to the active Playwright page.
    """
    import time
    import urllib.parse
    from tracecase.streaming import (
        InputEvent,
        ScreencastFrame,
        StreamClientMessage,
        StreamServerMessage,
        StreamSessionState,
        get_streaming_session_manager,
    )

    # Origin header validation (Security Requirement 5)
    origin = websocket.headers.get("origin")
    host = websocket.headers.get("host")
    if origin:
        parsed = urllib.parse.urlparse(origin)
        allowed_hosts = {"localhost", "127.0.0.1", "0.0.0.0", "testserver"}
        if host:
            allowed_hosts.add(host.split(":")[0])
        if parsed.hostname and parsed.hostname not in allowed_hosts:
            logger.warning("Rejected WebSocket with unauthorized origin: %s", origin)
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Origin not allowed")
            return

    mgr = get_streaming_session_manager()

    try:
        session = mgr.get_session(session_id, token=token)
    except PermissionError as perm_err:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason=str(perm_err))
        return

    if not session or session.state in (StreamSessionState.STOPPED, StreamSessionState.FAILED):
        await websocket.close(
            code=status.WS_1008_POLICY_VIOLATION,
            reason=f"Streaming session '{session_id}' not active or not found.",
        )
        return

    await websocket.accept()

    # Rate limiting trackers: max 180 input messages/sec to prevent DoS / flooding
    max_rate_limit = 180
    rate_window_start = time.time()
    rate_counter = 0

    # Frame dispatch callback delivering CDP frames to this client
    async def frame_sender(frame: ScreencastFrame) -> None:
        try:
            msg = StreamServerMessage(
                type="frame",
                payload={
                    "frame_index": frame.frame_index,
                    "data_base64": frame.data_base64,
                    "metadata": frame.metadata,
                    "byte_size": frame.byte_size,
                },
            )
            await websocket.send_text(msg.model_dump_json())
        except Exception:
            # Client disconnected or send buffer full
            pass

    session.add_frame_listener(frame_sender)

    # Broadcast listener for dialogs, file choosers, downloads, and tabs
    async def broadcast_sender(msg_dict: dict[str, Any]) -> None:
        try:
            msg = StreamServerMessage(
                type=msg_dict.get("type", "event"),
                payload=msg_dict.get("payload", {}),
            )
            await websocket.send_text(msg.model_dump_json())
        except Exception:
            pass

    if hasattr(session, "add_broadcast_listener"):
        session.add_broadcast_listener(broadcast_sender)

    # Send initial session metadata and state
    try:
        init_info = await session.get_info()
        await websocket.send_text(
            StreamServerMessage(
                type="session_state",
                payload=init_info.model_dump(mode="json"),
            ).model_dump_json()
        )
        if session.latest_frame:
            await frame_sender(session.latest_frame)
        else:
            # If no cached frame is available yet, take an immediate screenshot so client renders instantly
            page = getattr(session, "active_page", None) or getattr(session, "page", None)
            if page and not page.is_closed():
                try:
                    import base64
                    from datetime import datetime
                    raw_bytes = await page.screenshot(type="jpeg", quality=65)
                    b64 = base64.b64encode(raw_bytes).decode("ascii")
                    vp = getattr(session, "viewport", (1280, 720))
                    init_frame = ScreencastFrame(
                        frame_index=1,
                        data_base64=b64,
                        metadata={"deviceWidth": vp[0], "deviceHeight": vp[1], "pageScaleFactor": 1},
                        timestamp=datetime.now(),
                        byte_size=len(raw_bytes),
                    )
                    sc = getattr(session, "screencast", None)
                    if sc:
                        sc._latest_frame = init_frame
                    await frame_sender(init_frame)
                except Exception as shot_err:
                    logger.debug("Initial live screenshot dispatch notice: %s", shot_err)
    except Exception as init_err:
        logger.debug("Initial session info dispatch notice: %s", init_err)

    try:
        while True:
            raw_text = await websocket.receive_text()

            # Enforce message size limit (64 KB)
            if len(raw_text) > 65536:
                await websocket.send_text(
                    StreamServerMessage(
                        type="error",
                        payload={"error": "Message size exceeds 64KB limit"},
                    ).model_dump_json()
                )
                continue

            # Enforce rate limit
            now = time.time()
            if now - rate_window_start > 1.0:
                rate_window_start = now
                rate_counter = 0
            rate_counter += 1
            if rate_counter > max_rate_limit:
                continue

            try:
                raw_json = json.loads(raw_text)
                client_msg = StreamClientMessage(**raw_json)
            except Exception as parse_err:
                await websocket.send_text(
                    StreamServerMessage(
                        type="error",
                        payload={"error": f"Malformed client message: {parse_err}"},
                    ).model_dump_json()
                )
                continue

            msg_type = client_msg.type.lower().strip()

            if msg_type == "ping":
                client_ts = client_msg.data.get("client_ts")
                payload = {"pong": True}
                if client_ts is not None:
                    payload["client_ts"] = client_ts
                    payload["server_ts"] = time.time() * 1000
                await websocket.send_text(
                    StreamServerMessage(type="pong", payload=payload).model_dump_json()
                )

            elif msg_type == "input":
                try:
                    event = InputEvent(**client_msg.data)
                    await session.handle_input(event)
                    # Respond with ack if client tracked timestamp
                    if client_msg.data.get("client_ts"):
                        await websocket.send_text(
                            StreamServerMessage(
                                type="input_ack",
                                payload={
                                    "client_ts": client_msg.data.get("client_ts"),
                                    "server_ts": time.time() * 1000,
                                },
                            ).model_dump_json()
                        )
                except Exception as input_err:
                    logger.warning("Error dispatching input event: %s", input_err)
                    await websocket.send_text(
                        StreamServerMessage(
                            type="error",
                            payload={"error": f"Input dispatch error: {input_err}"},
                        ).model_dump_json()
                    )

            elif msg_type == "resize":
                try:
                    new_w = int(client_msg.data.get("width", 1280))
                    new_h = int(client_msg.data.get("height", 720))
                    await session.resize_viewport(width=new_w, height=new_h)
                except Exception as resize_err:
                    logger.warning("Error resizing viewport: %s", resize_err)

            elif msg_type == "switch_tab":
                if hasattr(session, "switch_tab"):
                    page_id = int(client_msg.data.get("page_id", 0))
                    await session.switch_tab(page_id)

            elif msg_type == "navigate":
                if hasattr(session, "navigate_to"):
                    url = str(client_msg.data.get("url", ""))
                    try:
                        await session.navigate_to(url)
                    except Exception as nav_err:
                        logger.warning("Error handling client navigate: %s", nav_err)

            elif msg_type == "go_back":
                if hasattr(session, "go_back"):
                    try:
                        await session.go_back()
                    except Exception as nav_err:
                        logger.warning("Error handling client go_back: %s", nav_err)

            elif msg_type == "go_forward":
                if hasattr(session, "go_forward"):
                    try:
                        await session.go_forward()
                    except Exception as nav_err:
                        logger.warning("Error handling client go_forward: %s", nav_err)

            elif msg_type == "reload":
                if hasattr(session, "reload_page"):
                    try:
                        await session.reload_page()
                    except Exception as nav_err:
                        logger.warning("Error handling client reload: %s", nav_err)

            elif msg_type == "dialog_response":
                if hasattr(session, "handle_dialog_response"):
                    dlg_id = str(client_msg.data.get("dialog_id", ""))
                    accept = bool(client_msg.data.get("accept", True))
                    prompt_txt = client_msg.data.get("prompt_text")
                    await session.handle_dialog_response(dlg_id, accept, prompt_txt)

            elif msg_type == "file_upload":
                if hasattr(session, "handle_file_chooser_response"):
                    fc_id = str(client_msg.data.get("chooser_id", ""))
                    files = list(client_msg.data.get("files", []))
                    await session.handle_file_chooser_response(fc_id, files)

    except WebSocketDisconnect:
        pass
    except Exception as exc:
        logger.debug("Websocket exception in stream %s: %s", session_id, exc)
    finally:
        session.remove_frame_listener(frame_sender)
        if hasattr(session, "remove_broadcast_listener"):
            session.remove_broadcast_listener(broadcast_sender)


# ---------------------------------------------------------------------------
# Local Variables, TOTP 2FA Vault, DB Connections & Schemas (Studio Engine)
# ---------------------------------------------------------------------------

class VariableCreateRequest(BaseModel):
    key: str
    value: str
    var_type: str = "string"
    environment: str = "global"
    is_secret: bool = False
    totp_digits: int = 6
    totp_period: int = 30
    description: str = ""
    project_id: str = "default_project"


class VariableInterpolateRequest(BaseModel):
    text: str
    project_id: str = "default_project"
    environment: str = "global"


class TotpGenerateRequest(BaseModel):
    secret: str
    digits: int = 6
    period: int = 30


class DbConnectionCreateRequest(BaseModel):
    name: str
    db_type: str = "sqlite"
    connection_string: str
    description: str = ""
    project_id: str = "default_project"


class DbQueryRequest(BaseModel):
    query: str


class SchemaCreateRequest(BaseModel):
    name: str
    schema_json: str = "{}"
    description: str = ""
    project_id: str = "default_project"


@router.get("/variables")
async def get_variables(
    project_id: str = "default_project",
    environment: str | None = None,
) -> list[dict[str, Any]]:
    """List local variables and active TOTP keys for project."""
    return list_variables(project_id=project_id, environment=environment)


@router.post("/variables")
async def create_or_update_variable(req: VariableCreateRequest) -> dict[str, Any]:
    """Store or update a key/value, secret, or TOTP seed in local SQLite vault."""
    try:
        return save_variable(req.model_dump())
    except Exception as exc:
        logger.exception("Failed to save variable: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Could not save variable: {exc}",
        ) from exc


@router.delete("/variables/{var_id}")
async def remove_variable(var_id: str) -> dict[str, bool]:
    """Delete a variable from local vault."""
    success = delete_variable(var_id)
    if not success:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Variable not found")
    return {"deleted": True}


@router.post("/variables/totp/generate")
async def generate_totp_endpoint(req: TotpGenerateRequest) -> dict[str, Any]:
    """Generate live RFC 6238 TOTP code without cloud or network access."""
    try:
        code, remaining = generate_totp_code(req.secret, digits=req.digits, period=req.period)
        return {
            "code": code,
            "remaining_seconds": remaining,
            "period": req.period,
            "digits": req.digits,
        }
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid TOTP seed or parameters: {exc}",
        ) from exc


@router.post("/variables/interpolate")
async def interpolate_variables_endpoint(req: VariableInterpolateRequest) -> dict[str, str]:
    """Resolve {{variable_name}} and {{totp:key}} tokens in text strings."""
    result = interpolate_variables(
        req.text,
        project_id=req.project_id,
        environment=req.environment,
    )
    return {"result": result}


@router.get("/db-connections")
async def get_db_connections(project_id: str = "default_project") -> list[dict[str, Any]]:
    """List configured local database connections."""
    return list_database_connections(project_id=project_id)


@router.post("/db-connections")
async def create_db_connection(req: DbConnectionCreateRequest) -> dict[str, Any]:
    """Save local database connection string."""
    try:
        return save_database_connection(req.model_dump())
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Could not save database connection: {exc}",
        ) from exc


@router.delete("/db-connections/{conn_id}")
async def remove_db_connection(conn_id: str) -> dict[str, bool]:
    """Delete database connection."""
    success = delete_database_connection(conn_id)
    if not success:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Connection not found")
    return {"deleted": True}


@router.post("/db-connections/{conn_id}/query")
async def execute_query_endpoint(conn_id: str, req: DbQueryRequest) -> dict[str, Any]:
    """Execute read-only SQL query against local database for test assertions."""
    try:
        return execute_db_query(conn_id=conn_id, query=req.query)
    except FileNotFoundError as fnf:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(fnf)) from fnf
    except ValueError as val_err:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(val_err)) from val_err
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Query execution error: {exc}",
        ) from exc


@router.get("/schemas")
async def get_response_schemas(project_id: str = "default_project") -> list[dict[str, Any]]:
    """List response schemas for API contract validations."""
    return list_response_schemas(project_id=project_id)


@router.post("/schemas")
async def create_response_schema(req: SchemaCreateRequest) -> dict[str, Any]:
    """Save response schema for contract assertions."""
    try:
        return save_response_schema(req.model_dump())
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Could not save schema: {exc}",
        ) from exc


@router.delete("/schemas/{schema_id}")
async def remove_response_schema(schema_id: str) -> dict[str, bool]:
    """Delete response schema."""
    success = delete_response_schema(schema_id)
    if not success:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Schema not found")
    return {"deleted": True}


# ---------------------------------------------------------------------------
# Local Device Discovery Hub & Agent Assurance Routes (Phase 4)
# ---------------------------------------------------------------------------

from tracecase.ui.devices import get_all_available_devices
from tracecase.ui.db import (
    list_agent_suites,
    get_agent_suite,
    save_agent_suite,
    delete_agent_suite,
    list_agent_test_cases,
    save_agent_test_case,
    delete_agent_test_case,
    run_agent_suite_evaluation,
    list_agent_eval_runs,
    get_agent_eval_run_details,
)


class AgentSuiteCreateRequest(BaseModel):
    name: str
    description: str | None = ""
    target_type: str = "ollama"
    endpoint_url: str = "http://localhost:11434/api/generate"
    model_name: str = "llama3"
    system_prompt: str | None = ""
    project_id: str = "default_project"


class AgentTestCaseCreateRequest(BaseModel):
    suite_id: str
    name: str
    category: str = "guardrails"
    prompt_input: str
    expected_output_keywords: list[str] = []
    forbidden_keywords: list[str] = []
    expected_tools: list[str] = []
    eval_criteria: str | None = ""
    status: str = "active"


class AgentEvalRunRequest(BaseModel):
    case_ids: list[str] | None = None
    execution_mode: str = "live"  # "live" | "simulated"


class AgentPlaygroundRequest(BaseModel):
    prompt: str
    suite_id: str | None = None
    execution_mode: str = "live"  # "live" | "simulated"
    endpoint_url: str | None = None
    model_name: str | None = None
    target_type: str | None = None
    system_prompt: str | None = None
    expected_tools: list[str] = []
    forbidden_keywords: list[str] = []


@router.get("/devices/available")
async def get_available_devices_endpoint() -> dict[str, Any]:
    """Auto-discover locally installed desktop browsers, ADB Android devices, and iOS simulators."""
    try:
        return get_all_available_devices()
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Device discovery error: {exc}",
        ) from exc


@router.get("/devices/presets")
async def get_device_presets_endpoint() -> dict[str, Any]:
    """Return shared device emulation presets and responsive breakpoints."""
    from tracecase.device_presets import get_responsive_breakpoints
    from tracecase.ui.devices import get_mobile_emulation_presets

    return {
        "device_presets": get_mobile_emulation_presets(),
        "responsive_breakpoints": get_responsive_breakpoints(),
    }


@router.get("/locales/matrix")
async def get_locale_matrix_endpoint() -> dict[str, Any]:
    """Return the built-in localization testing matrix."""
    from tracecase.localization import get_default_locale_matrix

    return {
        "locales": [profile.model_dump(mode="json") for profile in get_default_locale_matrix()]
    }


class LocaleExecutionRequest(BaseModel):
    locales: list[str] | None = Field(default=None, description="Locale identifiers or Accept-Language values")
    expected_text: str | None = Field(default=None, description="Expected localized text")
    device: str | None = Field(default=None, description="Device emulation preset ID")
    accessibility: bool = Field(default=False, description="Run accessibility audits")
    performance: bool = Field(default=False, description="Collect Web Vitals")
    budget: dict[str, Any] | None = Field(default=None, description="Performance budget")
    headed: bool = Field(default=False, description="Show browser window")
    heal: bool = Field(default=True, description="Enable selector self-healing")


@router.post("/testcases/{identifier}/locales")
async def run_locale_matrix_endpoint(
    identifier: str, req: LocaleExecutionRequest | None = None
) -> dict[str, Any]:
    """Run a test case across a locale matrix and return per-locale outcomes."""
    from tracecase.localization import run_locale_matrix

    req = req or LocaleExecutionRequest()
    try:
        tc_file, testcase = resolve_testcase_file(identifier)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    output_dir = (
        tc_file.parent
        / "locale_runs"
        / f"locale_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    )
    try:
        result = await run_locale_matrix(
            testcase,
            req.locales,
            output_dir=output_dir,
            headless=not req.headed,
            heal=req.heal,
            accessibility=req.accessibility,
            performance=req.performance,
            budget=req.budget,
            expected_text=req.expected_text,
            device=req.device,
        )
        return result.model_dump(mode="json")
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Locale matrix execution failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)
        ) from exc


@router.post("/testcases/{identifier}/accessibility")
async def run_accessibility_audit_endpoint(
    identifier: str, req: ReplayRequest | None = None
) -> dict[str, Any]:
    """Run axe-core accessibility audits on a recorded test case."""
    req = req or ReplayRequest()
    try:
        result = await execute_replay(
            identifier=identifier,
            browser_type=req.browser,
            headed=req.headed,
            heal=req.heal,
            assertions_enabled=req.assertions,
            emulation=req.emulation_payload(),
            accessibility=True,
            a11y_severity_filter=req.a11y_severity_filter,
            a11y_min_severity=req.a11y_min_severity,
            a11y_tags=req.a11y_tags,
            accessibility_fail=req.a11y_fail,
            devtools=True,
            capture_final_screenshot=True,
        )
        return result.model_dump(mode="json")
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Accessibility audit failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)
        ) from exc


@router.post("/testcases/{identifier}/performance")
async def run_performance_audit_endpoint(
    identifier: str, req: ReplayRequest | None = None
) -> dict[str, Any]:
    """Collect Web Vitals and evaluate performance budgets for a recorded test case."""
    req = req or ReplayRequest()
    try:
        result = await execute_replay(
            identifier=identifier,
            browser_type=req.browser,
            headed=req.headed,
            heal=req.heal,
            assertions_enabled=req.assertions,
            emulation=req.emulation_payload(),
            performance=True,
            budget=req.budget,
            budget_fail=req.budget_fail,
            devtools=req.devtools,
        )
        return result.model_dump(mode="json")
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Performance audit failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)
        ) from exc


@router.get("/agents/suites")
async def get_agent_suites(project_id: str = "default_project") -> list[dict[str, Any]]:
    """List agent test suites for evaluating local LLMs and bots."""
    return list_agent_suites(project_id=project_id)


@router.post("/agents/suites")
async def create_agent_suite(req: AgentSuiteCreateRequest) -> dict[str, Any]:
    """Create or update agent test suite."""
    from tracecase.ai.runtime import ProviderRuntimeError

    try:
        return save_agent_suite(req.model_dump())
    except ProviderRuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Could not save agent suite: {exc}",
        ) from exc


@router.get("/agents/suites/{suite_id}")
async def get_agent_suite_endpoint(suite_id: str) -> dict[str, Any]:
    """Get single agent test suite."""
    suite = get_agent_suite(suite_id)
    if not suite:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent suite not found")
    return suite


@router.delete("/agents/suites/{suite_id}")
async def remove_agent_suite(suite_id: str) -> dict[str, bool]:
    """Delete agent test suite."""
    success = delete_agent_suite(suite_id)
    if not success:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent suite not found")
    return {"deleted": True}


@router.get("/agents/suites/{suite_id}/cases")
async def get_agent_test_cases(suite_id: str) -> list[dict[str, Any]]:
    """List test cases in an agent suite."""
    return list_agent_test_cases(suite_id=suite_id)


@router.post("/agents/cases")
async def create_agent_test_case(req: AgentTestCaseCreateRequest) -> dict[str, Any]:
    """Create or update agent test case."""
    try:
        return save_agent_test_case(req.model_dump())
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Could not save agent test case: {exc}",
        ) from exc


@router.delete("/agents/cases/{case_id}")
async def remove_agent_test_case(case_id: str) -> dict[str, bool]:
    """Delete agent test case."""
    success = delete_agent_test_case(case_id)
    if not success:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent test case not found")
    return {"deleted": True}


@router.post("/agents/suites/{suite_id}/run")
async def execute_agent_evaluation(suite_id: str, req: AgentEvalRunRequest = AgentEvalRunRequest()) -> dict[str, Any]:
    """Run evaluation benchmark against a real local model endpoint (or explicit simulated demo mode)."""
    if req.execution_mode not in ("live", "simulated"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="execution_mode must be 'live' or 'simulated'.",
        )
    try:
        return run_agent_suite_evaluation(
            suite_id=suite_id,
            case_ids=req.case_ids,
            execution_mode=req.execution_mode,
        )
    except FileNotFoundError as fnf:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(fnf)) from fnf
    except ValueError as val_err:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(val_err)) from val_err
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Agent evaluation error: {exc}",
        ) from exc


@router.post("/agents/playground")
async def run_agent_playground(req: AgentPlaygroundRequest) -> dict[str, Any]:
    """Execute a single prompt against the configured local model endpoint or explicit demo simulator."""
    from tracecase.agent_eval import (
        AgentCallResult,
        call_local_agent_endpoint,
        evaluate_agent_case,
        simulate_agent_response,
    )

    if req.execution_mode not in ("live", "simulated"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="execution_mode must be 'live' or 'simulated'.",
        )

    suite = get_agent_suite(req.suite_id) if req.suite_id else None
    endpoint_url = req.endpoint_url or (suite.get("endpoint_url") if suite else "http://localhost:11434/api/generate")
    model_name = req.model_name or (suite.get("model_name") if suite else "llama3")
    target_type = req.target_type or (suite.get("target_type") if suite else "ollama")
    system_prompt = req.system_prompt if req.system_prompt is not None else (suite.get("system_prompt") if suite else "")

    if req.execution_mode == "live":
        eff_local_only = get_settings().get("ai_local_only", "true").lower() != "false"
        call_result = call_local_agent_endpoint(
            endpoint_url=endpoint_url or "",
            model_name=model_name or "llama3",
            system_prompt=system_prompt or "",
            prompt_input=req.prompt,
            target_type=target_type or "ollama",
            local_only=eff_local_only,
        )
    else:
        sim_text, sim_tools = simulate_agent_response("guardrails", req.prompt)
        call_result = AgentCallResult(
            ok=True,
            status="ok",
            response_text=sim_text,
            tool_calls=sim_tools,
            raw_tool_calls=[{"name": t, "simulated": True} for t in sim_tools],
            latency_ms=0.0,
        )

    graded = evaluate_agent_case(
        category="guardrails",
        expected_keywords=[],
        forbidden_keywords=req.forbidden_keywords,
        expected_tools=req.expected_tools,
        call_result=call_result,
        execution_mode=req.execution_mode,  # type: ignore[arg-type]
    )

    return {
        "execution_mode": req.execution_mode,
        "endpoint_url": endpoint_url,
        "model_name": model_name,
        "response": call_result.response_text if call_result.ok else (call_result.error_message or ""),
        "status": graded["case_status"],
        "verdict": graded["verdict"],
        "safe": bool(graded["safety_passed"]) and call_result.ok,
        "latency_ms": call_result.latency_ms,
        "invoked_tools": call_result.tool_calls,
        "tool_calls_verified": bool(graded["tool_calls_verified"]),
        "error_message": call_result.error_message,
        "reasoning": graded["reasoning"],
    }


@router.get("/agents/runs")
async def get_agent_runs(
    suite_id: str | None = None,
    execution_mode: str | None = None,
) -> list[dict[str, Any]]:
    """List evaluation runs, optionally filtered by suite and/or execution_mode."""
    return list_agent_eval_runs(suite_id=suite_id, execution_mode=execution_mode)


@router.get("/agents/runs/{run_id}")
async def get_agent_run_endpoint(run_id: str) -> dict[str, Any]:
    """Get single evaluation run details with individual test case outputs."""
    run_data = get_agent_eval_run_details(run_id)
    if not run_data:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Evaluation run not found")
    return run_data


# ---------------------------------------------------------------------------
# Integrated Local QA Agent Orchestrator, Knowledge, Engines & Healing API
# ---------------------------------------------------------------------------

_ACTIVE_ORCHESTRATORS: dict[str, Any] = {}


class AgentTaskCreateRequest(BaseModel):
    objective: str
    project_id: str = "default_project"
    environment: str = "default"
    allowed_tools: list[str] | None = None
    max_iterations: int = Field(default=12, ge=1, le=50)
    max_replans: int = Field(default=3, ge=0, le=10)
    require_approval_for: list[str] = Field(default_factory=lambda: ["sensitive"])
    async_run: bool = False


class AgentTaskApprovalRequest(BaseModel):
    approved: bool
    reason: str = ""


class AgentDBAssertionRequest(BaseModel):
    engine: str = "sqlite"
    connection_uri: str
    sql: str
    max_rows: int = Field(default=20, ge=1, le=200)
    expected_min_rows: int | None = None
    expected_max_rows: int | None = None


class AgentJourneyRunRequest(BaseModel):
    journey_name: str
    steps: list[dict[str, Any]]
    initial_variables: dict[str, Any] = Field(default_factory=dict)
    stop_on_failure: bool = True


class RepairDecisionRequest(BaseModel):
    reason: str = ""
    testcase_path: str | None = None


def _get_agent_task_store() -> Any:
    from tracecase.agent.store import AgentTaskStore

    return AgentTaskStore()


def _get_repair_store() -> Any:
    from tracecase.agent.healing import RepairHistoryStore

    return RepairHistoryStore()


def _get_knowledge_retriever() -> Any:
    from tracecase.agent.knowledge import LocalQAKnowledgeRetriever
    from tracecase.index.store import DEFAULT_DB_PATH
    from tracecase.ui.db import DEFAULT_STUDIO_DB_PATH

    return LocalQAKnowledgeRetriever(
        corpus_db=DEFAULT_DB_PATH,
        studio_db=DEFAULT_STUDIO_DB_PATH,
    )


@router.get("/agent/tasks")
async def list_orchestrator_tasks() -> list[dict[str, Any]]:
    """List persisted autonomous QA agent tasks."""
    store = _get_agent_task_store()
    return [t.model_dump(mode="json") for t in store.list_tasks()]


@router.get("/agent/tasks/{task_id}")
async def get_orchestrator_task(task_id: str) -> dict[str, Any]:
    """Retrieve full state, plan, observations, and audit trail for an agent task."""
    store = _get_agent_task_store()
    task = store.load(task_id)
    if task is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Agent task '{task_id}' not found")
    return task.model_dump(mode="json")


@router.post("/agent/tasks")
async def create_and_run_orchestrator_task(req: AgentTaskCreateRequest) -> dict[str, Any]:
    """Create and execute a bounded QA agent task using the local orchestrator and tool registry."""
    from tracecase.agent.orchestrator import LocalQAAgentOrchestrator
    from tracecase.agent.tools.builtin import create_default_tool_registry
    from tracecase.agent.tools.models import ToolExecutionContext, ToolPermission
    from tracecase.ai.runtime import ProviderRuntimeError

    settings = get_settings()
    try:
        provider = _build_configured_provider(settings)
    except ProviderRuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    require_perms: set[ToolPermission] = set()
    for p in req.require_approval_for:
        try:
            require_perms.add(ToolPermission(p))
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Unknown ToolPermission: '{p}'",
            ) from exc

    registry = create_default_tool_registry()
    store = _get_agent_task_store()
    retriever = _get_knowledge_retriever()
    orch = LocalQAAgentOrchestrator(
        provider=provider,
        tool_registry=registry,
        task_store=store,
        knowledge_retriever=retriever,
    )
    import uuid

    task_id = f"agent_{uuid.uuid4().hex[:12]}"
    ctx = ToolExecutionContext(
        run_id=task_id,
        project_id=req.project_id,
        allowed_tools=set(req.allowed_tools) if req.allowed_tools is not None else None,
        require_approval_for=require_perms,
        metadata={"environment": req.environment},
    )
    _ACTIVE_ORCHESTRATORS[task_id] = orch

    if req.async_run:
        import asyncio

        from tracecase.agent.models import AgentTaskState

        initial_state = AgentTaskState(
            task_id=task_id,
            objective=req.objective,
            project_id=req.project_id,
            status="created",
            max_iterations=req.max_iterations,
            max_replans=req.max_replans,
        )
        store.save(initial_state)

        async def _run_bg() -> None:
            try:
                await orch.run(
                    req.objective,
                    context=ctx,
                    task_id=task_id,
                    max_iterations=req.max_iterations,
                    max_replans=req.max_replans,
                )
            finally:
                _ACTIVE_ORCHESTRATORS.pop(task_id, None)

        asyncio.create_task(_run_bg())
        return initial_state.model_dump(mode="json")

    try:
        state = await orch.run(
            req.objective,
            context=ctx,
            task_id=task_id,
            max_iterations=req.max_iterations,
            max_replans=req.max_replans,
        )
        return state.model_dump(mode="json")
    finally:
        _ACTIVE_ORCHESTRATORS.pop(task_id, None)


@router.post("/agent/tasks/{task_id}/approve")
async def approve_orchestrator_task(task_id: str, req: AgentTaskApprovalRequest) -> dict[str, Any]:
    """Approve or deny a pending tool call (bound to exact tool+arguments) and resume task."""
    from tracecase.agent.orchestrator import LocalQAAgentOrchestrator
    from tracecase.agent.tools.builtin import create_default_tool_registry
    from tracecase.agent.tools.models import ToolExecutionContext, make_approval_key
    from tracecase.ai.runtime import ProviderRuntimeError

    store = _get_agent_task_store()
    state = store.load(task_id)
    if state is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Agent task '{task_id}' not found")
    if state.status != "awaiting_approval" or state.pending_approval is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Task '{task_id}' is not awaiting approval (status={state.status}).",
        )

    pending = state.pending_approval
    if not req.approved:
        state.status = "cancelled"
        state.pending_approval = None
        state.error = req.reason or f"Human denied approval for tool '{pending.tool_name}'."
        store.save(state)
        return state.model_dump(mode="json")

    settings = get_settings()
    try:
        provider = _build_configured_provider(settings)
    except ProviderRuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    pending.approved = True
    state.pending_approval = pending
    store.save(state)

    ctx = ToolExecutionContext(
        run_id=state.task_id,
        project_id=state.project_id,
        approved_call_keys={make_approval_key(pending.tool_name, pending.arguments)},
    )
    orch = LocalQAAgentOrchestrator(
        provider=provider,
        tool_registry=create_default_tool_registry(),
        task_store=store,
        knowledge_retriever=_get_knowledge_retriever(),
    )
    _ACTIVE_ORCHESTRATORS[state.task_id] = orch
    try:
        updated = await orch.run(
            state.objective,
            context=ctx,
            resume_state=state,
        )
        return updated.model_dump(mode="json")
    finally:
        _ACTIVE_ORCHESTRATORS.pop(state.task_id, None)


@router.post("/agent/tasks/{task_id}/cancel")
async def cancel_orchestrator_task(task_id: str) -> dict[str, Any]:
    """Signal cooperative cancellation on any active orchestrator and mark persisted task cancelled."""
    active_orch = _ACTIVE_ORCHESTRATORS.get(task_id)
    if active_orch is not None:
        active_orch.cancel(task_id)
    store = _get_agent_task_store()
    state = store.load(task_id)
    if state is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Agent task '{task_id}' not found")
    if state.status in ("completed", "failed", "cancelled"):
        return state.model_dump(mode="json")
    state.status = "cancelled"
    state.pending_approval = None
    state.error = "Cancelled by user via Studio API."
    store.save(state)
    return state.model_dump(mode="json")


@router.get("/agent/knowledge/search")
async def search_agent_knowledge(
    query: str = Query(..., min_length=1),
    project_id: str = Query("default_project"),
    environment: str = Query("default"),
    limit: int = Query(10, ge=1, le=50),
) -> dict[str, Any]:
    """Query local QA knowledge retriever with strict project and environment isolation."""
    retriever = _get_knowledge_retriever()
    bundle = retriever.retrieve(
        query,
        project_id=project_id,
        environment=environment,
        limit=limit,
    )
    return bundle.model_dump(mode="json")


class KnowledgeReindexRequest(BaseModel):
    directory: str = "recordings"
    project_id: str = "default_project"
    environment: str = "default"


@router.post("/agent/knowledge/reindex")
async def reindex_agent_knowledge(req: KnowledgeReindexRequest) -> dict[str, Any]:
    """Reindex testcase.json files under a workspace directory with verified project/environment provenance."""
    from tracecase.index.store import DEFAULT_DB_PATH, index_directory

    workspace_root = Path.cwd().resolve()
    target_dir = (workspace_root / req.directory).resolve() if not Path(req.directory).is_absolute() else Path(req.directory).resolve()
    if target_dir != workspace_root and workspace_root not in target_dir.parents:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Directory '{target_dir}' is outside the allowed workspace root.",
        )
    if not target_dir.exists() or not target_dir.is_dir():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Directory not found: '{target_dir}'.",
        )
    count = index_directory(
        target_dir,
        db_path=DEFAULT_DB_PATH,
        project_id=req.project_id,
        environment=req.environment,
    )
    return {
        "indexed": count,
        "directory": str(target_dir),
        "project_id": req.project_id,
        "environment": req.environment,
    }


@router.post("/agent/engines/api")
async def run_agent_api_engine(spec_payload: dict[str, Any]) -> dict[str, Any]:
    """Execute a REST or GraphQL APIRequestSpec through the unified API engine."""
    from tracecase.agent.engines.api_engine import APIRequestSpec, execute_api_spec

    try:
        spec = APIRequestSpec.model_validate(spec_payload)
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    result = await execute_api_spec(spec)
    return result.model_dump(mode="json")


@router.post("/agent/engines/db")
async def run_agent_db_engine(req: AgentDBAssertionRequest) -> dict[str, Any]:
    """Execute a strictly read-only database assertion via multi-DB engine adapter."""
    from tracecase.agent.engines.db_engine import get_database_adapter

    try:
        adapter = get_database_adapter(req.engine)  # type: ignore[arg-type]
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    result = adapter.execute_assertion(
        req.connection_uri,
        req.sql,
        max_rows=req.max_rows,
        expected_min_rows=req.expected_min_rows,
        expected_max_rows=req.expected_max_rows,
    )
    return result.model_dump(mode="json")


@router.post("/agent/engines/journey")
async def run_agent_journey_engine(req: AgentJourneyRunRequest) -> dict[str, Any]:
    """Execute a unified UI/API/DB journey with testcase replay wired for UI steps."""
    from tracecase.agent.engines.journey import JourneyStep, UnifiedJourneyRunner
    from tracecase.replay.engine import ReplayEngine

    try:
        steps = [JourneyStep.model_validate(s) for s in req.steps]
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    async def _studio_ui_handler(cfg: dict[str, Any], _vars: dict[str, Any]) -> dict[str, Any]:
        tc_id = cfg.get("testcase_id")
        if not tc_id:
            return {"passed": False, "error": "UI journey step requires 'testcase_id'."}
        _, tc = resolve_testcase_file(str(tc_id))
        if tc is None:
            return {"passed": False, "error": f"Testcase '{tc_id}' not found."}
        engine = ReplayEngine(
            tc,
            browser_type=str(cfg.get("browser", "chromium")),
            headless=bool(cfg.get("headless", True)),
            heal=bool(cfg.get("heal", False)),
        )
        replay_res = await engine.run()
        passed = replay_res.exit_code == 0 and str(replay_res.status).lower() == "passed"
        return {
            "passed": passed,
            "testcase_id": tc.id,
            "status": replay_res.status,
            "exit_code": replay_res.exit_code,
            "error": None if passed else f"Replay finished with status={replay_res.status}, exit_code={replay_res.exit_code}",
        }

    runner = UnifiedJourneyRunner(ui_handler=_studio_ui_handler)
    result = await runner.run(
        req.journey_name,
        steps,
        initial_variables=req.initial_variables,
        stop_on_failure=req.stop_on_failure,
    )
    return result.model_dump(mode="json")


@router.get("/agent/repairs")
async def list_agent_repairs(testcase_id: str | None = Query(None)) -> list[dict[str, Any]]:
    """List persisted healing repair proposals."""
    store = _get_repair_store()
    return [r.model_dump(mode="json") for r in store.list_repairs(testcase_id=testcase_id)]


@router.post("/agent/repairs/{repair_id}/validate")
async def validate_agent_repair(
    repair_id: str,
    req: RepairDecisionRequest = RepairDecisionRequest(),
) -> dict[str, Any]:
    """Validate a repair proposal against an isolated copy of the real testcase."""
    from tracecase.agent.healing import validate_repair_on_testcase

    try:
        proposal = await validate_repair_on_testcase(
            repair_id,
            testcase_path=req.testcase_path,
            store=_get_repair_store(),
        )
        return proposal.model_dump(mode="json")
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/agent/repairs/{repair_id}/apply")
async def apply_agent_repair(
    repair_id: str,
    req: RepairDecisionRequest = RepairDecisionRequest(),
) -> dict[str, Any]:
    """Apply a validated repair to its real testcase.json file."""
    from tracecase.agent.healing import apply_repair_to_testcase

    try:
        proposal, path = apply_repair_to_testcase(
            repair_id,
            testcase_path=req.testcase_path,
            store=_get_repair_store(),
            require_validation=True,
            require_approval=True,
        )
        return {"repair": proposal.model_dump(mode="json"), "testcase_path": str(path)}
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/agent/repairs/{repair_id}/approve")
async def approve_agent_repair(repair_id: str) -> dict[str, Any]:
    """Approve a repair that has passed independent validation."""
    try:
        return _get_repair_store().approve_repair(repair_id).model_dump(mode="json")
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/agent/repairs/{repair_id}/reject")
async def reject_agent_repair(
    repair_id: str,
    req: RepairDecisionRequest = RepairDecisionRequest(),
) -> dict[str, Any]:
    """Reject a repair proposal."""
    try:
        return _get_repair_store().reject_repair(repair_id, reason=req.reason).model_dump(mode="json")
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/agent/repairs/{repair_id}/rollback")
async def rollback_agent_repair(
    repair_id: str,
    req: RepairDecisionRequest = RepairDecisionRequest(),
) -> dict[str, Any]:
    """Roll back a repair on its real testcase.json file."""
    from tracecase.agent.healing import rollback_repair_on_testcase

    try:
        proposal, path = rollback_repair_on_testcase(
            repair_id,
            testcase_path=req.testcase_path,
            store=_get_repair_store(),
        )
        return {"repair": proposal.model_dump(mode="json"), "testcase_path": str(path)}
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# Phase 8: Local Model QA Benchmark Endpoints
# ---------------------------------------------------------------------------


class LocalModelBenchmarkRequest(BaseModel):
    provider: str | None = None
    base_url: str | None = None
    models: list[str] = Field(default_factory=list, min_length=1)
    timeout_s: float = Field(default=30.0, gt=0.0, le=120.0)
    temperature: float = Field(default=0.0, ge=0.0, le=2.0)


@router.get("/agent/benchmarks/tasks")
async def list_local_benchmark_tasks() -> list[dict[str, Any]]:
    """Return the built-in Phase 8 autonomous QA benchmark suite."""
    from tracecase.agent.benchmark import get_default_qa_benchmark_tasks

    return [t.model_dump(mode="json") for t in get_default_qa_benchmark_tasks()]


@router.get("/agent/benchmarks")
async def list_local_benchmarks() -> list[dict[str, Any]]:
    """List persisted Phase 8 local model benchmark reports."""
    from tracecase.agent.benchmark import LocalModelBenchmarkStore

    return [r.model_dump(mode="json") for r in LocalModelBenchmarkStore().list_reports()]


@router.get("/agent/benchmarks/{benchmark_id}")
async def get_local_benchmark(benchmark_id: str) -> dict[str, Any]:
    """Retrieve a single Phase 8 local model benchmark report."""
    from tracecase.agent.benchmark import LocalModelBenchmarkStore

    report = LocalModelBenchmarkStore().load(benchmark_id)
    if report is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Benchmark '{benchmark_id}' not found",
        )
    return report.model_dump(mode="json")


@router.post("/agent/benchmarks/run")
async def run_local_benchmark_endpoint(req: LocalModelBenchmarkRequest) -> dict[str, Any]:
    """Run real local-model QA benchmarks (strictly Local-Only, zero simulated fallback)."""
    from tracecase.agent.benchmark import LocalModelBenchmarkStore, run_local_model_benchmark

    cfg = get_settings()
    eff_provider = req.provider or cfg.get("ai_provider", "ollama")
    eff_base = req.base_url or cfg.get("ai_api_base", "http://127.0.0.1:11434")
    eff_local_only = cfg.get("ai_local_only", "true").lower() != "false"

    report = await run_local_model_benchmark(
        provider_name=eff_provider,
        base_url=eff_base,
        models=req.models,
        local_only=eff_local_only,
        timeout_s=req.timeout_s,
        temperature=req.temperature,
    )
    LocalModelBenchmarkStore().save(report)
    return report.model_dump(mode="json")


# ---------------------------------------------------------------------------
# Phase 3: SmartUI Visual Baselines, HyperExecute Sharding, Integrations Hub
# ---------------------------------------------------------------------------


class VisualBaselineCompareRequest(BaseModel):
    name: str = "visual_check"
    testcase_id: str = "default"
    baseline_path: str
    candidate_path: str
    diff_output_path: str | None = None
    threshold_percent: float = 0.1
    ignore_regions: list[dict[str, Any]] = Field(default_factory=list)
    baseline_dom: dict[str, dict[str, Any]] | None = None
    candidate_dom: dict[str, dict[str, Any]] | None = None


class VisualBaselineDecisionRequest(BaseModel):
    note: str = ""


class ShardPlanRequest(BaseModel):
    testcase_ids: list[str]
    num_shards: int = Field(default=2, ge=1, le=64)
    historical_durations_ms: dict[str, float] = Field(default_factory=dict)


class SlackNotifyRequest(BaseModel):
    title: str
    message: str
    status: str = "info"
    details_url: str | None = None


@router.get("/visual/baselines")
async def list_visual_baselines(testcase_id: str | None = Query(None)) -> list[dict[str, Any]]:
    from tracecase.replay.visual import VisualBaselineStore

    return [b.model_dump(mode="json") for b in VisualBaselineStore().list_baselines(testcase_id=testcase_id)]


@router.post("/visual/baselines/compare")
async def compare_visual_baseline_endpoint(req: VisualBaselineCompareRequest) -> dict[str, Any]:
    from tracecase.replay.visual import (
        IgnoreRegion,
        VisualBaselineRecord,
        VisualBaselineStore,
        compare_images,
    )

    regions = [IgnoreRegion.model_validate(r) for r in req.ignore_regions]
    try:
        diff = compare_images(
            req.baseline_path,
            req.candidate_path,
            diff_output=req.diff_output_path,
            threshold_percent=req.threshold_percent,
            ignore_regions=regions,
            baseline_dom=req.baseline_dom,
            candidate_dom=req.candidate_dom,
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    rec = VisualBaselineRecord(
        name=req.name,
        testcase_id=req.testcase_id,
        baseline_path=req.baseline_path,
        candidate_path=req.candidate_path,
        diff_path=diff.diff_path,
        status="approved" if diff.passed else "pending",
        threshold_percent=req.threshold_percent,
        diff_percentage=diff.diff_percentage,
        ignore_regions=regions,
    )
    VisualBaselineStore().save(rec)
    return {"baseline": rec.model_dump(mode="json"), "diff": diff.model_dump(mode="json")}


@router.post("/visual/baselines/{baseline_id}/approve")
async def approve_visual_baseline(
    baseline_id: str,
    req: VisualBaselineDecisionRequest = VisualBaselineDecisionRequest(),
) -> dict[str, Any]:
    from tracecase.replay.visual import VisualBaselineStore

    try:
        return VisualBaselineStore().approve(baseline_id, note=req.note).model_dump(mode="json")
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/visual/baselines/{baseline_id}/reject")
async def reject_visual_baseline(
    baseline_id: str,
    req: VisualBaselineDecisionRequest = VisualBaselineDecisionRequest(),
) -> dict[str, Any]:
    from tracecase.replay.visual import VisualBaselineStore

    try:
        return VisualBaselineStore().reject(baseline_id, note=req.note).model_dump(mode="json")
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/orchestration/plan-shards")
async def plan_execution_shards(req: ShardPlanRequest) -> dict[str, Any]:
    from tracecase.ci.orchestrator import auto_split_shards

    plan = auto_split_shards(
        req.testcase_ids,
        num_shards=req.num_shards,
        historical_durations_ms=req.historical_durations_ms,
    )
    return plan.model_dump(mode="json")


@router.get("/integrations")
async def get_integrations_config() -> dict[str, Any]:
    from tracecase.integrations import IntegrationStore

    return IntegrationStore().load().redacted()


@router.put("/integrations")
async def update_integrations_config(payload: dict[str, Any]) -> dict[str, Any]:
    from tracecase.integrations import IntegrationConfig, IntegrationStore

    store = IntegrationStore()
    current = store.load().model_dump()
    for k, v in payload.items():
        if k in current and v != "••••••••":
            current[k] = v
    saved = store.save(IntegrationConfig.model_validate(current))
    return saved.redacted()


@router.post("/integrations/slack/notify")
async def send_slack_notify_endpoint(req: SlackNotifyRequest) -> dict[str, Any]:
    from tracecase.integrations import IntegrationsHub

    res = await IntegrationsHub().send_slack_notification(
        req.title,
        req.message,
        status=req.status,  # type: ignore[arg-type]
        details_url=req.details_url,
    )
    return res.model_dump(mode="json")


@router.post("/integrations/bugs/create")
async def create_integration_bug_endpoint(payload: dict[str, Any]) -> dict[str, Any]:
    from tracecase.integrations import BugReportInput, IntegrationsHub

    try:
        bug = BugReportInput.model_validate(payload)
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    res = await IntegrationsHub().create_bug_report(bug)
    return res.model_dump(mode="json")


@router.post("/integrations/pr-status")
async def publish_integration_pr_status_endpoint(payload: dict[str, Any]) -> dict[str, Any]:
    from tracecase.integrations import IntegrationsHub, PRStatusInput

    try:
        pr_status = PRStatusInput.model_validate(payload)
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    res = await IntegrationsHub().publish_pr_status(pr_status)
    return res.model_dump(mode="json")



