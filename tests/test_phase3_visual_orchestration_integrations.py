"""Unit tests for Phase 3: SmartUI Visual Diff, HyperExecute Sharding, and Integrations Hub."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image, ImageDraw

from tracecase.ci.orchestrator import MatrixOrchestrator, RetryPolicy, auto_split_shards
from tracecase.integrations import (
    BugReportInput,
    IntegrationConfig,
    IntegrationsHub,
    IntegrationStore,
    PRStatusInput,
    format_jira_issue_payload,
    format_linear_issue_payload,
    format_slack_payload,
)
from tracecase.replay.visual import (
    IgnoreRegion,
    VisualBaselineRecord,
    VisualBaselineStore,
    compare_images,
)


def _make_img(path: Path, bg: tuple[int, int, int], box: tuple[int, int, int, int] | None = None) -> None:
    img = Image.new("RGB", (100, 100), bg)
    if box is not None:
        draw = ImageDraw.Draw(img)
        draw.rectangle(box, fill=(255, 0, 0))
    img.save(path, format="PNG")


def test_smartui_region_masking_and_dom_diff(tmp_path: Path) -> None:
    base_p = tmp_path / "base.png"
    cand_p = tmp_path / "cand.png"
    diff_p = tmp_path / "diff.png"
    _make_img(base_p, (255, 255, 255))
    _make_img(cand_p, (255, 255, 255), box=(10, 10, 29, 29))  # 20x20 changed region

    # Without masking, diff fails
    unmasked = compare_images(base_p, cand_p, diff_output=diff_p, threshold_percent=0.1)
    assert unmasked.passed is False
    assert unmasked.diff_pixels == 400
    assert diff_p.exists()

    # With masking over the changed region, diff passes with 0 unmasked diff pixels
    masked = compare_images(
        base_p,
        cand_p,
        diff_output=diff_p,
        threshold_percent=0.1,
        ignore_regions=[IgnoreRegion(x=10, y=10, width=20, height=20, label="dynamic_clock")],
        baseline_dom={
            "#title": {"text": "Hello", "bbox": {"x": 0, "y": 0, "width": 100, "height": 20}},
            "#old": {"text": "Gone"},
        },
        candidate_dom={
            "#title": {"text": "Hello World", "bbox": {"x": 0, "y": 10, "width": 100, "height": 20}},
            "#new": {"text": "Added"},
        },
    )
    assert masked.passed is True
    assert masked.masked_pixels == 400
    assert masked.diff_pixels == 0
    assert masked.dom_diff is not None
    assert masked.dom_diff.added_count == 1
    assert masked.dom_diff.removed_count == 1
    assert masked.dom_diff.changed_count == 2  # text_changed + layout_shift

    # Baseline approval workflow
    store = VisualBaselineStore(base_dir=tmp_path / "baselines")
    rec = store.save(
        VisualBaselineRecord(
            name="home_header",
            testcase_id="tc_1",
            baseline_path=str(base_p),
            candidate_path=str(cand_p),
            diff_percentage=4.0,
        )
    )
    assert rec.status == "pending"
    approved = store.approve(rec.baseline_id, note="Intentional redesign")
    assert approved.status == "approved"
    assert approved.baseline_path == str(cand_p)


def test_hyperexecute_lpt_auto_split_balances_durations() -> None:
    plan = auto_split_shards(
        ["t1", "t2", "t3", "t4"],
        num_shards=2,
        historical_durations_ms={"t1": 10000, "t2": 2000, "t3": 6000, "t4": 4000},
    )
    assert plan.num_shards == 2
    assert plan.total_tests == 4
    # Optimal LPT split: [t1 (10s)] + [t2 (2s)] = 12s vs [t3 (6s)] + [t4 (4s)] = 10s
    assert plan.imbalance_ratio <= 1.25
    assert sorted(t for s in plan.shards for t in s.testcase_ids) == ["t1", "t2", "t3", "t4"]


@pytest.mark.asyncio
async def test_matrix_orchestrator_retries_and_logs() -> None:
    attempts: dict[tuple[str, str], int] = {}
    logs: list[str] = []

    async def _runner(tc_id: str, browser: str) -> dict[str, Any]:
        key = (tc_id, browser)
        attempts[key] = attempts.get(key, 0) + 1
        # First attempt of t_flaky fails, retry passes
        if tc_id == "t_flaky" and attempts[key] == 1:
            return {"status": "failed", "error": "transient blip"}
        return {"status": "passed"}

    orch = MatrixOrchestrator(
        _runner,
        retry_policy=RetryPolicy(max_retries=1, backoff_s=0.0),
        log_callback=logs.append,
    )
    report = await orch.run(
        ["t_ok", "t_flaky"],
        browsers=["chromium", "firefox"],
        num_shards=2,
        max_concurrency=4,
    )
    assert report.total_executions == 4
    assert report.passed == 4
    assert report.failed == 0
    assert report.total_retries == 2  # t_flaky retried once per browser
    assert len(logs) >= 6


@pytest.mark.asyncio
async def test_integrations_hub_dispatch_redaction_and_unconfigured_handling(tmp_path: Path) -> None:
    cfg = IntegrationConfig(
        slack_webhook_url="https://hooks.slack.example/test",
        jira_base_url="https://jira.example",
        jira_project_key="QA",
        jira_email="qa@example.test",
        jira_api_token="jira-secret",
        linear_api_key="lin-secret",
        linear_team_id="team-1",
        github_token="gh-secret",
        github_repo="owner/repo",
        gitlab_token="gl-secret",
        gitlab_project_id="123",
    )
    redacted = cfg.redacted()
    assert redacted["jira_api_token"] == "••••••••"
    assert redacted["github_token"] == "••••••••"

    store = IntegrationStore(path=tmp_path / "integrations.json")
    store.save(cfg)
    assert store.load().jira_project_key == "QA"

    # Unconfigured hub must never fabricate delivery success
    empty_hub = IntegrationsHub(IntegrationConfig())
    assert (await empty_hub.send_slack_notification("Hi", "Body")).delivered is False

    seen_urls: list[str] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        seen_urls.append(str(req.url))
        if "jira.example" in str(req.url):
            return httpx.Response(201, json={"key": "QA-42"})
        if "api.linear.app" in str(req.url):
            return httpx.Response(200, json={"data": {"issueCreate": {"success": True, "issue": {"identifier": "QA-9"}}}})
        return httpx.Response(200, json={"ok": True})

    hub = IntegrationsHub(cfg, transport=httpx.MockTransport(_handler))

    assert (await hub.send_slack_notification("Run Passed", "All green", status="passed")).delivered is True

    jira_res = await hub.create_bug_report(
        BugReportInput(provider="jira", title="Checkout crash", repro_steps=["Open cart", "Click pay"], screenshot_path="/shots/1.png")
    )
    assert jira_res.delivered is True
    assert jira_res.external_id == "QA-42"

    lin_res = await hub.create_bug_report(
        BugReportInput(provider="linear", title="Header shift", repro_steps=["Load home"])
    )
    assert lin_res.delivered is True
    assert lin_res.external_id == "QA-9"

    gh_res = await hub.publish_pr_status(
        PRStatusInput(provider="github", commit_sha="abc123", state="success", description="All checks passed")
    )
    assert gh_res.delivered is True

    gl_res = await hub.publish_pr_status(
        PRStatusInput(provider="gitlab", commit_sha="abc123", state="failure", description="1 failed")
    )
    assert gl_res.delivered is True
    assert len(seen_urls) == 5

    # Payload shape spot checks
    assert "attachments" in format_slack_payload("T", "M")
    assert "Reproduction Steps" in format_jira_issue_payload("QA", BugReportInput(title="Bug", repro_steps=["s1"]))["fields"]["description"]
    assert "issueCreate" in format_linear_issue_payload("team-1", BugReportInput(title="Bug"))["query"]
