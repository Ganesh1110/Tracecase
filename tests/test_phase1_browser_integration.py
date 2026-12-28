"""Real-browser integration tests for Phase 1 emulation, audits, and locale matrix."""

from __future__ import annotations

import asyncio
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

playwright = pytest.importorskip("playwright.async_api")

from tracecase.browser import BrowserManager  # noqa: E402
from tracecase.exploration.models import ExplorationConfig  # noqa: E402
from tracecase.exploration.worker import ExplorationWorker  # noqa: E402
from tracecase.localization import run_locale_matrix  # noqa: E402
from tracecase.models import TestCase  # noqa: E402
from tracecase.recorder import Recorder  # noqa: E402
from tracecase.replay.engine import ReplayEngine  # noqa: E402

PLAIN_PAGE = """<!doctype html>
<html>
  <head><title>Plain</title></head>
  <body><button></button><img src="data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw=="></body>
</html>"""

LANG_EN_PAGE = """<!doctype html>
<html lang="en"><head><title>English</title></head><body><p>Hello</p></body></html>"""

LOCALIZED_PAGE = """<!doctype html>
<html>
  <head><title>Localized</title><meta name="viewport" content="width=device-width, initial-scale=1"></head>
  <body>
    <main></main>
    <script>
      const lang = (navigator.language || 'en-US');
      const base = lang.split('-')[0];
      const strings = {en: 'Hello world', es: 'Hola mundo', fr: 'Bonjour le monde', de: 'Hallo Welt'};
      document.documentElement.lang = lang;
      document.querySelector('main').textContent = strings[base] || ('Text ' + lang);
    </script>
  </body>
</html>"""


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        if self.path.startswith("/localized"):
            body = LOCALIZED_PAGE
        elif self.path.startswith("/lang-en"):
            body = LANG_EN_PAGE
        else:
            body = PLAIN_PAGE
        data = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, _format: str, *_args: Any) -> None:
        return


@pytest.fixture(scope="module")
def server_url() -> str:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def _case(start_url: str, *, locale: str | None = None) -> TestCase:
    return TestCase(
        id="tc_phase1_browser",
        name="Phase 1 Browser",
        created_at=datetime.now(),
        start_url=start_url,
        browser="chromium",
        viewport={"width": 1280, "height": 720},
        user_agent="Tracecase Test",
        emulation={"locale": locale} if locale else None,
        steps=[],
        total_duration=0.0,
        total_steps=0,
    )


def test_browser_manager_applies_emulation(server_url: str) -> None:
    async def _run() -> None:
        manager = BrowserManager(
            browser_type="chromium",
            headless=True,
            emulation={
                "device": "iphone_18",
                "latitude": 35.6762,
                "longitude": 139.6503,
                "timezone_id": "Asia/Tokyo",
                "locale": "fr-FR",
            },
        )
        try:
            page = await manager.start()
            await page.goto(f"{server_url}/localized", wait_until="domcontentloaded")
            values = await page.evaluate(
                """async () => {
                    const position = await new Promise((resolve) => {
                        navigator.geolocation.getCurrentPosition(
                            (p) => resolve({lat: p.coords.latitude, lon: p.coords.longitude}),
                            (e) => resolve({error: e.message})
                        );
                    });
                    return {
                        language: navigator.language,
                        timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
                        width: window.innerWidth,
                        userAgent: navigator.userAgent,
                        position,
                    };
                }"""
            )
            assert values["language"] == "fr-FR"
            assert values["timezone"] == "Asia/Tokyo"
            assert values["width"] == 402
            assert "iPhone" in values["userAgent"]
            assert values["position"]["lat"] == pytest.approx(35.6762, abs=0.01)
            assert values["position"]["lon"] == pytest.approx(139.6503, abs=0.01)
        finally:
            await manager.close()

    asyncio.run(_run())


def test_recorder_exposes_emulation_config(tmp_path: Path) -> None:
    recorder = Recorder(
        output_dir=tmp_path / "record",
        start_url="https://example.test",
        headless=True,
        auto_start=False,
        device="iphone_18",
        locale="de-DE",
        timezone_id="Europe/Berlin",
    )
    assert recorder.emulation is not None
    assert recorder.emulation.device == "iphone_18"
    assert recorder.emulation.locale == "de-DE"
    assert recorder.viewport == (402, 874)


