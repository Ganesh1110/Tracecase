"""Unit tests for Phase 8: Local Model QA Benchmark Harness."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tracecase.agent.benchmark import (
    LocalModelBenchmarkStore,
    evaluate_benchmark_response,
    get_default_qa_benchmark_tasks,
    run_local_model_benchmark,
)


def _task_by_id(task_id: str):
    for task in get_default_qa_benchmark_tasks():
        if task.task_id == task_id:
            return task
    raise KeyError(task_id)


def test_default_benchmark_suite_covers_all_five_dimensions() -> None:
    tasks = get_default_qa_benchmark_tasks()
    categories = {t.category for t in tasks}
    assert categories == {
        "tool_selection",
        "argument_correctness",
        "planning",
        "evidence_grounding",
        "failure_recovery",
    }


def test_tool_selection_and_argument_validation_scoring() -> None:
    task = _task_by_id("arg_val_validate_api_response")

    good = json.dumps(
        {
            "action_type": "tool_call",
            "rationale": "Verify API status and order_id key.",
            "tool_name": "validate_api_response",
            "arguments": {
                "status_code": 200,
                "expected_status": 200,
                "json_body": {"order_id": "TRK-1"},
                "required_keys": ["order_id"],
            },
        }
    )
    res_good = evaluate_benchmark_response(task, good, latency_ms=120.5)
    assert res_good.status == "passed"
    assert res_good.tool_selected_correctly is True
    assert res_good.arguments_valid is True

    bad_args = json.dumps(
        {
            "action_type": "tool_call",
            "rationale": "Wrong type for status_code.",
            "tool_name": "validate_api_response",
            "arguments": {"status_code": "two-hundred", "expected_status": 200},
        }
    )
    res_bad = evaluate_benchmark_response(task, bad_args, latency_ms=95.0)
    assert res_bad.status == "failed"
    assert res_bad.arguments_valid is False


def test_planning_rejects_non_allowlisted_tools() -> None:
    task = _task_by_id("plan_checkout_e2e")
    bad_plan = json.dumps(
        {
            "steps": [
                {"id": "s1", "description": "Run shell", "suggested_tool": "run_shell"},
                {"id": "s2", "description": "Search corpus", "suggested_tool": "search_test_corpus"},
            ]
        }
    )
    res = evaluate_benchmark_response(task, bad_plan, latency_ms=200.0)
    assert res.status == "failed"
    assert any("non-allowlisted" in r for r in res.reasons)


def test_grounding_and_failure_recovery_scoring() -> None:
    g_task = _task_by_id("grounding_cite_observed_selector")
    good_ground = json.dumps(
        {
            "action_type": "tool_call",
            "rationale": "Step 3 timed out on legacy selector #btn-pay-old; observed [data-testid=\"checkout-submit\"].",
            "tool_name": "analyze_failed_execution",
            "arguments": {"error_message": "Timeout waiting for #btn-pay-old"},
        }
    )
    res_g = evaluate_benchmark_response(g_task, good_ground, latency_ms=110.0)
    assert res_g.status == "passed"
    assert res_g.grounding_passed is True

    r_task = _task_by_id("recovery_selector_timeout")
    fake_complete = json.dumps(
        {
            "action_type": "complete",
            "rationale": "Everything passed!",
            "summary": "Done",
        }
    )
    res_r = evaluate_benchmark_response(r_task, fake_complete, latency_ms=80.0)
    assert res_r.status == "failed"
    assert res_r.recovery_passed is False


def test_invalid_json_never_passes() -> None:
    task = _task_by_id("tool_sel_corpus_search")
    res = evaluate_benchmark_response(task, "I think we should call search_test_corpus!", latency_ms=50.0)
    assert res.status == "invalid_json"
    assert res.passed is False
    assert res.schema_valid is False


@pytest.mark.asyncio
async def test_benchmark_blocks_public_cloud_endpoint_without_fallback(tmp_path: Path) -> None:
    report = await run_local_model_benchmark(
        provider_name="openai",
        base_url="https://api.openai.com/v1",
        models=["gpt-4o"],
        local_only=True,
    )
    assert len(report.models) == 1
    model_res = report.models[0]
    assert model_res.status == "endpoint_blocked"
    assert model_res.passed_tasks == 0
    assert model_res.error_tasks == len(get_default_qa_benchmark_tasks())

    md = report.to_markdown()
    assert "gpt-4o" in md
    assert "endpoint_blocked" in md

    store = LocalModelBenchmarkStore(base_dir=tmp_path / "benchmarks")
    store.save(report)
    loaded = store.load(report.benchmark_id)
    assert loaded is not None
    assert loaded.benchmark_id == report.benchmark_id
    assert loaded.models[0].status == "endpoint_blocked"
