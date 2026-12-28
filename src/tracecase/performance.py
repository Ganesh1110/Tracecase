"""Web Vitals and Lighthouse-style page performance collection and budgets."""

from __future__ import annotations

import time
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field

PERFORMANCE_INIT_SCRIPT = r"""
(() => {
  if (window.__tracecasePerfInstalled) return;
  window.__tracecasePerfInstalled = true;
  const state = {
    lcp: 0,
    cls: 0,
    fcp: 0,
    firstInput: 0,
    eventDurations: [],
    shifts: 0,
    lcpElement: null,
  };
  window.__tracecasePerfState = state;

  try {
    new PerformanceObserver((list) => {
      for (const entry of list.getEntries()) {
        if (entry.startTime > state.lcp) {
          state.lcp = entry.startTime;
          state.lcpElement = entry.element ? entry.element.tagName : null;
        }
      }
    }).observe({ type: 'largest-contentful-paint', buffered: true });
  } catch (e) {}

  try {
    new PerformanceObserver((list) => {
      for (const entry of list.getEntries()) {
        if (!entry.hadRecentInput) {
          state.cls += entry.value;
          state.shifts += 1;
        }
      }
    }).observe({ type: 'layout-shift', buffered: true });
  } catch (e) {}

  try {
    new PerformanceObserver((list) => {
      for (const entry of list.getEntries()) {
        if (typeof entry.startTime === 'number' && entry.startTime > 0) {
          state.fcp = Math.max(state.fcp, entry.startTime);
        }
      }
    }).observe({ type: 'paint', buffered: true });
  } catch (e) {}

  try {
    new PerformanceObserver((list) => {
      for (const entry of list.getEntries()) {
        const duration = entry.duration || 0;
        if (entry.interactionId) {
          state.eventDurations.push(duration);
        } else if (!state.firstInput) {
          state.firstInput = duration;
        }
      }
    }).observe({ type: 'event', buffered: true, durationThreshold: 16 });
  } catch (e) {}

  try {
    new PerformanceObserver((list) => {
      for (const entry of list.getEntries()) {
        if (!state.firstInput) state.firstInput = entry.processingStart - entry.startTime;
      }
    }).observe({ type: 'first-input', buffered: true });
  } catch (e) {}
})();
"""

_COLLECT_JS = r"""
() => {
  const state = window.__tracecasePerfState || {};
  const navEntry = performance.getEntriesByType('navigation')[0] || null;
  const paints = performance.getEntriesByType('paint') || [];
  let fcp = state.fcp || 0;
  for (const paint of paints) {
    if (paint.name === 'first-contentful-paint') {
      fcp = Math.max(fcp, paint.startTime || 0);
    }
  }

  let inp = 0;
  const durations = Array.isArray(state.eventDurations) ? state.eventDurations.slice() : [];
  if (durations.length) {
    durations.sort((a, b) => a - b);
    const idx = Math.min(durations.length - 1, Math.ceil(durations.length * 0.98) - 1);
    inp = durations[Math.max(0, idx)] || 0;
  } else if (state.firstInput) {
    inp = state.firstInput;
  }

  const resources = (performance.getEntriesByType('resource') || []).map((r) => ({
    name: r.name,
    initiator_type: r.initiatorType || '',
    start_time_ms: r.startTime || 0,
    duration_ms: r.duration || 0,
    transfer_size_bytes: r.transferSize || 0,
    encoded_body_size_bytes: r.encodedBodySize || 0,
    decoded_body_size_bytes: r.decodedBodySize || 0,
    protocol: r.nextHopProtocol || '',
  }));

  let totalTransfer = 0;
  let totalDuration = 0;
  for (const r of resources) {
    totalTransfer += r.transfer_size_bytes || 0;
    totalDuration += r.duration_ms || 0;
  }

  const nav = navEntry || {};
  const ttfb = nav.responseStart || 0;
  const domContentLoaded = nav.domContentLoadedEventEnd || 0;
  const loadEvent = nav.loadEventEnd || 0;

  return {
    url: location.href,
    lcp_ms: state.lcp || 0,
    cls: state.cls || 0,
    inp_ms: inp,
    ttfb_ms: ttfb,
    fcp_ms: fcp,
    dom_content_loaded_ms: domContentLoaded,
    load_event_ms: loadEvent,
    request_start_ms: nav.requestStart || 0,
    response_end_ms: nav.responseEnd || 0,
    navigation_transfer_size_bytes: nav.transferSize || 0,
    resource_count: resources.length,
    total_transfer_size_bytes: totalTransfer,
    total_resource_duration_ms: totalDuration,
    resources,
    lcp_element: state.lcpElement || null,
  };
}
"""


