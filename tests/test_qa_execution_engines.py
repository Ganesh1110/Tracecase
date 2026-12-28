"""Tests for Phase 6: API Engine, Multi-DB Read-Only Adapters & Unified Journey Runner."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from tracecase.agent.engines import (
    APIAssertion,
    APIRequestSpec,
    JourneyStep,
    UnifiedJourneyRunner,
    execute_api_spec,
    generate_api_checks_from_openapi,
    get_database_adapter,
    list_database_adapter_status,
    validate_readonly_sql,
)


def _mock_transport() -> httpx.MockTransport:
    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/register" and request.method == "POST":
            return httpx.Response(
                201,
                headers={"x-trace-id": "tr_abc"},
                json={"data": {"user": {"id": 42, "email": "qa@example.test"}}},
            )
        if request.url.path == "/graphql":
            return httpx.Response(200, json={"data": {"user": {"id": 42}}})
        return httpx.Response(404, json={"error": "not found"})

    return httpx.MockTransport(_handler)


@pytest.mark.asyncio
async def test_rest_and_graphql_execution_with_extraction_and_schema() -> None:
    transport = _mock_transport()
    variables: dict[str, Any] = {"token": "tok_local"}

    rest_spec = APIRequestSpec(
        name="Register User",
        kind="rest",
        method="POST",
        url="http://app.local/api/register",
        bearer_token="{{token}}",
        json_body={"email": "qa@example.test"},
        assertions=APIAssertion(
            expected_status=201,
            required_headers={"x-trace-id": "tr_"},
            json_schema={"type": "object", "required": ["data"]},
            json_equals={"data.user.email": "qa@example.test"},
        ),
        extract={"user_id": "data.user.id"},
    )
    res = await execute_api_spec(rest_spec, variables=variables, transport=transport)
    assert res.passed is True
    assert res.extracted["user_id"] == 42
    assert variables["user_id"] == 42

    gql_spec = APIRequestSpec(
        name="Fetch User",
        kind="graphql",
        url="http://app.local/graphql",
        graphql_query="query { user(id: {{user_id}}) { id } }",
        assertions=APIAssertion(expected_status=200, json_equals={"data.user.id": 42}),
    )
    gql_res = await execute_api_spec(gql_spec, variables=variables, transport=transport)
    assert gql_res.passed is True


def test_openapi_check_generation() -> None:
    openapi = {
        "servers": [{"url": "http://localhost:8000"}],
        "paths": {
            "/users": {
                "get": {"operationId": "listUsers", "responses": {"200": {"description": "ok"}}},
                "post": {"operationId": "createUser", "responses": {"201": {"description": "created"}}},
            }
        },
    }
    checks = generate_api_checks_from_openapi(openapi)
    assert len(checks) == 2
    assert checks[0].url == "http://localhost:8000/users"
    assert checks[0].assertions.expected_status == 200
    assert checks[1].assertions.expected_status == 201


def test_multi_db_adapters_sqlite_and_honest_missing_drivers(tmp_path: Path) -> None:
    db_file = tmp_path / "users.db"
    conn = sqlite3.connect(db_file)
    conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, email TEXT)")
    conn.execute("INSERT INTO users (id, email) VALUES (42, 'qa@example.test')")
    conn.commit()
    conn.close()

    sqlite_adapter = get_database_adapter("sqlite")
    assert sqlite_adapter.is_driver_installed() is True
    ok = sqlite_adapter.execute_assertion(
        str(db_file),
        "SELECT id, email FROM users WHERE id = 42",
        expected_min_rows=1,
        expected_max_rows=1,
    )
    assert ok.status == "passed"
    assert ok.rows[0]["email"] == "qa@example.test"

    bounds_fail = sqlite_adapter.execute_assertion(
        str(db_file),
        "SELECT id FROM users WHERE id = 999",
        expected_min_rows=1,
    )
    assert bounds_fail.status == "failed"

    with pytest.raises(ValueError, match="read-only"):
        validate_readonly_sql("DELETE FROM users")

    # Missing drivers must NEVER fake success
    for engine in ("postgresql", "mysql", "sqlserver"):
        adapter = get_database_adapter(engine)  # type: ignore[arg-type]
        with patch.object(adapter, "is_driver_installed", return_value=False):
            res = adapter.execute_assertion("db://local", "SELECT 1")
            assert res.status == "driver_not_installed"

    statuses = list_database_adapter_status()
    assert len(statuses) == 4


@pytest.mark.asyncio
async def test_unified_ui_api_db_ui_journey(tmp_path: Path) -> None:
    db_file = tmp_path / "journey.db"
    conn = sqlite3.connect(db_file)
    conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, email TEXT)")
    conn.execute("INSERT INTO users (id, email) VALUES (42, 'qa@example.test')")
    conn.commit()
    conn.close()

    ui_calls: list[dict[str, Any]] = []

    async def _fake_ui(cfg: dict[str, Any], _vars: dict[str, Any]) -> dict[str, Any]:
        ui_calls.append(cfg)
        return {"passed": True, "action": cfg.get("action")}

    runner = UnifiedJourneyRunner(ui_handler=_fake_ui, api_transport=_mock_transport())
    result = await runner.run(
        "User Registration Journey",
        [
            JourneyStep(name="Fill signup UI", kind="ui", config={"action": "register_form"}),
            JourneyStep(
                name="POST register API",
                kind="api",
                config={
                    "name": "register",
                    "method": "POST",
                    "url": "http://app.local/api/register",
                    "assertions": {"expected_status": 201},
                    "extract": {"user_id": "data.user.id"},
                },
            ),
            JourneyStep(
                name="Verify DB record",
                kind="db",
                config={
                    "engine": "sqlite",
                    "connection_uri": str(db_file),
                    "sql": "SELECT id, email FROM users WHERE id = {{user_id}}",
                    "expected_min_rows": 1,
                },
            ),
            JourneyStep(
                name="Confirm UI profile",
                kind="ui",
                config={"action": "verify_profile", "expected_user_id": "{{user_id}}"},
            ),
        ],
    )
    assert result.status == "passed"
    assert result.total_steps == 4
    assert result.passed_steps == 4
    assert result.variables["user_id"] == 42
    assert ui_calls[1]["expected_user_id"] == "42"
