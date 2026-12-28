"""Unit tests for Taiko codegen and runner (Phase 2 / #13)."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tracecase.codegen import TaikoExporter, generate_taiko_code, run_taiko_script
from tracecase.models import ElementInfo, Step, TestCase


def _sample_case() -> TestCase:
    now = datetime.now()
    bbox = {"x": 0.0, "y": 0.0, "width": 120.0, "height": 36.0}
    inp = ElementInfo(tag_name="input", selector="#email", attributes={"id": "email"}, bounding_box=bbox)
    btn = ElementInfo(tag_name="button", selector="#login", attributes={"id": "login"}, bounding_box=bbox)
    return TestCase(
        id="tc_tk_01",
        name="Taiko Login",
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
                input_value="qa@example.test",
                description_short="Type email",
                description_detailed="Type email",
            ),
            Step(
                number=2,
                timestamp=now,
                action_type="click",
                element=btn,
                description_short="Login",
                description_detailed="Click login",
            ),
        ],
        total_duration=0.0,
        total_steps=2,
    )


def test_generate_taiko_code_and_export(tmp_path: Path) -> None:
    code = generate_taiko_code(_sample_case(), headless=True)
    assert "require('taiko')" in code
    assert "await openBrowser({ headless: true });" in code
    assert "await setViewPort({ width: 1280, height: 720 });" in code
    assert 'await write("qa@example.test", into($("#email")));' in code
    assert 'await click($("#login"));' in code

    out = TaikoExporter(headless=False).export(_sample_case(), tmp_path / "login.js")
    assert "headless: false" in out.read_text(encoding="utf-8")


def test_run_taiko_script_missing_and_mocked(tmp_path: Path) -> None:
    missing = run_taiko_script(tmp_path / "missing.js")
    assert missing["status"] == "failed"
    assert missing["exit_code"] == 2

    script = tmp_path / "login.js"
    script.write_text("console.log('ok');", encoding="utf-8")
    fake_proc = SimpleNamespace(returncode=0, stdout="ok\n", stderr="")
    with (
        patch("tracecase.codegen.taiko_exporter.shutil.which", return_value="/usr/bin/npx"),
        patch("tracecase.codegen.taiko_exporter.subprocess.run", return_value=fake_proc) as run_mock,
    ):
        res = run_taiko_script(script)

    assert res["runner"] == "taiko"
    assert res["status"] == "passed"
    assert res["exit_code"] == 0
    assert "taiko" in run_mock.call_args.args[0]