class ResourceTiming(BaseModel):
    """Performance resource timing entry."""

    name: str
    initiator_type: str = ""
    start_time_ms: float = 0.0
    duration_ms: float = 0.0
    transfer_size_bytes: int = 0
    encoded_body_size_bytes: int = 0
    decoded_body_size_bytes: int = 0
    protocol: str = ""


class WebVitalsMetrics(BaseModel):
    """Web Vitals and page-load metrics for a page or replay step."""

    url: str = ""
    captured_at: datetime = Field(default_factory=datetime.now)
    lcp_ms: float = 0.0
    cls: float = 0.0
    inp_ms: float = 0.0
    ttfb_ms: float = 0.0
    fcp_ms: float = 0.0
    dom_content_loaded_ms: float = 0.0
    load_event_ms: float = 0.0
    request_start_ms: float = 0.0
    response_end_ms: float = 0.0
    navigation_transfer_size_bytes: int = 0
    resource_count: int = 0
    total_transfer_size_bytes: int = 0
    total_resource_duration_ms: float = 0.0
    resources: list[ResourceTiming] = Field(default_factory=list)
    lcp_element: str | None = None
    collection_duration_ms: float = 0.0
    step_number: int | None = None


class PerformanceBudget(BaseModel):
    """Page-load performance budgets."""

    lcp_ms: float | None = None
    cls: float | None = None
    inp_ms: float | None = None
    ttfb_ms: float | None = None
    fcp_ms: float | None = None
    dom_content_loaded_ms: float | None = None
    load_event_ms: float | None = None
    max_resource_count: int | None = None
    max_transfer_bytes: int | None = None


class PerformanceBudgetCheck(BaseModel):
    """Single budget comparison."""

    metric: str
    actual: float | int
    budget: float | int
    unit: str
    passed: bool
    message: str = ""


class PerformanceBudgetResult(BaseModel):
    """Outcome of evaluating Web Vitals against a budget."""

    passed: bool = True
    checks: list[PerformanceBudgetCheck] = Field(default_factory=list)
    breaches: list[PerformanceBudgetCheck] = Field(default_factory=list)


def evaluate_budget(
    metrics: WebVitalsMetrics, budget: PerformanceBudget | None
) -> PerformanceBudgetResult:
    """Compare collected metrics against configured budgets."""
    if budget is None:
        return PerformanceBudgetResult(passed=True)
    limits: list[tuple[str, float | int | None, float | int, str]] = [
        ("lcp_ms", budget.lcp_ms, metrics.lcp_ms, "ms"),
        ("cls", budget.cls, metrics.cls, ""),
        ("inp_ms", budget.inp_ms, metrics.inp_ms, "ms"),
        ("ttfb_ms", budget.ttfb_ms, metrics.ttfb_ms, "ms"),
        ("fcp_ms", budget.fcp_ms, metrics.fcp_ms, "ms"),
        (
            "dom_content_loaded_ms",
            budget.dom_content_loaded_ms,
            metrics.dom_content_loaded_ms,
            "ms",
        ),
        ("load_event_ms", budget.load_event_ms, metrics.load_event_ms, "ms"),
        ("max_resource_count", budget.max_resource_count, metrics.resource_count, "requests"),
        (
            "max_transfer_bytes",
            budget.max_transfer_bytes,
            metrics.total_transfer_size_bytes,
            "bytes",
        ),
    ]
    checks: list[PerformanceBudgetCheck] = []
    for metric, limit, actual, unit in limits:
        if limit is None:
            continue
        passed = actual <= limit
        checks.append(
            PerformanceBudgetCheck(
                metric=metric,
                actual=actual,
                budget=limit,
                unit=unit,
                passed=passed,
                message=f"{metric} {'within' if passed else 'exceeds'} budget"
                f" ({actual}{unit} vs {limit}{unit})",
            )
        )
    breaches = [check for check in checks if not check.passed]
    return PerformanceBudgetResult(passed=not breaches, checks=checks, breaches=breaches)


