"""Unit tests for Selenium Grid status probing, Compose generation, and matrix runner (Phase 2 / #8)."""

from __future__ import annotations

from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from tracecase.engines.selenium.grid import (
    generate_grid_compose,
    normalize_grid_url,
    parse_grid_status_payload,
    probe_selenium_grid,
    run_grid_matrix,
)
from tracecase.models import TestCase
from tracecase.ui.server import create_app


def _sample_case() -> TestCase:
    return TestCase(
        id="tc_grid_01",
        name="Grid Smoke",
        created_at=datetime.now(),
        start_url="https://example.test",
        browser="chrome",
        viewport={"width": 1280, "height": 720},
        user_agent="Tracecase",
        steps=[],
        total_duration=0.0,
        total_steps=0,
    )


def test_normalize_grid_url() -> None:
    assert normalize_grid_url("http://localhost:4444/") == "http://localhost:4444"
    assert normalize_grid_url("https://grid.example.com/wd/hub/") == "https://grid.example.com/wd/hub"
    with pytest.raises(ValueError, match="cannot be empty"):
        normalize_grid_url("   ")
    with pytest.raises(ValueError, match="http:// or https://"):
        normalize_grid_url("grid.example.com:4444")


def test_parse_grid_status_payload() -> None:
    payload = {
        "value": {
            "ready": True,
            "message": "Selenium Grid ready.",
            "nodes": [
                {
                    "id": "node-1",
                    "uri": "http://10.0.0.2:5555",
                    "availability": "UP",
                    "maxSessions": 2,
                    "slots": [
                        {"stereotype": {"browserName": "chrome"}, "session": {"sessionId": "s1"}},
                        {"stereotype": {"browserName": "firefox"}, "session": None},
                    ],
                }
            ],
        }
    }
    status = parse_grid_status_payload("http://127.0.0.1:4444", payload)
    assert status.reachable is True
    assert status.ready is True
    assert status.total_nodes == 1
    assert status.total_slots == 2
    assert status.active_sessions == 1
    assert status.nodes[0].browsers == ["chrome", "firefox"]


@pytest.mark.asyncio
async def test_probe_selenium_grid_unreachable() -> None:
    with patch("tracecase.engines.selenium.grid.httpx.AsyncClient") as client_cls:
        client = AsyncMock()
        client.get.side_effect = ConnectionError("refused")
        client_cls.return_value.__aenter__.return_value = client
        status = await probe_selenium_grid("http://127.0.0.1:4444")
    assert status.reachable is False
    assert status.ready is False
    assert status.error == "refused"


def test_generate_grid_compose_yaml() -> None:
    compose = generate_grid_compose(chrome_replicas=3, firefox_replicas=2, edge_replicas=0, port=4445)
    assert "selenium/hub:4.25.0" in compose
    assert '"4445:4444"' in compose
    assert "selenium/node-chrome:4.25.0" in compose
    assert "replicas: 3" in compose
    assert "selenium/node-firefox:4.25.0" in compose
    assert "replicas: 2" in compose
    assert "selenium/node-edge" not in compose


@pytest.mark.asyncio
async def test_run_grid_matrix_handles_partial_failure() -> None:
    fake_executor = MagicMock()

    async def _fake_exec(tc: TestCase, *, browser: str, **_kwargs: object) -> dict[str, object]:
        if browser == "firefox":
            raise RuntimeError("node busy")
        return {
            "engine": "selenium",
            "browser": browser,
            "testcase_id": tc.id,
            "status": "passed",
            "exit_code": 0,
            "steps": [],
        }

    fake_executor.execute_testcase = AsyncMock(side_effect=_fake_exec)
    fake_adapter = MagicMock()
    fake_adapter.create_executor.return_value = fake_executor

    result = await run_grid_matrix(
        _sample_case(),
        hub_url="http://127.0.0.1:4444",
        browsers=["chrome", "firefox"],
        adapter=fake_adapter,
    )
    assert result["engine"] == "selenium_grid"
    assert result["total_browsers"] == 2
    assert result["passed_count"] == 1
    assert result["failed_count"] == 1
    assert result["status"] == "failed"
    assert result["exit_code"] == 1


def test_selenium_grid_api_endpoints() -> None:
    client = TestClient(create_app())

    compose_resp = client.get("/api/engines/selenium/grid/compose?chrome_replicas=2&port=4444")
    assert compose_resp.status_code == 200
    assert "selenium/hub" in compose_resp.json()["yaml"]

    fake_status_payload = {"value": {"ready": True, "message": "Ready", "nodes": []}}
    with patch("tracecase.engines.selenium.grid.probe_selenium_grid", new=AsyncMock()) as probe_mock:
        from tracecase.engines.selenium.grid import parse_grid_status_payload

        probe_mock.return_value = parse_grid_status_payload("http://127.0.0.1:4444", fake_status_payload)
        status_resp = client.get("/api/engines/selenium/grid/status?hub_url=http://127.0.0.1:4444")
    assert status_resp.status_code == 200
    assert status_resp.json()["ready"] is True

    case = _sample_case()
    fake_matrix = {
        "engine": "selenium_grid",
        "hub_url": "http://127.0.0.1:4444",
        "testcase_id": case.id,
        "status": "passed",
        "exit_code": 0,
        "total_browsers": 1,
        "passed_count": 1,
        "failed_count": 0,
        "results": [],
    }
    with (
        patch("tracecase.ui.api.resolve_testcase_file", return_value=(None, case)),
        patch("tracecase.engines.selenium.grid.run_grid_matrix", new=AsyncMock(return_value=fake_matrix)),
    ):
        run_resp = client.post(
            f"/api/testcases/{case.id}/selenium-grid",
            json={"hub_url": "http://127.0.0.1:4444", "browsers": ["chrome"]},
        )
    assert run_resp.status_code == 200
    assert run_resp.json()["status"] == "passed"
