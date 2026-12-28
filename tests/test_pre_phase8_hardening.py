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
            INSERT INTO agent_eval_runs (id, suite_id, run_name, execution_mode, total_cases, passed_cases, failed_cases, error_cases, status, created_at)
            VALUES ('r_empty', 's1', 'Eval Empty Live', 'live', 1, 1, 0, 0, 'evaluation_completed', ?)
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
    )
    assert validated.validation_status == "validated_pass"
    assert observed_selector == ['[data-testid="submit-btn"]']
    # Original file must NOT be mutated by validation
    assert json.loads(tc_path.read_text(encoding="utf-8"))["steps"][0]["element"]["selector"] == "#old-submit"

    # Apply to real testcase
    applied, _ = apply_repair_to_testcase(
        proposal.repair_id,
        testcase_path=tc_path,
        store=store,
        require_validation=True,
    )
    assert applied.applied_to_path == str(tc_path.resolve())
    assert json.loads(tc_path.read_text(encoding="utf-8"))["steps"][0]["element"]["selector"] == '[data-testid="submit-btn"]'

    # Rollback on real testcase restores original selector
    rolled, _ = rollback_repair_on_testcase(
        proposal.repair_id,
        testcase_path=tc_path,
        store=store,
    )
    assert rolled.rolled_back is True
    assert json.loads(tc_path.read_text(encoding="utf-8"))["steps"][0]["element"]["selector"] == "#old-submit"
