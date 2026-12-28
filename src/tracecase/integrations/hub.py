"""Outbound webhooks and connectors for Slack, Jira, Linear, GitHub, and GitLab (Phase 3).

Never fabricates successful delivery when a connector is unconfigured or a remote request fails.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

import httpx
from pydantic import BaseModel, Field

DEFAULT_INTEGRATIONS_PATH = Path.home() / ".tracecase" / "integrations.json"


class IntegrationConfig(BaseModel):
    """Persisted outbound integration settings."""

    slack_webhook_url: str = ""
    jira_base_url: str = ""
    jira_project_key: str = ""
    jira_email: str = ""
    jira_api_token: str = ""
    linear_api_key: str = ""
    linear_team_id: str = ""
    github_token: str = ""
    github_repo: str = ""  # owner/repo
    gitlab_base_url: str = "https://gitlab.com"
    gitlab_token: str = ""
    gitlab_project_id: str = ""

    def redacted(self) -> dict[str, Any]:
        """Return config with secret tokens masked for safe UI display."""
        data = self.model_dump()
        for key in ("slack_webhook_url", "jira_api_token", "linear_api_key", "github_token", "gitlab_token"):
            if data.get(key):
                data[key] = "••••••••"
        return data


class IntegrationStore:
    """Local JSON persistence for ``IntegrationConfig``."""

    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path) if path else DEFAULT_INTEGRATIONS_PATH

    def load(self) -> IntegrationConfig:
        if not self.path.exists():
            return IntegrationConfig()
        try:
            return IntegrationConfig.model_validate_json(self.path.read_text(encoding="utf-8"))
        except Exception:
            return IntegrationConfig()

    def save(self, config: IntegrationConfig) -> IntegrationConfig:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(config.model_dump(), indent=2), encoding="utf-8")
        return config


class BugReportInput(BaseModel):
    """Structured bug payload with reproduction steps and optional screenshot reference."""

    provider: Literal["jira", "linear"] = "jira"
    title: str
    description: str = ""
    repro_steps: list[str] = Field(default_factory=list)
    screenshot_path: str | None = None
    severity: Literal["low", "medium", "high", "critical"] = "high"
    labels: list[str] = Field(default_factory=lambda: ["tracecase", "qa"])


class PRStatusInput(BaseModel):
    """Pull/Merge Request status check payload."""

    provider: Literal["github", "gitlab"] = "github"
    commit_sha: str
    state: Literal["pending", "success", "failure", "error"]
    context: str = "tracecase/qa-gate"
    description: str = ""
    target_url: str | None = None


class IntegrationDeliveryResult(BaseModel):
    """Result of dispatching an outbound integration event."""

    provider: str
    delivered: bool
    status_code: int | None = None
    response_body: str = ""
    external_id: str | None = None
    error: str | None = None
    timestamp: str = Field(default_factory=lambda: datetime.now().isoformat())


def format_slack_payload(
    title: str,
    message: str,
    *,
    status: Literal["passed", "failed", "warning", "info"] = "info",
    details_url: str | None = None,
) -> dict[str, Any]:
    """Build a Slack Block Kit webhook payload."""
    color_map = {
        "passed": "#10b981",
        "failed": "#ef4444",
        "warning": "#f59e0b",
        "info": "#6366f1",
    }
    blocks: list[dict[str, Any]] = [
        {"type": "header", "text": {"type": "plain_text", "text": title[:150]}},
        {"type": "section", "text": {"type": "mrkdwn", "text": message[:2900]}},
    ]
    if details_url:
        blocks.append(
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "View in Tracecase Studio"},
                        "url": details_url,
                    }
                ],
            }
        )
    return {
        "text": f"{title}: {message}",
        "attachments": [{"color": color_map.get(status, "#6366f1"), "blocks": blocks}],
    }


def format_jira_issue_payload(project_key: str, bug: BugReportInput) -> dict[str, Any]:
    """Build a Jira REST v2 issue payload with repro steps and screenshot metadata."""
    lines = [bug.description.strip()] if bug.description.strip() else []
    if bug.repro_steps:
        lines.append("\nh3. Reproduction Steps")
        for idx, step in enumerate(bug.repro_steps, start=1):
            lines.append(f"{idx}. {step}")
    if bug.screenshot_path:
        lines.append(f"\nh3. Screenshot Artifact\n{{code}}{bug.screenshot_path}{{code}}")

    priority_map = {"critical": "Highest", "high": "High", "medium": "Medium", "low": "Low"}
    return {
        "fields": {
            "project": {"key": project_key},
            "summary": bug.title[:255],
            "description": "\n".join(lines).strip() or bug.title,
            "issuetype": {"name": "Bug"},
            "priority": {"name": priority_map.get(bug.severity, "High")},
            "labels": bug.labels,
        }
    }


def format_linear_issue_payload(team_id: str, bug: BugReportInput) -> dict[str, Any]:
    """Build a Linear GraphQL ``issueCreate`` mutation payload."""
    lines = [bug.description.strip()] if bug.description.strip() else []
    if bug.repro_steps:
        lines.append("\n### Reproduction Steps")
        for idx, step in enumerate(bug.repro_steps, start=1):
            lines.append(f"{idx}. {step}")
    if bug.screenshot_path:
        lines.append(f"\n### Screenshot Artifact\n`{bug.screenshot_path}`")
    prio_map = {"critical": 1, "high": 2, "medium": 3, "low": 4}
    return {
        "query": (
            "mutation IssueCreate($input: IssueCreateInput!) { "
            "issueCreate(input: $input) { success issue { id identifier url } } }"
        ),
        "variables": {
            "input": {
                "teamId": team_id,
                "title": bug.title,
                "description": "\n".join(lines).strip() or bug.title,
                "priority": prio_map.get(bug.severity, 2),
            }
        },
    }


def format_github_check_payload(status: PRStatusInput) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "state": status.state,
        "context": status.context,
        "description": status.description[:140],
    }
    if status.target_url:
        payload["target_url"] = status.target_url
    return payload


def format_gitlab_status_payload(status: PRStatusInput) -> dict[str, Any]:
    state_map = {
        "pending": "pending",
        "success": "success",
        "failure": "failed",
        "error": "failed",
    }
    payload: dict[str, Any] = {
        "state": state_map[status.state],
        "name": status.context,
        "description": status.description[:140],
    }
    if status.target_url:
        payload["target_url"] = status.target_url
    return payload


class IntegrationsHub:
    """Unified outbound dispatcher for Slack, Jira, Linear, GitHub, and GitLab."""

    def __init__(
        self,
        config: IntegrationConfig | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_s: float = 15.0,
    ) -> None:
        self.config = config or IntegrationStore().load()
        self.transport = transport
        self.timeout_s = timeout_s

    async def send_slack_notification(
        self,
        title: str,
        message: str,
        *,
        status: Literal["passed", "failed", "warning", "info"] = "info",
        details_url: str | None = None,
    ) -> IntegrationDeliveryResult:
        if not self.config.slack_webhook_url:
            return IntegrationDeliveryResult(
                provider="slack",
                delivered=False,
                error="Slack webhook URL is not configured.",
            )
        payload = format_slack_payload(title, message, status=status, details_url=details_url)
        try:
            async with httpx.AsyncClient(timeout=self.timeout_s, transport=self.transport) as client:
                resp = await client.post(self.config.slack_webhook_url, json=payload)
            return IntegrationDeliveryResult(
                provider="slack",
                delivered=200 <= resp.status_code < 300,
                status_code=resp.status_code,
                response_body=resp.text[:500],
                error=None if 200 <= resp.status_code < 300 else f"HTTP {resp.status_code}",
            )
        except Exception as exc:
            return IntegrationDeliveryResult(provider="slack", delivered=False, error=str(exc))

    async def create_bug_report(self, bug: BugReportInput) -> IntegrationDeliveryResult:
        if bug.provider == "jira":
            if not (self.config.jira_base_url and self.config.jira_project_key and self.config.jira_api_token):
                return IntegrationDeliveryResult(
                    provider="jira",
                    delivered=False,
                    error="Jira integration is incomplete (base_url, project_key, api_token required).",
                )
            url = f"{self.config.jira_base_url.rstrip('/')}/rest/api/2/issue"
            payload = format_jira_issue_payload(self.config.jira_project_key, bug)
            auth = (self.config.jira_email, self.config.jira_api_token) if self.config.jira_email else None
            try:
                async with httpx.AsyncClient(timeout=self.timeout_s, transport=self.transport) as client:
                    resp = await client.post(url, json=payload, auth=auth)
                ext_id: str | None = None
                if 200 <= resp.status_code < 300:
                    try:
                        ext_id = str(resp.json().get("key") or resp.json().get("id") or "")
                    except Exception:
                        pass
                return IntegrationDeliveryResult(
                    provider="jira",
                    delivered=200 <= resp.status_code < 300,
                    status_code=resp.status_code,
                    response_body=resp.text[:500],
                    external_id=ext_id or None,
                    error=None if 200 <= resp.status_code < 300 else f"HTTP {resp.status_code}",
                )
            except Exception as exc:
                return IntegrationDeliveryResult(provider="jira", delivered=False, error=str(exc))

        # Linear
        if not (self.config.linear_api_key and self.config.linear_team_id):
            return IntegrationDeliveryResult(
                provider="linear",
                delivered=False,
                error="Linear integration is incomplete (api_key and team_id required).",
            )
        payload = format_linear_issue_payload(self.config.linear_team_id, bug)
        headers = {"Authorization": self.config.linear_api_key, "Content-Type": "application/json"}
        try:
            async with httpx.AsyncClient(timeout=self.timeout_s, transport=self.transport) as client:
                resp = await client.post("https://api.linear.app/graphql", json=payload, headers=headers)
            ext_id = None
            ok = 200 <= resp.status_code < 300
            if ok:
                try:
                    data = resp.json()
                    if data.get("errors"):
                        ok = False
                    issue = ((data.get("data") or {}).get("issueCreate") or {}).get("issue") or {}
                    ext_id = str(issue.get("identifier") or issue.get("id") or "") or None
                except Exception:
                    pass
            return IntegrationDeliveryResult(
                provider="linear",
                delivered=ok,
                status_code=resp.status_code,
                response_body=resp.text[:500],
                external_id=ext_id,
                error=None if ok else f"Linear request failed (HTTP {resp.status_code})",
            )
        except Exception as exc:
            return IntegrationDeliveryResult(provider="linear", delivered=False, error=str(exc))

    async def publish_pr_status(self, pr_status: PRStatusInput) -> IntegrationDeliveryResult:
        if pr_status.provider == "github":
            if not (self.config.github_token and self.config.github_repo):
                return IntegrationDeliveryResult(
                    provider="github",
                    delivered=False,
                    error="GitHub integration is incomplete (token and repo required).",
                )
            url = f"https://api.github.com/repos/{self.config.github_repo}/statuses/{pr_status.commit_sha}"
            headers = {
                "Authorization": f"Bearer {self.config.github_token}",
                "Accept": "application/vnd.github+json",
            }
            payload = format_github_check_payload(pr_status)
            try:
                async with httpx.AsyncClient(timeout=self.timeout_s, transport=self.transport) as client:
                    resp = await client.post(url, json=payload, headers=headers)
                return IntegrationDeliveryResult(
                    provider="github",
                    delivered=200 <= resp.status_code < 300,
                    status_code=resp.status_code,
                    response_body=resp.text[:500],
                    error=None if 200 <= resp.status_code < 300 else f"HTTP {resp.status_code}",
                )
            except Exception as exc:
                return IntegrationDeliveryResult(provider="github", delivered=False, error=str(exc))

        # GitLab
        if not (self.config.gitlab_token and self.config.gitlab_project_id):
            return IntegrationDeliveryResult(
                provider="gitlab",
                delivered=False,
                error="GitLab integration is incomplete (token and project_id required).",
            )
        url = (
            f"{self.config.gitlab_base_url.rstrip('/')}/api/v4/projects/"
            f"{self.config.gitlab_project_id}/statuses/{pr_status.commit_sha}"
        )
        headers = {"PRIVATE-TOKEN": self.config.gitlab_token}
        payload = format_gitlab_status_payload(pr_status)
        try:
            async with httpx.AsyncClient(timeout=self.timeout_s, transport=self.transport) as client:
                resp = await client.post(url, json=payload, headers=headers)
            return IntegrationDeliveryResult(
                provider="gitlab",
                delivered=200 <= resp.status_code < 300,
                status_code=resp.status_code,
                response_body=resp.text[:500],
                error=None if 200 <= resp.status_code < 300 else f"HTTP {resp.status_code}",
            )
        except Exception as exc:
            return IntegrationDeliveryResult(provider="gitlab", delivered=False, error=str(exc))
