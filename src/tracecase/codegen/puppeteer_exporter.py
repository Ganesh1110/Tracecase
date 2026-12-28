"""Puppeteer JavaScript code generator and Node.js runner for Tracecase."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from tracecase.exporters.base import BaseExporter
from tracecase.models import Step, TestCase
from tracecase.replay.assertions import derive_assertions


def _slugify(text: str) -> str:
    cleaned = re.sub(r"[^\w\s-]", "", text).strip().lower()
    slug = re.sub(r"[-\s]+", "_", cleaned)
    return slug or "test_case"


def _js_str(value: str) -> str:
    return json.dumps(value)


def _best_css_selector(step: Step) -> str:
    element = step.element
    if not element:
        return ""
    if element.attributes.get("id"):
        return f"#{element.attributes['id']}"
    if element.attributes.get("data-testid"):
        return f"[data-testid={json.dumps(element.attributes['data-testid'])}]"
    if element.attributes.get("name"):
        tag = element.tag_name or ""
        return f"{tag}[name={json.dumps(element.attributes['name'])}]"
    if element.selector:
        return re.sub(r"\.(focus|active|hover|[\w-]+--focus|[\w-]+--active)", "", element.selector)
    return element.selector or ""


def _format_step(step: Step) -> list[str]:
    lines: list[str] = []
    action = step.action_type
    selector = _best_css_selector(step)
    xpath = step.element.xpath if step.element else None

    def _wait_and_expr(css: str, xp: str | None) -> str:
        if css:
            return _js_str(css)
        if xp:
            return _js_str(f"xpath/{xp}")
        return _js_str("")

    if action == "navigate" and step.url:
        lines.append(f"await page.goto({_js_str(step.url)}, {{ waitUntil: 'domcontentloaded' }});")
    elif action == "click" and (selector or xpath):
        sel_expr = _wait_and_expr(selector, xpath)
        lines.append(f"await page.waitForSelector({sel_expr});")
        lines.append(f"await page.click({sel_expr});")
    elif action == "dblclick" and (selector or xpath):
        sel_expr = _wait_and_expr(selector, xpath)
        lines.append(f"await page.waitForSelector({sel_expr});")
        lines.append(f"await page.click({sel_expr}, {{ clickCount: 2 }});")
    elif action == "input" and (selector or xpath):
        sel_expr = _wait_and_expr(selector, xpath)
        val = _js_str(step.input_value or "")
        lines.append(f"await page.waitForSelector({sel_expr});")
        lines.append(
            f"await page.$eval({sel_expr}, (el) => {{ if ('value' in el) el.value = ''; }});"
        )
        lines.append(f"await page.type({sel_expr}, {val});")
    elif action == "select" and (selector or xpath):
        sel_expr = _wait_and_expr(selector, xpath)
        lines.append(f"await page.waitForSelector({sel_expr});")
        lines.append(f"await page.select({sel_expr}, {_js_str(step.input_value or '')});")
    elif action == "check" and (selector or xpath):
        sel_expr = _wait_and_expr(selector, xpath)
        lines.append(f"await page.waitForSelector({sel_expr});")
        lines.append(
            f"if (!(await page.$eval({sel_expr}, (el) => Boolean(el.checked)))) await page.click({sel_expr});"
        )
    elif action == "uncheck" and (selector or xpath):
        sel_expr = _wait_and_expr(selector, xpath)
        lines.append(f"await page.waitForSelector({sel_expr});")
        lines.append(
            f"if (await page.$eval({sel_expr}, (el) => Boolean(el.checked))) await page.click({sel_expr});"
        )
    elif action == "hover" and (selector or xpath):
        sel_expr = _wait_and_expr(selector, xpath)
        lines.append(f"await page.waitForSelector({sel_expr});")
        lines.append(f"await page.hover({sel_expr});")
    elif action == "keypress":
        lines.append(f"await page.keyboard.press({_js_str(step.key or 'Enter')});")
    elif action == "wait":
        ms = int(step.input_value or "1000")
        lines.append(f"await new Promise((r) => setTimeout(r, {ms}));")

    return lines


def generate_puppeteer_code(
    testcase: TestCase,
    *,
    headless: bool = True,
    timeout_ms: int = 30000,
    use_esm: bool = True,
) -> str:
    """Generate standalone executable Puppeteer JS test source code."""
    width = int(testcase.viewport.get("width", 1280))
    height = int(testcase.viewport.get("height", 720))
    assertions = derive_assertions(testcase)
    assertions_by_step: dict[int, list[str]] = {}
    for assertion in assertions:
        if assertion.step_number is None:
            continue
        if assertion.kind == "url" and assertion.expected:
            exp_js = _js_str(str(assertion.expected))
            assertions_by_step.setdefault(assertion.step_number, []).append(
                f"assert.ok(page.url().includes({exp_js}), `Expected URL to include ${{{exp_js}}}, got ${{page.url()}}`);"
            )

    if use_esm:
        imports = [
            "import assert from 'node:assert/strict';",
            "import puppeteer from 'puppeteer';",
        ]
    else:
        imports = [
            "const assert = require('node:assert/strict');",
            "const puppeteer = require('puppeteer');",
        ]

    lines: list[str] = [
        f"// Generated by Tracecase for: {testcase.name}",
        *imports,
        "",
        "async function main() {",
        f"  const browser = await puppeteer.launch({{ headless: {'true' if headless else 'false'} }});",
        "  try {",
        "    const page = await browser.newPage();",
        f"    page.setDefaultTimeout({timeout_ms});",
        f"    await page.setViewport({{ width: {width}, height: {height} }});",
    ]

    raw_emulation = testcase.emulation
    if raw_emulation is None:
        emulation: dict[str, Any] | None = None
    elif isinstance(raw_emulation, dict):
        emulation = raw_emulation
    elif hasattr(raw_emulation, "model_dump"):
        emulation = raw_emulation.model_dump()
    else:
        emulation = None

    if emulation:
        if emulation.get("user_agent"):
            lines.append(f"    await page.setUserAgent({_js_str(str(emulation['user_agent']))});")
        if emulation.get("timezone_id"):
            lines.append(
                f"    await page.emulateTimezone({_js_str(str(emulation['timezone_id']))});"
            )
        if emulation.get("latitude") is not None and emulation.get("longitude") is not None:
            lat = float(emulation["latitude"])
            lon = float(emulation["longitude"])
            lines.append(
                f"    await page.setGeolocation({{ latitude: {lat}, longitude: {lon} }});"
            )

    lines.append(
        f"    await page.goto({_js_str(testcase.start_url)}, {{ waitUntil: 'domcontentloaded' }});"
    )
    lines.append("")

    for step in testcase.steps:
        desc = step.description_short or step.action_type
        lines.append(f"    // Step {step.number}: {desc}")
        for stmt in _format_step(step):
            lines.append(f"    {stmt}")
        for assert_stmt in assertions_by_step.get(step.number, []):
            lines.append(f"    {assert_stmt}")

    lines.extend(
        [
            "",
            f"    console.log({_js_str(f'PASS: {testcase.name}')});",
            "  } finally {",
            "    await browser.close();",
            "  }",
            "}",
            "",
            "main().catch((err) => {",
            "  console.error(err);",
            "  process.exit(1);",
            "});",
            "",
        ]
    )
    return "\n".join(lines)


class PuppeteerExporter(BaseExporter):
    """Export a recorded TestCase as a standalone Puppeteer script."""

    def __init__(self, *, headless: bool = True, timeout_ms: int = 30000, use_esm: bool = True) -> None:
        self.headless = headless
        self.timeout_ms = timeout_ms
        self.use_esm = use_esm

    def export(self, testcase: TestCase, output_path: Path | None = None) -> Path:
        code = generate_puppeteer_code(
            testcase,
            headless=self.headless,
            timeout_ms=self.timeout_ms,
            use_esm=self.use_esm,
        )
        ext = "mjs" if self.use_esm else "cjs"
        target = output_path or Path(f"test_{_slugify(testcase.name)}.{ext}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(code, encoding="utf-8")
        return target


def run_puppeteer_script(
    script_path: Path | str,
    *,
    node_bin: str = "node",
    timeout_seconds: int = 120,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Execute a generated Puppeteer script via Node.js."""
    path = Path(script_path)
    if not path.exists():
        return {
            "runner": "puppeteer",
            "script_path": str(path),
            "status": "failed",
            "exit_code": 2,
            "duration_ms": 0.0,
            "stdout": "",
            "stderr": f"Puppeteer script not found: {path}",
        }

    resolved_node = shutil.which(node_bin)
    if not resolved_node:
        return {
            "runner": "puppeteer",
            "script_path": str(path),
            "status": "failed",
            "exit_code": 2,
            "duration_ms": 0.0,
            "stdout": "",
            "stderr": "Node.js binary not found in PATH.",
        }

    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            [resolved_node, str(path)],
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            env=env,
        )
        duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return {
            "runner": "puppeteer",
            "script_path": str(path),
            "status": "passed" if proc.returncode == 0 else "failed",
            "exit_code": proc.returncode,
            "duration_ms": duration_ms,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
        }
    except subprocess.TimeoutExpired:
        return {
            "runner": "puppeteer",
            "script_path": str(path),
            "status": "failed",
            "exit_code": 124,
            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "stdout": "",
            "stderr": f"Puppeteer script timed out after {timeout_seconds}s.",
        }
