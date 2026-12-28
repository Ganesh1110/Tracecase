"""Replay recorded test cases and evaluate assertions."""

from __future__ import annotations

import asyncio
import contextlib
import time
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from playwright.async_api import Error as PlaywrightError

from tracecase.accessibility import (
    AccessibilityAudit,
    AxeCoreRunner,
    summarize_audits,
)
from tracecase.browser import BrowserManager, BrowserType
from tracecase.devtools import DevToolsInspector
from tracecase.emulation import EmulationConfig, normalize_emulation
from tracecase.localization import LanguageVerificationResult, verify_language_switch
from tracecase.models import Step, TestCase
from tracecase.performance import (
    PerformanceBudget,
    PerformanceBudgetResult,
    PerformanceCollector,
    WebVitalsMetrics,
    evaluate_budget,
)
from tracecase.replay.assertions import derive_assertions, evaluate_assertions
from tracecase.replay.har import install_har_routes
from tracecase.replay.healing import resolve_element
from tracecase.replay.models import ReplayResult, ReplayStatus, StepResult, StepStatus
from tracecase.replay.visual import compare_images

if TYPE_CHECKING:
    from playwright.async_api import BrowserContext, Locator, Page

    from tracecase.browser_pool import BrowserPool


class ReplayEngine:
    """Replay a recorded test case in a fresh browser or context-isolated pool."""

    def __init__(
        self,
        testcase: TestCase,
        *,
        browser_type: str | None = None,
        headless: bool = True,
        timeout: int = 30000,
        heal: bool = False,
        har: dict[str, Any] | None = None,
        output_dir: Path | None = None,
        assertions_enabled: bool = True,
        visual_diff: bool = False,
        diff_threshold: float = 0.1,
        visual_fail: bool = False,
        testcase_dir: Path | None = None,
        step_callback: Any = None,
        browser_pool: BrowserPool | None = None,
        emulation: EmulationConfig | dict[str, Any] | None = None,
        accessibility: bool = False,
        a11y_severity_filter: list[str] | None = None,
        a11y_min_severity: str | None = None,
        a11y_tags: list[str] | None = None,
        accessibility_fail: bool = False,
        performance: bool = False,
        budget: PerformanceBudget | dict[str, Any] | None = None,
        budget_fail: bool = False,
        devtools: bool = False,
        verify_language: bool = False,
        previous_language_signature: str | None = None,
        expected_locale_text: str | None = None,
        language_fail: bool = True,
        capture_final_screenshot: bool = False,
    ) -> None:
        self.testcase = testcase
        self.browser_type = browser_type or testcase.browser
        self.headless = headless
        self.timeout = timeout
        self.heal = heal
        self.har = har
        self.output_dir = Path(output_dir) if output_dir is not None else None
        self.assertions_enabled = assertions_enabled
        self.visual_diff = visual_diff
        self.diff_threshold = diff_threshold
        self.visual_fail = visual_fail
        self.testcase_dir = Path(testcase_dir) if testcase_dir is not None else None
        self.step_callback = step_callback
        self.browser_pool = browser_pool

        base_emulation = normalize_emulation(getattr(testcase, "emulation", None))
        override_emulation = normalize_emulation(emulation)
        if base_emulation is not None and override_emulation is not None:
            self.emulation: EmulationConfig | None = base_emulation.merge(override_emulation)
        else:
            self.emulation = base_emulation or override_emulation

        self.accessibility = accessibility
        self.a11y_severity_filter = list(a11y_severity_filter or []) or None
        self.a11y_min_severity = a11y_min_severity
        self.a11y_tags = list(a11y_tags or []) or None
        self.accessibility_fail = accessibility_fail
        self.a11y_runner = AxeCoreRunner()

        self.performance = performance
        if isinstance(budget, dict):
            budget = PerformanceBudget.model_validate(budget)
        self.budget = budget
        self.budget_fail = budget_fail

        self.devtools_enabled = devtools
        self.verify_language = verify_language
        self.previous_language_signature = previous_language_signature
        self.expected_locale_text = expected_locale_text
        self.language_fail = language_fail
        self.capture_final_screenshot = capture_final_screenshot

    async def run(self) -> ReplayResult:
        mono_start = time.monotonic()
        started_at = datetime.now()
        assertions = derive_assertions(self.testcase) if self.assertions_enabled else []
        custom_assertions = getattr(self.testcase, "custom_assertions", []) or []
        if self.assertions_enabled and custom_assertions:
            from tracecase.replay.models import Assertion

            for ca in custom_assertions:
                if isinstance(ca, dict):
                    assertions.append(Assertion.model_validate(ca))
                elif isinstance(ca, Assertion):
                    assertions.append(ca)

        manager: BrowserManager | None = None
        context: BrowserContext | None = None
        page: Page | None = None
        responses: list[tuple[str, int]] = []
        errors: list[str] = []
        step_results: list[StepResult] = []

        browser_startup_ms = 0.0
        execution_duration_ms = 0.0
        teardown_ms = 0.0

        performance_collector = (
            PerformanceCollector(self.budget) if self.performance else None
        )
        inspector = DevToolsInspector() if self.devtools_enabled else None
        accessibility_audits: list[AccessibilityAudit] = []
        run_metrics: WebVitalsMetrics | None = None
        language_verification: LanguageVerificationResult | None = None
        final_screenshot: str | None = None
        devtools_snapshot: dict[str, Any] | None = None

        try:
            t0 = time.monotonic()
            testcase_viewport = (
                self.testcase.viewport.get("width", 1280),
                self.testcase.viewport.get("height", 720),
            )
            if self.browser_pool is not None:
                context, page = await self.browser_pool.acquire_context(
                    browser_type=cast(BrowserType, self.browser_type),
                    headless=self.headless,
                    viewport=testcase_viewport,
                    timeout=self.timeout,
                    emulation=self.emulation,
                )
            else:
                manager = BrowserManager(
                    browser_type=cast(BrowserType, self.browser_type),
                    headless=self.headless,
                    viewport=testcase_viewport,
                    timeout=self.timeout,
                    emulation=self.emulation,
                )
                page = await manager.start()
                context = manager.context

            browser_startup_ms = round((time.monotonic() - t0) * 1000.0, 2)

            def _attach_page_listeners(p: Page) -> None:
                p.on(
                    "response",
                    lambda response: responses.append((response.url, response.status)),
                )
                p.on("pageerror", lambda error: errors.append(str(error)))

            _attach_page_listeners(page)
            context.on("page", _attach_page_listeners)

            if performance_collector is not None:
                await performance_collector.attach(context)
                await performance_collector.attach_page(page)
            if inspector is not None:
                inspector.attach(page, context)
                inspector.attach_context()

            if self.har is not None:
                await install_har_routes(context, self.har)

            t_exec_start = time.monotonic()
            await page.goto(self.testcase.start_url, wait_until="domcontentloaded")

            if performance_collector is not None:
                with contextlib.suppress(Exception):
                    run_metrics = await performance_collector.collect(page)

            for step in self.testcase.steps:
                result = await self._run_step(
                    context,
                    step,
                    assertions,
                    responses,
                    errors,
                    performance_collector=performance_collector,
                )
                step_results.append(result)
                if result.web_vitals is not None:
                    run_metrics = result.web_vitals
                if result.accessibility is not None:
                    accessibility_audits.append(result.accessibility)
                if self.step_callback:
                    try:
                        cb_res = self.step_callback(result, step.number, len(self.testcase.steps))
                        if asyncio.iscoroutine(cb_res):
                            await cb_res
                    except Exception:
                        pass
            execution_duration_ms = round((time.monotonic() - t_exec_start) * 1000.0, 2)

            if page is not None and not page.is_closed():
                if self.capture_final_screenshot and self.output_dir is not None:
                    locale_suffix = (
                        self.emulation.locale.replace("/", "_")
                        if self.emulation is not None and self.emulation.locale
                        else "default"
                    )
                    final_path = self.output_dir / f"final_{locale_suffix}.png"
                    final_path.parent.mkdir(parents=True, exist_ok=True)
                    with contextlib.suppress(Exception):
                        await page.screenshot(path=final_path, full_page=True)
                        final_screenshot = str(final_path.relative_to(self.output_dir))

                if self.verify_language:
                    expected_locale = (
                        self.emulation.locale
                        if self.emulation is not None and self.emulation.locale
                        else "en-US"
                    )
                    with contextlib.suppress(Exception):
                        language_verification = await verify_language_switch(
                            page,
                            expected_locale,
                            expected_text=self.expected_locale_text,
                            previous_signature=self.previous_language_signature,
                        )

                if performance_collector is not None:
                    with contextlib.suppress(Exception):
                        run_metrics = await performance_collector.collect(page)

                if self.accessibility and not accessibility_audits:
                    with contextlib.suppress(Exception):
                        final_audit = await self._audit_page(page, step_number=None)
                        accessibility_audits.append(final_audit)

                if inspector is not None:
                    with contextlib.suppress(Exception):
                        devtools_snapshot = await inspector.snapshot(include_html=False)
                        if self.output_dir is not None:
                            import json

                            (self.output_dir / "devtools.json").write_text(
                                json.dumps(devtools_snapshot, indent=2), encoding="utf-8"
                            )
        except Exception as exc:
            step_results.append(StepResult(number=0, status="error", error=str(exc)))
        finally:
            t_td_start = time.monotonic()
            if self.browser_pool is not None and context is not None:
                with contextlib.suppress(Exception):
                    await self.browser_pool.release_context(context)
            elif manager is not None:
                with contextlib.suppress(Exception):
                    await manager.close()
            teardown_ms = round((time.monotonic() - t_td_start) * 1000.0, 2)

        finished_at = datetime.now()
        total_duration_ms = round((time.monotonic() - mono_start) * 1000.0, 2)
        errored = any(result.status == "error" for result in step_results)
        failed = any(result.status == "failed" for result in step_results)

        budget_result: PerformanceBudgetResult | None = None
        if self.budget is not None and run_metrics is not None:
            budget_result = evaluate_budget(run_metrics, self.budget)
            if self.budget_fail and not budget_result.passed:
                failed = True

        accessibility_summary = (
            summarize_audits(accessibility_audits)
            if self.accessibility and accessibility_audits
            else None
        )
        if self.accessibility_fail and any(audit.violations for audit in accessibility_audits):
            failed = True

        if (
            self.verify_language
            and self.language_fail
            and language_verification is not None
            and not language_verification.matched
        ):
            failed = True

        status: ReplayStatus
        exit_code: int
        if errored:
            status, exit_code = "error", 2
        elif failed:
            status, exit_code = "failed", 1
        else:
            status, exit_code = "passed", 0

        visual_diffs = [
            result.visual_diff for result in step_results if result.visual_diff is not None
        ]

        return ReplayResult(
            testcase_id=self.testcase.id,
            started_at=started_at,
            finished_at=finished_at,
            status=status,
            exit_code=exit_code,
            steps=step_results,
            visual_diffs=visual_diffs,
            browser_startup_ms=browser_startup_ms,
            execution_duration_ms=execution_duration_ms,
            teardown_ms=teardown_ms,
            total_duration_ms=total_duration_ms,
            web_vitals=run_metrics,
            performance_budget=budget_result,
            accessibility_summary=accessibility_summary,
            language_verification=language_verification,
            final_screenshot=final_screenshot,
            devtools_snapshot=devtools_snapshot,
            emulation=self.emulation.summarize() if self.emulation is not None else None,
            locale=self.emulation.locale if self.emulation is not None else None,
        )

    async def _audit_page(
        self, page: Page, *, step_number: int | None
    ) -> AccessibilityAudit:
        locale = (
            self.emulation.locale
            if self.emulation is not None and self.emulation.locale
            else None
        )
        return await self.a11y_runner.audit(
            page,
            step_number=step_number,
            locale=locale,
            severities=self.a11y_severity_filter,
            min_severity=self.a11y_min_severity,
            tags=self.a11y_tags,
        )

    async def _get_target_page(self, context: BrowserContext, page_id: int | None) -> Page:
        """Resolve the target page/tab for a step, waiting for popups if needed."""
        target_idx = page_id or 0
        deadline = time.monotonic() + min(self.timeout / 1000, 5.0)

        while len(context.pages) <= target_idx and time.monotonic() < deadline:
            await asyncio.sleep(0.05)

        if target_idx < len(context.pages):
            return context.pages[target_idx]
        return context.pages[0]

    async def _run_step(
        self,
        context: BrowserContext,
        step: Step,
        assertions: list[Any],
        responses: list[tuple[str, int]],
        errors: list[str],
        *,
        performance_collector: PerformanceCollector | None = None,
    ) -> StepResult:
        started = time.monotonic()
        page = await self._get_target_page(context, step.page_id)
        error_count_start = len(errors)
        response_count_start = len(responses)
        step_assertions = [item for item in assertions if item.step_number == step.number]
        selector_used: str | None = None
        healed_from: str | None = None
        error: str | None = None

        try:
            if step.action_type == "navigate" and step.url:
                await page.goto(step.url, wait_until="domcontentloaded")
            else:
                locator, heal_result = await resolve_element(
                    page, step, heal=self.heal, timeout_ms=min(self.timeout, 5000)
                )
                selector_used = heal_result.selector
                healed_from = heal_result.healed_from
                if locator is None:
                    attempts = ", ".join(heal_result.attempts)
                    return StepResult(
                        number=step.number,
                        status="error",
                        error=f"Element not found. Tried: {attempts}",
                        duration_ms=(time.monotonic() - started) * 1000,
                    )

                step_idx = step.number - 1
                expects_popup = step_idx + 1 < len(self.testcase.steps) and (
                    self.testcase.steps[step_idx + 1].page_id or 0
                ) > (step.page_id or 0)

                if expects_popup:
                    try:
                        async with page.expect_popup(timeout=min(self.timeout, 5000)):
                            await self._perform(page, locator, step)
                    except Exception:
                        pass
                else:
                    await self._perform(page, locator, step)

            targets = [
                item.target for item in step_assertions if item.kind == "status" and item.target
            ]
            if targets:
                await self._wait_for_responses(responses, response_count_start, targets)

            url_targets = [
                item.expected for item in step_assertions if item.kind == "url" and item.expected
            ]
            for exp in url_targets:
                with contextlib.suppress(Exception):
                    await page.wait_for_url(f"**{exp}*", timeout=min(self.timeout, 5000))
        except Exception as exc:
            error = str(exc)

        step_statuses: dict[str, list[int]] = {}
        for url, status_code in responses[response_count_start:]:
            step_statuses.setdefault(url, []).append(status_code)

        page_text: str | None = None
        visible_targets: set[str] = set()
        with contextlib.suppress(Exception):
            page_text = await page.inner_text("body")
        for item in step_assertions:
            if item.kind == "visible":
                target = item.target or (step.element.selector if step.element else None)
                if target:
                    with contextlib.suppress(Exception):
                        if await page.locator(target).first.is_visible():
                            visible_targets.add(target)

        step_vitals: WebVitalsMetrics | None = None
        step_budget: PerformanceBudgetResult | None = None
        if performance_collector is not None:
            with contextlib.suppress(Exception):
                step_vitals = await performance_collector.collect(page, step_number=step.number)
                if self.budget is not None:
                    step_budget = evaluate_budget(step_vitals, self.budget)

        step_audit: AccessibilityAudit | None = None
        if self.accessibility and error is None:
            with contextlib.suppress(Exception):
                step_audit = await self._audit_page(page, step_number=step.number)

        assertion_results = evaluate_assertions(
            step,
            step_assertions,
            response_statuses=step_statuses,
            final_url=page.url,
            new_page_errors=errors[error_count_start:],
            visible_targets=visible_targets,
            page_text=page_text,
        )
        failed = any(not result.passed for result in assertion_results)
        if self.budget_fail and step_budget is not None and not step_budget.passed:
            failed = True
        if self.accessibility_fail and step_audit is not None and step_audit.violations:
            failed = True

        candidate_screenshot = await self._screenshot(page, step)
        visual_diff_result = None
        baseline_screenshot = step.screenshot_path or step.screenshot_with_highlight

        if self.visual_diff and baseline_screenshot and candidate_screenshot and self.output_dir:
            base_file = Path(baseline_screenshot)
            if self.testcase_dir and not base_file.is_absolute():
                base_file = self.testcase_dir / baseline_screenshot
            if base_file.exists():
                cand_full_path = self.output_dir / candidate_screenshot
                diff_out = self.output_dir / "diffs" / f"{step.number:03d}_diff.png"
                visual_diff_result = compare_images(
                    base_file,
                    cand_full_path,
                    diff_output=diff_out,
                    threshold_percent=self.diff_threshold,
                )
                if self.visual_fail and not visual_diff_result.passed:
                    failed = True

        step_status: StepStatus
        if error is not None:
            step_status = "error"
        elif failed:
            step_status = "failed"
        elif healed_from is not None:
            step_status = "healed"
        else:
            step_status = "passed"

        return StepResult(
            number=step.number,
            status=step_status,
            selector_used=selector_used,
            healed_from=healed_from,
            assertions=assertion_results,
            screenshot=candidate_screenshot,
            visual_diff=visual_diff_result,
            web_vitals=step_vitals,
            performance_budget=step_budget,
            accessibility=step_audit,
            error=error,
            duration_ms=(time.monotonic() - started) * 1000,
        )

    async def _perform(self, page: Page, locator: Locator, step: Step) -> None:
        action = step.action_type
        if action == "click":
            await locator.click()
        elif action == "dblclick":
            await locator.dblclick()
        elif action == "input":
            await locator.fill(step.input_value or "")
        elif action == "select":
            try:
                await locator.select_option(value=step.input_value or "")
            except PlaywrightError:
                await locator.select_option(label=step.input_value or "")
        elif action == "check":
            await locator.check()
        elif action == "uncheck":
            await locator.uncheck()
        elif action == "hover":
            await locator.hover()
        elif action == "keypress":
            await page.keyboard.press(step.key or "Enter")
        elif action == "wait":
            await page.wait_for_timeout(int(step.input_value or "0"))
        else:
            raise ValueError(f"Unsupported action type: {action}")

    async def _wait_for_responses(
        self,
        responses: list[tuple[str, int]],
        start: int,
        targets: list[str],
    ) -> None:
        from urllib.parse import urlparse

        deadline = time.monotonic() + min(self.timeout / 1000, 3.0)
        while time.monotonic() < deadline:
            seen = {url for url, _ in responses[start:]}
            matched_all = True
            for target in targets:
                t_path = urlparse(target).path or target
                if not any(target in s or (t_path and t_path in s) for s in seen):
                    matched_all = False
                    break
            if matched_all:
                return
            await asyncio.sleep(0.05)

    async def _screenshot(self, page: Page, step: Step) -> str | None:
        output_dir = self.output_dir
        if output_dir is None:
            return None
        path = output_dir / "replay" / f"{step.number:03d}.png"
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            await page.screenshot(path=path)
            return str(path.relative_to(output_dir))
        except Exception:
            return None


def write_replay_result(result: ReplayResult, output_dir: Path) -> Path:
    """Write a replay report to disk."""
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    path = output_dir / "replay.json"
    path.write_text(result.model_dump_json(indent=2), encoding="utf-8")
    return path
