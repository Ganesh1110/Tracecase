"""Axe-core accessibility auditing for replay and autonomous exploration."""

from __future__ import annotations

import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

Severity = Literal["critical", "serious", "moderate", "minor"]

SEVERITY_ORDER: dict[str, int] = {"minor": 0, "moderate": 1, "serious": 2, "critical": 3}
WCAG_TAGS = ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"]


class AccessibilityNode(BaseModel):
    """Single DOM node affected by an accessibility violation."""

    target: list[str] = Field(default_factory=list)
    html: str = ""
    failure_summary: str | None = None
    impact: str | None = None


class AccessibilityViolation(BaseModel):
    """One axe-core accessibility rule violation."""

    id: str
    impact: Severity = "moderate"
    description: str = ""
    help: str = ""
    help_url: str = ""
    tags: list[str] = Field(default_factory=list)
    wcag: list[str] = Field(default_factory=list)
    nodes: list[AccessibilityNode] = Field(default_factory=list)


class AccessibilityAudit(BaseModel):
    """Result of running axe-core against a page at a point in time."""

    url: str = ""
    timestamp: datetime = Field(default_factory=datetime.now)
    engine: str = "axe-core"
    engine_version: str | None = None
    violations: list[AccessibilityViolation] = Field(default_factory=list)
    passes: int = 0
    incomplete: int = 0
    inapplicable: int = 0
    severity_filter: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    step_number: int | None = None
    locale: str | None = None
    duration_ms: float = 0.0
    error: str | None = None

    @property
    def violation_count(self) -> int:
        return len(self.violations)

    def severity_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {"critical": 0, "serious": 0, "moderate": 0, "minor": 0}
        for violation in self.violations:
            counts[violation.impact] = counts.get(violation.impact, 0) + 1
        return counts


def _wcag_criteria(tags: list[str]) -> list[str]:
    return sorted({tag for tag in tags if tag.startswith("wcag")})


def filter_violations(
    violations: list[AccessibilityViolation],
    *,
    severities: list[str] | None = None,
    tags: list[str] | None = None,
    min_severity: str | None = None,
) -> list[AccessibilityViolation]:
    """Filter violations by severity and/or axe tags."""
    filtered = list(violations)
    if severities:
        wanted = {severity.lower() for severity in severities}
        filtered = [v for v in filtered if v.impact.lower() in wanted]
    if min_severity:
        threshold = SEVERITY_ORDER.get(min_severity.lower(), 0)
        filtered = [v for v in filtered if SEVERITY_ORDER.get(v.impact.lower(), 0) >= threshold]
    if tags:
        wanted_tags = {tag.lower() for tag in tags}
        filtered = [
            v for v in filtered if any(tag.lower() in wanted_tags for tag in v.tags)
        ]
    return filtered


def summarize_audits(audits: list[AccessibilityAudit]) -> dict[str, Any]:
    """Aggregate multiple audits into a run-level accessibility summary."""
    severity_totals: dict[str, int] = {"critical": 0, "serious": 0, "moderate": 0, "minor": 0}
    rule_counts: dict[str, int] = {}
    total_violations = 0
    node_violations = 0
    total_passes = 0
    total_incomplete = 0
    for audit in audits:
        total_passes += audit.passes
        total_incomplete += audit.incomplete
        for violation in audit.violations:
            total_violations += 1
            severity_totals[violation.impact] = severity_totals.get(violation.impact, 0) + 1
            rule_counts[violation.id] = rule_counts.get(violation.id, 0) + 1
            node_violations += max(1, len(violation.nodes))
    return {
        "audits": len(audits),
        "total_violations": total_violations,
        "node_violations": node_violations,
        "total_passes": total_passes,
        "total_incomplete": total_incomplete,
        "severity_counts": severity_totals,
        "rule_counts": rule_counts,
        "passed": total_violations == 0,
    }


def _default_axe_path() -> Path:
    return Path(__file__).resolve().parent / "vendor" / "axe.min.js"