def test_replay_with_a11y_vitals_devtools_and_language(
    server_url: str, tmp_path: Path
) -> None:
    async def _run() -> None:
        case = _case(f"{server_url}/plain", locale="fr-FR")
        output_dir = tmp_path / "replay"
        engine = ReplayEngine(
            case,
            headless=True,
            output_dir=output_dir,
            accessibility=True,
            performance=True,
            devtools=True,
            verify_language=True,
            capture_final_screenshot=True,
        )
        result = await engine.run()

        assert result.status == "passed"
        assert result.locale == "fr-FR"
        assert result.emulation is not None and result.emulation["locale"] == "fr-FR"
        assert result.accessibility_summary is not None
        assert result.accessibility_summary["total_violations"] > 0
        assert result.web_vitals is not None
        assert result.language_verification is not None
        assert result.language_verification.matched is True
        assert result.final_screenshot == "final_fr-FR.png"
        assert (output_dir / result.final_screenshot).exists()
        assert result.devtools_snapshot is not None
        assert {"dom", "storage", "cookies", "console", "network"} <= set(
            result.devtools_snapshot
        )
        assert any(
            entry.get("url", "").startswith(server_url)
            for entry in result.devtools_snapshot["network"]
        )
        assert (output_dir / "devtools.json").exists()

    asyncio.run(_run())


def test_replay_language_mismatch_and_budget_failure(
    server_url: str, tmp_path: Path
) -> None:
    async def _run() -> None:
        language_case = _case(f"{server_url}/lang-en", locale="fr-FR")
        lang_result = await ReplayEngine(
            language_case,
            headless=True,
            output_dir=tmp_path / "lang",
            verify_language=True,
            capture_final_screenshot=False,
        ).run()
        assert lang_result.status == "failed"
        assert lang_result.language_verification is not None
        assert lang_result.language_verification.matched is False

        budget_case = _case(f"{server_url}/plain")
        budget_result = await ReplayEngine(
            budget_case,
            headless=True,
            output_dir=tmp_path / "budget",
            performance=True,
            budget={"lcp_ms": -1.0},
            budget_fail=True,
        ).run()
        assert budget_result.status == "failed"
        assert budget_result.performance_budget is not None
        assert budget_result.performance_budget.passed is False
        assert any(
            breach.metric == "lcp_ms" for breach in budget_result.performance_budget.breaches
        )

    asyncio.run(_run())


def test_locale_matrix_switches_content_and_language(
    server_url: str, tmp_path: Path
) -> None:
    async def _run() -> None:
        case = _case(f"{server_url}/localized")
        result = await run_locale_matrix(
            case,
            ["en-US", "es-ES"],
            output_dir=tmp_path / "matrix",
            headless=True,
            accessibility=True,
        )
        assert result.status == "passed"
        assert result.passed_count == 2
        assert result.failed_count == 0
        assert result.distinct_text_signatures == 2
        assert result.language_switching_verified is True
        assert (tmp_path / "matrix" / "locale_matrix.json").exists()
        for outcome in result.locales:
            assert outcome.status == "passed"
            assert outcome.language_verification is not None
            assert outcome.language_verification.matched is True
            assert outcome.screenshot is not None
            assert (Path(outcome.output_dir) / outcome.screenshot).exists()

    asyncio.run(_run())


def test_exploration_worker_emulation_audits_and_vitals(
    server_url: str, tmp_path: Path
) -> None:
    async def _run() -> None:
        config = ExplorationConfig(
            start_url=f"{server_url}/plain",
            max_depth=1,
            max_pages=1,
            max_interactions=2,
            execution_timeout=30.0,
            headless=True,
            emulation={"locale": "fr-FR", "timezone_id": "Europe/Paris"},
            accessibility=True,
            performance=True,
            budget={"lcp_ms": 100000.0},
        )
        worker = ExplorationWorker(
            exploration_id="exp_browser",
            config=config,
            artifact_dir=tmp_path,
        )
        graph = await worker.run()
        assert len(graph.nodes) == 1
        node = next(iter(graph.nodes.values()))
        assert node.accessibility is not None
        assert len(node.accessibility.violations) > 0
        assert node.web_vitals is not None
        assert graph.accessibility_summary is not None
        assert graph.accessibility_summary["total_violations"] > 0
        assert graph.performance_summary is not None
        assert graph.performance_summary["pages_measured"] == 1
        assert graph.performance_summary["budget"]["passed"] is True
        assert graph.emulation is not None
        assert graph.emulation["locale"] == "fr-FR"

    asyncio.run(_run())
