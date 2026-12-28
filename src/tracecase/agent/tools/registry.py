"""Controlled deterministic tool registry mediating between local LLMs and Tracecase engines."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any

from pydantic import BaseModel, ValidationError

from tracecase.agent.knowledge import redact_secrets
from tracecase.agent.tools.models import (
    ToolAuditRecord,
    ToolExecutionContext,
    ToolExecutionResult,
    ToolPermission,
    make_approval_key,
)


def _sanitize_audit_value(value: Any) -> Any:
    if isinstance(value, str):
        clean, _ = redact_secrets(value)
        return clean
    if isinstance(value, dict):
        return {k: _sanitize_audit_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_audit_value(v) for v in value]
    return value

ToolHandler = Callable[[BaseModel, ToolExecutionContext], Awaitable[BaseModel]]


class QATool:
    """Registered QA tool pairing Pydantic input/output schemas with a deterministic handler."""

    def __init__(
        self,
        *,
        name: str,
        description: str,
        input_schema: type[BaseModel],
        output_schema: type[BaseModel],
        handler: ToolHandler,
        permission: ToolPermission = ToolPermission.READ_ONLY,
        timeout_s: float | None = None,
        untrusted_output: bool = False,
        requires_approval_when: Callable[[dict[str, Any]], bool] | None = None,
    ) -> None:
        self.name = name
        self.description = description
        self.input_schema = input_schema
        self.output_schema = output_schema
        self.handler = handler
        self.permission = permission
        self.timeout_s = timeout_s
        self.untrusted_output = untrusted_output
        self.requires_approval_when = requires_approval_when

    def to_openai_tool_schema(self) -> dict[str, Any]:
        """Export tool specification in OpenAI-compatible function-calling format."""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.input_schema.model_json_schema(),
            },
        }


class QAToolRegistry:
    """Allowlisted, permission-gated, audited QA tool registry."""

    def __init__(self) -> None:
        self._tools: dict[str, QATool] = {}
        self._audit_log: list[ToolAuditRecord] = []
        self._call_counts: dict[str, int] = {}

    def register(self, tool: QATool) -> None:
        if not tool.name or not tool.name.strip():
            raise ValueError("Tool name cannot be empty.")
        self._tools[tool.name] = tool

    def get(self, name: str) -> QATool | None:
        return self._tools.get(name)

    def list_tools(self) -> list[QATool]:
        return list(self._tools.values())

    def to_openai_tools(
        self,
        *,
        context: ToolExecutionContext | None = None,
    ) -> list[dict[str, Any]]:
        """Return OpenAI-compatible tool definitions filtered by allowlist and permissions."""
        tools: list[dict[str, Any]] = []
        for tool in self._tools.values():
            if context is not None:
                if context.allowed_tools is not None and tool.name not in context.allowed_tools:
                    continue
                if tool.permission not in context.allowed_permissions:
                    continue
            tools.append(tool.to_openai_tool_schema())
        return tools

    def get_audit_log(self, run_id: str | None = None) -> list[ToolAuditRecord]:
        if run_id is None:
            return list(self._audit_log)
        return [r for r in self._audit_log if r.run_id == run_id]

    def _record_audit(
        self,
        *,
        ctx: ToolExecutionContext,
        tool_name: str,
        permission: ToolPermission,
        arguments: dict[str, Any],
        status: str,
        duration_ms: float,
        untrusted: bool,
        error: str | None = None,
    ) -> None:
        self._audit_log.append(
            ToolAuditRecord(
                run_id=ctx.run_id,
                tool_name=tool_name,
                permission=permission,
                arguments=_sanitize_audit_value(arguments),
                status=status,
                duration_ms=duration_ms,
                untrusted_content=untrusted,
                error=error,
            )
        )

    async def invoke(
        self,
        tool_name: str,
        raw_arguments: dict[str, Any] | None,
        context: ToolExecutionContext | None = None,
    ) -> ToolExecutionResult:
        """Validate, authorize, execute with timeout/budget, and audit a tool invocation."""
        ctx = context or ToolExecutionContext()
        args_dict = raw_arguments if isinstance(raw_arguments, dict) else {}
        tool = self._tools.get(tool_name)

        if tool is None:
            err = f"Tool '{tool_name}' is not registered or not allowlisted."
            self._record_audit(
                ctx=ctx,
                tool_name=tool_name,
                permission=ToolPermission.READ_ONLY,
                arguments=args_dict,
                status="denied",
                duration_ms=0.0,
                untrusted=False,
                error=err,
            )
            return ToolExecutionResult(
                tool_name=tool_name,
                status="denied",
                error=err,
            )

        # Allowlist check
        if ctx.allowed_tools is not None and tool.name not in ctx.allowed_tools:
            err = f"Tool '{tool.name}' is blocked by the run allowlist."
            self._record_audit(
                ctx=ctx,
                tool_name=tool.name,
                permission=tool.permission,
                arguments=args_dict,
                status="denied",
                duration_ms=0.0,
                untrusted=False,
                error=err,
            )
            return ToolExecutionResult(
                tool_name=tool.name,
                status="denied",
                error=err,
                permission=tool.permission,
            )

        # Permission check
        if tool.permission not in ctx.allowed_permissions:
            err = f"Permission '{tool.permission.value}' not granted for tool '{tool.name}'."
            self._record_audit(
                ctx=ctx,
                tool_name=tool.name,
                permission=tool.permission,
                arguments=args_dict,
                status="denied",
                duration_ms=0.0,
                untrusted=False,
                error=err,
            )
            return ToolExecutionResult(
                tool_name=tool.name,
                status="denied",
                error=err,
                permission=tool.permission,
            )

        # Approval gate check (permission-level OR operation-level risk classification)
        op_needs_approval = False
        if tool.requires_approval_when is not None:
            try:
                op_needs_approval = bool(tool.requires_approval_when(args_dict))
            except Exception:
                op_needs_approval = True

        if tool.permission in ctx.require_approval_for or op_needs_approval:
            call_key = make_approval_key(tool.name, args_dict)
            if call_key in ctx.approved_call_keys:
                if ctx.consume_approval:
                    ctx.approved_call_keys.discard(call_key)
            elif tool.name in ctx.approved_tools:
                if ctx.consume_approval:
                    ctx.approved_tools.discard(tool.name)
            else:
                reason = (
                    f"Tool '{tool.name}' operation requires human approval."
                    if op_needs_approval and tool.permission not in ctx.require_approval_for
                    else f"Tool '{tool.name}' requires human approval (permission: {tool.permission.value})."
                )
                err = f"{reason} (call_key: {call_key})"
                self._record_audit(
                    ctx=ctx,
                    tool_name=tool.name,
                    permission=tool.permission,
                    arguments=args_dict,
                    status="approval_required",
                    duration_ms=0.0,
                    untrusted=False,
                    error=err,
                )
                return ToolExecutionResult(
                    tool_name=tool.name,
                    status="approval_required",
                    error=err,
                    permission=tool.permission,
                )

        # Budget check
        current_count = self._call_counts.get(ctx.run_id, 0)
        if current_count >= ctx.budget.max_calls:
            err = f"Tool call budget exceeded ({ctx.budget.max_calls} calls for run '{ctx.run_id}')."
            self._record_audit(
                ctx=ctx,
                tool_name=tool.name,
                permission=tool.permission,
                arguments=args_dict,
                status="budget_exceeded",
                duration_ms=0.0,
                untrusted=False,
                error=err,
            )
            return ToolExecutionResult(
                tool_name=tool.name,
                status="budget_exceeded",
                error=err,
                permission=tool.permission,
            )

        # Validate inputs strictly against Pydantic schema
        try:
            validated_input = tool.input_schema.model_validate(args_dict)
        except ValidationError as exc:
            err = f"Invalid arguments for tool '{tool.name}': {exc}"
            self._record_audit(
                ctx=ctx,
                tool_name=tool.name,
                permission=tool.permission,
                arguments=args_dict,
                status="invalid_arguments",
                duration_ms=0.0,
                untrusted=False,
                error=err,
            )
            return ToolExecutionResult(
                tool_name=tool.name,
                status="invalid_arguments",
                error=err,
                permission=tool.permission,
            )

        timeout_s = tool.timeout_s if tool.timeout_s is not None else ctx.budget.default_timeout_s
        self._call_counts[ctx.run_id] = current_count + 1
        t0 = time.perf_counter()

        try:
            raw_output = await asyncio.wait_for(
                tool.handler(validated_input, ctx),
                timeout=timeout_s,
            )
            duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            validated_output = (
                raw_output
                if isinstance(raw_output, tool.output_schema)
                else tool.output_schema.model_validate(raw_output)
            )
            out_dict = validated_output.model_dump(mode="json")
            self._record_audit(
                ctx=ctx,
                tool_name=tool.name,
                permission=tool.permission,
                arguments=validated_input.model_dump(mode="json"),
                status="ok",
                duration_ms=duration_ms,
                untrusted=tool.untrusted_output,
            )
            return ToolExecutionResult(
                tool_name=tool.name,
                status="ok",
                output=out_dict,
                duration_ms=duration_ms,
                untrusted_content=tool.untrusted_output,
                permission=tool.permission,
            )
        except TimeoutError:
            duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            err = f"Tool '{tool.name}' timed out after {timeout_s}s."
            self._record_audit(
                ctx=ctx,
                tool_name=tool.name,
                permission=tool.permission,
                arguments=validated_input.model_dump(mode="json"),
                status="timeout",
                duration_ms=duration_ms,
                untrusted=False,
                error=err,
            )
            return ToolExecutionResult(
                tool_name=tool.name,
                status="timeout",
                error=err,
                duration_ms=duration_ms,
                permission=tool.permission,
            )
        except Exception as exc:
            duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            err = str(exc)
            self._record_audit(
                ctx=ctx,
                tool_name=tool.name,
                permission=tool.permission,
                arguments=validated_input.model_dump(mode="json"),
                status="error",
                duration_ms=duration_ms,
                untrusted=False,
                error=err,
            )
            return ToolExecutionResult(
                tool_name=tool.name,
                status="error",
                error=err,
                duration_ms=duration_ms,
                permission=tool.permission,
            )
