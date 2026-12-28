"""Intelligent Healing, Semantic Locator Scoring, and Auditable Repair History (Phase 7).

Builds on ``tracecase.replay.healing`` and ``tracecase.ai.failure_analyst``.
Safety invariant: a test is NEVER marked passed merely because a repair was proposed
or applied — every repair must be independently validated and remains reversible.
"""

from __future__ import annotations

import json
import tempfile
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from tracecase.ai.failure_analyst import FailureAnalysisResult, analyze_failure_heuristics
from tracecase.models import ElementInfo
from tracecase.replay.healing import candidate_selectors

RepairKind = Literal["selector_update", "assertion_update", "wait_adjustment", "none"]
ValidationStatus = Literal["pending", "validated_pass", "validated_fail", "rejected"]
ApprovalStatus = Literal["pending", "approved", "rejected"]


class ScoredLocatorCandidate(BaseModel):
    """Semantic locator candidate with deterministic resilience score."""

    selector: str
    strategy: str
    score: float = Field(ge=0.0, le=1.0)
    reasons: list[str] = Field(default_factory=list)


def _classify_and_score_selector(selector: str, original_selector: str | None) -> ScoredLocatorCandidate:
    reasons: list[str] = []
    if selector.startswith("[data-testid="):
        strategy, score = "data-testid", 0.98
        reasons.append("Explicit test contract attribute.")
    elif selector.startswith("role="):
        strategy, score = "role", 0.92
        reasons.append("Accessible role + name locator resists layout/CSS drift.")
    elif selector.startswith("[aria-label="):
        strategy, score = "aria-label", 0.90
        reasons.append("Semantic accessibility label.")
    elif selector.startswith("#") and not any(ch.isdigit() for ch in selector[-4:]):
        strategy, score = "id", 0.86
        reasons.append("Stable element ID without trailing dynamic digits.")
    elif "[name=" in selector:
        strategy, score = "name", 0.82
        reasons.append("Form field name attribute.")
    elif selector.startswith("[placeholder="):
        strategy, score = "placeholder", 0.74
        reasons.append("Input placeholder (may change under localization).")
    elif selector.startswith("text="):
        strategy, score = "text", 0.70
        reasons.append("Visible text locator (sensitive to copy/i18n edits).")
    elif selector.startswith("xpath="):
        strategy, score = "xpath", 0.50
        reasons.append("XPath fallback (can be brittle on structural changes).")
    else:
        strategy, score = "css", 0.62
        reasons.append("CSS selector.")

    # Penalize dynamic-looking nth-child / nth-of-type positional selectors
    if ":nth-" in selector:
        score = max(0.15, round(score - 0.30, 2))
        reasons.append("Penalized for brittle positional ':nth-' selector.")
    if selector == original_selector:
        reasons.append("Matches originally recorded selector.")

    return ScoredLocatorCandidate(
        selector=selector,
        strategy=strategy,
        score=round(score, 2),
        reasons=reasons,
    )


def score_locator_candidates(element: ElementInfo) -> list[ScoredLocatorCandidate]:
    """Generate and rank semantic locator candidates from highest resilience to lowest."""
    raw = candidate_selectors(element)
    scored = [_classify_and_score_selector(sel, element.selector) for sel in raw]
    scored.sort(key=lambda c: c.score, reverse=True)
    return scored


class RepairProposal(BaseModel):
    """Auditable, versioned, reversible repair proposal for a failed test step."""

    repair_id: str = Field(default_factory=lambda: f"rep_{uuid.uuid4().hex[:12]}")
    testcase_id: str
    step_number: int | None = None
    repair_kind: RepairKind = "selector_update"
    original_value: str
    proposed_value: str
    original_failure: str
    failure_category: str = "UNKNOWN"
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    evidence: list[str] = Field(default_factory=list)
    validation_status: ValidationStatus = "pending"
    validation_note: str = ""
    approval_status: ApprovalStatus = "pending"
    version: int = 1
    rolled_back: bool = False
    applied_to_path: str | None = None
    applied_at: str | None = None
    previous_step_selector: str | None = None
    created_at: str = Field(default_factory=lambda: datetime.now().isoformat())
    updated_at: str = Field(default_factory=lambda: datetime.now().isoformat())


