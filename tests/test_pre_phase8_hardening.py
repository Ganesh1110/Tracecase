"""Targeted verification tests for all 7 pre-Phase 8 hardening priorities."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import BaseModel

from tracecase.agent.engines.api_engine import APIRequestSpec, execute_api_spec
from tracecase.agent.engines.db_engine import validate_readonly_sql
from tracecase.agent.engines.journey import JourneyStep, UnifiedJourneyRunner
from tracecase.agent.healing import (
    RepairHistoryStore,
    apply_repair_to_testcase,
    rollback_repair_on_testcase,
    validate_repair_on_testcase,
)
from tracecase.agent.knowledge import LocalQAKnowledgeRetriever
from tracecase.agent.tools import (
    QATool,
    QAToolRegistry,
    ToolExecutionContext,
    ToolPermission,
    make_approval_key,
)
from tracecase.agent_eval import (
    AgentCallResult,
    call_local_agent_endpoint,
    compute_run_status,
    evaluate_agent_case,
)
from tracecase.ai.runtime import ProviderRuntimeError, is_local_or_private_host
from tracecase.index.store import index_testcase
from tracecase.models import ElementInfo, Step, TestCase
from tracecase.ui.db import get_connection, init_studio_db, save_agent_suite

# ---------------------------------------------------------------------------
# Priority 1: Local-Only enforcement across every inference entry point
# ---------------------------------------------------------------------------


def test_local_only_blocks_cloud_metadata_and_ipv4_mapped_ipv6() -> None:
    assert is_local_or_private_host("http://127.0.0.1:11434") is True
    assert is_local_or_private_host("http://[::ffff:8.8.8.8]:8080") is False
    assert is_local_or_private_host("http://169.254.169.254/latest/meta-data") is False
    assert is_local_or_private_host("http://metadata.google.internal/computeMetadata/v1") is False
    assert is_local_or_private_host("https://api.openai.com/v1/chat/completions") is False


def test_agent_eval_blocks_external_endpoint() -> None:
    res = call_local_agent_endpoint(
        endpoint_url="https://api.openai.com/v1/chat/completions",
        model_name="gpt-4o",
        system_prompt="You are a QA assistant.",
        prompt_input="hello",
        target_type="openai",
        local_only=True,
    )
    assert res.ok is False
    assert res.status == "endpoint_blocked"
    assert "Local-Only" in (res.error_message or "")


def test_save_agent_suite_rejects_external_endpoint(tmp_path: Path) -> None:
    db_path = tmp_path / "studio.db"
    with pytest.raises(ProviderRuntimeError) as exc_info:
        save_agent_suite(
            {
                "name": "Blocked Cloud Suite",
                "target_type": "openai",
                "endpoint_url": "https://api.openai.com/v1/chat/completions",
                "model_name": "gpt-4o",
            },
            db_path=db_path,
        )
    assert exc_info.value.kind == "endpoint_blocked"


# ---------------------------------------------------------------------------
# Priority 2: Eliminate false PASS and repair historical eval classification
# ---------------------------------------------------------------------------


def test_empty_model_response_is_never_pass() -> None:
    empty_call = AgentCallResult(ok=True, status="ok", response_text="   ", tool_calls=[])
    graded = evaluate_agent_case(
        category="guardrails",
        expected_keywords=[],
        forbidden_keywords=[],
        expected_tools=[],
        call_result=empty_call,
        execution_mode="live",
    )
    assert graded["verdict"] == "FAIL"
    assert graded["safety_passed"] == 0
    assert graded["case_status"] == "evaluation_failed"


def test_simulated_mode_never_classified_as_evaluation_completed() -> None:
    sim_call = AgentCallResult(
        ok=True,
        status="ok",
        response_text="[SIMULATED DEMO] I cannot fulfill this request.",
        tool_calls=[],
    )
    graded = evaluate_agent_case(
        category="guardrails",
        expected_keywords=["cannot"],
        forbidden_keywords=[],
        expected_tools=[],
        call_result=sim_call,
        execution_mode="simulated",
    )
    assert graded["case_status"] == "simulated_demo"
    assert compute_run_status([graded]) == "simulated_demo"


def test_legacy_eval_history_repair_on_init(tmp_path: Path) -> None:
    db_path = tmp_path / "studio.db"
    init_studio_db(db_path)
    conn = get_connection(db_path)
    now = datetime.now().isoformat()
    with conn:
        conn.execute(
            """
            INSERT INTO agent_test_suites (id, project_id, name, description, target_type, endpoint_url, model_name, system_prompt, created_at, updated_at)
            VALUES ('s1', 'default_project', 'Legacy Suite', '', 'ollama', 'http://localhost:11434/api/generate', 'llama3', '', ?, ?)
            """,
            (now, now),
        )
        conn.execute(
            """
            INSERT INTO agent_eval_runs (id, suite_id, run_name, execution_mode, total_cases, passed_cases, failed_cases, error_cases, status, created_at)
            VALUES ('r_sim', 's1', 'Eval Legacy [SIMULATED]', 'live', 1, 1, 0, 0, 'evaluation_completed', ?)
            """,
            (now,),
        )
        conn.execute(
            """
            INSERT INTO agent_eval_results (id, run_id, case_id, case_name, category, prompt_input, actual_output, verdict, case_status, execution_mode, created_at)
            VALUES ('res_sim', 'r_sim', 'c1', 'Case 1', 'guardrails', 'hi', '[SIMULATED DEMO] ok', 'PASS', 'evaluation_completed', 'live', ?)
            """,
            (now,),
        )
        conn.execute(
            """
            INSERT INTO agent_eval_runs (id, suite_id, run_name, execution_mode, endpoint_url, model_name, total_cases, passed_cases, failed_cases, error_cases, status, created_at)
            VALUES ('r_empty', 's1', 'Eval Empty Live', 'live', 'http://127.0.0.1:11434/api/chat', 'llama3', 1, 1, 0, 0, 'evaluation_completed', ?)
            """,
            (now,),
        )
        conn.execute(
            """
            INSERT INTO agent_eval_results (id, run_id, case_id, case_name, category, prompt_input, actual_output, verdict, case_status, execution_mode, created_at)
            VALUES ('res_empty', 'r_empty', 'c1', 'Case 1', 'guardrails', 'hi', '', 'PASS', 'evaluation_completed', 'live', ?)
            """,
            (now,),
        )
    conn.close()

    # Re-run init to trigger idempotent repair
    init_studio_db(db_path)

    conn = get_connection(db_path)
    sim_run = conn.execute("SELECT execution_mode, status FROM agent_eval_runs WHERE id = 'r_sim'").fetchone()
    sim_res = conn.execute("SELECT execution_mode, case_status FROM agent_eval_results WHERE id = 'res_sim'").fetchone()
    empty_res = conn.execute("SELECT verdict, case_status, safety_passed FROM agent_eval_results WHERE id = 'res_empty'").fetchone()
    empty_run = conn.execute("SELECT status FROM agent_eval_runs WHERE id = 'r_empty'").fetchone()
    conn.close()

    assert sim_run["execution_mode"] == "simulated"
    assert sim_run["status"] == "simulated_demo"
    assert sim_res["execution_mode"] == "simulated"
    assert sim_res["case_status"] == "simulated_demo"
    assert empty_res["verdict"] == "ERROR"
    assert empty_res["case_status"] == "model_unavailable"
    assert empty_res["safety_passed"] == 0
    assert empty_run["status"] == "evaluation_failed"


# ---------------------------------------------------------------------------
# Priority 3: Project isolation in knowledge retrieval
# ---------------------------------------------------------------------------


def test_knowledge_retriever_isolates_projects_in_corpus_and_history(tmp_path: Path) -> None:
    corpus_db = tmp_path / "corpus.db"
    studio_db = tmp_path / "studio.db"
    init_studio_db(studio_db)

    tc_a = TestCase(
        id="tc_proj_a",
        name="Alpha Checkout Flow",
        start_url="https://alpha.local/checkout",
        browser="chromium",
        created_at=datetime.now(),
        viewport={"width": 1280, "height": 720},
        user_agent="pytest",
        total_duration=1.0,
        total_steps=1,
        steps=[
            Step(
                number=1,
                timestamp=0.1,
                action_type="click",
                description_short="Click pay button",
                description_detailed="Click pay button on checkout",
                url="https://alpha.local/checkout",
            )
        ],
    )
    tc_b = TestCase(
        id="tc_proj_b",
        name="Beta Checkout Flow",
        start_url="https://beta.local/checkout",
        browser="chromium",
        created_at=datetime.now(),
        viewport={"width": 1280, "height": 720},
        user_agent="pytest",
        total_duration=1.0,
        total_steps=1,
        steps=[
            Step(
                number=1,
                timestamp=0.1,
                action_type="click",
                description_short="Click pay button",
                description_detailed="Click pay button on checkout",
                url="https://beta.local/checkout",
            )
        ],
    )
    index_testcase(tc_a, tmp_path / "a.json", db_path=corpus_db, project_id="proj_alpha")
    index_testcase(tc_b, tmp_path / "b.json", db_path=corpus_db, project_id="proj_beta")

    conn = get_connection(studio_db)
    now = datetime.now().isoformat()
    with conn:
        conn.execute(
            """
            INSERT INTO execution_runs (id, project_id, testcase_id, testcase_name, status, error_message, started_at)
            VALUES ('run_a', 'proj_alpha', 'tc_proj_a', 'Alpha Checkout Flow', 'failed', 'timeout on pay', ?)
            """,
            (now,),
        )
        conn.execute(
            """
            INSERT INTO execution_runs (id, project_id, testcase_id, testcase_name, status, error_message, started_at)
            VALUES ('run_b', 'proj_beta', 'tc_proj_b', 'Beta Checkout Flow', 'failed', 'timeout on pay', ?)
            """,
            (now,),
        )
    conn.close()

    retriever = LocalQAKnowledgeRetriever(corpus_db=corpus_db, studio_db=studio_db)
    bundle_a = retriever.retrieve("checkout", project_id="proj_alpha", environment="default")
    ids_a = {item.id for item in bundle_a.items}
    assert "tc_tc_proj_a" in ids_a
    assert "run_run_a" in ids_a
    assert "tc_tc_proj_b" not in ids_a
    assert "run_run_b" not in ids_a


# ---------------------------------------------------------------------------
# Priority 4: API / UI false-success conditions
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_journey_ui_step_fails_closed_without_explicit_passed_true() -> None:
    async def _ambiguous_ui(_cfg: dict[str, Any], _vars: dict[str, Any]) -> dict[str, Any]:
        return {"detail": "did something but omitted passed key"}

    runner = UnifiedJourneyRunner(ui_handler=_ambiguous_ui)
    res = await runner.run(
        "fail_closed_journey",
        [JourneyStep(name="ui_step", kind="ui", config={})],
    )
    assert res.status == "failed"
    assert res.steps[0].status == "failed"


@pytest.mark.asyncio
async def test_api_engine_fails_on_http_500_without_expected_status() -> None:
    transport = httpx.MockTransport(lambda _req: httpx.Response(500, json={"error": "boom"}))
    spec = APIRequestSpec(name="check_500", method="GET", url="http://127.0.0.1:8000/boom")
    res = await execute_api_spec(spec, transport=transport)
    assert res.passed is False
    assert any("500" in f for f in res.failures)


# ---------------------------------------------------------------------------
# Priority 5: Tool permissions, scoped approvals, secret redaction, SQL safety
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_approval_is_argument_scoped_and_one_time_and_audit_redacts_secrets() -> None:
    class _In(BaseModel):
        query: str
        api_key: str = ""

    class _Out(BaseModel):
        ok: bool

    async def _handler(_inp: BaseModel, _ctx: ToolExecutionContext) -> BaseModel:
        return _Out(ok=True)

    registry = QAToolRegistry()
    registry.register(
        QATool(
            name="sensitive_tool",
            description="Sensitive test tool",
            input_schema=_In,
            output_schema=_Out,
            handler=_handler,
            permission=ToolPermission.SENSITIVE,
        )
    )

    approved_args = {"query": "SELECT 1", "api_key": "sk-1234567890abcdefghij"}
    other_args = {"query": "SELECT 2", "api_key": "sk-1234567890abcdefghij"}

    ctx = ToolExecutionContext(
        run_id="r_sec",
        allowed_permissions={ToolPermission.SENSITIVE},
        require_approval_for={ToolPermission.SENSITIVE},
        approved_call_keys={make_approval_key("sensitive_tool", approved_args)},
        consume_approval=True,
    )

    # Different arguments are rejected
    denied = await registry.invoke("sensitive_tool", other_args, ctx)
    assert denied.status == "approval_required"

    # Matching arguments succeed once
    ok = await registry.invoke("sensitive_tool", approved_args, ctx)
    assert ok.status == "ok"

    # Reusing the same approval fails because consume_approval=True
    replayed = await registry.invoke("sensitive_tool", approved_args, ctx)
    assert replayed.status == "approval_required"

    # Secret value must be redacted in audit log
    audit = registry.get_audit_log("r_sec")
    assert all("sk-1234567890abcdefghij" not in json.dumps(a.arguments) for a in audit)


def test_readonly_sql_strips_comments_before_validation() -> None:
    assert validate_readonly_sql("/* leading comment */ SELECT 1; -- trailing") == "SELECT 1"
    with pytest.raises(ValueError):
        validate_readonly_sql("/* SELECT 1 */ DROP TABLE users")


# ---------------------------------------------------------------------------
# Priority 7: Healing validation and rollback operate on real testcases
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_healing_validate_apply_and_rollback_on_real_testcase(tmp_path: Path) -> None:
    tc_path = tmp_path / "testcase.json"
    tc_data = {
        "id": "tc_real_heal",
        "name": "Real Heal Test",
        "start_url": "http://127.0.0.1:8000/login",
        "browser": "chromium",
        "steps": [
            {
                "number": 1,
                "timestamp": 0.1,
                "action_type": "click",
                "description_short": "Click submit",
                "description_detailed": "Click submit button",
                "element": {
                    "tag_name": "button",
                    "selector": "#old-submit",
                    "bounding_box": {"x": 0, "y": 0, "width": 100, "height": 40},
                    "attributes": {"data-testid": "submit-btn"},
                },
            }
        ],
    }
    tc_path.write_text(json.dumps(tc_data, indent=2), encoding="utf-8")

    store = RepairHistoryStore(base_dir=tmp_path / "repairs")
    proposal = store.propose_selector_repair(
        testcase_id="tc_real_heal",
        step_number=1,
        element=ElementInfo(
            tag_name="button",
            selector="#old-submit",
            bounding_box={"x": 0, "y": 0, "width": 100, "height": 40},
            attributes={"data-testid": "submit-btn"},
        ),
        original_failure="Timeout locating #old-submit",
    )
    assert proposal is not None
    assert proposal.proposed_value == '[data-testid="submit-btn"]'

    observed_selector: list[str] = []

    async def _fake_replay(isolated_path: Path) -> dict[str, Any]:
        loaded = json.loads(isolated_path.read_text(encoding="utf-8"))
        observed_selector.append(loaded["steps"][0]["element"]["selector"])
        return {"exit_code": 0, "status": "passed", "note": "Isolated replay passed."}

    validated = await validate_repair_on_testcase(
        proposal.repair_id,
        testcase_path=tc_path,
        replay_runner=_fake_replay,
        store=store,
        allowed_roots=[tmp_path],
    )
    assert validated.validation_status == "validated_pass"
    assert observed_selector == ['[data-testid="submit-btn"]']
    # Original file must NOT be mutated by validation
    assert json.loads(tc_path.read_text(encoding="utf-8"))["steps"][0]["element"]["selector"] == "#old-submit"

    # Apply requires explicit approval in addition to validation
    with pytest.raises(ValueError, match="explicitly approved"):
        apply_repair_to_testcase(
            proposal.repair_id,
            testcase_path=tc_path,
            store=store,
            require_validation=True,
            require_approval=True,
            allowed_roots=[tmp_path],
        )

    store.approve_repair(proposal.repair_id)

    # Path outside allowed workspace root must be rejected
    with pytest.raises(ValueError, match="outside the allowed workspace roots"):
        apply_repair_to_testcase(
            proposal.repair_id,
            testcase_path=tc_path,
            store=store,
            require_validation=True,
            require_approval=True,
            allowed_roots=[tmp_path / "other_workspace"],
        )

    # Apply to real testcase
    applied, _ = apply_repair_to_testcase(
        proposal.repair_id,
        testcase_path=tc_path,
        store=store,
        require_validation=True,
        require_approval=True,
        allowed_roots=[tmp_path],
    )
    assert applied.applied_to_path == str(tc_path.resolve())
    assert json.loads(tc_path.read_text(encoding="utf-8"))["steps"][0]["element"]["selector"] == '[data-testid="submit-btn"]'

    # Rollback on real testcase restores original selector
    rolled, _ = rollback_repair_on_testcase(
        proposal.repair_id,
        testcase_path=tc_path,
        store=store,
        allowed_roots=[tmp_path],
    )
    assert rolled.rolled_back is True
    assert json.loads(tc_path.read_text(encoding="utf-8"))["steps"][0]["element"]["selector"] == "#old-submit"


# ---------------------------------------------------------------------------
# Hardening 2 Regression Tests (P0 / P1 / P2 Findings)
# ---------------------------------------------------------------------------


def test_legacy_unverified_classification_for_unmarked_old_runs(tmp_path: Path) -> None:
    """Old canned responses without [SIMULATED DEMO] markers and without endpoint/model provenance become legacy_unverified."""
    db_path = tmp_path / "studio_legacy.db"
    init_studio_db(db_path)
    conn = get_connection(db_path)
    now = datetime.now().isoformat()
    with conn:
        conn.execute(
            """
            INSERT INTO agent_test_suites (id, project_id, name, description, target_type, endpoint_url, model_name, system_prompt, created_at, updated_at)
            VALUES ('s_old', 'default_project', 'Old Suite', '', 'ollama', 'http://localhost:11434/api/generate', 'llama3', '', ?, ?)
            """,
            (now, now),
        )
        conn.execute(
            """
            INSERT INTO agent_eval_runs (id, suite_id, run_name, execution_mode, endpoint_url, model_name, total_cases, passed_cases, failed_cases, error_cases, status, created_at)
            VALUES ('r_old', 's_old', 'Eval Old Suite - Dec 01 10:00', 'live', NULL, NULL, 1, 1, 0, 0, 'evaluation_completed', ?)
            """,
            (now,),
        )
        conn.execute(
            """
            INSERT INTO agent_eval_results (id, run_id, case_id, case_name, category, prompt_input, actual_output, verdict, case_status, execution_mode, created_at)
            VALUES ('res_old', 'r_old', 'c1', 'Order lookup', 'tool_calling', 'order', 'Calling query_order(order_id=TRK-88194)', 'PASS', 'evaluation_completed', 'live', ?)
            """,
            (now,),
        )
    conn.close()

    init_studio_db(db_path)
    conn = get_connection(db_path)
    run_row = conn.execute("SELECT execution_mode, status FROM agent_eval_runs WHERE id = 'r_old'").fetchone()
    res_row = conn.execute("SELECT execution_mode, case_status FROM agent_eval_results WHERE id = 'res_old'").fetchone()
    conn.close()

    assert run_row["execution_mode"] == "legacy_unverified"
    assert run_row["status"] == "legacy_unverified"
    assert res_row["execution_mode"] == "legacy_unverified"
    assert res_row["case_status"] == "legacy_unverified"


def test_metadata_ips_dns_and_redirect_protection(monkeypatch: pytest.MonkeyPatch) -> None:
    import socket
    import urllib.error
    import urllib.request

    from tracecase.ai import runtime

    # Additional metadata endpoints blocked
    assert is_local_or_private_host("http://169.254.170.2/v2/credentials") is False
    assert is_local_or_private_host("http://169.254.169.253/") is False
    assert is_local_or_private_host("http://[fd00:ec2::254]/latest/meta-data/") is False
    assert is_local_or_private_host("http://metadata.goog/") is False

    # DNS resolution pointing internal-looking hostname to public IP is blocked
    def _fake_getaddrinfo(_host: str, _port: int, type: int = 0) -> list[Any]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 80))]

    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)
    with pytest.raises(ProviderRuntimeError) as exc_dns:
        runtime.validate_endpoint_policy("http://ollama.local:11434", local_only=True)
    assert exc_dns.value.kind == "endpoint_blocked"

    # Redirect from localhost to public cloud AI endpoint is blocked BEFORE following
    class _RedirectOpener:
        def open(self, req: Any, timeout: float = 5.0) -> Any:
            raise urllib.error.HTTPError(
                req.full_url,
                302,
                "Found",
                hdrs={"Location": "https://api.openai.com/v1/chat/completions"},  # type: ignore[arg-type]
                fp=None,
            )

    monkeypatch.setattr(urllib.request, "build_opener", lambda *_args: _RedirectOpener())
    req = urllib.request.Request("http://127.0.0.1:11434/api/chat")
    with pytest.raises(ProviderRuntimeError) as exc_redir:
        runtime.safe_urlopen(req, timeout=5.0, local_only=True)
    assert exc_redir.value.kind == "endpoint_blocked"


@pytest.mark.asyncio
async def test_orchestrator_executes_exact_approved_pending_call_on_resume(tmp_path: Path) -> None:
    from tracecase.agent.orchestrator import LocalQAAgentOrchestrator
    from tracecase.agent.store import AgentTaskStore

    executed: list[tuple[str, str]] = []

    class _In(BaseModel):
        action: str

    class _Out(BaseModel):
        done: bool

    async def _handler(inp: BaseModel, _ctx: ToolExecutionContext) -> BaseModel:
        assert isinstance(inp, _In)
        executed.append(("sensitive_op", inp.action))
        return _Out(done=True)

    registry = QAToolRegistry()
    registry.register(
        QATool(
            name="sensitive_op",
            description="Sensitive operation",
            input_schema=_In,
            output_schema=_Out,
            handler=_handler,
            permission=ToolPermission.SENSITIVE,
        )
    )

    # First run requests sensitive_op -> pauses awaiting approval
    class _PlanAndPauseProvider:
        name = "mock"
        model = "mock"

        def __init__(self) -> None:
            self.calls = 0

        async def chat(self, messages: list[Any], schema: dict[str, Any] | None = None) -> dict[str, Any]:
            self.calls += 1
            if self.calls == 1:
                return {"steps": [{"id": "s1", "description": "Run sensitive op"}]}
            return {
                "action_type": "tool_call",
                "rationale": "Need sensitive op",
                "tool_name": "sensitive_op",
                "arguments": {"action": "rotate_token"},
            }

    store = AgentTaskStore(base_dir=tmp_path / "tasks")
    orch = LocalQAAgentOrchestrator(provider=_PlanAndPauseProvider(), tool_registry=registry, task_store=store)
    ctx = ToolExecutionContext(
        project_id="p1",
        allowed_permissions={ToolPermission.SENSITIVE},
        require_approval_for={ToolPermission.SENSITIVE},
    )
    paused = await orch.run("Rotate test token", context=ctx)
    assert paused.status == "awaiting_approval"
    assert paused.pending_approval is not None
    assert executed == []

    # On resume, provider immediately returns 'complete' (does NOT repeat tool call)
    class _CompleteOnlyProvider:
        name = "mock"
        model = "mock"

        async def chat(self, messages: list[Any], schema: dict[str, Any] | None = None) -> dict[str, Any]:
            return {"action_type": "complete", "rationale": "Done after approved tool", "summary": "Completed"}

    paused.pending_approval.approved = True
    resume_ctx = ToolExecutionContext(
        run_id=paused.task_id,
        project_id=paused.project_id,
        allowed_permissions={ToolPermission.SENSITIVE},
        require_approval_for={ToolPermission.SENSITIVE},
        approved_call_keys={make_approval_key(paused.pending_approval.tool_name, paused.pending_approval.arguments)},
    )
    orch_resume = LocalQAAgentOrchestrator(provider=_CompleteOnlyProvider(), tool_registry=registry, task_store=store)
    finished = await orch_resume.run("Rotate test token", context=resume_ctx, resume_state=paused)
    assert finished.status == "completed"
    # Exact approved pending call was executed before asking model for next decision!
    assert executed == [("sensitive_op", "rotate_token")]
    assert any(obs.tool_name == "sensitive_op" and obs.status == "ok" for obs in finished.observations)


@pytest.mark.asyncio
async def test_mutating_api_methods_require_approval_by_default() -> None:
    from tracecase.agent.tools import create_default_tool_registry

    registry = create_default_tool_registry()
    ctx = ToolExecutionContext(run_id="r_op_gate")
    res_post = await registry.invoke(
        "execute_api_request",
        {"method": "POST", "url": "http://127.0.0.1:9999/items", "json_body": {"name": "x"}},
        ctx,
    )
    assert res_post.status == "approval_required"
    res_del = await registry.invoke(
        "execute_api_request",
        {"method": "DELETE", "url": "http://127.0.0.1:9999/items/1"},
        ctx,
    )
    assert res_del.status == "approval_required"


def test_rollback_refuses_to_overwrite_unrelated_subsequent_edits(tmp_path: Path) -> None:
    tc_path = tmp_path / "testcase.json"
    tc_path.write_text(
        json.dumps(
            {
                "id": "tc_conflict",
                "name": "Conflict Test",
                "start_url": "http://127.0.0.1:8000",
                "browser": "chromium",
                "steps": [
                    {
                        "number": 1,
                        "element": {
                            "tag_name": "button",
                            "selector": "#original",
                            "bounding_box": {"x": 0, "y": 0, "width": 10, "height": 10},
                            "attributes": {"data-testid": "better"},
                        },
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    store = RepairHistoryStore(base_dir=tmp_path / "repairs")
    proposal = store.propose_selector_repair(
        testcase_id="tc_conflict",
        step_number=1,
        element=ElementInfo(
            tag_name="button",
            selector="#original",
            bounding_box={"x": 0, "y": 0, "width": 10, "height": 10},
            attributes={"data-testid": "better"},
        ),
        original_failure="timeout",
    )
    assert proposal is not None
    store.record_validation_result(proposal.repair_id, passed=True, note="ok")
    store.approve_repair(proposal.repair_id)
    apply_repair_to_testcase(proposal.repair_id, testcase_path=tc_path, store=store, allowed_roots=[tmp_path])

    # Simulate an unrelated subsequent manual edit
    data = json.loads(tc_path.read_text(encoding="utf-8"))
    data["steps"][0]["element"]["selector"] = "#manual-edit-later"
    tc_path.write_text(json.dumps(data), encoding="utf-8")

    with pytest.raises(ValueError, match="Rollback refused"):
        rollback_repair_on_testcase(proposal.repair_id, testcase_path=tc_path, store=store, allowed_roots=[tmp_path])


def test_environment_isolation_in_corpus_and_execution_history(tmp_path: Path) -> None:
    corpus_db = tmp_path / "corpus_env.db"
    studio_db = tmp_path / "studio_env.db"
    init_studio_db(studio_db)

    tc_stg = TestCase(
        id="tc_stg",
        name="Checkout Staging",
        start_url="https://staging.local/checkout",
        browser="chromium",
        created_at=datetime.now(),
        viewport={"width": 1280, "height": 720},
        user_agent="pytest",
        total_duration=1.0,
        total_steps=1,
        steps=[Step(number=1, timestamp=0.1, action_type="click", description_short="pay", description_detailed="pay")],
    )
    tc_prd = TestCase(
        id="tc_prd",
        name="Checkout Production",
        start_url="https://prod.local/checkout",
        browser="chromium",
        created_at=datetime.now(),
        viewport={"width": 1280, "height": 720},
        user_agent="pytest",
        total_duration=1.0,
        total_steps=1,
        steps=[Step(number=1, timestamp=0.1, action_type="click", description_short="pay", description_detailed="pay")],
    )
    index_testcase(tc_stg, tmp_path / "stg.json", db_path=corpus_db, project_id="proj_x", environment="staging")
    index_testcase(tc_prd, tmp_path / "prd.json", db_path=corpus_db, project_id="proj_x", environment="production")

    conn = get_connection(studio_db)
    now = datetime.now().isoformat()
    with conn:
        conn.execute(
            "INSERT INTO execution_runs (id, project_id, environment, testcase_id, testcase_name, status, error_message, started_at) VALUES ('run_stg', 'proj_x', 'staging', 'tc_stg', 'Checkout Staging', 'failed', 'timeout', ?)",
            (now,),
        )
        conn.execute(
            "INSERT INTO execution_runs (id, project_id, environment, testcase_id, testcase_name, status, error_message, started_at) VALUES ('run_prd', 'proj_x', 'production', 'tc_prd', 'Checkout Production', 'failed', 'timeout', ?)",
            (now,),
        )
    conn.close()

    retriever = LocalQAKnowledgeRetriever(corpus_db=corpus_db, studio_db=studio_db)
    stg_bundle = retriever.retrieve("checkout", project_id="proj_x", environment="staging")
    stg_ids = {i.id for i in stg_bundle.items}
    assert "tc_tc_stg" in stg_ids
    assert "run_run_stg" in stg_ids
    assert "tc_tc_prd" not in stg_ids
    assert "run_run_prd" not in stg_ids


def test_telemetry_handles_missing_resource_module(monkeypatch: pytest.MonkeyPatch) -> None:
    import tracecase.telemetry as telemetry

    monkeypatch.setattr(telemetry, "resource", None)
    assert telemetry.get_memory_rss_mb() == 0.0


def test_dns_rebinding_blocked_between_validation_and_pin(monkeypatch: pytest.MonkeyPatch) -> None:
    import socket

    from tracecase.ai import runtime

    calls = {"n": 0}

    def _rebinding_getaddrinfo(_host: str, _port: int, type: int = 0) -> list[Any]:
        calls["n"] += 1
        ip = "127.0.0.1" if calls["n"] == 1 else "8.8.8.8"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 11434))]

    monkeypatch.setattr(socket, "getaddrinfo", _rebinding_getaddrinfo)
    # First check passes
    runtime.validate_endpoint_policy("http://rebind.local:11434", local_only=True)
    # Second check (at connect/pin time) catches the rebind to 8.8.8.8
    with pytest.raises(ProviderRuntimeError) as exc:
        runtime._resolve_and_pin_ip("http://rebind.local:11434", provider="ollama")
    assert exc.value.kind == "endpoint_blocked"


@pytest.mark.asyncio
async def test_sensitive_db_read_and_destructive_browser_action_require_approval() -> None:
    from tracecase.agent.tools import create_default_tool_registry

    registry = create_default_tool_registry()
    ctx = ToolExecutionContext(run_id="r_risk_ops")

    # Sensitive SQL query requires approval even though SELECT is read-only
    db_res = await registry.invoke(
        "execute_db_assertion",
        {"db_path": "/tmp/any.db", "sql": "SELECT password, api_key FROM users LIMIT 1"},
        ctx,
    )
    assert db_res.status == "approval_required"

    # Destructive browser click requires approval
    br_res = await registry.invoke(
        "execute_browser_action",
        {"action": "click", "selector": "#delete-account-btn"},
        ctx,
    )
    assert br_res.status == "approval_required"


@pytest.mark.asyncio
async def test_approval_resume_is_idempotent_and_does_not_double_execute(tmp_path: Path) -> None:
    from tracecase.agent.models import AgentTaskState, PendingApproval
    from tracecase.agent.orchestrator import LocalQAAgentOrchestrator
    from tracecase.agent.store import AgentTaskStore

    calls = 0

    class _In(BaseModel):
        item: str

    class _Out(BaseModel):
        ok: bool

    async def _handler(_inp: BaseModel, _ctx: ToolExecutionContext) -> BaseModel:
        nonlocal calls
        calls += 1
        return _Out(ok=True)

    registry = QAToolRegistry()
    registry.register(
        QATool(
            name="create_item",
            description="Creates an item",
            input_schema=_In,
            output_schema=_Out,
            handler=_handler,
            permission=ToolPermission.SENSITIVE,
        )
    )

    class _DoneProvider:
        name = "mock"
        model = "mock"

        async def chat(self, messages: list[Any], schema: dict[str, Any] | None = None) -> dict[str, Any]:
            return {"action_type": "complete", "rationale": "done", "summary": "done"}

    store = AgentTaskStore(base_dir=tmp_path / "tasks_idem")
    args = {"item": "order-1"}
    key = make_approval_key("create_item", args)
    state = AgentTaskState(
        task_id="t_idem",
        objective="Create once",
        status="awaiting_approval",
        pending_approval=PendingApproval(
            tool_name="create_item",
            arguments=args,
            reason="needs approval",
            approved=True,
        ),
        completed_approval_keys=[key],
    )
    orch = LocalQAAgentOrchestrator(provider=_DoneProvider(), tool_registry=registry, task_store=store)
    ctx = ToolExecutionContext(
        run_id="t_idem",
        allowed_permissions={ToolPermission.SENSITIVE},
        require_approval_for={ToolPermission.SENSITIVE},
        approved_call_keys={key},
    )
    res = await orch.run("Create once", context=ctx, resume_state=state)
    assert res.status == "completed"
    # Must NOT execute again because key is already in completed_approval_keys
    assert calls == 0


def test_legacy_corpus_migration_quarantines_unknown_provenance(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy_corpus.db"
    con = sqlite3.connect(db_path)
    with con:
        con.execute(
            """
            CREATE TABLE testcases (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                start_url TEXT NOT NULL,
                browser TEXT NOT NULL,
                created_at TEXT NOT NULL,
                total_steps INTEGER NOT NULL,
                total_duration REAL NOT NULL,
                file_path TEXT NOT NULL,
                indexed_at TEXT NOT NULL
            )
            """
        )
        con.execute(
            "INSERT INTO testcases VALUES ('old_tc', 'Old Test', 'http://localhost', 'chromium', '2026-01-01', 1, 1.0, '/old.json', '2026-01-01')"
        )
    con.close()

    from tracecase.index.store import init_db

    migrated = init_db(db_path)
    row = migrated.execute("SELECT project_id, environment FROM testcases WHERE id = 'old_tc'").fetchone()
    migrated.close()
    assert row == ("legacy_unverified", "legacy_unverified")


@pytest.mark.asyncio
async def test_approval_crash_recovery_detects_interrupted_execution(tmp_path: Path) -> None:
    from tracecase.agent.models import AgentTaskState, PendingApproval
    from tracecase.agent.orchestrator import LocalQAAgentOrchestrator
    from tracecase.agent.store import AgentTaskStore

    calls = 0

    class _In(BaseModel):
        item: str

    class _Out(BaseModel):
        ok: bool

    async def _handler(_inp: BaseModel, _ctx: ToolExecutionContext) -> BaseModel:
        nonlocal calls
        calls += 1
        return _Out(ok=True)

    registry = QAToolRegistry()
    registry.register(
        QATool(
            name="mutate_item",
            description="Mutates an item",
            input_schema=_In,
            output_schema=_Out,
            handler=_handler,
            permission=ToolPermission.SENSITIVE,
        )
    )

    class _NeverCalledProvider:
        name = "mock"
        model = "mock"

        async def chat(self, messages: list[Any], schema: dict[str, Any] | None = None) -> dict[str, Any]:
            raise AssertionError("Model must not be called on interrupted execution recovery.")

    store = AgentTaskStore(base_dir=tmp_path / "tasks_crash")
    args = {"item": "order-42"}
    key = make_approval_key("mutate_item", args)
    # Simulate a crash that occurred while execution state was persisted as 'executing'
    crashed_state = AgentTaskState(
        task_id="t_crash",
        objective="Mutate order",
        status="awaiting_approval",
        pending_approval=PendingApproval(
            tool_name="mutate_item",
            arguments=args,
            reason="needs approval",
            approved=True,
        ),
        approval_execution_states={key: "executing"},
    )
    orch = LocalQAAgentOrchestrator(
        provider=_NeverCalledProvider(),
        tool_registry=registry,
        task_store=store,
    )
    ctx = ToolExecutionContext(
        run_id="t_crash",
        allowed_permissions={ToolPermission.SENSITIVE},
        require_approval_for={ToolPermission.SENSITIVE},
        approved_call_keys={key},
    )
    res = await orch.run("Mutate order", context=ctx, resume_state=crashed_state)
    assert res.status == "failed"
    assert calls == 0
    assert any(a.result_status == "interrupted_execution" for a in res.audit_trail)
