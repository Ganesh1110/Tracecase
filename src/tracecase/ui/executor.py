"""Background execution orchestrator and live status tracker for Tracecase Studio."""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from tracecase.artifact_manager import ArtifactManager
from tracecase.browser_pool import BrowserPool
from tracecase.replay.engine import ReplayEngine
from tracecase.replay.models import ReplayResult, StepResult
from tracecase.resource_monitor import ResourceMonitor
from tracecase.telemetry import (
    elapsed_ms,
    get_cpu_percent,
    get_directory_size_bytes,
    get_load_average,
    get_memory_rss_mb,
    get_monotonic_time,
)
from tracecase.ui.broadcaster import (
    broadcast_batch_event,
    broadcast_execution_event,
    broadcast_matrix_event,
)
from tracecase.ui.db import (
    create_execution_batch,
    create_execution_matrix,
    create_execution_run,
    get_execution_batch,
    get_execution_matrix,
    log_execution_step,
    record_execution_attempt,
    update_execution_batch,
    update_execution_matrix,
    update_execution_run_status,
)
from tracecase.ui.service import resolve_testcase_file

logger = logging.getLogger("tracecase.ui.executor")


def is_browser_env_error(err_msg: str | None) -> bool:
    """Detect whether an error is caused by missing browser binaries / runtime environment."""
    if not err_msg:
        return False
    lower = err_msg.lower()
    return any(
        p in lower
        for p in [
            "executable doesn't exist",
            "playwright install",
            "failed to launch",
            "browser binary missing",
            "executable path does not exist",
        ]
    )