class RepairHistoryStore:
    """Versioned local JSON persistence for auditable test repairs and rollbacks."""

    def __init__(self, base_dir: Path | str | None = None) -> None:
        self.base_dir = Path(base_dir) if base_dir else Path.home() / ".tracecase" / "repairs"

    def _repair_path(self, repair_id: str) -> Path:
        safe = "".join(c for c in repair_id if c.isalnum() or c in ("_", "-"))
        return self.base_dir / f"{safe}.json"

    def save(self, proposal: RepairProposal) -> RepairProposal:
        self.base_dir.mkdir(parents=True, exist_ok=True)
        proposal.updated_at = datetime.now().isoformat()
        self._repair_path(proposal.repair_id).write_text(
            json.dumps(proposal.model_dump(mode="json"), indent=2),
            encoding="utf-8",
        )
        return proposal

    def get(self, repair_id: str) -> RepairProposal | None:
        path = self._repair_path(repair_id)
        if not path.exists():
            return None
        return RepairProposal.model_validate_json(path.read_text(encoding="utf-8"))

    def list_repairs(self, testcase_id: str | None = None) -> list[RepairProposal]:
        if not self.base_dir.exists():
            return []
        items: list[RepairProposal] = []
        for path in sorted(self.base_dir.glob("*.json"), reverse=True):
            try:
                rec = RepairProposal.model_validate_json(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            if testcase_id is None or rec.testcase_id == testcase_id:
                items.append(rec)
        return items

    def propose_selector_repair(
        self,
        *,
        testcase_id: str,
        step_number: int | None,
        element: ElementInfo,
        original_failure: str,
        failure_category: str = "SELECTOR_DRIFT",
    ) -> RepairProposal | None:
        """Create a pending, unvalidated selector repair proposal using semantic scoring."""
        ranked = score_locator_candidates(element)
        best_alt = next((c for c in ranked if c.selector != element.selector), None)
        if best_alt is None:
            return None
        existing = self.list_repairs(testcase_id=testcase_id)
        next_version = max((r.version for r in existing), default=0) + 1
        proposal = RepairProposal(
            testcase_id=testcase_id,
            step_number=step_number,
            repair_kind="selector_update",
            original_value=element.selector or "",
            proposed_value=best_alt.selector,
            original_failure=original_failure,
            failure_category=failure_category,
            confidence=best_alt.score,
            evidence=[
                f"strategy={best_alt.strategy}",
                f"score={best_alt.score}",
                *best_alt.reasons,
            ],
            validation_status="pending",
            approval_status="pending",
            version=next_version,
        )
        return self.save(proposal)

    def record_validation_result(
        self,
        repair_id: str,
        *,
        passed: bool,
        note: str = "",
    ) -> RepairProposal:
        """Record actual independent replay validation outcome for a repair."""
        proposal = self.get(repair_id)
        if proposal is None:
            raise FileNotFoundError(f"Repair '{repair_id}' not found.")
        proposal.validation_status = "validated_pass" if passed else "validated_fail"
        proposal.validation_note = note
        return self.save(proposal)

    def approve_repair(self, repair_id: str) -> RepairProposal:
        proposal = self.get(repair_id)
        if proposal is None:
            raise FileNotFoundError(f"Repair '{repair_id}' not found.")
        if proposal.validation_status != "validated_pass":
            raise ValueError(
                f"Repair '{repair_id}' cannot be approved until independent validation passes "
                f"(current status: {proposal.validation_status})."
            )
        proposal.approval_status = "approved"
        return self.save(proposal)

    def reject_repair(self, repair_id: str, reason: str = "") -> RepairProposal:
        proposal = self.get(repair_id)
        if proposal is None:
            raise FileNotFoundError(f"Repair '{repair_id}' not found.")
        proposal.approval_status = "rejected"
        proposal.validation_status = "rejected"
        proposal.validation_note = reason
        return self.save(proposal)

    def rollback_repair(self, repair_id: str) -> tuple[RepairProposal, str]:
        """Roll back a repair and return ``(updated_proposal, original_value)``."""
        proposal = self.get(repair_id)
        if proposal is None:
            raise FileNotFoundError(f"Repair '{repair_id}' not found.")
        proposal.rolled_back = True
        proposal.approval_status = "rejected"
        proposal.validation_note = (
            f"{proposal.validation_note} [ROLLED BACK]".strip()
        )
        return self.save(proposal), proposal.original_value


def _validate_workspace_testcase_path(
    path: Path,
    allowed_roots: list[Path] | None = None,
) -> Path:
    resolved = path.resolve()
    roots = [r.resolve() for r in (allowed_roots or [Path.cwd()])]
    if not any(resolved == root or root in resolved.parents for root in roots):
        raise ValueError(
            f"Testcase path '{resolved}' is outside the allowed workspace roots."
        )
    if resolved.suffix.lower() != ".json":
        raise ValueError(f"Only JSON testcase files may be modified (got '{resolved.name}').")
    return resolved


def _resolve_repair_testcase_path(
    proposal: RepairProposal,
    testcase_path: Path | str | None = None,
    allowed_roots: list[Path] | None = None,
) -> Path:
    if testcase_path is not None:
        p = _validate_workspace_testcase_path(Path(testcase_path), allowed_roots=allowed_roots)
        if not p.exists():
            raise FileNotFoundError(f"Testcase file not found: {p}")
        return p
    if proposal.applied_to_path:
        p = Path(proposal.applied_to_path).resolve()
        if p.exists():
            return _validate_workspace_testcase_path(p, allowed_roots=allowed_roots)
    from tracecase.ui.service import resolve_testcase_file

    resolved, _ = resolve_testcase_file(proposal.testcase_id)
    return _validate_workspace_testcase_path(Path(resolved), allowed_roots=allowed_roots)


def _locate_target_step(tc_data: dict[str, Any], proposal: RepairProposal) -> dict[str, Any]:
    steps = tc_data.get("steps")
    if not isinstance(steps, list) or not steps:
        raise ValueError(f"Testcase '{proposal.testcase_id}' contains no steps.")
    if proposal.step_number is not None:
        for step in steps:
            if isinstance(step, dict) and (
                step.get("number") == proposal.step_number
                or step.get("step_number") == proposal.step_number
            ):
                return step
        idx = proposal.step_number - 1
        if 0 <= idx < len(steps) and isinstance(steps[idx], dict):
            return steps[idx]
        raise ValueError(
            f"Step {proposal.step_number} not found in testcase '{proposal.testcase_id}'."
        )
    for step in steps:
        if isinstance(step, dict):
            el = step.get("element") or {}
            if isinstance(el, dict) and el.get("selector") == proposal.original_value:
                return step
    raise ValueError(
        f"No step with original selector '{proposal.original_value}' found in testcase '{proposal.testcase_id}'."
    )


def _write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp_path.replace(path)


def apply_repair_to_testcase(
    repair_id: str,
    *,
    testcase_path: Path | str | None = None,
    store: RepairHistoryStore | None = None,
    require_validation: bool = True,
    require_approval: bool = True,
    allowed_roots: list[Path] | None = None,
) -> tuple[RepairProposal, Path]:
    """Apply an approved, validated selector repair to a real ``testcase.json`` file."""
    target_store = store or RepairHistoryStore()
    proposal = target_store.get(repair_id)
    if proposal is None:
        raise FileNotFoundError(f"Repair '{repair_id}' not found.")
    if require_validation and proposal.validation_status != "validated_pass":
        raise ValueError(
            f"Repair '{repair_id}' must pass independent validation before applying "
            f"(current status: {proposal.validation_status})."
        )
    if require_approval and proposal.approval_status != "approved":
        raise ValueError(
            f"Repair '{repair_id}' must be explicitly approved before applying "
            f"(current approval_status: {proposal.approval_status})."
        )
    tc_path = _resolve_repair_testcase_path(
        proposal, testcase_path, allowed_roots=allowed_roots
    )
    tc_data = json.loads(tc_path.read_text(encoding="utf-8"))
    step = _locate_target_step(tc_data, proposal)
    element = step.get("element")
    if not isinstance(element, dict):
        raise ValueError(f"Target step in '{tc_path}' has no element metadata.")

    prev_selector = element.get("selector") or ""
    if proposal.original_value and prev_selector != proposal.original_value:
        raise ValueError(
            f"Repair conflict: current selector '{prev_selector}' no longer matches "
            f"validated original selector '{proposal.original_value}'."
        )
    element["selector"] = proposal.proposed_value
    _write_json_atomic(tc_path, tc_data)

    proposal.previous_step_selector = prev_selector
    proposal.applied_to_path = str(tc_path.resolve())
    proposal.applied_at = datetime.now().isoformat()
    proposal.rolled_back = False
    return target_store.save(proposal), tc_path


def rollback_repair_on_testcase(
    repair_id: str,
    *,
    testcase_path: Path | str | None = None,
    store: RepairHistoryStore | None = None,
    allowed_roots: list[Path] | None = None,
) -> tuple[RepairProposal, Path]:
    """Roll back a repair on the real ``testcase.json`` file without overwriting unrelated edits."""
    target_store = store or RepairHistoryStore()
    proposal = target_store.get(repair_id)
    if proposal is None:
        raise FileNotFoundError(f"Repair '{repair_id}' not found.")

    tc_path = _resolve_repair_testcase_path(
        proposal, testcase_path, allowed_roots=allowed_roots
    )
    tc_data = json.loads(tc_path.read_text(encoding="utf-8"))
    step = _locate_target_step(tc_data, proposal)
    element = step.get("element")
    if not isinstance(element, dict):
        raise ValueError(f"Target step in '{tc_path}' has no element metadata.")

    current_selector = element.get("selector") or ""
    if current_selector != proposal.proposed_value:
        raise ValueError(
            f"Rollback refused: current selector '{current_selector}' does not match "
            f"applied repair selector '{proposal.proposed_value}' (avoiding overwrite of newer changes)."
        )

    restore_selector = proposal.previous_step_selector or proposal.original_value
    element["selector"] = restore_selector
    _write_json_atomic(tc_path, tc_data)

    proposal.rolled_back = True
    proposal.approval_status = "rejected"
    proposal.validation_note = (
        f"{proposal.validation_note} [ROLLED BACK on {tc_path.name}]".strip()
    )
    return target_store.save(proposal), tc_path


ReplayValidationRunner = Callable[[Path], Awaitable[dict[str, Any]]]


async def validate_repair_on_testcase(
    repair_id: str,
    *,
    testcase_path: Path | str | None = None,
    replay_runner: ReplayValidationRunner | None = None,
    headless: bool = True,
    store: RepairHistoryStore | None = None,
    allowed_roots: list[Path] | None = None,
) -> RepairProposal:
    """Validate a repair against a temporary copy of the REAL ``testcase.json``.

    Never mutates the original testcase during validation and never marks a repair
    passed unless the replay actually exits with code 0 and status ``'passed'``.
    """
    target_store = store or RepairHistoryStore()
    proposal = target_store.get(repair_id)
    if proposal is None:
        raise FileNotFoundError(f"Repair '{repair_id}' not found.")

    tc_path = _resolve_repair_testcase_path(
        proposal, testcase_path, allowed_roots=allowed_roots
    )
    tc_data = json.loads(tc_path.read_text(encoding="utf-8"))
    step = _locate_target_step(tc_data, proposal)
    element = step.get("element")
    if not isinstance(element, dict):
        raise ValueError(f"Target step in '{tc_path}' has no element metadata.")

    with tempfile.TemporaryDirectory(prefix="tracecase_repair_val_") as tmp_dir:
        tmp_tc_path = Path(tmp_dir) / tc_path.name
        element["selector"] = proposal.proposed_value
        tmp_tc_path.write_text(json.dumps(tc_data, indent=2), encoding="utf-8")

        # Copy sibling assets (if any) minimally is not needed for replay JSON,
        # but keep parent directory clean and isolated.
        if replay_runner is not None:
            outcome = await replay_runner(tmp_tc_path)
            exit_code = int(outcome.get("exit_code", 1))
            status_val = str(outcome.get("status", "failed")).lower()
            note = str(outcome.get("note") or f"exit_code={exit_code}, status={status_val}")
        else:
            from tracecase.models import TestCase
            from tracecase.replay.engine import ReplayEngine

            try:
                tc_model = TestCase.model_validate_json(tmp_tc_path.read_text(encoding="utf-8"))
                engine = ReplayEngine(tc_model, headless=headless, heal=False)
                result = await engine.run()
                exit_code = int(getattr(result, "exit_code", 1))
                status_val = str(getattr(result, "status", "failed")).lower()
                note = f"Isolated replay finished: status={status_val}, exit_code={exit_code}"
            except Exception as exc:
                exit_code = 1
                status_val = "error"
                note = f"Isolated replay failed with error: {exc}"

    passed = exit_code == 0 and status_val == "passed"
    return target_store.record_validation_result(repair_id, passed=passed, note=note)


def analyze_and_propose_repair(
    execution: dict[str, Any],
    *,
    element: ElementInfo | None = None,
    store: RepairHistoryStore | None = None,
) -> tuple[FailureAnalysisResult, RepairProposal | None]:
    """Run deterministic failure diagnosis and propose a repair only for selector drift."""
    diagnosis = analyze_failure_heuristics(execution)
    proposal: RepairProposal | None = None

    if diagnosis.failure_category == "SELECTOR_DRIFT" and element is not None:
        target_store = store or RepairHistoryStore()
        proposal = target_store.propose_selector_repair(
            testcase_id=str(execution.get("testcase_id") or execution.get("id") or "unknown"),
            step_number=diagnosis.failed_step_number,
            element=element,
            original_failure=diagnosis.error_summary,
            failure_category=diagnosis.failure_category,
        )
    return diagnosis, proposal
