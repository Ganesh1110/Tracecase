"""REST, GraphQL, and OpenAPI API testing engine for Tracecase QA Agent (Phase 6)."""

from __future__ import annotations

import re
import time
from typing import Any, Literal

import httpx
from pydantic import BaseModel, Field

from tracecase.ai.runtime import validate_json_schema

_VAR_RE = re.compile(r"\{\{\s*([a-zA-Z0-9_.-]+)\s*\}\}")


def interpolate_vars(value: Any, variables: dict[str, Any]) -> Any:
    """Recursively substitute ``{{var_name}}`` placeholders using runtime variables."""
    if isinstance(value, str):
        def _repl(match: re.Match[str]) -> str:
            key = match.group(1)
            return str(variables.get(key, match.group(0)))
        return _VAR_RE.sub(_repl, value)
    if isinstance(value, dict):
        return {k: interpolate_vars(v, variables) for k, v in value.items()}
    if isinstance(value, list):
        return [interpolate_vars(v, variables) for v in value]
    return value


def extract_dot_path(data: Any, path: str) -> Any:
    """Extract a nested value from JSON data using dot notation (e.g. ``data.user.id``)."""
    current = data
    for part in path.split("."):
        if isinstance(current, dict) and part in current:
            current = current[part]
        elif isinstance(current, list) and part.isdigit() and int(part) < len(current):
            current = current[int(part)]
        else:
            return None
    return current


class APIAssertion(BaseModel):
    """Assertion evaluated against an HTTP/GraphQL API response."""

    expected_status: int | None = None
    max_latency_ms: float | None = None
    required_headers: dict[str, str] = Field(default_factory=dict)
    json_schema: dict[str, Any] | None = None
    json_equals: dict[str, Any] = Field(default_factory=dict)


class APIRequestSpec(BaseModel):
    """Specification for a single REST or GraphQL request."""

    name: str = "api_request"
    kind: Literal["rest", "graphql"] = "rest"
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"] = "GET"
    url: str
    headers: dict[str, str] = Field(default_factory=dict)
    bearer_token: str | None = None
    json_body: dict[str, Any] | list[Any] | None = None
    graphql_query: str | None = None
    graphql_variables: dict[str, Any] = Field(default_factory=dict)
    timeout_s: float = Field(default=15.0, gt=0.0, le=60.0)
    assertions: APIAssertion = Field(default_factory=APIAssertion)
    extract: dict[str, str] = Field(default_factory=dict)  # var_name -> dot.path


class APIExecutionResult(BaseModel):
    """Structured result of executing and asserting an API request."""

    name: str
    kind: str
    url: str
    method: str
    status_code: int | None = None
    latency_ms: float = 0.0
    headers: dict[str, str] = Field(default_factory=dict)
    json_body: Any = None
    body_preview: str = ""
    extracted: dict[str, Any] = Field(default_factory=dict)
    passed: bool = False
    failures: list[str] = Field(default_factory=list)
    error: str | None = None


async def execute_api_spec(
    spec: APIRequestSpec,
    *,
    variables: dict[str, Any] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> APIExecutionResult:
    """Execute a REST or GraphQL request, assert expectations, and extract chained variables."""
    ctx_vars = variables if variables is not None else {}
    url = str(interpolate_vars(spec.url, ctx_vars))
    headers = {str(k): str(v) for k, v in interpolate_vars(spec.headers, ctx_vars).items()}
    if spec.bearer_token:
        token = str(interpolate_vars(spec.bearer_token, ctx_vars))
        headers.setdefault("Authorization", f"Bearer {token}")

    method = "POST" if spec.kind == "graphql" else spec.method
    body: Any
    if spec.kind == "graphql":
        body = {
            "query": interpolate_vars(spec.graphql_query or "", ctx_vars),
            "variables": interpolate_vars(spec.graphql_variables, ctx_vars),
        }
    else:
        body = interpolate_vars(spec.json_body, ctx_vars)

    t0 = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=spec.timeout_s, transport=transport) as client:
            resp = await client.request(method, url, headers=headers, json=body)
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    except Exception as exc:
        return APIExecutionResult(
            name=spec.name,
            kind=spec.kind,
            url=url,
            method=method,
            latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            passed=False,
            error=str(exc),
            failures=[f"Request failed: {exc}"],
        )

    parsed_json: Any = None
    try:
        parsed_json = resp.json()
    except Exception:
        parsed_json = None

    failures: list[str] = []
    a = spec.assertions
    if a.expected_status is not None and resp.status_code != a.expected_status:
        failures.append(f"Expected status {a.expected_status}, got {resp.status_code}.")
    elif a.expected_status is None and resp.status_code >= 400:
        failures.append(f"HTTP error status {resp.status_code} (no expected_status assertion set).")
    if a.max_latency_ms is not None and latency_ms > a.max_latency_ms:
        failures.append(f"Latency {latency_ms}ms exceeded budget {a.max_latency_ms}ms.")
    lower_headers = {k.lower(): v for k, v in resp.headers.items()}
    for hk, hv in a.required_headers.items():
        actual = lower_headers.get(hk.lower())
        if actual is None or hv.lower() not in actual.lower():
            failures.append(f"Header '{hk}' expected to contain '{hv}', got {actual!r}.")
    if a.json_schema is not None:
        if parsed_json is None:
            failures.append("Response body is not valid JSON for schema validation.")
        else:
            failures.extend(validate_json_schema(parsed_json, a.json_schema))
    for path, expected in a.json_equals.items():
        actual = extract_dot_path(parsed_json, path)
        if actual != expected:
            failures.append(f"JSON path '{path}': expected {expected!r}, got {actual!r}.")
    if spec.kind == "graphql" and isinstance(parsed_json, dict) and parsed_json.get("errors"):
        failures.append(f"GraphQL returned errors: {parsed_json['errors']}")

    extracted: dict[str, Any] = {}
    for var_name, dot_path in spec.extract.items():
        val = extract_dot_path(parsed_json, dot_path)
        if val is not None:
            extracted[var_name] = val
            ctx_vars[var_name] = val

    return APIExecutionResult(
        name=spec.name,
        kind=spec.kind,
        url=url,
        method=method,
        status_code=resp.status_code,
        latency_ms=latency_ms,
        headers=dict(resp.headers),
        json_body=parsed_json,
        body_preview=resp.text[:1000],
        extracted=extracted,
        passed=len(failures) == 0,
        failures=failures,
    )


def generate_api_checks_from_openapi(
    spec: dict[str, Any],
    *,
    base_url: str = "",
) -> list[APIRequestSpec]:
    """Generate baseline REST APIRequestSpec items from an OpenAPI 3.x document."""
    servers = spec.get("servers") or []
    effective_base = (base_url or (servers[0].get("url") if servers else "")).rstrip("/")
    paths = spec.get("paths") or {}
    checks: list[APIRequestSpec] = []

    for route, path_item in paths.items():
        if not isinstance(path_item, dict):
            continue
        for method in ("get", "post", "put", "patch", "delete"):
            op = path_item.get(method)
            if not isinstance(op, dict):
                continue
            responses = op.get("responses") or {}
            expected_status: int | None = None
            for code_str in sorted(responses.keys()):
                if str(code_str).startswith("2") and str(code_str).isdigit():
                    expected_status = int(code_str)
                    break
            checks.append(
                APIRequestSpec(
                    name=str(op.get("operationId") or f"{method.upper()} {route}"),
                    kind="rest",
                    method=method.upper(),  # type: ignore[arg-type]
                    url=f"{effective_base}{route}",
                    assertions=APIAssertion(expected_status=expected_status),
                )
            )
    return checks
