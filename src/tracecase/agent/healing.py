"""Intelligent Healing, Semantic Locator Scoring, and Auditable Repair History (Phase 7).

Builds on ``tracecase.replay.healing`` and ``tracecase.ai.failure_analyst``.
Safety invariant: a test is NEVER marked passed merely because a repair was proposed
or applied — every repair must be independently validated and remains reversible.
"""

from __future__ import annotations

import json
import uuid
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