def budget_from_thresholds(
    *,
    lcp_ms: float | None = None,
    cls: float | None = None,
    inp_ms: float | None = None,
    ttfb_ms: float | None = None,
    fcp_ms: float | None = None,
    dom_content_loaded_ms: float | None = None,
    load_event_ms: float | None = None,
    max_resource_count: int | None = None,
    max_transfer_bytes: int | None = None,
) -> PerformanceBudget | None:
    """Create a PerformanceBudget if any threshold was supplied."""
    payload = {
        key: value
        for key, value in {
            "lcp_ms": lcp_ms,
            "cls": cls,
            "inp_ms": inp_ms,
            "ttfb_ms": ttfb_ms,
            "fcp_ms": fcp_ms,
            "dom_content_loaded_ms": dom_content_loaded_ms,
            "load_event_ms": load_event_ms,
            "max_resource_count": max_resource_count,
            "max_transfer_bytes": max_transfer_bytes,
        }.items()
        if value is not None
    }
    return PerformanceBudget.model_validate(payload) if payload else None


class PerformanceCollector:
    """Collects Web Vitals and resource timings from Playwright pages."""

    def __init__(self, budget: PerformanceBudget | None = None) -> None:
        self.budget = budget

    async def attach(self, context: Any) -> None:
        """Install collection instrumentation for all pages in a context."""
        try:
            await context.add_init_script(PERFORMANCE_INIT_SCRIPT)
        except Exception:
            pass

    async def attach_page(self, page: Any) -> None:
        """Install collection instrumentation on an existing page."""
        try:
            await page.add_init_script(PERFORMANCE_INIT_SCRIPT)
        except Exception:
            pass
        try:
            await page.evaluate(PERFORMANCE_INIT_SCRIPT)
        except Exception:
            pass

    async def collect(
        self, page: Any, *, step_number: int | None = None
    ) -> WebVitalsMetrics:
        """Collect current Web Vitals and resource timings from a page."""
        started = time.monotonic()
        try:
            await page.evaluate(PERFORMANCE_INIT_SCRIPT)
        except Exception:
            pass
        try:
            raw = await page.evaluate(_COLLECT_JS)
        except Exception:
            raw = {"url": str(getattr(page, "url", ""))}

        resources = [ResourceTiming.model_validate(item) for item in raw.get("resources", [])]
        return WebVitalsMetrics(
            url=str(raw.get("url") or ""),
            lcp_ms=round(float(raw.get("lcp_ms", 0.0) or 0.0), 2),
            cls=round(float(raw.get("cls", 0.0) or 0.0), 4),
            inp_ms=round(float(raw.get("inp_ms", 0.0) or 0.0), 2),
            ttfb_ms=round(float(raw.get("ttfb_ms", 0.0) or 0.0), 2),
            fcp_ms=round(float(raw.get("fcp_ms", 0.0) or 0.0), 2),
            dom_content_loaded_ms=round(float(raw.get("dom_content_loaded_ms", 0.0) or 0.0), 2),
            load_event_ms=round(float(raw.get("load_event_ms", 0.0) or 0.0), 2),
            request_start_ms=round(float(raw.get("request_start_ms", 0.0) or 0.0), 2),
            response_end_ms=round(float(raw.get("response_end_ms", 0.0) or 0.0), 2),
            navigation_transfer_size_bytes=int(raw.get("navigation_transfer_size_bytes", 0) or 0),
            resource_count=int(raw.get("resource_count", len(resources)) or 0),
            total_transfer_size_bytes=int(raw.get("total_transfer_size_bytes", 0) or 0),
            total_resource_duration_ms=round(
                float(raw.get("total_resource_duration_ms", 0.0) or 0.0), 2
            ),
            resources=resources,
            lcp_element=raw.get("lcp_element"),
            collection_duration_ms=round((time.monotonic() - started) * 1000.0, 2),
            step_number=step_number,
        )


async def install_performance_collector(context: Any) -> None:
    """Install Web Vitals observers into a browser context."""
    await PerformanceCollector().attach(context)


async def collect_web_vitals(
    page: Any, *, step_number: int | None = None
) -> WebVitalsMetrics:
    """Collect Web Vitals from a page without requiring pre-installation."""
    return await PerformanceCollector().collect(page, step_number=step_number)
