"""Pydantic models for the Tracecase QA Tool Registry."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field


def make_approval_key(tool_name: str, arguments: dict[str, Any] | None = None) -> str:
    """Compute a deterministic fingerprint binding an approval to exact tool name and arguments."""
    canonical = json.dumps(arguments or {}, sort_keys=True, ensure_ascii=False, default=str)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    return f"{tool_name}:{digest}"


class ToolPermission(StrEnum):
    """Explicit permission category required before a tool may execute."""

    READ_ONLY = "read_only"
    BROWSER_ACTION = "browser_action"
    NETWORK_REQUEST = "network_request"
    DATABASE_READ = "database_read"
    WRITE_ARTIFACT = "write_artifact"
    SENSITIVE = "sensitive"


class ToolBudget(BaseModel):
    """Resource and rate limits enforced by the tool registry."""

    max_calls: int = Field(default=50, ge=1)
    default_timeout_s: float = Field(default=30.0, gt=0.0)


class ToolExecutionContext(BaseModel):
    """Execution permissions, allowlist, and runtime metadata for a tool invocation."""

    run_id: str = "manual"
    project_id: str = "default_project"
    allowed_permissions: set[ToolPermission] = Field(
        default_factory=lambda: {
            ToolPermission.READ_ONLY,
            ToolPermission.BROWSER_ACTION,
            ToolPermission.NETWORK_REQUEST,
            ToolPermission.DATABASE_READ,
            ToolPermission.WRITE_ARTIFACT,
        }
    )
    allowed_tools: set[str] | None = None  # None = all registered tools permitted by permission
    require_approval_for: set[ToolPermission] = Field(
        default_factory=lambda: {ToolPermission.SENSITIVE}
    )
    approved_tools: set[str] = Field(default_factory=set)
    approved_call_keys: set[str] = Field(default_factory=set)
    consume_approval: bool = True
    budget: ToolBudget = Field(default_factory=ToolBudget)
    metadata: dict[str, Any] = Field(default_factory=dict)


class ToolExecutionResult(BaseModel):
    """Structured result returned by deterministic tool execution."""

    tool_name: str
    status: Literal[
        "ok",
        "error",
        "denied",
        "approval_required",
        "invalid_arguments",
        "timeout",
        "budget_exceeded",
    ]
    output: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None
    duration_ms: float = 0.0
    untrusted_content: bool = False
    permission: ToolPermission = ToolPermission.READ_ONLY


class ToolAuditRecord(BaseModel):
    """Immutable audit record created for every attempted tool invocation."""

    timestamp: str = Field(default_factory=lambda: datetime.now().isoformat())
    run_id: str
    tool_name: str
    permission: ToolPermission
    arguments: dict[str, Any] = Field(default_factory=dict)
    status: str
    duration_ms: float = 0.0
    untrusted_content: bool = False
    error: str | None = None
