"""Verification tests for internal QA release hardening (CORS, API token auth, corpus reindex)."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tracecase.ui.server import create_app


def test_cors_defaults_to_loopback_origins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TRACECASE_ALLOWED_ORIGINS", raising=False)
    monkeypatch.delenv("TRACECASE_API_TOKEN", raising=False)
    app = create_app()
    client = TestClient(app)

    res_local = client.options(
        "/api/settings",
        headers={
            "Origin": "http://127.0.0.1:8000",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert res_local.headers.get("access-control-allow-origin") == "http://127.0.0.1:8000"

    res_evil = client.options(
        "/api/settings",
        headers={
            "Origin": "https://evil.example.com",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert res_evil.headers.get("access-control-allow-origin") is None


def test_api_token_guard_protects_api_routes_when_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TRACECASE_API_TOKEN", "qa-internal-secret-token")
    app = create_app()
    client = TestClient(app)

    # Unauthenticated request denied
    assert client.get("/api/settings").status_code == 401
    # Wrong token denied
    assert client.get("/api/settings", headers={"Authorization": "Bearer wrong"}).status_code == 401
    # Valid Bearer token allowed
    assert (
        client.get("/api/settings", headers={"Authorization": "Bearer qa-internal-secret-token"}).status_code
        == 200
    )
    # Valid X-Tracecase-Token allowed
    assert (
        client.get("/api/settings", headers={"X-Tracecase-Token": "qa-internal-secret-token"}).status_code
        == 200
    )


def test_knowledge_reindex_rejects_outside_workspace_and_indexes_with_provenance(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.delenv("TRACECASE_API_TOKEN", raising=False)
    app = create_app()
    client = TestClient(app)

    # Traversal outside workspace root must be rejected
    bad = client.post(
        "/api/agent/knowledge/reindex",
        json={"directory": "/etc", "project_id": "qa_proj", "environment": "staging"},
    )
    assert bad.status_code == 400

    # Valid reindex inside workspace (using a temporary subdir under cwd)
    monkeypatch.chdir(tmp_path)
    rec_dir = tmp_path / "sample_rec"
    rec_dir.mkdir()
    (rec_dir / "testcase.json").write_text(
        json.dumps(
            {
                "id": "tc_reindex_1",
                "name": "Reindexed Checkout",
                "start_url": "http://127.0.0.1:8000/checkout",
                "browser": "chromium",
                "created_at": datetime.now().isoformat(),
                "viewport": {"width": 1280, "height": 720},
                "user_agent": "pytest",
                "total_duration": 1.0,
                "total_steps": 1,
                "steps": [
                    {
                        "number": 1,
                        "timestamp": 0.1,
                        "action_type": "click",
                        "description_short": "Click pay",
                        "description_detailed": "Click pay button",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    from tracecase.index import store as idx_store

    corpus_db = tmp_path / "corpus.db"
    monkeypatch.setattr(idx_store, "DEFAULT_DB_PATH", corpus_db)
    ok = client.post(
        "/api/agent/knowledge/reindex",
        json={"directory": "sample_rec", "project_id": "qa_proj", "environment": "staging"},
    )
    assert ok.status_code == 200
    body = ok.json()
    assert body["indexed"] == 1
    assert body["project_id"] == "qa_proj"
    assert body["environment"] == "staging"
