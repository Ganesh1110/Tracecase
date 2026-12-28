"""Unit tests for Puppeteer codegen and Node.js runner (Phase 2 / #9)."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tracecase.codegen import (
    PuppeteerExporter,
    generate_puppeteer_code,
    run_puppeteer_script,
)
from tracecase.models import ElementInfo, Step, TestCase


def _sample_case() -> TestCase:
    now = datetime.now()
    bbox = {"x": 0.0, "y": 0.0, "width": 120.0, "height": 36.0}
    email = ElementInfo(
        tag_name="input",
        selector="input.email",
        attributes={"name": "email"},
        bounding_box=bbox,
    )
    btn = ElementInfo(
        tag_name="button",
        selector="#submit",
        attributes={"id": "submit"},
        bounding_box=bbox,
    )
    return TestCase(
        id="tc_pup_01",
        name="Puppeteer Login",
        created_at=now,
        start_url="https://example.test/login",
        browser="chromium",
        viewport={"width": 1440, "height": 900},
        user_agent="Tracecase",
        emulation={"timezone_id": "Asia/Tokyo", "latitude": 35.68, "longitude": 139.65},
        steps=[
            Step(
                number=1,
                timestamp=now,
                action_type="input",
                element=email,
                input_value="user@example.test",
                description_short="Enter email",
                description_detailed="Type email",
            ),
            Step(
                number=2,
                timestamp=now,
                action_type="click",
                element=btn,
                description_short="Submit",
                description_detailed="Click submit",
            ),
        ],
        total_duration=0.0,
        total_steps=2,
    )


def test_generate_puppeteer_esm_and_emulation() -> None:
    code = generate_puppeteer_code(_sample_case(), headless=True, timeout_ms=15000, use_esm=True)
    assert "import puppeteer from 'puppeteer';" in code
    assert "page.setDefaultTimeout(15000);" in code
    assert "width: 1440, height: 900" in code
    assert "page.emulateTimezone(\"Asia/Tokyo\")" in code
    assert "page.setGeolocation({ latitude: 35.68, longitude: 139.65 })" in code
    assert "page.type(\"input[name=\\\"email\\\"]\", \"user@example.test\")" in code
    assert "page.click(\"#submit\")" in code


def test_generate_puppeteer_cjs_and_export(tmp_path: Path) -> None:
    exporter = PuppeteerExporter(headless=False, use_esm=False)
    out = exporter.export(_sample_case(), tmp_path / "login.cjs")
    text = out.read_text(encoding="utf-8")
    assert "const puppeteer = require('puppeteer');" in text
    assert "headless: false" in text


def test_run_puppeteer_script_missing_and_mocked(tmp_path: Path) -> None:
    missing = run_puppeteer_script(tmp_path / "nope.mjs")
    assert missing["status"] == "failed"
    assert missing["exit_code"] == 2

    script = tmp_path / "ok.mjs"
    script.write_text("console.log('PASS');", encoding="utf-8")
    fake_proc = SimpleNamespace(returncode=0, stdout="PASS\n", stderr="")
    with (
        patch("tracecase.codegen.puppeteer_exporter.shutil.which", return_value="/usr/bin/node"),
        patch("tracecase.codegen.puppeteer_exporter.subprocess.run", return_value=fake_proc),
    ):
        res = run_puppeteer_script(script)
    assert res["runner"] == "puppeteer"
    assert res["status"] == "passed"
    assert res["exit_code"] == 0
    assert "PASS" in res["stdout"]
