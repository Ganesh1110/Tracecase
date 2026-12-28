"""Playwright Cloud–style distributed WebSocket worker pool for Tracecase."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from tracecase.models import TestCase


class PlaywrightWorkerNode(BaseModel):
    """Represents a remote or local Playwright ``run-server`` WebSocket node."""

    id: str
    ws_endpoint: str
    browsers: list[str] = Field(default_factory=lambda: ["chromium", "firefox", "webkit"])
    max_sessions: int = Field(default=4, ge=1)
    active_sessions: int = Field(default=0, ge=0)
    region: str = "local"
    status: str = "ready"  # "ready" | "draining" | "offline"

    @property
    def available_slots(self) -> int:
        if self.status != "ready":
            return 0
        return max(0, self.max_sessions - self.active_sessions)


def validate_ws_endpoint(ws_endpoint: str) -> str:
    """Validate and normalize a Playwright WebSocket server endpoint."""
    cleaned = ws_endpoint.strip().rstrip("/")
    if not cleaned.startswith(("ws://", "wss://")):
        raise ValueError(
            f"Playwright worker ws_endpoint must start with ws:// or wss://: '{ws_endpoint}'"
        )
    return cleaned


def build_playwright_server_command(port: int = 3000, host: str = "0.0.0.0") -> list[str]:
    """Return command arguments to start a Playwright WebSocket server node."""
    return ["playwright", "run-server", "--port", str(port), "--host", host]


async def connect_remote_browser(
    playwright_instance: Any,
    ws_endpoint: str,
    *,
    browser: str = "chromium",
    timeout_ms: int = 30000,
) -> Any:
    """Connect to a remote Playwright browser server over WebSocket."""
    endpoint = validate_ws_endpoint(ws_endpoint)
    channel = browser.lower().strip()
    if channel in ("chrome", "msedge", "chromium"):
        launcher = playwright_instance.chromium
    elif channel == "firefox":
        launcher = playwright_instance.firefox
    elif channel == "webkit":
        launcher = playwright_instance.webkit
    else:
        raise ValueError(f"Unsupported Playwright remote browser: '{browser}'")
    return await launcher.connect(endpoint, timeout=timeout_ms)


RemoteRunFn = Callable[[TestCase, PlaywrightWorkerNode, str, Path | None], Awaitable[dict[str, Any]]]


class PlaywrightCloudPool:
    """In-memory scheduler for distributed Playwright WebSocket worker nodes."""

    def __init__(self) -> None:
        self._nodes: dict[str, PlaywrightWorkerNode] = {}
        self._lock = asyncio.Lock()

    def register_node(self, node: PlaywrightWorkerNode) -> PlaywrightWorkerNode:
        validated_endpoint = validate_ws_endpoint(node.ws_endpoint)
        normalized = node.model_copy(
            update={
                "ws_endpoint": validated_endpoint,
                "browsers": [b.lower().strip() for b in node.browsers],
            }
        )
        self._nodes[normalized.id] = normalized
        return normalized

    def remove_node(self, node_id: str) -> bool:
        return self._nodes.pop(node_id, None) is not None

    def list_nodes(self) -> list[PlaywrightWorkerNode]:
        return list(self._nodes.values())

    def get_node(self, node_id: str) -> PlaywrightWorkerNode | None:
        return self._nodes.get(node_id)

    async def acquire_node(self, browser: str = "chromium") -> PlaywrightWorkerNode:
        target_browser = browser.lower().strip()
        async with self._lock:
            candidates = [
                n
                for n in self._nodes.values()
                if n.available_slots > 0 and target_browser in n.browsers
            ]
            if not candidates:
                raise RuntimeError(
                    f"No ready Playwright worker node available for browser '{target_browser}'."
                )
            chosen = min(candidates, key=lambda n: (n.active_sessions, -n.available_slots, n.id))
            chosen.active_sessions += 1
            return chosen

    async def release_node(self, node_id: str) -> None:
        async with self._lock:
            node = self._nodes.get(node_id)
            if node and node.active_sessions > 0:
                node.active_sessions -= 1

    async def run_distributed_matrix(
        self,
        testcase: TestCase,
        browsers: list[str],
        *,
        output_dir: Path | str | None = None,
        runner: RemoteRunFn | None = None,
    ) -> dict[str, Any]:
        """Dispatch parallel runs across available worker nodes in the pool."""
        if not browsers:
            raise ValueError("At least one browser is required for distributed Playwright execution.")

        base_out = Path(output_dir) if output_dir else None
        started_at = datetime.now()
        exec_fn = runner or _default_remote_runner

        async def _dispatch(browser_name: str) -> dict[str, Any]:
            norm_browser = browser_name.lower().strip()
            node: PlaywrightWorkerNode | None = None
            try:
                node = await self.acquire_node(norm_browser)
                run_out = (base_out / f"{node.id}_{norm_browser}") if base_out else None
                res = await exec_fn(testcase, node, norm_browser, run_out)
                res.setdefault("node_id", node.id)
                res.setdefault("ws_endpoint", node.ws_endpoint)
                res.setdefault("browser", norm_browser)
                return res
            except Exception as exc:
                now_iso = datetime.now().isoformat()
                return {
                    "engine": "playwright_cloud",
                    "browser": norm_browser,
                    "node_id": node.id if node else None,
                    "ws_endpoint": node.ws_endpoint if node else None,
                    "testcase_id": testcase.id,
                    "status": "failed",
                    "exit_code": 1,
                    "started_at": now_iso,
                    "finished_at": now_iso,
                    "error": str(exc),
                }
            finally:
                if node is not None:
                    await self.release_node(node.id)

        results = await asyncio.gather(*(_dispatch(b) for b in browsers))
        passed = sum(1 for r in results if r.get("status") == "passed")
        failed = len(results) - passed
        finished_at = datetime.now()

        return {
            "engine": "playwright_cloud",
            "testcase_id": testcase.id,
            "status": "passed" if failed == 0 else "failed",
            "exit_code": 0 if failed == 0 else 1,
            "total_browsers": len(results),
            "passed_count": passed,
            "failed_count": failed,
            "started_at": started_at.isoformat(),
            "finished_at": finished_at.isoformat(),
            "results": results,
        }


async def _default_remote_runner(
    testcase: TestCase,
    node: PlaywrightWorkerNode,
    browser: str,
    output_dir: Path | None,
) -> dict[str, Any]:
    """Connect to a Playwright WebSocket node and verify navigation to ``testcase.start_url``."""
    from playwright.async_api import async_playwright

    started_at = datetime.now()
    async with async_playwright() as pw:
        remote_browser = await connect_remote_browser(pw, node.ws_endpoint, browser=browser)
        try:
            context = await remote_browser.new_context(viewport=testcase.viewport)
            page = await context.new_page()
            await page.goto(testcase.start_url, wait_until="domcontentloaded")
            screenshot_name: str | None = None
            if output_dir is not None:
                output_dir.mkdir(parents=True, exist_ok=True)
                screenshot_name = f"cloud_{browser}.png"
                await page.screenshot(path=str(output_dir / screenshot_name))
            await context.close()
        finally:
            await remote_browser.close()

    finished_at = datetime.now()
    return {
        "engine": "playwright_cloud",
        "browser": browser,
        "node_id": node.id,
        "ws_endpoint": node.ws_endpoint,
        "testcase_id": testcase.id,
        "status": "passed",
        "exit_code": 0,
        "started_at": started_at.isoformat(),
        "finished_at": finished_at.isoformat(),
        "screenshot": screenshot_name,
    }


playwright_cloud_pool = PlaywrightCloudPool()
