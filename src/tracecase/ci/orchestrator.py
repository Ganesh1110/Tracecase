"""HyperExecute-style smart test sharding, retry policies, and matrix orchestration (Phase 3)."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

DEFAULT_DURATION_MS = 5000.0


class TestExecutionProfile(BaseModel):
    """Test case metadata used for duration-balanced shard packing."""

    testcase_id: str
    estimated_duration_ms: float = Field(default=DEFAULT_DURATION_MS, gt=0.0)
    priority: int = Field(default=0)
    tags: list[str] = Field(default_factory=list)


class ShardAssignment(BaseModel):
    """Single shard containing packed test cases and estimated wall-clock time."""

    shard_index: int
    testcase_ids: list[str] = Field(default_factory=list)
    estimated_duration_ms: float = 0.0


class ShardPlan(BaseModel):
    """Balanced shard allocation produced by Longest-Processing-Time-First (LPT)."""

    plan_id: str = Field(default_factory=lambda: f"shard_{uuid.uuid4().hex[:10]}")
    num_shards: int
    total_tests: int
    total_estimated_ms: float
    max_shard_ms: float
    min_shard_ms: float
    imbalance_ratio: float
    shards: list[ShardAssignment] = Field(default_factory=list)


class RetryPolicy(BaseModel):
    """Configurable retry behavior for transient execution failures."""

    max_retries: int = Field(default=1, ge=0, le=5)
    backoff_s: float = Field(default=0.1, ge=0.0, le=30.0)
    retry_on_statuses: set[str] = Field(default_factory=lambda: {"failed", "error", "timeout"})


class OrchestratedTestResult(BaseModel):
    """Outcome of executing a single testcase on a specific shard and browser."""

    testcase_id: str
    shard_index: int
    browser: str
    status: Literal["passed", "failed", "error", "timeout"]
    attempts: int = 1
    retries_used: int = 0
    duration_ms: float = 0.0
    error: str | None = None


class OrchestrationReport(BaseModel):
    """Aggregated report returned by ``MatrixOrchestrator``."""

    run_id: str = Field(default_factory=lambda: f"orch_{uuid.uuid4().hex[:10]}")
    started_at: str
    finished_at: str
    browsers: list[str]
    shard_plan: ShardPlan
    total_executions: int = 0
    passed: int = 0
    failed: int = 0
    errors: int = 0
    total_retries: int = 0
    wall_clock_ms: float = 0.0
    results: list[OrchestratedTestResult] = Field(default_factory=list)


def auto_split_shards(
    tests: list[str | TestExecutionProfile],
    *,
    num_shards: int = 2,
    historical_durations_ms: dict[str, float] | None = None,
) -> ShardPlan:
    """Pack tests into ``num_shards`` using greedy Longest-Processing-Time-First (LPT)."""
    if num_shards < 1:
        raise ValueError("num_shards must be >= 1.")
    durations = historical_durations_ms or {}
    profiles: list[TestExecutionProfile] = []
    for item in tests:
        if isinstance(item, TestExecutionProfile):
            profiles.append(item)
        else:
            est = float(durations.get(item, DEFAULT_DURATION_MS))
            profiles.append(
                TestExecutionProfile(
                    testcase_id=item,
                    estimated_duration_ms=est if est > 0 else DEFAULT_DURATION_MS,
                )
            )

    effective_shards = min(num_shards, max(1, len(profiles)))
    shards = [ShardAssignment(shard_index=i) for i in range(effective_shards)]

    # Sort descending by estimated duration (and priority tie-breaker)
    profiles.sort(key=lambda p: (p.estimated_duration_ms, p.priority), reverse=True)
    for prof in profiles:
        target = min(shards, key=lambda s: s.estimated_duration_ms)
        target.testcase_ids.append(prof.testcase_id)
        target.estimated_duration_ms = round(
            target.estimated_duration_ms + prof.estimated_duration_ms, 2
        )

    totals = [s.estimated_duration_ms for s in shards]
    max_ms = max(totals) if totals else 0.0
    min_ms = min(totals) if totals else 0.0
    imbalance = round(max_ms / min_ms, 3) if min_ms > 0 else (1.0 if max_ms == 0 else float("inf"))

    return ShardPlan(
        num_shards=effective_shards,
        total_tests=len(profiles),
        total_estimated_ms=round(sum(totals), 2),
        max_shard_ms=max_ms,
        min_shard_ms=min_ms,
        imbalance_ratio=imbalance,
        shards=shards,
    )


TestRunnerFn = Callable[[str, str], Awaitable[dict[str, Any]]]
LogEventFn = Callable[[str], Any]


class MatrixOrchestrator:
    """Fan-out execution engine across balanced shards and browser matrices with retry policy."""

    def __init__(
        self,
        runner: TestRunnerFn,
        *,
        retry_policy: RetryPolicy | None = None,
        log_callback: LogEventFn | None = None,
    ) -> None:
        self.runner = runner
        self.retry_policy = retry_policy or RetryPolicy()
        self.log_callback = log_callback

    def _log(self, msg: str) -> None:
        if self.log_callback is not None:
            self.log_callback(msg)

    async def _run_with_retry(
        self,
        testcase_id: str,
        shard_index: int,
        browser: str,
    ) -> OrchestratedTestResult:
        attempts = 0
        last_status: Literal["passed", "failed", "error", "timeout"] = "error"
        last_error: str | None = None
        t0 = time.perf_counter()

        for attempt in range(1, self.retry_policy.max_retries + 2):
            attempts = attempt
            self._log(f"[shard {shard_index}][{browser}] {testcase_id} attempt {attempt}")
            try:
                out = await self.runner(testcase_id, browser)
                raw_status = str(out.get("status", "failed")).lower()
                if raw_status == "passed":
                    last_status = "passed"
                    last_error = None
                    break
                last_status = (
                    raw_status
                    if raw_status in ("failed", "error", "timeout")
                    else "failed"
                )
                last_error = str(out.get("error") or "") or None
            except TimeoutError as exc:
                last_status = "timeout"
                last_error = str(exc)
            except Exception as exc:
                last_status = "error"
                last_error = str(exc)

            if (
                attempt <= self.retry_policy.max_retries
                and last_status in self.retry_policy.retry_on_statuses
            ):
                if self.retry_policy.backoff_s > 0:
                    await asyncio.sleep(self.retry_policy.backoff_s * attempt)
                continue
            break

        return OrchestratedTestResult(
            testcase_id=testcase_id,
            shard_index=shard_index,
            browser=browser,
            status=last_status,
            attempts=attempts,
            retries_used=max(0, attempts - 1),
            duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            error=last_error,
        )

    async def run(
        self,
        tests: list[str | TestExecutionProfile],
        *,
        browsers: list[str] | None = None,
        num_shards: int = 2,
        historical_durations_ms: dict[str, float] | None = None,
        max_concurrency: int = 4,
    ) -> OrchestrationReport:
        """Execute tests across balanced shards and browser matrix concurrently."""
        started_at = datetime.now().isoformat()
        t0 = time.perf_counter()
        target_browsers = browsers or ["chromium"]
        plan = auto_split_shards(
            tests,
            num_shards=num_shards,
            historical_durations_ms=historical_durations_ms,
        )
        sem = asyncio.Semaphore(max(1, max_concurrency))

        async def _bounded(tc_id: str, shard_idx: int, browser: str) -> OrchestratedTestResult:
            async with sem:
                return await self._run_with_retry(tc_id, shard_idx, browser)

        coros = [
            _bounded(tc_id, shard.shard_index, browser)
            for shard in plan.shards
            for tc_id in shard.testcase_ids
            for browser in target_browsers
        ]
        results = await asyncio.gather(*coros) if coros else []

        passed = sum(1 for r in results if r.status == "passed")
        failed = sum(1 for r in results if r.status == "failed")
        errors = sum(1 for r in results if r.status in ("error", "timeout"))
        total_retries = sum(r.retries_used for r in results)

        return OrchestrationReport(
            started_at=started_at,
            finished_at=datetime.now().isoformat(),
            browsers=target_browsers,
            shard_plan=plan,
            total_executions=len(results),
            passed=passed,
            failed=failed,
            errors=errors,
            total_retries=total_retries,
            wall_clock_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            results=list(results),
        )
