"""Unit tests for Cypress codegen and runner (Phase 2 / #10)."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tracecase.codegen import CypressExporter, generate_cypress_code, run_cypress_spec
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
        id="tc_cy_01",
        name="Cypress Login",
        created_at=now,
        start_url="https://example.test/login",
        browser="chrome",
        viewport={"width": 1280, "height": 800},
        user_agent="Tracecase",
        steps=[
            Step(
                number=1,
                timestamp=now,
                action_type="input",
                element=email,
                input_value="qa@example.test",
                description_short="Enter email",
                description_detailed="Type email",
            ),
            Step(
                number=2,
                timestamp=now,
                action_type="keypress",
                key="Enter",
                description_short="Submit via Enter",
                description_detailed="Press Enter",
            ),
            Step(
                number=3,
                timestamp=now,
                action_type="click",
                element=btn,
                description_short="Click submit",
                description_detailed="Click submit button",
            ),
        ],
        total_duration=0.0,
        total_steps=3,
    )


def test_generate_cypress_code_and_export(tmp_path: Path) -> None:
    code = generate_cypress_code(_sample_case())
    assert 'describe("Cypress Login"' in code
    assert "cy.viewport(1280, 800);" in code
    assert 'cy.visit("https://example.test/login");' in code
    assert ".clear().type(\"qa@example.test\");" in code
    assert 'cy.focused().type("{enter}");' in code
    assert 'cy.get("#submit").should(\'be.visible\').click();' in code

    out = CypressExporter().export(_sample_case(), tmp_path / "login.cy.js")
    assert out.exists()
    assert "describe(" in out.read_text(encoding="utf-8")


def test_run_cypress_spec_missing_and_mocked(tmp_path: Path) -> None:
    missing = run_cypress_spec(tmp_path / "missing.cy.js")
    assert missing["status"] == "failed"
    assert missing["exit_code"] == 2

    spec = tmp_path / "login.cy.js"
    spec.write_text("describe('ok', () => {});", encoding="utf-8")
    fake_proc = SimpleNamespace(returncode=0, stdout="All specs passed!", stderr="")
    with (
        patch("tracecase.codegen.cypress_exporter.shutil.which", return_value="/usr/bin/npx"),
        patch("tracecase.codegen.cypress_exporter.subprocess.run", return_value=fake_proc) as run_mock,
    ):
        res = run_cypress_spec(spec, browser="chrome", headless=True)

    assert res["runner"] == "cypress"
    assert res["status"] == "passed"
    assert res["exit_code"] == 0
    cmd = run_mock.call_args.args[0]
    assert "cypress" in cmd and "run" in cmd and "--headless" in cmd
