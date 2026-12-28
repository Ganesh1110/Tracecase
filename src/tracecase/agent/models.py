"""Pydantic models for the Local QA Agent Orchestrator (Phase 4)."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

AgentTaskStatus = Literal[
    "created",
    "planning",
    "running",
    "awaiting_approval",
    "completed",
    "failed",
    "cancelled",
]

AgentStage = Literal[
    "understand",
    "plan",
    "select_tool",
    "execute",
    "observe",
    "verify",
    "replan",
    "approval_required",
    "complete",
    "failed",
    "cancelled",
]


class PlanStep(BaseModel):
    """Single step in the agent's structured QA testing plan."""

    id: str
    description: str
    rationale: str = ""
    suggested_tool: str | None = None
    status: Literal["pending", "in_progress", "done", "failed", "skipped"] = "pending"


class AgentDecision(BaseModel):
    """Structured decision emitted by the local model at each agent step."""

    action_type: Literal["tool_call", "replan", "complete", "fail"]
    rationale: str
    tool_name: str | None = None
    arguments: dict[str, Any] = Field(default_factory=dict)
    summary: str = ""
    new_plan: list[PlanStep] | None = None


class AgentObservation(BaseModel):
    """Structured observation captured from deterministic tool execution."""

    step_index: int
    tool_name: str
    status: str
    summary: str
    output: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None
    untrusted_content: bool = False
    duration_ms: float = 0.0


class AgentEvent(BaseModel):
    """Progress event streamed to Tracecase Studio or CLI consumers."""

    task_id: str
    stage: AgentStage
    message: str
    timestamp: str = Field(default_factory=lambda: datetime.now().isoformat())
    payload: dict[str, Any] = Field(default_factory=dict)


class AgentAuditEntry(BaseModel):
    """Public audit trail entry (structured rationale/action/result; no private chain-of-thought)."""

    index: int
    stage: AgentStage
    rationale: str = ""
    tool_name: str | None = None
    arguments: dict[str, Any] = Field(default_factory=dict)
    result_status: str | None = None
    summary: str = ""
    timestamp: str = Field(default_factory=lambda: datetime.now().isoformat())


class PendingApproval(BaseModel):
    """Tool invocation paused waiting for explicit human approval."""

    tool_name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    reason: str
    approved: bool = False
    requested_at: str = Field(default_factory=lambda: datetime.now().isoformat())


class AgentTaskState(BaseModel):
    """Persisted state of a Local QA Agent run."""

    task_id: str
    objective: str
    project_id: str = "default_project"
    status: AgentTaskStatus = "created"
    plan: list[PlanStep] = Field(default_factory=list)
    current_iteration: int = 0
    max_iterations: int = Field(default=12, ge=1, le=100)
    replan_count: int = 0
    max_replans: int = Field(default=3, ge=0, le=10)
    observations: list[AgentObservation] = Field(default_factory=list)
    audit_trail: list[AgentAuditEntry] = Field(default_factory=list)
    pending_approval: PendingApproval | None = None
    completed_approval_keys: list[str] = Field(default_factory=list)
    approval_execution_states: dict[
        str, Literal["approved", "executing", "succeeded", "failed"]
    ] = Field(default_factory=dict)
    evidence_refs: list[str] = Field(default_factory=list)
    final_summary: str = ""
    error: str | None = None
    created_at: str = Field(default_factory=lambda: datetime.now().isoformat())
    updated_at: str = Field(default_factory=lambda: datetime.now().isoformat())
