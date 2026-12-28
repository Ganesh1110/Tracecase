"""Unified UI -> API -> Database -> UI journey execution engine (Phase 6)."""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any, Literal

import httpx
from pydantic import BaseModel, Field

from tracecase.agent.engines.api_engine import APIRequestSpec, execute_api_spec, interpolate_vars
from tracecase.agent.engines.db_engine import DBEngineType, get_database_adapter

UIStepHandler = Callable[[dict[str, Any], dict[str, Any]], Awaitable[dict[str, Any]]]


class JourneyStep(BaseModel):
    """Single step in a unified cross-layer QA journey."""

    name: str
    kind: Literal["ui", "api", "db"]
    config: dict[str, Any] = Field(default_factory=dict)


class JourneyStepResult(BaseModel):
    name: str
    kind: Literal["ui", "api", "db"]
    status: Literal["passed", "failed", "error"]
    latency_ms: float = 0.0
    output: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None


class UnifiedJourneyResult(BaseModel):
    journey_name: str
    status: Literal["passed", "failed"]
    started_at: str
    finished_at: str
    total_steps: int
    passed_steps: int
    failed_steps: int
    variables: dict[str, Any] = Field(default_factory=dict)
    steps: list[JourneyStepResult] = Field(default_factory=list)


class UnifiedJourneyRunner:
    """Execute chained UI, API, and read-only DB assertions with shared state."""

    def __init__(
        self,
        *,
        ui_handler: UIStepHandler | None = None,
        api_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.ui_handler = ui_handler
        self.api_transport = api_transport

    async def run(
        self,
        journey_name: str,
        steps: list[JourneyStep],
        *,
        initial_variables: dict[str, Any] | None = None,
        stop_on_failure: bool = True,
    ) -> UnifiedJourneyResult:
        started_at = datetime.now().isoformat()
        variables: dict[str, Any] = dict(initial_variables or {})
        results: list[JourneyStepResult] = []
        passed = 0
        failed = 0

        for step in steps:
            t0 = time.perf_counter()
            if step.kind == "ui":
                if self.ui_handler is None:
                    res = JourneyStepResult(
                        name=step.name,
                        kind="ui",
                        status="error",
                        error="No UI execution handler attached to UnifiedJourneyRunner.",
                    )
                else:
                    try:
                        cfg = interpolate_vars(step.config, variables)
                        out = await self.ui_handler(cfg, variables)
                        # Fail closed: require explicit passed=True from UI handler
                        ok = isinstance(out, dict) and out.get("passed") is True
                        res = JourneyStepResult(
                            name=step.name,
                            kind="ui",
                            status="passed" if ok else "failed",
                            latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                            output=out if isinstance(out, dict) else {"result": out},
                            error=(
                                out.get("error")
                                if isinstance(out, dict) and out.get("error")
                                else (None if ok else "UI handler did not report explicit passed=True.")
                            ),
                        )
                    except Exception as exc:
                        res = JourneyStepResult(
                            name=step.name,
                            kind="ui",
                            status="error",
                            latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                            error=str(exc),
                        )
            elif step.kind == "api":
                try:
                    spec = APIRequestSpec.model_validate(step.config)
                    api_res = await execute_api_spec(
                        spec,
                        variables=variables,
                        transport=self.api_transport,
                    )
                    res = JourneyStepResult(
                        name=step.name,
                        kind="api",
                        status="passed" if api_res.passed else "failed",
                        latency_ms=api_res.latency_ms,
                        output=api_res.model_dump(mode="json"),
                        error="; ".join(api_res.failures) if api_res.failures else api_res.error,
                    )
                except Exception as exc:
                    res = JourneyStepResult(
                        name=step.name,
                        kind="api",
                        status="error",
                        latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                        error=str(exc),
                    )
            else:
                try:
                    engine: DBEngineType = step.config.get("engine", "sqlite")
                    adapter = get_database_adapter(engine)
                    sql = str(interpolate_vars(step.config["sql"], variables))
                    uri = str(interpolate_vars(step.config["connection_uri"], variables))
                    db_res = adapter.execute_assertion(
                        uri,
                        sql,
                        max_rows=int(step.config.get("max_rows", 20)),
                        expected_min_rows=step.config.get("expected_min_rows"),
                        expected_max_rows=step.config.get("expected_max_rows"),
                    )
                    res = JourneyStepResult(
                        name=step.name,
                        kind="db",
                        status="passed" if db_res.status == "passed" else "failed",
                        latency_ms=db_res.latency_ms,
                        output=db_res.model_dump(mode="json"),
                        error=db_res.error,
                    )
                except Exception as exc:
                    res = JourneyStepResult(
                        name=step.name,
                        kind="db",
                        status="error",
                        latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                        error=str(exc),
                    )

            results.append(res)
            if res.status == "passed":
                passed += 1
            else:
                failed += 1
                if stop_on_failure:
                    break

        return UnifiedJourneyResult(
            journey_name=journey_name,
            status="passed" if failed == 0 else "failed",
            started_at=started_at,
            finished_at=datetime.now().isoformat(),
            total_steps=len(results),
            passed_steps=passed,
            failed_steps=failed,
            variables=variables,
            steps=results,
        )