class ExecutionOrchestrator:
    """Manages active and queued background execution tasks and owns the central browser pool."""

    def __init__(self) -> None:
        self.active_tasks: dict[str, asyncio.Task[Any]] = {}
        self.active_batches: dict[str, dict[str, Any]] = {}
        self.active_matrices: dict[str, dict[str, Any]] = {}
        self.browser_pool = BrowserPool()
        self.resource_monitor = ResourceMonitor()
        self.artifact_manager = ArtifactManager()

    async def start_execution(
        self,
        testcase_id: str,
        project_id: str = "default_project",
        suite_id: str | None = None,
        browser: str = "chromium",
        headed: bool = False,
        heal: bool = True,
        assertions: bool = True,
        visual_diff: bool = False,
        diff_threshold: float = 0.1,
        retries: int = 2,
        emulation: dict[str, Any] | None = None,
        accessibility: bool = False,
        a11y_severity_filter: list[str] | None = None,
        a11y_min_severity: str | None = None,
        a11y_tags: list[str] | None = None,
        accessibility_fail: bool = False,
        performance: bool = False,
        budget: dict[str, Any] | None = None,
        budget_fail: bool = False,
        devtools: bool = False,
        verify_language: bool = False,
        expected_locale_text: str | None = None,
    ) -> dict[str, Any]:
        """Create execution record and start asynchronous execution worker."""
        # Resolve test case
        tc_file, testcase = resolve_testcase_file(testcase_id)

        # Enforce Rule 2: Unapproved drafts can NEVER be executed
        from tracecase.ui.db import get_testcase_meta
        meta = get_testcase_meta(testcase.id)
        if meta and meta.get("approval_status") == "draft":
            raise ValueError(f"Cannot execute test case '{testcase.id}': draft requires human approval before execution.")

        bounded_retries = max(0, min(3, int(retries)))
        queued_at_mono = get_monotonic_time()

        # Create record in database
        run_record = create_execution_run(
            testcase_id=testcase.id,
            testcase_name=testcase.name,
            project_id=project_id,
            suite_id=suite_id,
            browser=browser,
            headed=headed,
            heal=heal,
            assertions=assertions,
            visual_diff=visual_diff,
            retries=bounded_retries,
        )
        execution_id = run_record["id"]

        # Spawn background task
        task = asyncio.create_task(
            self._run_execution_worker(
                execution_id=execution_id,
                testcase_id=testcase_id,
                tc_file=tc_file,
                browser=browser,
                headed=headed,
                heal=heal,
                assertions=assertions,
                visual_diff=visual_diff,
                diff_threshold=diff_threshold,
                retries=bounded_retries,
                queued_at_monotonic=queued_at_mono,
                emulation=emulation,
                accessibility=accessibility,
                a11y_severity_filter=a11y_severity_filter,
                a11y_min_severity=a11y_min_severity,
                a11y_tags=a11y_tags,
                accessibility_fail=accessibility_fail,
                performance=performance,
                budget=budget,
                budget_fail=budget_fail,
                devtools=devtools,
                verify_language=verify_language,
                expected_locale_text=expected_locale_text,
            )
        )
        self.active_tasks[execution_id] = task

        # Broadcast initial queued/started event
        await broadcast_execution_event(
            execution_id=execution_id,
            event_type="execution_queued",
            data=run_record,
        )

        return run_record

    async def _run_execution_worker(
        self,
        execution_id: str,
        testcase_id: str,
        tc_file: Path,
        browser: str,
        headed: bool,
        heal: bool,
        assertions: bool,
        visual_diff: bool,
        diff_threshold: float,
        retries: int = 2,
        queued_at_monotonic: float | None = None,
        emulation: dict[str, Any] | None = None,
        accessibility: bool = False,
        a11y_severity_filter: list[str] | None = None,
        a11y_min_severity: str | None = None,
        a11y_tags: list[str] | None = None,
        accessibility_fail: bool = False,
        performance: bool = False,
        budget: dict[str, Any] | None = None,
        budget_fail: bool = False,
        devtools: bool = False,
        verify_language: bool = False,
        expected_locale_text: str | None = None,
    ) -> None:
        """Internal execution loop with retry intelligence and attempt history."""
        queue_wait_ms = elapsed_ms(queued_at_monotonic) if queued_at_monotonic is not None else 0.0
        _, testcase = resolve_testcase_file(testcase_id)
        testcase_dir = tc_file.parent

        # Update status to running
        update_execution_run_status(
            execution_id=execution_id,
            status="running",
            queue_wait_ms=queue_wait_ms,
        )
        await broadcast_execution_event(
            execution_id=execution_id,
            event_type="execution_started",
            data={
                "status": "running",
                "total_steps": len(testcase.steps),
                "retries": retries,
                "queue_wait_ms": queue_wait_ms,
            },
        )

        overall_logs: list[str] = []
        attempt_history: list[dict[str, Any]] = []
        overall_start_time = datetime.now()
        total_attempts = 1 + max(0, min(3, int(retries)))
        final_status = "failed"
        last_failure_step: int | None = None
        last_failure_selector: str | None = None
        last_error_message: str | None = None
        last_output_dir: Path | None = None
        passed_count = 0
        failed_count = 0
        total_steps = len(testcase.steps)
        exit_code = 0
        last_replay_res: ReplayResult | None = None

        try:
            for attempt in range(1, total_attempts + 1):
                if attempt > 1:
                    overall_logs.append(f"--- Retrying test execution (Attempt {attempt}/{total_attempts}) ---")
                    update_execution_run_status(
                        execution_id=execution_id,
                        status="running",
                        attempt_count=attempt,
                        retry_history=attempt_history,
                        failure_step=last_failure_step,
                        failure_selector=last_failure_selector,
                        error_message=last_error_message,
                    )
                    await broadcast_execution_event(
                        execution_id=execution_id,
                        event_type="retry_attempt_started",
                        data={
                            "execution_id": execution_id,
                            "testcase_id": testcase.id,
                            "attempt": attempt,
                            "max_retries": retries,
                            "previous_error": last_error_message,
                        },
                    )

                ts_str = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
                output_dir = testcase_dir / "replay_runs" / f"{execution_id}_att{attempt}_{ts_str}"
                output_dir.mkdir(parents=True, exist_ok=True)
                last_output_dir = output_dir

                async def _step_callback(step_res: StepResult, step_num: int, tot_steps: int) -> None:
                    curr_step = next((s for s in testcase.steps if s.number == step_num), None)
                    action_type = curr_step.action_type if curr_step else None
                    screenshot = (
                        str(step_res.screenshot)
                        if getattr(step_res, "screenshot", None)
                        else (str(getattr(step_res, "screenshot_path")) if getattr(step_res, "screenshot_path", None) else None)
                    )

                    assertions_data = []
                    for a in getattr(step_res, "assertions", []):
                        assertions_data.append(
                            {
                                "kind": getattr(getattr(a, "assertion", None), "kind", ""),
                                "target": getattr(getattr(a, "assertion", None), "target", None),
                                "expected": str(a.assertion.expected)
                                if getattr(getattr(a, "assertion", None), "expected", None) is not None
                                else None,
                                "passed": bool(getattr(a, "passed", False)),
                                "actual": str(a.actual) if getattr(a, "actual", None) is not None else None,
                                "message": getattr(a, "message", ""),
                            }
                        )

                    a11y_data = (
                        step_res.accessibility.model_dump(mode="json")
                        if step_res.accessibility
                        else None
                    )
                    perf_data = (
                        step_res.web_vitals.model_dump(mode="json", exclude={"resources"})
                        if step_res.web_vitals
                        else None
                    )
                    budget_data = (
                        step_res.performance_budget.model_dump(mode="json")
                        if step_res.performance_budget
                        else None
                    )

                    log_execution_step(
                        execution_id=execution_id,
                        step_number=step_num,
                        action_type=action_type,
                        status=step_res.status,
                        duration_ms=step_res.duration_ms,
                        selector_used=step_res.selector_used,
                        healed_from=step_res.healed_from,
                        error=step_res.error,
                        screenshot_path=screenshot,
                        visual_diff=step_res.visual_diff.model_dump(mode="json")
                        if step_res.visual_diff
                        else None,
                        assertions=assertions_data,
                        accessibility=a11y_data,
                        performance=perf_data,
                        performance_budget=budget_data,
                    )

                    prefix = f"[Attempt {attempt}] " if total_attempts > 1 else ""
                    log_entry = f"{prefix}Step {step_num}/{tot_steps} [{action_type}]: {step_res.status.upper()} ({step_res.duration_ms:.1f}ms)"
                    if step_res.healed_from:
                        log_entry += f" [HEALED from '{step_res.healed_from}']"
                    if step_res.error:
                        log_entry += f" - Error: {step_res.error}"
                    for ad in assertions_data:
                        ast_status = "PASS" if ad["passed"] else "FAIL"
                        log_entry += f" | Assert [{ad['kind']}]: {ast_status}"
                    if a11y_data:
                        log_entry += f" | A11y violations: {len(a11y_data.get('violations') or [])}"
                    if perf_data:
                        log_entry += f" | LCP {perf_data.get('lcp_ms', 0)}ms CLS {perf_data.get('cls', 0)}"
                    overall_logs.append(log_entry)

                    await broadcast_execution_event(
                        execution_id=execution_id,
                        event_type="step_progress",
                        data={
                            "attempt": attempt,
                            "step_number": step_num,
                            "total_steps": tot_steps,
                            "action_type": action_type,
                            "status": step_res.status,
                            "duration_ms": step_res.duration_ms,
                            "selector_used": step_res.selector_used,
                            "healed_from": step_res.healed_from,
                            "error": step_res.error,
                            "screenshot_path": screenshot,
                            "assertions": assertions_data,
                            "accessibility": a11y_data,
                            "web_vitals": perf_data,
                            "performance_budget": budget_data,
                            "log": log_entry,
                        },
                    )

                att_start = datetime.now()
                try:
                    engine = ReplayEngine(
                        testcase=testcase,
                        browser_type=browser,
                        headless=not headed,
                        heal=heal,
                        assertions_enabled=assertions,
                        visual_diff=visual_diff,
                        diff_threshold=diff_threshold,
                        output_dir=output_dir,
                        testcase_dir=testcase_dir,
                        step_callback=_step_callback,
                        browser_pool=self.browser_pool,
                        emulation=emulation,
                        accessibility=accessibility,
                        a11y_severity_filter=a11y_severity_filter,
                        a11y_min_severity=a11y_min_severity,
                        a11y_tags=a11y_tags,
                        accessibility_fail=accessibility_fail,
                        performance=performance,
                        budget=budget,
                        budget_fail=budget_fail,
                        devtools=devtools,
                        verify_language=verify_language,
                        expected_locale_text=expected_locale_text,
                        capture_final_screenshot=bool(
                            emulation or verify_language or accessibility or performance
                        ),
                    )
                    replay_res: ReplayResult = await engine.run()
                    last_replay_res = replay_res
                    att_finish = datetime.now()
                    att_duration = (att_finish - att_start).total_seconds() * 1000.0

                    passed_count = sum(1 for s in replay_res.steps if s.status == "passed")
                    failed_count = sum(1 for s in replay_res.steps if s.status in ("failed", "error"))
                    total_steps = len(replay_res.steps)
                    exit_code = replay_res.exit_code

                    first_err = next((s.error for s in replay_res.steps if s.error), None)
                    first_f_step = next((s.number for s in replay_res.steps if s.status in ("failed", "error")), None)
                    first_f_sel = next((s.selector_used for s in replay_res.steps if s.status in ("failed", "error")), None)
                    if first_f_sel is None and first_f_step is not None:
                        target_step = next((s for s in testcase.steps if s.number == first_f_step), None)
                        if target_step and target_step.element:
                            first_f_sel = target_step.element.selector

                    if first_err:
                        last_error_message = first_err
                    if first_f_step is not None:
                        last_failure_step = first_f_step
                    if first_f_sel is not None:
                        last_failure_selector = first_f_sel

                    env_err = is_browser_env_error(first_err)
                    if env_err and "browser binary missing" not in (first_err or "").lower():
                        first_err = f"Browser binary missing for '{browser}': Please run 'playwright install {browser}' ({first_err})"
                        last_error_message = first_err

                    att_status = "passed" if replay_res.status == "passed" else ("error" if env_err else "failed")
                    att_startup_ms = getattr(replay_res, "browser_startup_ms", 0.0)
                    att_exec_ms = getattr(replay_res, "execution_duration_ms", 0.0)
                    att_teardown_ms = getattr(replay_res, "teardown_ms", 0.0)
                    att_art_bytes = get_directory_size_bytes(output_dir)
                    att_mem_mb = get_memory_rss_mb()

                    # Record attempt permanently in database
                    record_execution_attempt(
                        execution_id=execution_id,
                        attempt_number=attempt,
                        status=att_status,
                        duration_ms=att_duration,
                        error_message=first_err,
                        failed_step=first_f_step,
                        failed_selector=first_f_sel,
                        report_path=str(output_dir),
                        browser_startup_ms=att_startup_ms,
                        execution_duration_ms=att_exec_ms,
                        teardown_ms=att_teardown_ms,
                        memory_rss_mb=att_mem_mb,
                        artifact_size_bytes=att_art_bytes,
                    )
                    attempt_history.append({
                        "attempt_number": attempt,
                        "status": att_status,
                        "duration_ms": att_duration,
                        "error_message": first_err,
                        "failed_step": first_f_step,
                        "failed_selector": first_f_sel,
                        "report_path": str(output_dir),
                        "browser_startup_ms": att_startup_ms,
                        "execution_duration_ms": att_exec_ms,
                        "teardown_ms": att_teardown_ms,
                        "memory_rss_mb": att_mem_mb,
                        "artifact_size_bytes": att_art_bytes,
                    })

                    if replay_res.status == "passed":
                        final_status = "passed" if attempt == 1 else "flaky"
                        break
                    elif env_err:
                        # Environment error: do NOT retry
                        final_status = "error"
                        break
                    else:
                        if attempt < total_attempts:
                            await asyncio.sleep(0.2)
                            continue
                        else:
                            final_status = "failed"
                            break

                except asyncio.CancelledError:
                    att_finish = datetime.now()
                    att_duration = (att_finish - att_start).total_seconds() * 1000.0
                    att_art_bytes = get_directory_size_bytes(output_dir)
                    att_mem_mb = get_memory_rss_mb()
                    record_execution_attempt(
                        execution_id=execution_id,
                        attempt_number=attempt,
                        status="cancelled",
                        duration_ms=att_duration,
                        error_message="Execution cancelled.",
                        report_path=str(output_dir),
                        browser_startup_ms=0.0,
                        execution_duration_ms=att_duration,
                        teardown_ms=0.0,
                        memory_rss_mb=att_mem_mb,
                        artifact_size_bytes=att_art_bytes,
                    )
                    attempt_history.append({
                        "attempt_number": attempt,
                        "status": "cancelled",
                        "duration_ms": att_duration,
                        "error_message": "Execution cancelled.",
                        "report_path": str(output_dir),
                        "browser_startup_ms": 0.0,
                        "execution_duration_ms": att_duration,
                        "teardown_ms": 0.0,
                        "memory_rss_mb": att_mem_mb,
                        "artifact_size_bytes": att_art_bytes,
                    })
                    final_status = "cancelled"
                    raise
                except Exception as exc:
                    att_finish = datetime.now()
                    att_duration = (att_finish - att_start).total_seconds() * 1000.0
                    att_art_bytes = get_directory_size_bytes(output_dir)
                    att_mem_mb = get_memory_rss_mb()
                    err_str = str(exc)
                    last_error_message = err_str
                    env_err = is_browser_env_error(err_str)
                    if env_err and "browser binary missing" not in err_str.lower():
                        err_str = f"Browser binary missing for '{browser}': Please run 'playwright install {browser}' ({err_str})"
                        last_error_message = err_str

                    att_status = "error"
                    record_execution_attempt(
                        execution_id=execution_id,
                        attempt_number=attempt,
                        status=att_status,
                        duration_ms=att_duration,
                        error_message=err_str,
                        report_path=str(output_dir),
                        browser_startup_ms=0.0,
                        execution_duration_ms=att_duration,
                        teardown_ms=0.0,
                        memory_rss_mb=att_mem_mb,
                        artifact_size_bytes=att_art_bytes,
                    )
                    attempt_history.append({
                        "attempt_number": attempt,
                        "status": att_status,
                        "duration_ms": att_duration,
                        "error_message": err_str,
                        "report_path": str(output_dir),
                        "browser_startup_ms": 0.0,
                        "execution_duration_ms": att_duration,
                        "teardown_ms": 0.0,
                        "memory_rss_mb": att_mem_mb,
                        "artifact_size_bytes": att_art_bytes,
                    })

                    if env_err or attempt >= total_attempts:
                        final_status = att_status
                        break
                    else:
                        await asyncio.sleep(0.2)
                        continue

            finish_time = datetime.now()
            duration_ms = (finish_time - overall_start_time).total_seconds() * 1000.0
            total_art_bytes = sum(int(att.get("artifact_size_bytes") or 0) for att in attempt_history)
            total_startup_ms = sum(float(att.get("browser_startup_ms") or 0.0) for att in attempt_history)
            total_exec_ms = sum(float(att.get("execution_duration_ms") or 0.0) for att in attempt_history)
            total_teardown_ms = sum(float(att.get("teardown_ms") or 0.0) for att in attempt_history)
            curr_mem_mb = get_memory_rss_mb()
            curr_cpu_pct = get_cpu_percent()
            curr_load_avg = get_load_average()

            replay_extras: dict[str, Any] = {}
            if last_replay_res is not None:
                if last_replay_res.emulation is not None:
                    replay_extras["emulation"] = last_replay_res.emulation
                if last_replay_res.web_vitals is not None:
                    replay_extras["web_vitals"] = last_replay_res.web_vitals.model_dump(
                        mode="json", exclude={"resources"}
                    )
                if last_replay_res.performance_budget is not None:
                    replay_extras["performance_budget"] = (
                        last_replay_res.performance_budget.model_dump(mode="json")
                    )
                if last_replay_res.accessibility_summary is not None:
                    replay_extras["accessibility_summary"] = (
                        last_replay_res.accessibility_summary
                    )
                if last_replay_res.language_verification is not None:
                    replay_extras["language_verification"] = (
                        last_replay_res.language_verification.model_dump(mode="json")
                    )
                if last_replay_res.devtools_snapshot is not None:
                    replay_extras["devtools_snapshot"] = last_replay_res.devtools_snapshot
                if last_replay_res.final_screenshot is not None:
                    replay_extras["final_screenshot"] = last_replay_res.final_screenshot

            update_execution_run_status(
                execution_id=execution_id,
                status=final_status,
                finished_at=finish_time.isoformat(),
                duration_ms=duration_ms,
                passed_steps=passed_count,
                failed_steps=failed_count,
                total_steps=total_steps,
                exit_code=exit_code,
                error_message=last_error_message,
                report_path=str(last_output_dir) if last_output_dir else None,
                logs=overall_logs,
                attempt_count=len(attempt_history),
                retry_history=attempt_history,
                failure_step=last_failure_step,
                failure_selector=last_failure_selector,
                queue_wait_ms=queue_wait_ms,
                browser_startup_ms=total_startup_ms,
                execution_duration_ms=total_exec_ms,
                teardown_ms=total_teardown_ms,
                memory_rss_mb=curr_mem_mb,
                cpu_percent=curr_cpu_pct,
                load_average=curr_load_avg,
                artifact_size_bytes=total_art_bytes,
                **replay_extras,
            )

            # Apply configurable artifact retention policy
            self.artifact_manager.apply_execution_retention(
                output_dir=last_output_dir,
                status=final_status,
                testcase_dir=testcase_dir,
            )

            await broadcast_execution_event(
                execution_id=execution_id,
                event_type="execution_completed" if final_status in ("passed", "flaky") else "execution_failed",
                data={
                    "status": final_status,
                    "duration_ms": duration_ms,
                    "passed_steps": passed_count,
                    "failed_steps": failed_count,
                    "total_steps": total_steps,
                    "exit_code": exit_code,
                    "attempt_count": len(attempt_history),
                    "retry_history": attempt_history,
                    "failure_step": last_failure_step,
                    "failure_selector": last_failure_selector,
                    "error_message": last_error_message,
                    "logs": overall_logs,
                    "queue_wait_ms": queue_wait_ms,
                    "browser_startup_ms": total_startup_ms,
                    "execution_duration_ms": total_exec_ms,
                    "teardown_ms": total_teardown_ms,
                    "memory_rss_mb": curr_mem_mb,
                    "cpu_percent": curr_cpu_pct,
                    "load_average": curr_load_avg,
                    "artifact_size_bytes": total_art_bytes,
                    **replay_extras,
                },
            )
        except asyncio.CancelledError:
            finish_time = datetime.now()
            duration_ms = (finish_time - overall_start_time).total_seconds() * 1000.0
            total_art_bytes = sum(int(att.get("artifact_size_bytes") or 0) for att in attempt_history)
            total_startup_ms = sum(float(att.get("browser_startup_ms") or 0.0) for att in attempt_history)
            total_exec_ms = sum(float(att.get("execution_duration_ms") or 0.0) for att in attempt_history)
            total_teardown_ms = sum(float(att.get("teardown_ms") or 0.0) for att in attempt_history)
            curr_mem_mb = get_memory_rss_mb()
            curr_cpu_pct = get_cpu_percent()
            curr_load_avg = get_load_average()

            update_execution_run_status(
                execution_id=execution_id,
                status="cancelled",
                finished_at=finish_time.isoformat(),
                duration_ms=duration_ms,
                error_message="Execution cancelled.",
                attempt_count=len(attempt_history),
                retry_history=attempt_history,
                logs=overall_logs,
                queue_wait_ms=queue_wait_ms,
                browser_startup_ms=total_startup_ms,
                execution_duration_ms=total_exec_ms,
                teardown_ms=total_teardown_ms,
                memory_rss_mb=curr_mem_mb,
                cpu_percent=curr_cpu_pct,
                load_average=curr_load_avg,
                artifact_size_bytes=total_art_bytes,
            )
            await broadcast_execution_event(
                execution_id=execution_id,
                event_type="execution_cancelled",
                data={"status": "cancelled", "logs": overall_logs},
            )
            raise
        except Exception as exc:
            logger.exception("Execution failed for %s: %s", execution_id, exc)
            finish_time = datetime.now()
            duration_ms = (finish_time - overall_start_time).total_seconds() * 1000.0
            error_str = str(exc)
            overall_logs.append(f"Execution Error: {error_str}")
            total_art_bytes = sum(int(att.get("artifact_size_bytes") or 0) for att in attempt_history)
            total_startup_ms = sum(float(att.get("browser_startup_ms") or 0.0) for att in attempt_history)
            total_exec_ms = sum(float(att.get("execution_duration_ms") or 0.0) for att in attempt_history)
            total_teardown_ms = sum(float(att.get("teardown_ms") or 0.0) for att in attempt_history)
            curr_mem_mb = get_memory_rss_mb()
            curr_cpu_pct = get_cpu_percent()
            curr_load_avg = get_load_average()

            update_execution_run_status(
                execution_id=execution_id,
                status="error",
                finished_at=finish_time.isoformat(),
                duration_ms=duration_ms,
                error_message=error_str,
                logs=overall_logs,
                attempt_count=len(attempt_history),
                retry_history=attempt_history,
                queue_wait_ms=queue_wait_ms,
                browser_startup_ms=total_startup_ms,
                execution_duration_ms=total_exec_ms,
                teardown_ms=total_teardown_ms,
                memory_rss_mb=curr_mem_mb,
                cpu_percent=curr_cpu_pct,
                load_average=curr_load_avg,
                artifact_size_bytes=total_art_bytes,
            )
            await broadcast_execution_event(
                execution_id=execution_id,
                event_type="execution_failed",
                data={"status": "error", "error": error_str, "logs": overall_logs},
            )
        finally:
            self.active_tasks.pop(execution_id, None)

    async def cancel_execution(self, execution_id: str) -> bool:
        """Cancel a running execution task."""
        task = self.active_tasks.get(execution_id)
        if task and not task.done():
            task.cancel()
            update_execution_run_status(
                execution_id=execution_id,
                status="cancelled",
                finished_at=datetime.now().isoformat(),
                error_message="Execution cancelled by user.",
            )
            await broadcast_execution_event(
                execution_id=execution_id,
                event_type="execution_cancelled",
                data={"status": "cancelled"},
            )
            return True
        return False

    async def start_batch_execution(
        self,
        testcase_ids: list[str],
        concurrency: int = 2,
        project_id: str = "default_project",
        suite_id: str | None = None,
        browser: str = "chromium",
        headed: bool = False,
        heal: bool = True,
        assertions: bool = True,
        visual_diff: bool = False,
        diff_threshold: float = 0.1,
        retries: int = 2,
    ) -> dict[str, Any]:
        """Launch parallel or sequential execution of multiple test cases via a bounded worker pool."""
        bounded_concurrency = self.resource_monitor.get_safe_concurrency_ceiling(concurrency)
        bounded_retries = max(0, min(3, int(retries)))

        # Deduplicate testcase_ids preserving original sequence order
        seen = set()
        deduped_ids = []
        for tid in testcase_ids:
            if tid and tid not in seen:
                seen.add(tid)
                deduped_ids.append(tid)

        if not deduped_ids:
            raise ValueError("No valid test cases provided for batch execution.")

        # Enforce Rule 2: Unapproved drafts can NEVER be executed
        from tracecase.ui.db import get_testcase_meta

        items_to_run = []
        for tid in deduped_ids:
            tc_file, testcase = resolve_testcase_file(tid)
            meta = get_testcase_meta(testcase.id)
            if meta and meta.get("approval_status") == "draft":
                raise ValueError(
                    f"Cannot execute test case '{testcase.id}': draft requires human approval before execution."
                )
            items_to_run.append((tc_file, testcase))

        batch_id = f"batch_{uuid.uuid4().hex[:10]}"
        batch_record = create_execution_batch(
            batch_id=batch_id,
            project_id=project_id,
            suite_id=suite_id,
            concurrency=bounded_concurrency,
            total_tests=len(items_to_run),
        )

        queued_items = []
        run_records = []
        for tc_file, testcase in items_to_run:
            run_rec = create_execution_run(
                testcase_id=testcase.id,
                testcase_name=testcase.name,
                project_id=project_id,
                suite_id=suite_id,
                browser=browser,
                headed=headed,
                heal=heal,
                assertions=assertions,
                visual_diff=visual_diff,
                batch_id=batch_id,
                concurrency=bounded_concurrency,
                retries=bounded_retries,
            )
            queued_at_mono = get_monotonic_time()
            queued_items.append((tc_file, testcase, run_rec, queued_at_mono))
            run_records.append(run_rec)

        queue: asyncio.Queue = asyncio.Queue()
        for item in queued_items:
            queue.put_nowait(item)

        batch_ctx: dict[str, Any] = {
            "batch_id": batch_id,
            "project_id": project_id,
            "suite_id": suite_id,
            "concurrency": bounded_concurrency,
            "total_tests": len(items_to_run),
            "queue": queue,
            "active_worker_tasks": {},
            "cancelled": False,
            "passed_tests": 0,
            "failed_tests": 0,
            "cancelled_tests": 0,
            "flaky_tests": 0,
            "running_testcases": set(),
            "start_time": datetime.now(),
            "run_metrics": [],
        }
        self.active_batches[batch_id] = batch_ctx

        coordinator_task = asyncio.create_task(
            self._run_batch_coordinator(
                batch_id=batch_id,
                batch_ctx=batch_ctx,
                browser=browser,
                headed=headed,
                heal=heal,
                assertions=assertions,
                visual_diff=visual_diff,
                diff_threshold=diff_threshold,
                retries=bounded_retries,
            )
        )
        self.active_tasks[batch_id] = coordinator_task

        # Broadcast initial batch event
        await broadcast_batch_event(
            batch_id=batch_id,
            event_type="batch_started",
            data={
                "batch_id": batch_id,
                "project_id": project_id,
                "suite_id": suite_id,
                "total_tests": len(items_to_run),
                "concurrency": bounded_concurrency,
                "retries": bounded_retries,
                "status": "running",
                "runs": run_records,
            },
        )

        return {**batch_record, "runs": run_records}

    async def _run_batch_coordinator(
        self,
        batch_id: str,
        batch_ctx: dict[str, Any],
        browser: str,
        headed: bool,
        heal: bool,
        assertions: bool,
        visual_diff: bool,
        diff_threshold: float,
        retries: int = 2,
    ) -> None:
        """Coordinates concurrent workers, tracks overall batch progress, and finalizes status."""
        concurrency = batch_ctx["concurrency"]
        update_execution_batch(batch_id=batch_id, status="running")

        worker_tasks = []
        for i in range(concurrency):
            worker_id = f"worker-{i+1}"
            w_task = asyncio.create_task(
                self._run_batch_worker(
                    worker_id=worker_id,
                    batch_id=batch_id,
                    batch_ctx=batch_ctx,
                    browser=browser,
                    headed=headed,
                    heal=heal,
                    assertions=assertions,
                    visual_diff=visual_diff,
                    diff_threshold=diff_threshold,
                    retries=retries,
                )
            )
            batch_ctx["active_worker_tasks"][worker_id] = w_task
            worker_tasks.append(w_task)

        try:
            await asyncio.gather(*worker_tasks, return_exceptions=True)
        finally:
            finish_time = datetime.now()
            duration_ms = (finish_time - batch_ctx["start_time"]).total_seconds() * 1000.0

            if batch_ctx.get("cancelled") or (batch_ctx["cancelled_tests"] > 0 and batch_ctx["passed_tests"] == 0 and batch_ctx["failed_tests"] == 0):
                status = "cancelled"
            elif batch_ctx["failed_tests"] > 0:
                status = "failed"
            else:
                status = "passed"

            run_metrics = batch_ctx.get("run_metrics", [])
            avg_queue_wait = (
                sum(float(m.get("queue_wait_ms", 0.0)) for m in run_metrics) / len(run_metrics)
                if run_metrics else 0.0
            )
            avg_startup = (
                sum(float(m.get("browser_startup_ms", 0.0)) for m in run_metrics) / len(run_metrics)
                if run_metrics else 0.0
            )
            total_batch_art_bytes = sum(int(m.get("artifact_size_bytes", 0)) for m in run_metrics)

            update_execution_batch(
                batch_id=batch_id,
                status=status,
                passed_tests=batch_ctx["passed_tests"],
                failed_tests=batch_ctx["failed_tests"],
                cancelled_tests=batch_ctx["cancelled_tests"],
                flaky_tests=batch_ctx.get("flaky_tests", 0),
                finished_at=finish_time.isoformat(),
                duration_ms=duration_ms,
                queue_wait_ms=avg_queue_wait,
                avg_startup_ms=avg_startup,
                artifact_size_bytes=total_batch_art_bytes,
            )

            await broadcast_batch_event(
                batch_id=batch_id,
                event_type="batch_completed" if status != "cancelled" else "batch_cancelled",
                data={
                    "batch_id": batch_id,
                    "status": status,
                    "total_tests": batch_ctx["total_tests"],
                    "passed_tests": batch_ctx["passed_tests"],
                    "failed_tests": batch_ctx["failed_tests"],
                    "cancelled_tests": batch_ctx["cancelled_tests"],
                    "flaky_tests": batch_ctx.get("flaky_tests", 0),
                    "duration_ms": duration_ms,
                    "queue_wait_ms": avg_queue_wait,
                    "avg_startup_ms": avg_startup,
                    "artifact_size_bytes": total_batch_art_bytes,
                },
            )

            self.active_batches.pop(batch_id, None)
            self.active_tasks.pop(batch_id, None)

    async def _run_batch_worker(
        self,
        worker_id: str,
        batch_id: str,
        batch_ctx: dict[str, Any],
        browser: str,
        headed: bool,
        heal: bool,
        assertions: bool,
        visual_diff: bool,
        diff_threshold: float,
        retries: int = 2,
    ) -> None:
        """Worker loop consuming items from the queue with full browser context isolation and intelligent retry."""
        queue: asyncio.Queue = batch_ctx["queue"]
        total_attempts = 1 + max(0, min(3, int(retries)))

        while not queue.empty() and not batch_ctx.get("cancelled", False):
            try:
                tc_file, testcase, run_record, queued_at_mono = queue.get_nowait()
            except asyncio.QueueEmpty:
                break

            if batch_ctx.get("cancelled", False):
                queue.task_done()
                break

            execution_id = run_record["id"]
            queue_wait_ms = elapsed_ms(queued_at_mono)

            # Mutual exclusion: avoid simultaneous execution of identical test cases
            while testcase.id in batch_ctx["running_testcases"] and not batch_ctx.get("cancelled", False):
                await asyncio.sleep(0.1)

            if batch_ctx.get("cancelled", False):
                queue.task_done()
                break

            batch_ctx["running_testcases"].add(testcase.id)

            # Resource pressure check & safe backpressure throttling
            active_ctx = self.browser_pool.get_active_context_count(browser, not headed)
            pressure = self.resource_monitor.check_pressure(active_contexts=active_ctx)
            if pressure.is_under_pressure:
                logger.warning(
                    "[%s] Resource pressure active: %s. Applying safe worker backpressure...",
                    worker_id,
                    "; ".join(pressure.reasons),
                )
                await broadcast_batch_event(
                    batch_id=batch_id,
                    event_type="worker_throttled",
                    data={
                        "batch_id": batch_id,
                        "worker_id": worker_id,
                        "execution_id": execution_id,
                        "reasons": pressure.reasons,
                        "load_ratio": pressure.load_ratio,
                    },
                )
                await asyncio.sleep(0.3)

            update_execution_run_status(
                execution_id=execution_id,
                status="running",
                worker_id=worker_id,
                batch_id=batch_id,
                queue_wait_ms=queue_wait_ms,
            )

            await broadcast_batch_event(
                batch_id=batch_id,
                event_type="worker_started",
                data={
                    "batch_id": batch_id,
                    "worker_id": worker_id,
                    "execution_id": execution_id,
                    "testcase_id": testcase.id,
                    "testcase_name": testcase.name,
                    "queue_wait_ms": queue_wait_ms,
                },
            )

            overall_logs: list[str] = []
            attempt_history: list[dict[str, Any]] = []
            overall_start_time = datetime.now()
            final_status = "failed"
            last_failure_step: int | None = None
            last_failure_selector: str | None = None
            last_error_message: str | None = None
            last_output_dir: Path | None = None
            passed_count = 0
            failed_count = 0
            total_steps = len(testcase.steps)
            exit_code = 0

            try:
                for attempt in range(1, total_attempts + 1):
                    if batch_ctx.get("cancelled", False):
                        final_status = "cancelled"
                        break

                    if attempt > 1:
                        overall_logs.append(f"[{worker_id}] --- Retrying test (Attempt {attempt}/{total_attempts}) ---")
                        update_execution_run_status(
                            execution_id=execution_id,
                            status="running",
                            attempt_count=attempt,
                            retry_history=attempt_history,
                            failure_step=last_failure_step,
                            failure_selector=last_failure_selector,
                            error_message=last_error_message,
                            worker_id=worker_id,
                            batch_id=batch_id,
                        )
                        retry_event_data = {
                            "batch_id": batch_id,
                            "worker_id": worker_id,
                            "execution_id": execution_id,
                            "testcase_id": testcase.id,
                            "attempt": attempt,
                            "max_retries": retries,
                            "previous_error": last_error_message,
                        }
                        await broadcast_execution_event(
                            execution_id=execution_id,
                            event_type="retry_attempt_started",
                            data=retry_event_data,
                        )
                        await broadcast_batch_event(
                            batch_id=batch_id,
                            event_type="worker_retry_started",
                            data=retry_event_data,
                        )

                    # Strict context & artifact isolation: dedicated directory per worker and attempt
                    ts_str = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
                    output_dir = tc_file.parent / "replay_runs" / f"{batch_id}_{worker_id}_att{attempt}_{ts_str}"
                    output_dir.mkdir(parents=True, exist_ok=True)
                    last_output_dir = output_dir

                    async def _step_callback(step_res: StepResult, step_num: int, tot_steps: int) -> None:
                        curr_step = next((s for s in testcase.steps if s.number == step_num), None)
                        action_type = curr_step.action_type if curr_step else None
                        screenshot = (
                            str(step_res.screenshot)
                            if getattr(step_res, "screenshot", None)
                            else (str(getattr(step_res, "screenshot_path")) if getattr(step_res, "screenshot_path", None) else None)
                        )

                        assertions_data = []
                        for a in getattr(step_res, "assertions", []):
                            assertions_data.append(
                                {
                                    "kind": getattr(getattr(a, "assertion", None), "kind", ""),
                                    "target": getattr(getattr(a, "assertion", None), "target", None),
                                    "expected": str(a.assertion.expected)
                                    if getattr(getattr(a, "assertion", None), "expected", None) is not None
                                    else None,
                                    "passed": bool(getattr(a, "passed", False)),
                                    "actual": str(a.actual) if getattr(a, "actual", None) is not None else None,
                                    "message": getattr(a, "message", ""),
                                }
                            )

                        log_execution_step(
                            execution_id=execution_id,
                            step_number=step_num,
                            action_type=action_type,
                            status=step_res.status,
                            duration_ms=step_res.duration_ms,
                            selector_used=step_res.selector_used,
                            healed_from=step_res.healed_from,
                            error=step_res.error,
                            screenshot_path=screenshot,
                            visual_diff=step_res.visual_diff.model_dump(mode="json")
                            if step_res.visual_diff
                            else None,
                            assertions=assertions_data,
                        )

                        prefix = f"[{worker_id}][Att {attempt}] " if total_attempts > 1 else f"[{worker_id}] "
                        log_entry = f"{prefix}Step {step_num}/{tot_steps} [{action_type}]: {step_res.status.upper()} ({step_res.duration_ms:.1f}ms)"
                        if step_res.healed_from:
                            log_entry += f" [HEALED from '{step_res.healed_from}']"
                        if step_res.error:
                            log_entry += f" - Error: {step_res.error}"
                        for ad in assertions_data:
                            ast_status = "PASS" if ad["passed"] else "FAIL"
                            log_entry += f" | Assert [{ad['kind']}]: {ast_status}"
                        overall_logs.append(log_entry)

                        step_data = {
                            "batch_id": batch_id,
                            "worker_id": worker_id,
                            "execution_id": execution_id,
                            "testcase_id": testcase.id,
                            "attempt": attempt,
                            "step_number": step_num,
                            "total_steps": tot_steps,
                            "action_type": action_type,
                            "status": step_res.status,
                            "duration_ms": step_res.duration_ms,
                            "selector_used": step_res.selector_used,
                            "healed_from": step_res.healed_from,
                            "error": step_res.error,
                            "screenshot_path": screenshot,
                            "assertions": assertions_data,
                            "log": log_entry,
                        }
                        await broadcast_execution_event(
                            execution_id=execution_id,
                            event_type="step_progress",
                            data=step_data,
                        )
                        await broadcast_batch_event(
                            batch_id=batch_id,
                            event_type="worker_step_progress",
                            data=step_data,
                        )

                    att_start = datetime.now()
                    try:
                        engine = ReplayEngine(
                            testcase=testcase,
                            browser_type=browser,
                            headless=not headed,
                            heal=heal,
                            assertions_enabled=assertions,
                            visual_diff=visual_diff,
                            diff_threshold=diff_threshold,
                            output_dir=output_dir,
                            testcase_dir=tc_file.parent,
                            step_callback=_step_callback,
                            browser_pool=self.browser_pool,
                        )
                        replay_res: ReplayResult = await engine.run()
                        att_finish = datetime.now()
                        att_duration = (att_finish - att_start).total_seconds() * 1000.0

                        passed_count = sum(1 for s in replay_res.steps if s.status == "passed")
                        failed_count = sum(1 for s in replay_res.steps if s.status in ("failed", "error"))
                        total_steps = len(replay_res.steps)
                        exit_code = replay_res.exit_code

                        first_err = next((s.error for s in replay_res.steps if s.error), None)
                        first_f_step = next((s.number for s in replay_res.steps if s.status in ("failed", "error")), None)
                        first_f_sel = next((s.selector_used for s in replay_res.steps if s.status in ("failed", "error")), None)
                        if first_f_sel is None and first_f_step is not None:
                            target_step = next((s for s in testcase.steps if s.number == first_f_step), None)
                            if target_step and target_step.element:
                                first_f_sel = target_step.element.selector

                        if first_err:
                            last_error_message = first_err
                        if first_f_step is not None:
                            last_failure_step = first_f_step
                        if first_f_sel is not None:
                            last_failure_selector = first_f_sel

                        env_err = is_browser_env_error(first_err)
                        if env_err and "browser binary missing" not in (first_err or "").lower():
                            first_err = f"Browser binary missing for '{browser}': Please run 'playwright install {browser}' ({first_err})"
                            last_error_message = first_err

                        att_status = "passed" if replay_res.status == "passed" else ("error" if env_err else "failed")
                        att_startup_ms = getattr(replay_res, "browser_startup_ms", 0.0)
                        att_exec_ms = getattr(replay_res, "execution_duration_ms", 0.0)
                        att_teardown_ms = getattr(replay_res, "teardown_ms", 0.0)
                        att_art_bytes = get_directory_size_bytes(output_dir)
                        att_mem_mb = get_memory_rss_mb()

                        record_execution_attempt(
                            execution_id=execution_id,
                            attempt_number=attempt,
                            status=att_status,
                            duration_ms=att_duration,
                            error_message=first_err,
                            failed_step=first_f_step,
                            failed_selector=first_f_sel,
                            report_path=str(output_dir),
                            browser_startup_ms=att_startup_ms,
                            execution_duration_ms=att_exec_ms,
                            teardown_ms=att_teardown_ms,
                            memory_rss_mb=att_mem_mb,
                            artifact_size_bytes=att_art_bytes,
                        )
                        attempt_history.append({
                            "attempt_number": attempt,
                            "status": att_status,
                            "duration_ms": att_duration,
                            "error_message": first_err,
                            "failed_step": first_f_step,
                            "failed_selector": first_f_sel,
                            "report_path": str(output_dir),
                            "browser_startup_ms": att_startup_ms,
                            "execution_duration_ms": att_exec_ms,
                            "teardown_ms": att_teardown_ms,
                            "memory_rss_mb": att_mem_mb,
                            "artifact_size_bytes": att_art_bytes,
                        })

                        if replay_res.status == "passed":
                            final_status = "passed" if attempt == 1 else "flaky"
                            break
                        elif env_err:
                            final_status = "error"
                            break
                        else:
                            if attempt < total_attempts:
                                await asyncio.sleep(0.2)
                                continue
                            else:
                                final_status = "failed"
                                break

                    except asyncio.CancelledError:
                        att_finish = datetime.now()
                        att_duration = (att_finish - att_start).total_seconds() * 1000.0
                        att_art_bytes = get_directory_size_bytes(output_dir)
                        att_mem_mb = get_memory_rss_mb()
                        record_execution_attempt(
                            execution_id=execution_id,
                            attempt_number=attempt,
                            status="cancelled",
                            duration_ms=att_duration,
                            error_message="Execution cancelled.",
                            report_path=str(output_dir),
                            browser_startup_ms=0.0,
                            execution_duration_ms=att_duration,
                            teardown_ms=0.0,
                            memory_rss_mb=att_mem_mb,
                            artifact_size_bytes=att_art_bytes,
                        )
                        attempt_history.append({
                            "attempt_number": attempt,
                            "status": "cancelled",
                            "duration_ms": att_duration,
                            "error_message": "Execution cancelled.",
                            "report_path": str(output_dir),
                            "browser_startup_ms": 0.0,
                            "execution_duration_ms": att_duration,
                            "teardown_ms": 0.0,
                            "memory_rss_mb": att_mem_mb,
                            "artifact_size_bytes": att_art_bytes,
                        })
                        final_status = "cancelled"
                        raise
                    except Exception as exc:
                        att_finish = datetime.now()
                        att_duration = (att_finish - att_start).total_seconds() * 1000.0
                        att_art_bytes = get_directory_size_bytes(output_dir)
                        att_mem_mb = get_memory_rss_mb()
                        err_str = str(exc)
                        last_error_message = err_str
                        env_err = is_browser_env_error(err_str)
                        if env_err and "browser binary missing" not in err_str.lower():
                            err_str = f"Browser binary missing for '{browser}': Please run 'playwright install {browser}' ({err_str})"
                            last_error_message = err_str

                        att_status = "error"
                        record_execution_attempt(
                            execution_id=execution_id,
                            attempt_number=attempt,
                            status=att_status,
                            duration_ms=att_duration,
                            error_message=err_str,
                            report_path=str(output_dir),
                            browser_startup_ms=0.0,
                            execution_duration_ms=att_duration,
                            teardown_ms=0.0,
                            memory_rss_mb=att_mem_mb,
                            artifact_size_bytes=att_art_bytes,
                        )
                        attempt_history.append({
                            "attempt_number": attempt,
                            "status": att_status,
                            "duration_ms": att_duration,
                            "error_message": err_str,
                            "report_path": str(output_dir),
                            "browser_startup_ms": 0.0,
                            "execution_duration_ms": att_duration,
                            "teardown_ms": 0.0,
                            "memory_rss_mb": att_mem_mb,
                            "artifact_size_bytes": att_art_bytes,
                        })

                        if env_err or attempt >= total_attempts:
                            final_status = att_status
                            break
                        else:
                            await asyncio.sleep(0.2)
                            continue

                finish_time = datetime.now()
                duration_ms = (finish_time - overall_start_time).total_seconds() * 1000.0
                total_art_bytes = sum(int(att.get("artifact_size_bytes") or 0) for att in attempt_history)
                total_startup_ms = sum(float(att.get("browser_startup_ms") or 0.0) for att in attempt_history)
                total_exec_ms = sum(float(att.get("execution_duration_ms") or 0.0) for att in attempt_history)
                total_teardown_ms = sum(float(att.get("teardown_ms") or 0.0) for att in attempt_history)
                curr_mem_mb = get_memory_rss_mb()
                curr_cpu_pct = get_cpu_percent()
                curr_load_avg = get_load_average()

                batch_ctx.setdefault("run_metrics", []).append({
                    "queue_wait_ms": queue_wait_ms,
                    "browser_startup_ms": total_startup_ms,
                    "artifact_size_bytes": total_art_bytes,
                })

                if final_status == "passed":
                    batch_ctx["passed_tests"] += 1
                elif final_status == "flaky":
                    batch_ctx["passed_tests"] += 1
                    batch_ctx["flaky_tests"] += 1
                elif final_status == "cancelled":
                    batch_ctx["cancelled_tests"] += 1
                else:
                    batch_ctx["failed_tests"] += 1

                update_execution_run_status(
                    execution_id=execution_id,
                    status=final_status,
                    finished_at=finish_time.isoformat(),
                    duration_ms=duration_ms,
                    passed_steps=passed_count,
                    failed_steps=failed_count,
                    total_steps=total_steps,
                    exit_code=exit_code,
                    error_message=last_error_message,
                    report_path=str(last_output_dir) if last_output_dir else None,
                    logs=overall_logs,
                    worker_id=worker_id,
                    batch_id=batch_id,
                    attempt_count=len(attempt_history),
                    retry_history=attempt_history,
                    failure_step=last_failure_step,
                    failure_selector=last_failure_selector,
                    queue_wait_ms=queue_wait_ms,
                    browser_startup_ms=total_startup_ms,
                    execution_duration_ms=total_exec_ms,
                    teardown_ms=total_teardown_ms,
                    memory_rss_mb=curr_mem_mb,
                    cpu_percent=curr_cpu_pct,
                    load_average=curr_load_avg,
                    artifact_size_bytes=total_art_bytes,
                )

                # Apply configurable artifact retention policy
                self.artifact_manager.apply_execution_retention(
                    output_dir=last_output_dir,
                    status=final_status,
                    testcase_dir=tc_file.parent,
                )

                await broadcast_execution_event(
                    execution_id=execution_id,
                    event_type="execution_completed" if final_status in ("passed", "flaky") else "execution_failed",
                    data={
                        "status": final_status,
                        "duration_ms": duration_ms,
                        "passed_steps": passed_count,
                        "failed_steps": failed_count,
                        "total_steps": total_steps,
                        "exit_code": exit_code,
                        "logs": overall_logs,
                        "worker_id": worker_id,
                        "batch_id": batch_id,
                        "attempt_count": len(attempt_history),
                        "retry_history": attempt_history,
                        "queue_wait_ms": queue_wait_ms,
                        "browser_startup_ms": total_startup_ms,
                        "execution_duration_ms": total_exec_ms,
                        "teardown_ms": total_teardown_ms,
                        "memory_rss_mb": curr_mem_mb,
                        "cpu_percent": curr_cpu_pct,
                        "load_average": curr_load_avg,
                        "artifact_size_bytes": total_art_bytes,
                    },
                )
                await broadcast_batch_event(
                    batch_id=batch_id,
                    event_type="worker_completed",
                    data={
                        "batch_id": batch_id,
                        "worker_id": worker_id,
                        "execution_id": execution_id,
                        "testcase_id": testcase.id,
                        "status": final_status,
                        "duration_ms": duration_ms,
                        "passed_steps": passed_count,
                        "failed_steps": failed_count,
                        "attempt_count": len(attempt_history),
                        "queue_wait_ms": queue_wait_ms,
                        "browser_startup_ms": total_startup_ms,
                        "artifact_size_bytes": total_art_bytes,
                    },
                )
            except asyncio.CancelledError:
                finish_time = datetime.now()
                duration_ms = (finish_time - overall_start_time).total_seconds() * 1000.0
                batch_ctx["cancelled_tests"] += 1
                total_art_bytes = sum(int(att.get("artifact_size_bytes") or 0) for att in attempt_history)
                total_startup_ms = sum(float(att.get("browser_startup_ms") or 0.0) for att in attempt_history)
                total_exec_ms = sum(float(att.get("execution_duration_ms") or 0.0) for att in attempt_history)
                total_teardown_ms = sum(float(att.get("teardown_ms") or 0.0) for att in attempt_history)
                curr_mem_mb = get_memory_rss_mb()
                curr_cpu_pct = get_cpu_percent()
                curr_load_avg = get_load_average()

                update_execution_run_status(
                    execution_id=execution_id,
                    status="cancelled",
                    finished_at=finish_time.isoformat(),
                    duration_ms=duration_ms,
                    error_message="Execution cancelled.",
                    worker_id=worker_id,
                    batch_id=batch_id,
                    attempt_count=len(attempt_history),
                    retry_history=attempt_history,
                    queue_wait_ms=queue_wait_ms,
                    browser_startup_ms=total_startup_ms,
                    execution_duration_ms=total_exec_ms,
                    teardown_ms=total_teardown_ms,
                    memory_rss_mb=curr_mem_mb,
                    cpu_percent=curr_cpu_pct,
                    load_average=curr_load_avg,
                    artifact_size_bytes=total_art_bytes,
                )
                raise
            except Exception as exc:
                # Exception isolation: failure in one test does not terminate sibling workers
                logger.exception("Worker %s failed on testcase %s: %s", worker_id, testcase.id, exc)
                finish_time = datetime.now()
                duration_ms = (finish_time - overall_start_time).total_seconds() * 1000.0
                batch_ctx["failed_tests"] += 1
                err_msg = str(exc)
                overall_logs.append(f"Worker Error: {err_msg}")
                total_art_bytes = sum(int(att.get("artifact_size_bytes") or 0) for att in attempt_history)
                total_startup_ms = sum(float(att.get("browser_startup_ms") or 0.0) for att in attempt_history)
                total_exec_ms = sum(float(att.get("execution_duration_ms") or 0.0) for att in attempt_history)
                total_teardown_ms = sum(float(att.get("teardown_ms") or 0.0) for att in attempt_history)
                curr_mem_mb = get_memory_rss_mb()
                curr_cpu_pct = get_cpu_percent()
                curr_load_avg = get_load_average()

                update_execution_run_status(
                    execution_id=execution_id,
                    status="error",
                    finished_at=finish_time.isoformat(),
                    duration_ms=duration_ms,
                    error_message=err_msg,
                    logs=overall_logs,
                    worker_id=worker_id,
                    batch_id=batch_id,
                    attempt_count=len(attempt_history),
                    retry_history=attempt_history,
                    queue_wait_ms=queue_wait_ms,
                    browser_startup_ms=total_startup_ms,
                    execution_duration_ms=total_exec_ms,
                    teardown_ms=total_teardown_ms,
                    memory_rss_mb=curr_mem_mb,
                    cpu_percent=curr_cpu_pct,
                    load_average=curr_load_avg,
                    artifact_size_bytes=total_art_bytes,
                )
                await broadcast_execution_event(
                    execution_id=execution_id,
                    event_type="execution_failed",
                    data={
                        "status": "error",
                        "error": err_msg,
                        "logs": overall_logs,
                        "worker_id": worker_id,
                        "batch_id": batch_id,
                    },
                )
                await broadcast_batch_event(
                    batch_id=batch_id,
                    event_type="worker_completed",
                    data={
                        "batch_id": batch_id,
                        "worker_id": worker_id,
                        "execution_id": execution_id,
                        "testcase_id": testcase.id,
                        "status": "error",
                        "error": err_msg,
                    },
                )
            finally:
                batch_ctx["running_testcases"].discard(testcase.id)
                queue.task_done()
                completed_count = (
                    batch_ctx["passed_tests"]
                    + batch_ctx["failed_tests"]
                    + batch_ctx["cancelled_tests"]
                )
                await broadcast_batch_event(
                    batch_id=batch_id,
                    event_type="batch_progress",
                    data={
                        "batch_id": batch_id,
                        "total_tests": batch_ctx["total_tests"],
                        "completed_tests": completed_count,
                        "passed_tests": batch_ctx["passed_tests"],
                        "failed_tests": batch_ctx["failed_tests"],
                        "cancelled_tests": batch_ctx["cancelled_tests"],
                        "flaky_tests": batch_ctx.get("flaky_tests", 0),
                        "remaining_queue": queue.qsize(),
                    },
                )

    async def cancel_batch_execution(self, batch_id: str) -> bool:
        """Cancel a running batch execution and terminate active worker tasks."""
        batch_ctx = self.active_batches.get(batch_id)
        now_iso = datetime.now().isoformat()
        cancelled = False

        if batch_ctx:
            batch_ctx["cancelled"] = True
            queue: asyncio.Queue = batch_ctx["queue"]

            # Drain queued unstarted tests and mark them cancelled
            while not queue.empty():
                try:
                    item = queue.get_nowait()
                    run_record = item[2]
                    batch_ctx["cancelled_tests"] += 1
                    update_execution_run_status(
                        execution_id=run_record["id"],
                        status="cancelled",
                        finished_at=now_iso,
                        error_message="Batch execution cancelled before start.",
                        batch_id=batch_id,
                    )
                    queue.task_done()
                except asyncio.QueueEmpty:
                    break

            # Terminate active worker tasks
            for worker_id, w_task in list(batch_ctx["active_worker_tasks"].items()):
                if not w_task.done():
                    w_task.cancel()
            cancelled = True

        task = self.active_tasks.get(batch_id)
        if task and not task.done():
            task.cancel()
            cancelled = True

        batch = get_execution_batch(batch_id)
        if batch and batch.get("status") in ("queued", "running", "cancelled"):
            cancelled = True
            update_execution_batch(
                batch_id=batch_id,
                status="cancelled",
                finished_at=now_iso,
            )
            for r in batch.get("runs", []):
                if r.get("status") in ("queued", "running"):
                    update_execution_run_status(
                        execution_id=r["id"],
                        status="cancelled",
                        finished_at=now_iso,
                        error_message="Batch execution cancelled by user.",
                        batch_id=batch_id,
                    )

        if cancelled:
            update_execution_batch(
                batch_id=batch_id,
                status="cancelled",
                finished_at=now_iso,
            )
            await broadcast_batch_event(
                batch_id=batch_id,
                event_type="batch_cancelled",
                data={
                    "batch_id": batch_id,
                    "status": "cancelled",
                    "cancelled_tests": batch_ctx["cancelled_tests"] if batch_ctx else 0,
                },
            )
            return True
        return False

    async def start_matrix_execution(
        self,
        testcase_ids: list[str],
        browsers: list[str] | None = None,
        concurrency: int = 2,
        project_id: str = "default_project",
        suite_id: str | None = None,
        matrix_name: str | None = None,
        headed: bool = False,
        heal: bool = True,
        assertions: bool = True,
        visual_diff: bool = False,
        diff_threshold: float = 0.1,
        retries: int = 2,
    ) -> dict[str, Any]:
        """Launch cross-browser matrix execution of test cases across configured browser targets."""
        bounded_concurrency = self.resource_monitor.get_safe_concurrency_ceiling(concurrency)
        bounded_retries = max(0, min(3, int(retries)))

        # Validate and normalize browser targets
        valid_browsers = ["chromium", "firefox", "webkit"]
        target_browsers = [
            b.lower() for b in (browsers or ["chromium", "firefox", "webkit"]) if b.lower() in valid_browsers
        ]
        if not target_browsers:
            target_browsers = ["chromium"]

        # Deduplicate testcase_ids preserving sequence
        seen = set()
        deduped_ids = []
        for tid in testcase_ids:
            if tid and tid not in seen:
                seen.add(tid)
                deduped_ids.append(tid)

        if not deduped_ids:
            raise ValueError("No valid test cases provided for matrix execution.")

        from tracecase.ui.db import get_testcase_meta

        items_to_run = []
        for tid in deduped_ids:
            tc_file, testcase = resolve_testcase_file(tid)
            meta = get_testcase_meta(testcase.id)
            if meta and meta.get("approval_status") == "draft":
                raise ValueError(
                    f"Cannot execute test case '{testcase.id}': draft requires human approval before execution."
                )
            items_to_run.append((tc_file, testcase))

        matrix_id = f"matrix_{uuid.uuid4().hex[:10]}"
        total_executions = len(items_to_run) * len(target_browsers)

        matrix_record = create_execution_matrix(
            matrix_id=matrix_id,
            project_id=project_id,
            suite_id=suite_id,
            name=matrix_name or f"Matrix: {len(items_to_run)} tests x {len(target_browsers)} browsers",
            concurrency=bounded_concurrency,
            browsers=target_browsers,
            total_executions=total_executions,
        )

        queued_items = []
        run_records = []
        for tc_file, testcase in items_to_run:
            for b in target_browsers:
                run_rec = create_execution_run(
                    testcase_id=testcase.id,
                    testcase_name=testcase.name,
                    project_id=project_id,
                    suite_id=suite_id,
                    browser=b,
                    headed=headed,
                    heal=heal,
                    assertions=assertions,
                    visual_diff=visual_diff,
                    matrix_id=matrix_id,
                    concurrency=bounded_concurrency,
                    retries=bounded_retries,
                )
                queued_at_mono = get_monotonic_time()
                queued_items.append((tc_file, testcase, b, run_rec, queued_at_mono))
                run_records.append(run_rec)

        queue: asyncio.Queue = asyncio.Queue()
        for item in queued_items:
            queue.put_nowait(item)

        matrix_ctx: dict[str, Any] = {
            "matrix_id": matrix_id,
            "project_id": project_id,
            "suite_id": suite_id,
            "concurrency": bounded_concurrency,
            "browsers": target_browsers,
            "total_executions": total_executions,
            "queue": queue,
            "active_worker_tasks": {},
            "cancelled": False,
            "passed_executions": 0,
            "failed_executions": 0,
            "cancelled_executions": 0,
            "flaky_executions": 0,
            "running_keys": set(),
            "start_time": datetime.now(),
            "run_metrics": [],
        }
        self.active_matrices[matrix_id] = matrix_ctx

        coordinator_task = asyncio.create_task(
            self._run_matrix_coordinator(
                matrix_id=matrix_id,
                matrix_ctx=matrix_ctx,
                headed=headed,
                heal=heal,
                assertions=assertions,
                visual_diff=visual_diff,
                diff_threshold=diff_threshold,
                retries=bounded_retries,
            )
        )
        self.active_tasks[matrix_id] = coordinator_task

        # Broadcast initial matrix event
        await broadcast_matrix_event(
            matrix_id=matrix_id,
            event_type="matrix_started",
            data={
                "matrix_id": matrix_id,
                "project_id": project_id,
                "suite_id": suite_id,
                "browsers": target_browsers,
                "total_executions": total_executions,
                "concurrency": bounded_concurrency,
                "retries": bounded_retries,
                "status": "running",
                "runs": run_records,
            },
        )

        return get_execution_matrix(matrix_id) or matrix_record

    async def _run_matrix_coordinator(
        self,
        matrix_id: str,
        matrix_ctx: dict[str, Any],
        headed: bool,
        heal: bool,
        assertions: bool,
        visual_diff: bool,
        diff_threshold: float,
        retries: int = 2,
    ) -> None:
        """Coordinates concurrent workers for matrix execution and calculates cross-browser divergence."""
        concurrency = matrix_ctx["concurrency"]
        update_execution_matrix(matrix_id=matrix_id, status="running")

        worker_tasks = []
        for i in range(concurrency):
            worker_id = f"matrix-worker-{i+1}"
            w_task = asyncio.create_task(
                self._run_matrix_worker(
                    worker_id=worker_id,
                    matrix_id=matrix_id,
                    matrix_ctx=matrix_ctx,
                    headed=headed,
                    heal=heal,
                    assertions=assertions,
                    visual_diff=visual_diff,
                    diff_threshold=diff_threshold,
                    retries=retries,
                )
            )
            matrix_ctx["active_worker_tasks"][worker_id] = w_task
            worker_tasks.append(w_task)

        try:
            await asyncio.gather(*worker_tasks, return_exceptions=True)
        finally:
            finish_time = datetime.now()
            duration_ms = (finish_time - matrix_ctx["start_time"]).total_seconds() * 1000.0

            if matrix_ctx.get("cancelled") or (
                matrix_ctx["cancelled_executions"] > 0
                and matrix_ctx["passed_executions"] == 0
                and matrix_ctx["failed_executions"] == 0
            ):
                status = "cancelled"
            elif matrix_ctx["failed_executions"] > 0:
                status = "failed"
            else:
                status = "passed"

            run_metrics = matrix_ctx.get("run_metrics", [])
            avg_queue_wait = (
                sum(float(m.get("queue_wait_ms", 0.0)) for m in run_metrics) / len(run_metrics)
                if run_metrics else 0.0
            )
            avg_startup = (
                sum(float(m.get("browser_startup_ms", 0.0)) for m in run_metrics) / len(run_metrics)
                if run_metrics else 0.0
            )
            total_matrix_art_bytes = sum(int(m.get("artifact_size_bytes", 0)) for m in run_metrics)

            # Fetch consolidated grid & compute divergence count
            matrix_data = get_execution_matrix(matrix_id) or {}
            divergence_count = matrix_data.get("divergent_testcases_count", 0)

            update_execution_matrix(
                matrix_id=matrix_id,
                status=status,
                passed_executions=matrix_ctx["passed_executions"],
                failed_executions=matrix_ctx["failed_executions"],
                cancelled_executions=matrix_ctx["cancelled_executions"],
                flaky_executions=matrix_ctx.get("flaky_executions", 0),
                divergence_count=divergence_count,
                finished_at=finish_time.isoformat(),
                duration_ms=duration_ms,
                queue_wait_ms=avg_queue_wait,
                avg_startup_ms=avg_startup,
                artifact_size_bytes=total_matrix_art_bytes,
            )

            final_matrix = get_execution_matrix(matrix_id) or {}

            await broadcast_matrix_event(
                matrix_id=matrix_id,
                event_type="matrix_completed" if status != "cancelled" else "matrix_cancelled",
                data={
                    "matrix_id": matrix_id,
                    "status": status,
                    "total_executions": matrix_ctx["total_executions"],
                    "passed_executions": matrix_ctx["passed_executions"],
                    "failed_executions": matrix_ctx["failed_executions"],
                    "cancelled_executions": matrix_ctx["cancelled_executions"],
                    "flaky_executions": matrix_ctx.get("flaky_executions", 0),
                    "divergence_count": divergence_count,
                    "cross_browser_parity_pct": final_matrix.get("cross_browser_parity_pct", 100.0),
                    "browser_pass_rates": final_matrix.get("browser_pass_rates", {}),
                    "duration_ms": duration_ms,
                    "queue_wait_ms": avg_queue_wait,
                    "avg_startup_ms": avg_startup,
                    "artifact_size_bytes": total_matrix_art_bytes,
                },
            )

            self.active_matrices.pop(matrix_id, None)
            self.active_tasks.pop(matrix_id, None)

    async def _run_matrix_worker(
        self,
        worker_id: str,
        matrix_id: str,
        matrix_ctx: dict[str, Any],
        headed: bool,
        heal: bool,
        assertions: bool,
        visual_diff: bool,
        diff_threshold: float,
        retries: int = 2,
    ) -> None:
        """Worker loop executing (testcase, browser) tasks with browser-specific directory isolation and intelligent retry."""
        queue: asyncio.Queue = matrix_ctx["queue"]
        total_attempts = 1 + max(0, min(3, int(retries)))

        while not queue.empty() and not matrix_ctx.get("cancelled", False):
            try:
                tc_file, testcase, browser, run_record, queued_at_mono = queue.get_nowait()
            except asyncio.QueueEmpty:
                break

            if matrix_ctx.get("cancelled", False):
                queue.task_done()
                break

            execution_id = run_record["id"]
            queue_wait_ms = elapsed_ms(queued_at_mono)
            run_key = f"{testcase.id}::{browser}"

            # Avoid concurrent collision on the exact same (testcase, browser) tuple
            while run_key in matrix_ctx["running_keys"] and not matrix_ctx.get("cancelled", False):
                await asyncio.sleep(0.1)

            if matrix_ctx.get("cancelled", False):
                queue.task_done()
                break

            matrix_ctx["running_keys"].add(run_key)

            # Resource pressure check & safe backpressure throttling
            active_ctx = self.browser_pool.get_active_context_count(browser, not headed)
            pressure = self.resource_monitor.check_pressure(active_contexts=active_ctx)
            if pressure.is_under_pressure:
                logger.warning(
                    "[%s][%s] Resource pressure active: %s. Applying safe worker backpressure...",
                    worker_id,
                    browser,
                    "; ".join(pressure.reasons),
                )
                await broadcast_matrix_event(
                    matrix_id=matrix_id,
                    event_type="worker_throttled",
                    data={
                        "matrix_id": matrix_id,
                        "worker_id": worker_id,
                        "execution_id": execution_id,
                        "browser": browser,
                        "reasons": pressure.reasons,
                        "load_ratio": pressure.load_ratio,
                    },
                )
                await asyncio.sleep(0.3)

            update_execution_run_status(
                execution_id=execution_id,
                status="running",
                worker_id=worker_id,
                matrix_id=matrix_id,
                queue_wait_ms=queue_wait_ms,
            )

            await broadcast_matrix_event(
                matrix_id=matrix_id,
                event_type="worker_started",
                data={
                    "matrix_id": matrix_id,
                    "worker_id": worker_id,
                    "execution_id": execution_id,
                    "testcase_id": testcase.id,
                    "testcase_name": testcase.name,
                    "browser": browser,
                    "queue_wait_ms": queue_wait_ms,
                },
            )

            overall_logs: list[str] = []
            attempt_history: list[dict[str, Any]] = []
            overall_start_time = datetime.now()
            final_status = "failed"
            last_failure_step: int | None = None
            last_failure_selector: str | None = None
            last_error_message: str | None = None
            last_output_dir: Path | None = None
            passed_count = 0
            failed_count = 0
            total_steps = len(testcase.steps)
            exit_code = 0

            try:
                for attempt in range(1, total_attempts + 1):
                    if matrix_ctx.get("cancelled", False):
                        final_status = "cancelled"
                        break

                    if attempt > 1:
                        overall_logs.append(f"[{worker_id}][{browser}] --- Retrying test (Attempt {attempt}/{total_attempts}) ---")
                        update_execution_run_status(
                            execution_id=execution_id,
                            status="running",
                            attempt_count=attempt,
                            retry_history=attempt_history,
                            failure_step=last_failure_step,
                            failure_selector=last_failure_selector,
                            error_message=last_error_message,
                            worker_id=worker_id,
                            matrix_id=matrix_id,
                        )
                        retry_event_data = {
                            "matrix_id": matrix_id,
                            "worker_id": worker_id,
                            "execution_id": execution_id,
                            "testcase_id": testcase.id,
                            "browser": browser,
                            "attempt": attempt,
                            "max_retries": retries,
                            "previous_error": last_error_message,
                        }
                        await broadcast_execution_event(
                            execution_id=execution_id,
                            event_type="retry_attempt_started",
                            data=retry_event_data,
                        )
                        await broadcast_matrix_event(
                            matrix_id=matrix_id,
                            event_type="worker_retry_started",
                            data=retry_event_data,
                        )

                    # Strict context & artifact isolation: dedicated directory per matrix, browser, worker and attempt
                    ts_str = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
                    output_dir = tc_file.parent / "replay_runs" / f"{matrix_id}_{browser}_{worker_id}_att{attempt}_{ts_str}"
                    output_dir.mkdir(parents=True, exist_ok=True)
                    last_output_dir = output_dir

                    async def _step_callback(step_res: StepResult, step_num: int, tot_steps: int) -> None:
                        curr_step = next((s for s in testcase.steps if s.number == step_num), None)
                        action_type = curr_step.action_type if curr_step else None
                        screenshot = (
                            str(step_res.screenshot)
                            if getattr(step_res, "screenshot", None)
                            else (str(getattr(step_res, "screenshot_path")) if getattr(step_res, "screenshot_path", None) else None)
                        )

                        assertions_data = []
                        for a in getattr(step_res, "assertions", []):
                            assertions_data.append(
                                {
                                    "kind": getattr(getattr(a, "assertion", None), "kind", ""),
                                    "target": getattr(getattr(a, "assertion", None), "target", None),
                                    "expected": str(a.assertion.expected)
                                    if getattr(getattr(a, "assertion", None), "expected", None) is not None
                                    else None,
                                    "passed": bool(getattr(a, "passed", False)),
                                    "actual": str(a.actual) if getattr(a, "actual", None) is not None else None,
                                    "message": getattr(a, "message", ""),
                                }
                            )

                        log_execution_step(
                            execution_id=execution_id,
                            step_number=step_num,
                            action_type=action_type,
                            status=step_res.status,
                            duration_ms=step_res.duration_ms,
                            selector_used=step_res.selector_used,
                            healed_from=step_res.healed_from,
                            error=step_res.error,
                            screenshot_path=screenshot,
                            visual_diff=step_res.visual_diff.model_dump(mode="json")
                            if step_res.visual_diff
                            else None,
                            assertions=assertions_data,
                        )

                        prefix = f"[{worker_id}][{browser}][Att {attempt}] " if total_attempts > 1 else f"[{worker_id}][{browser}] "
                        log_entry = f"{prefix}Step {step_num}/{tot_steps} [{action_type}]: {step_res.status.upper()} ({step_res.duration_ms:.1f}ms)"
                        if step_res.healed_from:
                            log_entry += f" [HEALED from '{step_res.healed_from}']"
                        if step_res.error:
                            log_entry += f" - Error: {step_res.error}"
                        for ad in assertions_data:
                            ast_status = "PASS" if ad["passed"] else "FAIL"
                            log_entry += f" | Assert [{ad['kind']}]: {ast_status}"
                        overall_logs.append(log_entry)

                        step_data = {
                            "matrix_id": matrix_id,
                            "worker_id": worker_id,
                            "execution_id": execution_id,
                            "testcase_id": testcase.id,
                            "browser": browser,
                            "attempt": attempt,
                            "step_number": step_num,
                            "total_steps": tot_steps,
                            "action_type": action_type,
                            "status": step_res.status,
                            "duration_ms": step_res.duration_ms,
                            "selector_used": step_res.selector_used,
                            "healed_from": step_res.healed_from,
                            "error": step_res.error,
                            "screenshot_path": screenshot,
                            "assertions": assertions_data,
                            "log": log_entry,
                        }
                        await broadcast_execution_event(
                            execution_id=execution_id,
                            event_type="step_progress",
                            data=step_data,
                        )
                        await broadcast_matrix_event(
                            matrix_id=matrix_id,
                            event_type="worker_step_progress",
                            data=step_data,
                        )

                    att_start = datetime.now()
                    try:
                        engine = ReplayEngine(
                            testcase=testcase,
                            browser_type=browser,
                            headless=not headed,
                            heal=heal,
                            assertions_enabled=assertions,
                            visual_diff=visual_diff,
                            diff_threshold=diff_threshold,
                            output_dir=output_dir,
                            testcase_dir=tc_file.parent,
                            step_callback=_step_callback,
                            browser_pool=self.browser_pool,
                        )
                        replay_res: ReplayResult = await engine.run()
                        att_finish = datetime.now()
                        att_duration = (att_finish - att_start).total_seconds() * 1000.0

                        passed_count = sum(1 for s in replay_res.steps if s.status == "passed")
                        failed_count = sum(1 for s in replay_res.steps if s.status in ("failed", "error"))
                        total_steps = len(replay_res.steps)
                        exit_code = replay_res.exit_code

                        first_err = next((s.error for s in replay_res.steps if s.error), None)
                        first_f_step = next((s.number for s in replay_res.steps if s.status in ("failed", "error")), None)
                        first_f_sel = next((s.selector_used for s in replay_res.steps if s.status in ("failed", "error")), None)
                        if first_f_sel is None and first_f_step is not None:
                            target_step = next((s for s in testcase.steps if s.number == first_f_step), None)
                            if target_step and target_step.element:
                                first_f_sel = target_step.element.selector

                        if first_err:
                            last_error_message = first_err
                        if first_f_step is not None:
                            last_failure_step = first_f_step
                        if first_f_sel is not None:
                            last_failure_selector = first_f_sel

                        env_err = is_browser_env_error(first_err)
                        if env_err and "browser binary missing" not in (first_err or "").lower():
                            first_err = f"Browser binary missing for '{browser}': Please run 'playwright install {browser}' ({first_err})"
                            last_error_message = first_err

                        att_status = "passed" if replay_res.status == "passed" else ("error" if env_err else "failed")
                        att_startup_ms = getattr(replay_res, "browser_startup_ms", 0.0)
                        att_exec_ms = getattr(replay_res, "execution_duration_ms", 0.0)
                        att_teardown_ms = getattr(replay_res, "teardown_ms", 0.0)
                        att_art_bytes = get_directory_size_bytes(output_dir)
                        att_mem_mb = get_memory_rss_mb()

                        record_execution_attempt(
                            execution_id=execution_id,
                            attempt_number=attempt,
                            status=att_status,
                            duration_ms=att_duration,
                            error_message=first_err,
                            failed_step=first_f_step,
                            failed_selector=first_f_sel,
                            report_path=str(output_dir),
                            browser_startup_ms=att_startup_ms,
                            execution_duration_ms=att_exec_ms,
                            teardown_ms=att_teardown_ms,
                            memory_rss_mb=att_mem_mb,
                            artifact_size_bytes=att_art_bytes,
                        )
                        attempt_history.append({
                            "attempt_number": attempt,
                            "status": att_status,
                            "duration_ms": att_duration,
                            "error_message": first_err,
                            "failed_step": first_f_step,
                            "failed_selector": first_f_sel,
                            "report_path": str(output_dir),
                            "browser_startup_ms": att_startup_ms,
                            "execution_duration_ms": att_exec_ms,
                            "teardown_ms": att_teardown_ms,
                            "memory_rss_mb": att_mem_mb,
                            "artifact_size_bytes": att_art_bytes,
                        })

                        if replay_res.status == "passed":
                            final_status = "passed" if attempt == 1 else "flaky"
                            break
                        elif env_err:
                            final_status = "error"
                            break
                        else:
                            if attempt < total_attempts:
                                await asyncio.sleep(0.2)
                                continue
                            else:
                                final_status = "failed"
                                break

                    except asyncio.CancelledError:
                        att_finish = datetime.now()
                        att_duration = (att_finish - att_start).total_seconds() * 1000.0
                        att_art_bytes = get_directory_size_bytes(output_dir)
                        att_mem_mb = get_memory_rss_mb()
                        record_execution_attempt(
                            execution_id=execution_id,
                            attempt_number=attempt,
                            status="cancelled",
                            duration_ms=att_duration,
                            error_message="Execution cancelled.",
                            report_path=str(output_dir),
                            browser_startup_ms=0.0,
                            execution_duration_ms=att_duration,
                            teardown_ms=0.0,
                            memory_rss_mb=att_mem_mb,
                            artifact_size_bytes=att_art_bytes,
                        )
                        attempt_history.append({
                            "attempt_number": attempt,
                            "status": "cancelled",
                            "duration_ms": att_duration,
                            "error_message": "Execution cancelled.",
                            "report_path": str(output_dir),
                            "browser_startup_ms": 0.0,
                            "execution_duration_ms": att_duration,
                            "teardown_ms": 0.0,
                            "memory_rss_mb": att_mem_mb,
                            "artifact_size_bytes": att_art_bytes,
                        })
                        final_status = "cancelled"
                        raise
                    except Exception as exc:
                        att_finish = datetime.now()
                        att_duration = (att_finish - att_start).total_seconds() * 1000.0
                        att_art_bytes = get_directory_size_bytes(output_dir)
                        att_mem_mb = get_memory_rss_mb()
                        err_str = str(exc)
                        last_error_message = err_str
                        env_err = is_browser_env_error(err_str)
                        if env_err and "browser binary missing" not in err_str.lower():
                            err_str = f"Browser binary missing for '{browser}': Please run 'playwright install {browser}' ({err_str})"
                            last_error_message = err_str

                        att_status = "error"
                        record_execution_attempt(
                            execution_id=execution_id,
                            attempt_number=attempt,
                            status=att_status,
                            duration_ms=att_duration,
                            error_message=err_str,
                            report_path=str(output_dir),
                            browser_startup_ms=0.0,
                            execution_duration_ms=att_duration,
                            teardown_ms=0.0,
                            memory_rss_mb=att_mem_mb,
                            artifact_size_bytes=att_art_bytes,
                        )
                        attempt_history.append({
                            "attempt_number": attempt,
                            "status": att_status,
                            "duration_ms": att_duration,
                            "error_message": err_str,
                            "report_path": str(output_dir),
                            "browser_startup_ms": 0.0,
                            "execution_duration_ms": att_duration,
                            "teardown_ms": 0.0,
                            "memory_rss_mb": att_mem_mb,
                            "artifact_size_bytes": att_art_bytes,
                        })

                        if env_err or attempt >= total_attempts:
                            final_status = att_status
                            break
                        else:
                            await asyncio.sleep(0.2)
                            continue

                finish_time = datetime.now()
                duration_ms = (finish_time - overall_start_time).total_seconds() * 1000.0
                total_art_bytes = sum(int(att.get("artifact_size_bytes") or 0) for att in attempt_history)
                total_startup_ms = sum(float(att.get("browser_startup_ms") or 0.0) for att in attempt_history)
                total_exec_ms = sum(float(att.get("execution_duration_ms") or 0.0) for att in attempt_history)
                total_teardown_ms = sum(float(att.get("teardown_ms") or 0.0) for att in attempt_history)
                curr_mem_mb = get_memory_rss_mb()
                curr_cpu_pct = get_cpu_percent()
                curr_load_avg = get_load_average()

                matrix_ctx.setdefault("run_metrics", []).append({
                    "queue_wait_ms": queue_wait_ms,
                    "browser_startup_ms": total_startup_ms,
                    "artifact_size_bytes": total_art_bytes,
                })

                if final_status == "passed":
                    matrix_ctx["passed_executions"] += 1
                elif final_status == "flaky":
                    matrix_ctx["passed_executions"] += 1
                    matrix_ctx["flaky_executions"] += 1
                elif final_status == "cancelled":
                    matrix_ctx["cancelled_executions"] += 1
                else:
                    matrix_ctx["failed_executions"] += 1

                update_execution_run_status(
                    execution_id=execution_id,
                    status=final_status,
                    finished_at=finish_time.isoformat(),
                    duration_ms=duration_ms,
                    passed_steps=passed_count,
                    failed_steps=failed_count,
                    total_steps=total_steps,
                    exit_code=exit_code,
                    error_message=last_error_message,
                    report_path=str(last_output_dir) if last_output_dir else None,
                    logs=overall_logs,
                    worker_id=worker_id,
                    matrix_id=matrix_id,
                    attempt_count=len(attempt_history),
                    retry_history=attempt_history,
                    failure_step=last_failure_step,
                    failure_selector=last_failure_selector,
                    queue_wait_ms=queue_wait_ms,
                    browser_startup_ms=total_startup_ms,
                    execution_duration_ms=total_exec_ms,
                    teardown_ms=total_teardown_ms,
                    memory_rss_mb=curr_mem_mb,
                    cpu_percent=curr_cpu_pct,
                    load_average=curr_load_avg,
                    artifact_size_bytes=total_art_bytes,
                )

                # Apply configurable artifact retention policy
                self.artifact_manager.apply_execution_retention(
                    output_dir=last_output_dir,
                    status=final_status,
                    testcase_dir=tc_file.parent,
                )

                await broadcast_execution_event(
                    execution_id=execution_id,
                    event_type="execution_completed" if final_status in ("passed", "flaky") else "execution_failed",
                    data={
                        "status": final_status,
                        "duration_ms": duration_ms,
                        "passed_steps": passed_count,
                        "failed_steps": failed_count,
                        "total_steps": total_steps,
                        "exit_code": exit_code,
                        "logs": overall_logs,
                        "worker_id": worker_id,
                        "matrix_id": matrix_id,
                        "browser": browser,
                        "attempt_count": len(attempt_history),
                        "retry_history": attempt_history,
                        "queue_wait_ms": queue_wait_ms,
                        "browser_startup_ms": total_startup_ms,
                        "execution_duration_ms": total_exec_ms,
                        "teardown_ms": total_teardown_ms,
                        "memory_rss_mb": curr_mem_mb,
                        "cpu_percent": curr_cpu_pct,
                        "load_average": curr_load_avg,
                        "artifact_size_bytes": total_art_bytes,
                    },
                )
                await broadcast_matrix_event(
                    matrix_id=matrix_id,
                    event_type="worker_completed",
                    data={
                        "matrix_id": matrix_id,
                        "worker_id": worker_id,
                        "execution_id": execution_id,
                        "testcase_id": testcase.id,
                        "browser": browser,
                        "status": final_status,
                        "duration_ms": duration_ms,
                        "passed_steps": passed_count,
                        "failed_steps": failed_count,
                        "attempt_count": len(attempt_history),
                        "queue_wait_ms": queue_wait_ms,
                        "browser_startup_ms": total_startup_ms,
                        "artifact_size_bytes": total_art_bytes,
                    },
                )
            except asyncio.CancelledError:
                finish_time = datetime.now()
                duration_ms = (finish_time - overall_start_time).total_seconds() * 1000.0
                matrix_ctx["cancelled_executions"] += 1
                total_art_bytes = sum(int(att.get("artifact_size_bytes") or 0) for att in attempt_history)
                total_startup_ms = sum(float(att.get("browser_startup_ms") or 0.0) for att in attempt_history)
                total_exec_ms = sum(float(att.get("execution_duration_ms") or 0.0) for att in attempt_history)
                total_teardown_ms = sum(float(att.get("teardown_ms") or 0.0) for att in attempt_history)
                curr_mem_mb = get_memory_rss_mb()
                curr_cpu_pct = get_cpu_percent()
                curr_load_avg = get_load_average()

                update_execution_run_status(
                    execution_id=execution_id,
                    status="cancelled",
                    finished_at=finish_time.isoformat(),
                    duration_ms=duration_ms,
                    error_message="Matrix execution cancelled.",
                    worker_id=worker_id,
                    matrix_id=matrix_id,
                    attempt_count=len(attempt_history),
                    retry_history=attempt_history,
                    queue_wait_ms=queue_wait_ms,
                    browser_startup_ms=total_startup_ms,
                    execution_duration_ms=total_exec_ms,
                    teardown_ms=total_teardown_ms,
                    memory_rss_mb=curr_mem_mb,
                    cpu_percent=curr_cpu_pct,
                    load_average=curr_load_avg,
                    artifact_size_bytes=total_art_bytes,
                )
                raise
            except Exception as exc:
                logger.exception("Matrix worker %s failed on %s [%s]: %s", worker_id, testcase.id, browser, exc)
                finish_time = datetime.now()
                duration_ms = (finish_time - overall_start_time).total_seconds() * 1000.0
                matrix_ctx["failed_executions"] += 1
                raw_err = str(exc)
                env_err = is_browser_env_error(raw_err)
                if env_err and "browser binary missing" not in raw_err.lower():
                    err_msg = f"Browser binary missing for '{browser}': Please run 'playwright install {browser}' ({raw_err})"
                else:
                    err_msg = raw_err

                overall_logs.append(f"Worker Error: {err_msg}")
                total_art_bytes = sum(int(att.get("artifact_size_bytes") or 0) for att in attempt_history)
                total_startup_ms = sum(float(att.get("browser_startup_ms") or 0.0) for att in attempt_history)
                total_exec_ms = sum(float(att.get("execution_duration_ms") or 0.0) for att in attempt_history)
                total_teardown_ms = sum(float(att.get("teardown_ms") or 0.0) for att in attempt_history)
                curr_mem_mb = get_memory_rss_mb()
                curr_cpu_pct = get_cpu_percent()
                curr_load_avg = get_load_average()

                update_execution_run_status(
                    execution_id=execution_id,
                    status="error",
                    finished_at=finish_time.isoformat(),
                    duration_ms=duration_ms,
                    error_message=err_msg,
                    logs=overall_logs,
                    worker_id=worker_id,
                    matrix_id=matrix_id,
                    attempt_count=len(attempt_history),
                    retry_history=attempt_history,
                    queue_wait_ms=queue_wait_ms,
                    browser_startup_ms=total_startup_ms,
                    execution_duration_ms=total_exec_ms,
                    teardown_ms=total_teardown_ms,
                    memory_rss_mb=curr_mem_mb,
                    cpu_percent=curr_cpu_pct,
                    load_average=curr_load_avg,
                    artifact_size_bytes=total_art_bytes,
                )
                await broadcast_execution_event(
                    execution_id=execution_id,
                    event_type="execution_failed",
                    data={
                        "status": "error",
                        "error": err_msg,
                        "logs": overall_logs,
                        "worker_id": worker_id,
                        "matrix_id": matrix_id,
                        "browser": browser,
                    },
                )
                await broadcast_matrix_event(
                    matrix_id=matrix_id,
                    event_type="worker_completed",
                    data={
                        "matrix_id": matrix_id,
                        "worker_id": worker_id,
                        "execution_id": execution_id,
                        "testcase_id": testcase.id,
                        "browser": browser,
                        "status": "error",
                        "error": err_msg,
                    },
                )
            finally:
                matrix_ctx["running_keys"].discard(run_key)
                queue.task_done()
                completed_count = (
                    matrix_ctx["passed_executions"]
                    + matrix_ctx["failed_executions"]
                    + matrix_ctx["cancelled_executions"]
                )
                await broadcast_matrix_event(
                    matrix_id=matrix_id,
                    event_type="matrix_progress",
                    data={
                        "matrix_id": matrix_id,
                        "total_executions": matrix_ctx["total_executions"],
                        "completed_executions": completed_count,
                        "passed_executions": matrix_ctx["passed_executions"],
                        "failed_executions": matrix_ctx["failed_executions"],
                        "cancelled_executions": matrix_ctx["cancelled_executions"],
                        "flaky_executions": matrix_ctx.get("flaky_executions", 0),
                        "remaining_queue": queue.qsize(),
                    },
                )

    async def cancel_matrix_execution(self, matrix_id: str) -> bool:
        """Cancel a running cross-browser matrix execution and terminate active worker tasks."""
        matrix_ctx = self.active_matrices.get(matrix_id)
        now_iso = datetime.now().isoformat()
        cancelled = False

        if matrix_ctx:
            matrix_ctx["cancelled"] = True
            queue: asyncio.Queue = matrix_ctx["queue"]

            # Drain queued unstarted runs and mark them cancelled
            while not queue.empty():
                try:
                    item = queue.get_nowait()
                    run_record = item[3]
                    matrix_ctx["cancelled_executions"] += 1
                    update_execution_run_status(
                        execution_id=run_record["id"],
                        status="cancelled",
                        finished_at=now_iso,
                        error_message="Matrix execution cancelled before start.",
                        matrix_id=matrix_id,
                    )
                    queue.task_done()
                except asyncio.QueueEmpty:
                    break

            # Terminate active worker tasks
            for worker_id, w_task in list(matrix_ctx["active_worker_tasks"].items()):
                if not w_task.done():
                    w_task.cancel()
            cancelled = True

        task = self.active_tasks.get(matrix_id)
        if task and not task.done():
            task.cancel()
            cancelled = True

        matrix = get_execution_matrix(matrix_id)
        if matrix and matrix.get("status") in ("queued", "running", "cancelled"):
            cancelled = True
            update_execution_matrix(
                matrix_id=matrix_id,
                status="cancelled",
                finished_at=now_iso,
            )
            for r in matrix.get("runs", []):
                if r.get("status") in ("queued", "running"):
                    update_execution_run_status(
                        execution_id=r["id"],
                        status="cancelled",
                        finished_at=now_iso,
                        error_message="Matrix execution cancelled by user.",
                        matrix_id=matrix_id,
                    )

        if cancelled:
            update_execution_matrix(
                matrix_id=matrix_id,
                status="cancelled",
                finished_at=now_iso,
            )
            await broadcast_matrix_event(
                matrix_id=matrix_id,
                event_type="matrix_cancelled",
                data={
                    "matrix_id": matrix_id,
                    "status": "cancelled",
                    "cancelled_executions": matrix_ctx["cancelled_executions"] if matrix_ctx else 0,
                },
            )
            return True
        return False

    async def shutdown(self) -> None:
        """Gracefully cancel all active tasks and shut down the managed browser pool."""
        tasks_to_cancel = [t for t in self.active_tasks.values() if not t.done()]
        for t in tasks_to_cancel:
            t.cancel()
        if tasks_to_cancel:
            await asyncio.gather(*tasks_to_cancel, return_exceptions=True)
        self.active_tasks.clear()
        self.active_batches.clear()
        self.active_matrices.clear()
        await self.browser_pool.shutdown()


# Singleton orchestrator
orchestrator = ExecutionOrchestrator()
