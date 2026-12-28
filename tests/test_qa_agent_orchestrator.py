"""Tests for Phase 4: Local QA Agent Orchestrator (plan, tools, observe, replan, approval, cancel, persist)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tracecase.agent import (
    AgentEvent,
    AgentTaskStore,
    LocalQAAgentOrchestrator,
)
from tracecase.agent.tools import (
    ToolExecutionContext,
    ToolPermission,
    create_default_tool_registry,
)
from tracecase.ai.models import Message


class _ScriptedLocalProvider:
    """Deterministic fake provider mimicking a local model returning structured JSON decisions."""

    name = "mock_local"
    model = "scripted-qa"

    def __init__(self, responses: list[dict[str, Any]]) -> None:
        self._responses = list(responses)
        self.prompts_seen: list[str] = []

    async def chat(
        self,
        messages: list[Message],
        schema: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self.prompts_seen.append(messages[-1].content)
        if not self._responses:
            return {"action_type": "fail", "rationale": "Out of scripted responses."}
        return self._responses.pop(0)


@pytest.mark.asyncio
async def test_full_agent_loop_plan_execute_replan_complete(tmp_path: Path) -> None:
    provider = _ScriptedLocalProvider(
        [
            # Plan
            {
                "steps": [
                    {
                        "id": "s1",
                        "description": "Inspect project engines",
                        "rationale": "Verify available engines before testing",
                        "suggested_tool": "inspect_application",
                    },
                    {
                        "id": "s2",
                        "description": "Validate draft",
                        "rationale": "Ensure generated test draft is structurally sound",
                        "suggested_tool": "validate_test_draft",
                    },
                ]
            },
            # Decision 1: call inspect_application
            {
                "action_type": "tool_call",
                "rationale": "Start by checking application and engine readiness.",
                "tool_name": "inspect_application",
                "arguments": {"include_engines": True},
            },
            # Decision 2: replan based on observation
            {
                "action_type": "replan",
                "rationale": "Refining plan to validate a registration test draft.",
            },
            # Replan response
            {
                "steps": [
                    {
                        "id": "s2",
                        "description": "Validate registration test draft",
                        "rationale": "Check required draft fields",
                        "suggested_tool": "validate_test_draft",
                    }
                ]
            },
            # Decision 3: call generate_test_draft
            {
                "action_type": "tool_call",
                "rationale": "Create draft for registration flow.",
                "tool_name": "generate_test_draft",
                "arguments": {
                    "name": "User Registration",
                    "start_url": "https://example.test/register",
                    "steps": [{"action": "click", "selector": "#register"}],
                },
            },
            # Decision 4: complete
            {
                "action_type": "complete",
                "rationale": "Draft generated and environment inspected.",
                "summary": "Registration flow inspected and draft created.",
            },
        ]
    )

    events: list[AgentEvent] = []
    store = AgentTaskStore(tmp_path / "tasks")
    orchestrator = LocalQAAgentOrchestrator(
        provider=provider,
        tool_registry=create_default_tool_registry(),
        task_store=store,
        event_callback=events.append,
    )

    state = await orchestrator.run(
        "Test the user registration flow.",
        task_id="task_reg_1",
        max_iterations=8,
    )
    assert state.status == "completed"
    assert state.replan_count == 1
    assert len(state.observations) == 2
    assert state.observations[0].tool_name == "inspect_application"
    assert state.observations[1].tool_name == "generate_test_draft"
    assert "Registration flow inspected" in state.final_summary

    # Verify events streamed in logical lifecycle order
    stages = [e.stage for e in events]
    assert "understand" in stages
    assert "plan" in stages
    assert "execute" in stages
    assert "observe" in stages
    assert "replan" in stages
    assert "complete" in stages

    # Verify persistence round-trip
    loaded = store.load("task_reg_1")
    assert loaded is not None
    assert loaded.status == "completed"
    assert len(loaded.audit_trail) == len(state.audit_trail)


@pytest.mark.asyncio
async def test_human_approval_pause_and_resume(tmp_path: Path) -> None:
    provider = _ScriptedLocalProvider(
        [
            {"steps": [{"id": "s1", "description": "Check DB", "suggested_tool": "execute_db_assertion"}]},
            {
                "action_type": "tool_call",
                "rationale": "Need to read user table.",
                "tool_name": "execute_db_assertion",
                "arguments": {"db_path": str(tmp_path / "missing.db"), "sql": "SELECT 1"},
            },
            # After resume & tool observation:
            {
                "action_type": "complete",
                "rationale": "Approval executed and result observed.",
                "summary": "Done after approval.",
            },
        ]
    )
    store = AgentTaskStore(tmp_path / "tasks")
    orchestrator = LocalQAAgentOrchestrator(
        provider=provider,
        tool_registry=create_default_tool_registry(),
        task_store=store,
    )
    ctx = ToolExecutionContext(
        run_id="task_app",
        allowed_permissions={ToolPermission.READ_ONLY, ToolPermission.DATABASE_READ},
        require_approval_for={ToolPermission.DATABASE_READ},
    )

    paused = await orchestrator.run("Verify user row", context=ctx, task_id="task_app")
    assert paused.status == "awaiting_approval"
    assert paused.pending_approval is not None
    assert paused.pending_approval.tool_name == "execute_db_assertion"

    # Resume with explicit human approval
    ctx.approved_tools.add("execute_db_assertion")
    provider._responses.insert(
        0,
        {
            "action_type": "tool_call",
            "rationale": "Retry approved DB assertion.",
            "tool_name": "execute_db_assertion",
            "arguments": {"db_path": str(tmp_path / "missing.db"), "sql": "SELECT 1"},
        },
    )
    resumed = await orchestrator.run(
        paused.objective,
        context=ctx,
        resume_state=paused,
    )
    assert resumed.status == "completed"
    assert resumed.final_summary == "Done after approval."


@pytest.mark.asyncio
async def test_cancellation_and_iteration_limit(tmp_path: Path) -> None:
    store = AgentTaskStore(tmp_path / "tasks")
    provider = _ScriptedLocalProvider(
        [
            {"steps": [{"id": "s1", "description": "Loop"}]},
            {"action_type": "tool_call", "rationale": "step", "tool_name": "inspect_application", "arguments": {}},
            {"action_type": "tool_call", "rationale": "step", "tool_name": "inspect_application", "arguments": {}},
            {"action_type": "tool_call", "rationale": "step", "tool_name": "inspect_application", "arguments": {}},
        ]
    )
    orchestrator = LocalQAAgentOrchestrator(
        provider=provider,
        tool_registry=create_default_tool_registry(),
        task_store=store,
    )
    capped = await orchestrator.run("Keep checking", task_id="task_cap", max_iterations=2)
    assert capped.status == "failed"
    assert "maximum iteration limit" in (capped.error or "")

    provider2 = _ScriptedLocalProvider([{"steps": [{"id": "s1", "description": "Wait"}]}])
    orch2 = LocalQAAgentOrchestrator(
        provider=provider2,
        tool_registry=create_default_tool_registry(),
        task_store=store,
    )
    orch2.cancel("task_cancel")
    cancelled = await orch2.run("Cancel me", task_id="task_cancel")
    assert cancelled.status == "cancelled"
    assert len(store.list_tasks()) == 2
