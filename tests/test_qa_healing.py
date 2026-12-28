"""Tests for Phase 7: Intelligent Healing, Locator Scoring, Repair Validation & Rollback."""

from __future__ import annotations

from pathlib import Path

import pytest

from tracecase.agent.healing import (
    RepairHistoryStore,
    analyze_and_propose_repair,
    score_locator_candidates,
)
from tracecase.models import ElementInfo


def _sample_element() -> ElementInfo:
    return ElementInfo(
        tag_name="button",
        selector="div > button:nth-child(2)",
        xpath="//div/button[2]",
        text="Create Account",
        attributes={"data-testid": "signup-submit", "aria-label": "Create Account"},
        bounding_box={"x": 0.0, "y": 0.0, "width": 120.0, "height": 40.0},
    )


def test_semantic_locator_scoring_prefers_test_id_and_role() -> None:
    ranked = score_locator_candidates(_sample_element())
    assert len(ranked) >= 3
    assert ranked[0].strategy == "data-testid"
    assert ranked[0].score > 0.9
    nth = next(c for c in ranked if ":nth-" in c.selector)
    assert nth.score < ranked[0].score


def test_repair_cannot_be_approved_before_validation_and_supports_rollback(tmp_path: Path) -> None:
    store = RepairHistoryStore(tmp_path / "repairs")
    execution = {
        "id": "exec_1",
        "testcase_id": "tc_signup",
        "testcase_name": "Signup Flow",
        "step_logs": [
            {
                "step_number": 3,
                "status": "failed",
                "selector": "div > button:nth-child(2)",
                "error": "Timeout waiting for locator 'div > button:nth-child(2)'",
            }
        ],
    }

    diagnosis, proposal = analyze_and_propose_repair(
        execution,
        element=_sample_element(),
        store=store,
    )
    assert diagnosis.failure_category == "SELECTOR_DRIFT"
    assert proposal is not None
    assert proposal.validation_status == "pending"
    assert proposal.approval_status == "pending"
    assert proposal.proposed_value == '[data-testid="signup-submit"]'

    # MUST refuse approval before independent validation passes
    with pytest.raises(ValueError, match="cannot be approved until independent validation passes"):
        store.approve_repair(proposal.repair_id)

    # Record independent validation pass, then approve
    validated = store.record_validation_result(
        proposal.repair_id,
        passed=True,
        note="Re-ran Playwright replay cleanly with new selector.",
    )
    assert validated.validation_status == "validated_pass"
    approved = store.approve_repair(proposal.repair_id)
    assert approved.approval_status == "approved"

    # Rollback restores exact original selector
    rolled, orig = store.rollback_repair(proposal.repair_id)
    assert rolled.rolled_back is True
    assert rolled.approval_status == "rejected"
    assert orig == "div > button:nth-child(2)"


def test_non_selector_failure_does_not_propose_selector_repair(tmp_path: Path) -> None:
    store = RepairHistoryStore(tmp_path / "repairs")
    execution = {
        "id": "exec_2",
        "testcase_id": "tc_api",
        "testcase_name": "API Crash",
        "step_logs": [
            {
                "step_number": 2,
                "status": "failed",
                "error": "500 Internal Server Error on POST /api/register",
            }
        ],
    }
    diagnosis, proposal = analyze_and_propose_repair(
        execution,
        element=_sample_element(),
        store=store,
    )
    assert diagnosis.failure_category == "APPLICATION_BUG"
    assert proposal is None
