"""Tests for Phase 3: QA Tool Registry (schemas, allowlists, permissions, budgets, audit, SQL safety)."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import pytest
from pydantic import BaseModel

from tracecase.agent.tools import (
    QATool,
    QAToolRegistry,
    ToolBudget,
    ToolExecutionContext,
    ToolPermission,
    create_default_tool_registry,
)


def test_default_registry_has_16_tools_and_no_shell() -> None:
    registry = create_default_tool_registry()
    names = {t.name for t in registry.list_tools()}
    assert len(names) == 16
    assert "inspect_application" in names
    assert "execute_db_assertion" in names
    assert "search_test_corpus" in names
    assert "analyze_failed_execution" in names
    # Never expose arbitrary shell execution
    assert not any(k in name for name in names for k in ("shell", "bash", "exec_cmd", "subprocess"))

    schemas = registry.to_openai_tools()
    assert len(schemas) == 16
    assert all(s["type"] == "function" and "parameters" in s["function"] for s in schemas)


@pytest.mark.asyncio
async def test_allowlist_permission_approval_and_audit() -> None:
    registry = create_default_tool_registry()

    # Unknown tool denied
    unknown = await registry.invoke("run_shell", {"cmd": "ls"}, ToolExecutionContext(run_id="r1"))
    assert unknown.status == "denied"

    # Allowlist blocks tool not listed
    ctx_allow = ToolExecutionContext(run_id="r1", allowed_tools={"validate_api_response"})
    blocked = await registry.invoke(
        "analyze_failed_execution",
        {"error_message": "timeout"},
        ctx_allow,
    )
    assert blocked.status == "denied"

    # Permission blocks unauthorized action
    ctx_ro = ToolExecutionContext(run_id="r1", allowed_permissions={ToolPermission.READ_ONLY})
    perm_denied = await registry.invoke(
        "execute_api_request",
        {"url": "http://127.0.0.1:1/health"},
        ctx_ro,
    )
    assert perm_denied.status == "denied"

    # Approval gate
    ctx_approval = ToolExecutionContext(
        run_id="r1",
        allowed_permissions={ToolPermission.READ_ONLY, ToolPermission.DATABASE_READ},
        require_approval_for={ToolPermission.DATABASE_READ},
    )
    needs_approval = await registry.invoke(
        "execute_db_assertion",
        {"db_path": "/tmp/nope.db", "sql": "SELECT 1"},
        ctx_approval,
    )
    assert needs_approval.status == "approval_required"

    # Invalid arguments caught by Pydantic
    bad_args = await registry.invoke(
        "validate_api_response",
        {"status_code": "not_an_int"},
        ToolExecutionContext(run_id="r1"),
    )
    assert bad_args.status == "invalid_arguments"

    # Every attempt was audited
    audit = registry.get_audit_log(run_id="r1")
    assert len(audit) == 5
    assert [a.status for a in audit] == [
        "denied",
        "denied",
        "denied",
        "approval_required",
        "invalid_arguments",
    ]


@pytest.mark.asyncio
async def test_timeout_and_call_budget_enforcement() -> None:
    class _In(BaseModel):
        delay: float = 0.0

    class _Out(BaseModel):
        ok: bool

    async def _slow_handler(inp: BaseModel, _ctx: ToolExecutionContext) -> BaseModel:
        assert isinstance(inp, _In)
        await asyncio.sleep(inp.delay)
        return _Out(ok=True)

    registry = QAToolRegistry()
    registry.register(
        QATool(
            name="slow_tool",
            description="Sleeps for delay",
            input_schema=_In,
            output_schema=_Out,
            handler=_slow_handler,
            timeout_s=0.05,
        )
    )
    ctx = ToolExecutionContext(run_id="r_budget", budget=ToolBudget(max_calls=2))

    first = await registry.invoke("slow_tool", {"delay": 0.0}, ctx)
    assert first.status == "ok"

    second = await registry.invoke("slow_tool", {"delay": 0.5}, ctx)
    assert second.status == "timeout"

    third = await registry.invoke("slow_tool", {"delay": 0.0}, ctx)
    assert third.status == "budget_exceeded"


@pytest.mark.asyncio
async def test_db_assertion_enforces_read_only_sql(tmp_path: Path) -> None:
    db_file = tmp_path / "app.db"
    conn = sqlite3.connect(db_file)
    conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, email TEXT)")
    conn.execute("INSERT INTO users (email) VALUES ('qa@example.test')")
    conn.commit()
    conn.close()

    registry = create_default_tool_registry()
    ctx = ToolExecutionContext(run_id="r_db")

    ok_res = await registry.invoke(
        "execute_db_assertion",
        {"db_path": str(db_file), "sql": "SELECT id, email FROM users"},
        ctx,
    )
    assert ok_res.status == "ok"
    assert ok_res.untrusted_content is True
    assert ok_res.output["row_count"] == 1
    assert ok_res.output["rows"][0]["email"] == "qa@example.test"

    # Write / destructive SQL must fail
    for bad_sql in (
        "DELETE FROM users",
        "DROP TABLE users",
        "SELECT 1; DROP TABLE users",
        "INSERT INTO users (email) VALUES ('x')",
    ):
        bad_res = await registry.invoke(
            "execute_db_assertion",
            {"db_path": str(db_file), "sql": bad_sql},
            ctx,
        )
        assert bad_res.status == "error"


@pytest.mark.asyncio
async def test_builtin_draft_validation_api_validation_and_failure_analysis() -> None:
    registry = create_default_tool_registry()
    ctx = ToolExecutionContext(run_id="r_builtin")

    draft_res = await registry.invoke(
        "generate_test_draft",
        {
            "name": "Signup Flow",
            "start_url": "https://example.test/signup",
            "steps": [{"action": "click", "selector": "#submit"}],
        },
        ctx,
    )
    assert draft_res.status == "ok"
    assert draft_res.output["step_count"] == 1

    val_ok = await registry.invoke("validate_test_draft", {"draft": draft_res.output["draft"]}, ctx)
    assert val_ok.status == "ok"
    assert val_ok.output["valid"] is True

    val_bad = await registry.invoke("validate_test_draft", {"draft": {"name": ""}}, ctx)
    assert val_bad.output["valid"] is False
    assert len(val_bad.output["issues"]) >= 2

    api_ok = await registry.invoke(
        "validate_api_response",
        {"status_code": 201, "expected_status": 201, "json_body": {"id": 7}, "required_keys": ["id"]},
        ctx,
    )
    assert api_ok.output["passed"] is True

    diag = await registry.invoke(
        "analyze_failed_execution",
        {"error_message": "Timeout waiting for locator '#login-btn'"},
        ctx,
    )
    assert diag.output["category"] == "selector_drift"

    app_info = await registry.invoke("inspect_application", {"include_engines": True}, ctx)
    assert app_info.status == "ok"
    assert "playwright" in app_info.output["engines"]
