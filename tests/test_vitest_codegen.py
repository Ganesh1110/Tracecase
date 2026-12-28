"""Unit tests for Vitest Browser Mode exporter and runner (Phase 2 / #12)."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tracecase.codegen import (
    VitestBrowserExporter,
    generate_vitest_browser_code,
    run_vitest_browser_test,
)
from tracecase.models import ElementInfo, Step, TestCase


def _sample_case() -> TestCase:
    now = datetime.now()
    bbox = {"x": 0.0, "y": 0.0, "width": 120.0, "height": 36.0}
    btn = ElementInfo(tag_name="button", selector="#ok", attributes={"id": "ok"}, bounding_box=bbox)
    inp = ElementInfo(tag_name="input", selector="#email", attributes={"id": "email"}, bounding_box=bbox)
    return TestCase(
        id="tc_vit_01",
        name="Vitest Login",
        created_at=now,
        start_url="https://example.test/login",
        browser="chromium",
        viewport={"width": 1280, "height": 720},
        user_agent="Tracecase",
        steps=[
            Step(
                number=1,
                timestamp=now,
                action_type="input",
                element=inp,
                input_value="hi@example.test",
                description_short="Type email",
                description_detailed="Type email",
            ),
            Step(
                number=2,
                timestamp=now,
                action_type="click",
                element=btn,
                description_short="Click OK",
                description_detailed="Click OK",
            ),
        ],
        total_duration=0.0,
        total_steps=2,
    )


def test_generate_vitest_browser_code_and_export(tmp_path: Path) -> None:
    code = generate_vitest_browser_code(_sample_case())
    assert "@vitest/browser/context" in code
    assert "await page.viewport(1280, 720);" in code
    assert "userEvent.type(" in code
    assert "userEvent.click(" in code

    out = VitestBrowserExporter().export(_sample_case(), tmp_path / "login.browser.test.ts")
    assert out.exists()
    assert "describe(" in out.read_text(encoding="utf-8")


def test_run_vitest_browser_test_missing_and_mocked(tmp_path: Path) -> None:
    missing = run_vitest_browser_test(tmp_path / "missing.test.ts")
    assert missing["status"] == "failed"
    assert missing["exit_code"] == 2

    test_file = tmp_path / "login.browser.test.ts"
    test_file.write_text("it('ok', () => {});", encoding="utf-8")
    fake_proc = SimpleNamespace(returncode=0, stdout="PASS", stderr="")
    with (
        patch("tracecase.codegen.vitest_exporter.shutil.which", return_value="/usr/bin/npx"),
        patch("tracecase.codegen.vitest_exporter.subprocess.run", return_value=fake_proc) as run_mock,
    ):
        res = run_vitest_browser_test(test_file)

    assert res["runner"] == "vitest_browser"
    assert res["status"] == "passed"
    assert res["exit_code"] == 0
    assert "--browser.enabled" in run_mock.call_args.args[0]
