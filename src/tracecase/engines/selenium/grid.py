"""Selenium Grid hub status probing, Docker Compose generation, and parallel matrix runner."""

from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel, Field

from tracecase.engines.selenium.adapter import SeleniumEngineAdapter, normalize_selenium_browser
from tracecase.models import TestCase


class SeleniumGridNode(BaseModel):
    """Summary of a single node registered with a Selenium 4 Grid hub."""

    id: str
    uri: str | None = None
    availability: str = "UNKNOWN"
    max_sessions: int = 0
    active_sessions: int = 0
    browsers: list[str] = Field(default_factory=list)


class SeleniumGridStatus(BaseModel):
    """Normalized health snapshot returned by ``GET <hub_url>/status``."""

    hub_url: str
    reachable: bool = False
    ready: bool = False
    message: str = ""
    total_nodes: int = 0
    total_slots: int = 0
    active_sessions: int = 0
    nodes: list[SeleniumGridNode] = Field(default_factory=list)
    error: str | None = None


def normalize_grid_url(hub_url: str) -> str:
    """Normalize a Selenium Grid hub URL (strip trailing slash)."""
    cleaned = hub_url.strip().rstrip("/")
    if not cleaned:
        raise ValueError("Selenium Grid hub_url cannot be empty.")
    if not cleaned.startswith(("http://", "https://")):
        raise ValueError(f"Selenium Grid hub_url must start with http:// or https://: '{hub_url}'")
    return cleaned


def _status_endpoint(hub_url: str) -> str:
    base = normalize_grid_url(hub_url)
    if base.endswith("/wd/hub"):
        base = base[: -len("/wd/hub")]
    return f"{base}/status"


def parse_grid_status_payload(hub_url: str, payload: dict[str, Any]) -> SeleniumGridStatus:
    """Parse a W3C / Selenium 4 ``/status`` response body."""
    value = payload.get("value", payload) if isinstance(payload, dict) else {}
    ready = bool(value.get("ready", False))
    message = str(value.get("message", ""))

    raw_nodes = value.get("nodes") or []
    nodes: list[SeleniumGridNode] = []
    total_slots = 0
    active_sessions = 0

    for idx, node in enumerate(raw_nodes):
        if not isinstance(node, dict):
            continue
        slots = node.get("slots") or []
        browsers: set[str] = set()
        node_active = 0
        for slot in slots:
            if not isinstance(slot, dict):
                continue
            stereo = slot.get("stereotype") or {}
            bname = stereo.get("browserName")
            if bname:
                browsers.add(str(bname).lower())
            if slot.get("session"):
                node_active += 1

        max_sess = int(node.get("maxSessions") or len(slots) or 0)
        total_slots += max_sess
        active_sessions += node_active
        nodes.append(
            SeleniumGridNode(
                id=str(node.get("id") or f"node_{idx + 1}"),
                uri=node.get("uri"),
                availability=str(node.get("availability") or "UNKNOWN"),
                max_sessions=max_sess,
                active_sessions=node_active,
                browsers=sorted(browsers),
            )
        )

    return SeleniumGridStatus(
        hub_url=normalize_grid_url(hub_url),
        reachable=True,
        ready=ready,
        message=message,
        total_nodes=len(nodes),
        total_slots=total_slots,
        active_sessions=active_sessions,
        nodes=nodes,
    )


async def probe_selenium_grid(hub_url: str, timeout: float = 3.0) -> SeleniumGridStatus:
    """Probe a Selenium Grid hub's ``/status`` endpoint."""
    normalized = normalize_grid_url(hub_url)
    endpoint = _status_endpoint(normalized)
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.get(endpoint)
            response.raise_for_status()
            payload = response.json()
        return parse_grid_status_payload(normalized, payload)
    except Exception as exc:
        return SeleniumGridStatus(
            hub_url=normalized,
            reachable=False,
            ready=False,
            message="Selenium Grid hub unreachable.",
            error=str(exc),
        )


def generate_grid_compose(
    *,
    chrome_replicas: int = 2,
    firefox_replicas: int = 1,
    edge_replicas: int = 1,
    port: int = 4444,
    image_tag: str = "4.25.0",
) -> str:
    """Generate a Docker Compose YAML file for a local Selenium 4 Grid hub and browser nodes."""
    services: list[str] = [
        "services:",
        "  selenium-hub:",
        f"    image: selenium/hub:{image_tag}",
        "    container_name: tracecase-selenium-hub",
        "    ports:",
        f'      - "{port}:4444"',
        '      - "4442:4442"',
        '      - "4443:4443"',
    ]

    def _add_node(name: str, image: str, replicas: int) -> None:
        if replicas <= 0:
            return
        services.extend(
            [
                f"  {name}:",
                f"    image: {image}:{image_tag}",
                "    shm_size: 2gb",
                "    depends_on:",
                "      - selenium-hub",
                "    environment:",
                "      - SE_EVENT_BUS_HOST=selenium-hub",
                "      - SE_EVENT_BUS_PUBLISH_PORT=4442",
                "      - SE_EVENT_BUS_SUBSCRIBE_PORT=4443",
                "    deploy:",
                f"      replicas: {replicas}",
            ]
        )

    _add_node("chrome", "selenium/node-chrome", chrome_replicas)
    _add_node("firefox", "selenium/node-firefox", firefox_replicas)
    _add_node("edge", "selenium/node-edge", edge_replicas)

    return "\n".join(services) + "\n"


async def run_grid_matrix(
    testcase: TestCase,
    hub_url: str,
    browsers: list[str],
    *,
    max_concurrency: int = 4,
    headless: bool = True,
    timeout_ms: int = 30000,
    output_dir: Path | str | None = None,
    adapter: SeleniumEngineAdapter | None = None,
) -> dict[str, Any]:
    """Execute a TestCase in parallel across a browser matrix on a Selenium Grid hub."""
    normalized_hub = normalize_grid_url(hub_url)
    if not browsers:
        raise ValueError("At least one browser is required for a Selenium Grid matrix run.")

    normalized_browsers = [normalize_selenium_browser(b) for b in browsers]
    engine = adapter or SeleniumEngineAdapter()
    executor = engine.create_executor()
    semaphore = asyncio.Semaphore(max(1, max_concurrency))
    base_out = Path(output_dir) if output_dir else None
    started_at = datetime.now()

    async def _run_one(browser_name: str) -> dict[str, Any]:
        async with semaphore:
            browser_out = (base_out / browser_name) if base_out else None
            try:
                return await executor.execute_testcase(
                    testcase,
                    browser=browser_name,
                    headless=headless,
                    remote_url=normalized_hub,
                    timeout_ms=timeout_ms,
                    output_dir=browser_out,
                )
            except Exception as exc:
                now_iso = datetime.now().isoformat()
                return {
                    "engine": "selenium",
                    "browser": browser_name,
                    "remote_url": normalized_hub,
                    "testcase_id": testcase.id,
                    "status": "failed",
                    "exit_code": 1,
                    "started_at": now_iso,
                    "finished_at": now_iso,
                    "error": str(exc),
                    "steps": [],
                }

    results = await asyncio.gather(*(_run_one(b) for b in normalized_browsers))
    passed = sum(1 for r in results if r.get("status") == "passed")
    failed = len(results) - passed
    finished_at = datetime.now()

    return {
        "engine": "selenium_grid",
        "hub_url": normalized_hub,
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
