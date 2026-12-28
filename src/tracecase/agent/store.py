"""JSON-backed persistence store for Local QA Agent task state."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from tracecase.agent.models import AgentTaskState


class AgentTaskStore:
    """Persist and reload ``AgentTaskState`` snapshots on local disk."""

    def __init__(self, base_dir: Path | str | None = None) -> None:
        self.base_dir = Path(base_dir) if base_dir else Path.home() / ".tracecase" / "agent_tasks"

    def _task_path(self, task_id: str) -> Path:
        safe_id = "".join(c for c in task_id if c.isalnum() or c in ("_", "-"))
        return self.base_dir / f"{safe_id}.json"

    def save(self, state: AgentTaskState) -> Path:
        self.base_dir.mkdir(parents=True, exist_ok=True)
        state.updated_at = datetime.now().isoformat()
        target = self._task_path(state.task_id)
        target.write_text(json.dumps(state.model_dump(mode="json"), indent=2), encoding="utf-8")
        return target

    def load(self, task_id: str) -> AgentTaskState | None:
        path = self._task_path(task_id)
        if not path.exists():
            return None
        return AgentTaskState.model_validate_json(path.read_text(encoding="utf-8"))

    def list_tasks(self, project_id: str | None = None) -> list[AgentTaskState]:
        if not self.base_dir.exists():
            return []
        tasks: list[AgentTaskState] = []
        for path in sorted(self.base_dir.glob("*.json"), reverse=True):
            try:
                task = AgentTaskState.model_validate_json(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            if project_id is None or task.project_id == project_id:
                tasks.append(task)
        return tasks
