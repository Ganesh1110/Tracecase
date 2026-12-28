"""Unit tests for Playwright Cloud distributed WebSocket worker pool (Phase 2 / #11)."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from tracecase.engines.playwright.cloud import (
    PlaywrightCloudPool,
    PlaywrightWorkerNode,
    build_playwright_server_command,
    connect_remote_browser,
    playwright_cloud_pool,
    validate_ws_endpoint,
)
from tracecase.models import TestCase
from tracecase.ui.server import create_app


def _sample_case() -> TestCase:
    return TestCase(
        id="tc_pwc_01",
        name="Cloud Smoke",
        created_at=datetime.now(),
        start_url="https://example.test",
        browser="chromium",
        viewport={"width": 1280, "height": 720},
        user_agent="Tracecase",
        steps=[],
        total_duration=0.0,
        total_steps=0,
    )


def test_validate_ws_endpoint_and_server_cmd() -> None:
    assert validate_ws_endpoint("ws://127.0.0.1:3000/") == "ws://127.0.0.1:3000"
    assert validate_ws_endpoint("wss://pw.example.com/ws") == "wss://pw.example.com/ws"
    with pytest.raises(ValueError, match="ws:// or wss://"):
        validate_ws_endpoint("http://127.0.0.1:3000")

    cmd = build_playwright_server_command(port=4000, host="127.0.0.1")
    assert cmd == ["playwright", "run-server", "--port", "4000", "--host", "127.0.0.1"]


@pytest.mark.asyncio
async def test_connect_remote_browser_routes_by_engine() -> None:
    pw = MagicMock()
    pw.firefox.connect = AsyncMock(return_value="ff_remote")
    res = await connect_remote_browser(pw, "ws://127.0.0.1:3000", browser="firefox", timeout_ms=5000)
    assert res == "ff_remote"
    pw.firefox.connect.assert_awaited_once_with("ws://127.0.0.1:3000", timeout=5000)


@pytest.mark.asyncio
async def test_cloud_pool_load_balancing_and_matrix() -> None:
    pool = PlaywrightCloudPool()
    pool.register_node(
        PlaywrightWorkerNode(
            id="node_a",
            ws_endpoint="ws://10.0.0.1:3000",
            browsers=["chromium", "firefox"],
            max_sessions=2,
        )
    )
    pool.register_node(
        PlaywrightWorkerNode(
            id="node_b",
            ws_endpoint="ws://10.0.0.2:3000",
            browsers=["webkit"],
            max_sessions=1,
        )
    )

    async def _fake_runner(
        tc: TestCase,
        node: PlaywrightWorkerNode,
        browser: str,
        _out: Path | None,
    ) -> dict[str, object]:
        return {
            "engine": "playwright_cloud",
            "testcase_id": tc.id,
            "node_id": node.id,
            "browser": browser,
            "status": "passed",
            "exit_code": 0,
        }

    result = await pool.run_distributed_matrix(
        _sample_case(),
        ["chromium", "webkit", "firefox"],
        runner=_fake_runner,
    )
    assert result["status"] == "passed"
    assert result["passed_count"] == 3
    assert result["failed_count"] == 0
    # All session leases must be released
    assert all(n.active_sessions == 0 for n in pool.list_nodes())
    by_browser = {r["browser"]: r["node_id"] for r in result["results"]}
    assert by_browser["webkit"] == "node_b"
    assert by_browser["chromium"] == "node_a"


def test_playwright_cloud_api_endpoints() -> None:
    playwright_cloud_pool.remove_node("api_node_1")
    client = TestClient(create_app())

    reg = client.post(
        "/api/engines/playwright/cloud/nodes",
        json={
            "id": "api_node_1",
            "ws_endpoint": "ws://127.0.0.1:3000",
            "browsers": ["chromium"],
            "max_sessions": 2,
        },
    )
    assert reg.status_code == 200
    assert reg.json()["id"] == "api_node_1"

    listed = client.get("/api/engines/playwright/cloud/nodes")
    assert listed.status_code == 200
    assert any(n["id"] == "api_node_1" for n in listed.json())

    deleted = client.delete("/api/engines/playwright/cloud/nodes/api_node_1")
    assert deleted.status_code == 200
    assert deleted.json()["removed"] is True