class AxeCoreRunner:
    """Runs the vendored axe-core engine inside any Playwright page."""

    def __init__(self, script_path: str | Path | None = None) -> None:
        self.script_path = Path(script_path) if script_path else None
        self._script_cache: str | None = None

    def resolve_script_path(self) -> Path | None:
        env_path = os.environ.get("TRACECASE_AXE_SCRIPT")
        candidates = [
            self.script_path,
            Path(env_path) if env_path else None,
            _default_axe_path(),
        ]
        for candidate in candidates:
            if candidate and candidate.exists():
                return candidate
        return None

    def load_script(self) -> str | None:
        if self._script_cache is not None:
            return self._script_cache
        path = self.resolve_script_path()
        if not path:
            return None
        self._script_cache = path.read_text(encoding="utf-8")
        return self._script_cache

    async def ensure_injected(self, page: Any) -> bool:
        """Inject axe-core into the page if not already present."""
        try:
            present = await page.evaluate("() => typeof window.axe !== 'undefined'")
            if present:
                return True
        except Exception:
            pass
        script = self.load_script()
        if not script:
            return False
        try:
            await page.evaluate(script)
            return True
        except Exception:
            # Fall back to an explicit script tag for restrictive pages.
            try:
                await page.add_script_tag(content=script)
                return True
            except Exception:
                return False

    async def audit(
        self,
        page: Any,
        *,
        url: str | None = None,
        step_number: int | None = None,
        locale: str | None = None,
        severities: list[str] | None = None,
        min_severity: str | None = None,
        tags: list[str] | None = None,
        include: str | None = None,
        exclude: str | None = None,
        timeout_ms: int = 15000,
    ) -> AccessibilityAudit:
        """Run an axe-core audit on the current page state."""
        started = time.monotonic()
        page_url = url or str(getattr(page, "url", ""))
        audit_tags = list(tags) if tags else list(WCAG_TAGS)
        base = AccessibilityAudit(
            url=page_url,
            tags=audit_tags,
            severity_filter=list(severities or []),
            step_number=step_number,
            locale=locale,
        )

        injected = await self.ensure_injected(page)
        if not injected:
            base.error = "axe-core script not available"
            base.duration_ms = round((time.monotonic() - started) * 1000.0, 2)
            return base

        context: Any = None
        if include:
            context = {
                "include": [[include]],
                "exclude": [[exclude]] if exclude else [],
            }
        elif exclude:
            context = {"exclude": [[exclude]]}

        options: dict[str, Any] = {
            "runOnly": {"type": "tag", "values": audit_tags},
            "resultTypes": ["violations", "passes", "incomplete", "inapplicable"],
        }

        try:
            raw = await page.evaluate(
                """async ({ context, options }) => {
                    const results = await window.axe.run(context || document, options);
                    return {
                        version: (window.axe && window.axe.version) || null,
                        violations: results.violations || [],
                        passes: (results.passes || []).length,
                        incomplete: (results.incomplete || []).length,
                        inapplicable: (results.inapplicable || []).length,
                    };
                }""",
                {"context": context, "options": options},
            )
        except Exception as exc:
            base.error = f"axe-core execution failed: {exc}"
            base.duration_ms = round((time.monotonic() - started) * 1000.0, 2)
            return base

        violations: list[AccessibilityViolation] = []
        for item in raw.get("violations", []):
            tags_list = list(item.get("tags") or [])
            nodes = [
                AccessibilityNode(
                    target=[str(part) for part in (n.get("target") or [])]
                    if isinstance(n.get("target"), list)
                    else [str(n.get("target"))],
                    html=str(n.get("html") or ""),
                    failure_summary=n.get("failureSummary"),
                    impact=n.get("impact"),
                )
                for n in (item.get("nodes") or [])
            ]
            impact = str(item.get("impact") or "moderate").lower()
            if impact not in SEVERITY_ORDER:
                impact = "moderate"
            violations.append(
                AccessibilityViolation(
                    id=str(item.get("id") or "unknown"),
                    impact=impact,  # type: ignore[arg-type]
                    description=str(item.get("description") or ""),
                    help=str(item.get("help") or ""),
                    help_url=str(item.get("helpUrl") or ""),
                    tags=tags_list,
                    wcag=_wcag_criteria(tags_list),
                    nodes=nodes,
                )
            )

        violations = filter_violations(
            violations,
            severities=severities,
            min_severity=min_severity,
            tags=tags,
        )

        return AccessibilityAudit(
            url=page_url,
            engine="axe-core",
            engine_version=raw.get("version"),
            violations=violations,
            passes=int(raw.get("passes", 0)),
            incomplete=int(raw.get("incomplete", 0)),
            inapplicable=int(raw.get("inapplicable", 0)),
            severity_filter=list(severities or []),
            tags=audit_tags,
            step_number=step_number,
            locale=locale,
            duration_ms=round((time.monotonic() - started) * 1000.0, 2),
        )


_default_runner = AxeCoreRunner()


async def audit_page(page: Any, **kwargs: Any) -> AccessibilityAudit:
    """Convenience wrapper around the default AxeCoreRunner."""
    return await _default_runner.audit(page, **kwargs)
