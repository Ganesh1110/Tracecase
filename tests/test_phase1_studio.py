"""Phase 1 Studio DB, API, and service-layer tests."""

from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from tracecase.emulation import EmulationConfig
from tracecase.localization import LocaleMatrixResult, LocaleProfile
from tracecase.models import TestCase
from tracecase.replay.models import ReplayResult
from tracecase.ui.api import RecordRequest, ReplayRequest
from tracecase.ui.db import (
    create_execution_run,
    create_exploration_run,
    get_execution_run,
    get_exploration_graph,
    get_exploration_run,
    init_studio_db,
    list_exploration_runs,
    log_execution_step,
    save_exploration_page,
    update_execution_run_status,
    update_exploration_run_status,
)
from tracecase.ui.server import create_app
from tracecase.ui.service import recording_manager


@pytest.fixture
def temp_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    db_path = tmp_path / "studio.db"
    monkeypatch.setattr("tracecase.ui.db.DEFAULT_STUDIO_DB_PATH", db_path)
    init_studio_db(db_path)
    return db_path


def _case(tmp_path: Path) -> tuple[Path, TestCase]:
    case = TestCase(
        id="tc_phase1",
        name="Phase 1",
        created_at=datetime.now(),
        start_url="https://example.test",
        browser="chromium",
        viewport={"width": 1280, "height": 720},
        user_agent="Tracecase",
        steps=[],
        total_duration=0.0,
        total_steps=0,
    )
    path = tmp_path / "testcase.json"
    path.write_text(case.model_dump_json(), encoding="utf-8")
    return path, case


def _replay_result(case_id: str = "tc_phase1") -> ReplayResult:
    now = datetime.now()
    return ReplayResult(
        testcase_id=case_id,
        started_at=now,
        finished_at=now,
        status="passed",
        exit_code=0,
        accessibility_summary={"total_violations": 0, "passed": True},
        emulation={"locale": "fr-FR"},
    )


def test_execution_extras_persist_round_trip(temp_db: Path) -> None:
    run = create_execution_run("tc_phase1", "Phase 1", db_path=temp_db)
    run_id = run["id"]

    update_execution_run_status(
        run_id,
        status="passed",
        emulation={"locale": "fr-FR", "timezone_id": "Europe/Paris"},
        web_vitals={"lcp_ms": 123.0, "cls": 0.01},
        performance_budget={"passed": True, "breaches": []},
        accessibility_summary={"total_violations": 2, "passed": False},
        language_verification={"expected_locale": "fr-FR", "matched": True},
        devtools_snapshot={"dom": {"title": "Bonjour"}},
        final_screenshot="final_fr-FR.png",
        db_path=temp_db,
    )
    log_execution_step(
        execution_id=run_id,
        step_number=1,
        action_type="navigate",
        status="passed",
        duration_ms=12.5,
        accessibility={"violations": [{"id": "image-alt"}]},
        performance={"lcp_ms": 100.0},
        performance_budget={"passed": False},
        db_path=temp_db,
    )

    loaded = get_execution_run(run_id, db_path=temp_db)
    assert loaded is not None
    assert loaded["emulation"]["locale"] == "fr-FR"
    assert loaded["web_vitals"]["lcp_ms"] == 123.0
    assert loaded["performance_budget"]["passed"] is True
    assert loaded["accessibility_summary"]["total_violations"] == 2
    assert loaded["language_verification"]["matched"] is True
    assert loaded["devtools"]["dom"]["title"] == "Bonjour"
    assert loaded["final_screenshot"] == "final_fr-FR.png"
    assert loaded["step_logs"][0]["accessibility"]["violations"][0]["id"] == "image-alt"
    assert loaded["step_logs"][0]["performance"]["lcp_ms"] == 100.0
    assert loaded["step_logs"][0]["performance_budget"]["passed"] is False


def test_exploration_audit_and_vitals_persist(temp_db: Path) -> None:
    config = {
        "max_depth": 2,
        "allowed_origins": ["https://example.test"],
        "accessibility": True,
        "performance": True,
        "emulation": {"locale": "fr-FR"},
    }
    create_exploration_run("exp_phase1", "default_project", "https://example.test", config, db_path=temp_db)
    save_exploration_page(
        "exp_phase1",
        {
            "id": "node_1",
            "url": "https://example.test/",
            "normalized_url": "https://example.test/",
            "title": "Accueil",
            "depth": 0,
            "state_fingerprint": "fp1",
            "status_code": 200,
            "forms": [],
            "interactive_elements": [],
            "links": [],
            "accessibility": {
                "url": "https://example.test/",
                "violations": [{"id": "image-alt", "impact": "critical"}],
                "passes": 3,
            },
            "web_vitals": {"url": "https://example.test/", "lcp_ms": 420.0, "cls": 0.02},
        },
        db_path=temp_db,
    )
    update_exploration_run_status(
        "exp_phase1",
        status="completed",
        pages_discovered=1,
        transitions_discovered=0,
        forms_discovered=0,
        finished_at=datetime.now().isoformat(),
        accessibility_summary={"total_violations": 1, "passed": False},
        performance_summary={"average_lcp_ms": 420.0, "budget": {"passed": True}},
        emulation={"locale": "fr-FR"},
        db_path=temp_db,
    )

    run = get_exploration_run("exp_phase1", db_path=temp_db)
    assert run is not None
    assert run["accessibility_summary"]["total_violations"] == 1
    assert run["performance_summary"]["average_lcp_ms"] == 420.0
    assert run["emulation"]["locale"] == "fr-FR"

    listed = list_exploration_runs(db_path=temp_db)
    assert any(item["id"] == "exp_phase1" for item in listed)

    graph = get_exploration_graph("exp_phase1", db_path=temp_db)
    assert graph["accessibility_summary"]["total_violations"] == 1
    assert graph["performance_summary"]["budget"]["passed"] is True
    node = graph["nodes"]["https://example.test/"]
    assert node["accessibility"]["violations"][0]["id"] == "image-alt"
    assert node["web_vitals"]["lcp_ms"] == 420.0


def test_request_models_merge_flat_and_nested_emulation() -> None:
    record = RecordRequest(
        url="https://example.test",
        device="iphone_18",
        locale="fr-FR",
        emulation={"timezone_id": "Europe/Paris", "locale": "de-DE"},
    )
    payload = record.emulation_payload()
    assert payload is not None
    assert payload["device"] == "iphone_18"
    assert payload["locale"] == "fr-FR"
    assert payload["timezone_id"] == "Europe/Paris"
    assert RecordRequest(url="https://example.test").emulation_payload() is None

    replay = ReplayRequest(latitude=1.5, longitude=2.5, device="pixel_8_pro")
    assert replay.emulation_payload() == {
        "device": "pixel_8_pro",
        "latitude": 1.5,
        "longitude": 2.5,
    }


def test_devices_and_locale_matrix_endpoints(temp_db: Path) -> None:
    client = TestClient(create_app())

    devices = client.get("/api/devices/presets")
    assert devices.status_code == 200
    body = devices.json()
    assert any(item["id"] == "iphone_18" for item in body["device_presets"])
    assert any(item["id"] == "laptop" for item in body["responsive_breakpoints"])

    available = client.get("/api/devices/available")
    assert available.status_code == 200
    available_body = available.json()
    assert any(
        item["id"] == "iphone_18" for item in available_body["mobile_emulation_presets"]
    )
    assert len(available_body["responsive_breakpoints"]) > 0

    matrix = client.get("/api/locales/matrix")
    assert matrix.status_code == 200
    locales = [item["locale"] for item in matrix.json()["locales"]]
    assert "en-US" in locales
    assert "fr-FR" in locales
    assert "ar-SA" in locales


def test_accessibility_endpoint_passes_flags(temp_db: Path, tmp_path: Path) -> None:
    path, case = _case(tmp_path)
    with (
        patch("tracecase.ui.api.resolve_testcase_file", return_value=(path, case)),
        patch("tracecase.ui.api.execute_replay", new=AsyncMock(return_value=_replay_result())) as replay,
    ):
        response = TestClient(create_app()).post(
            "/api/testcases/tc_phase1/accessibility",
            json={"device": "iphone_18", "locale": "fr-FR", "a11y_severity_filter": ["critical"]},
        )
    assert response.status_code == 200
    assert response.json()["status"] == "passed"
    kwargs = replay.await_args.kwargs
    assert kwargs["accessibility"] is True
    assert kwargs["devtools"] is True
    assert kwargs["capture_final_screenshot"] is True
    assert kwargs["emulation"]["device"] == "iphone_18"
    assert kwargs["emulation"]["locale"] == "fr-FR"
    assert kwargs["a11y_severity_filter"] == ["critical"]


def test_performance_endpoint_passes_budget(temp_db: Path, tmp_path: Path) -> None:
    path, case = _case(tmp_path)
    with (
        patch("tracecase.ui.api.resolve_testcase_file", return_value=(path, case)),
        patch("tracecase.ui.api.execute_replay", new=AsyncMock(return_value=_replay_result())) as replay,
    ):
        response = TestClient(create_app()).post(
            "/api/testcases/tc_phase1/performance",
            json={"budget": {"lcp_ms": 2500}, "budget_fail": True},
        )
    assert response.status_code == 200
    kwargs = replay.await_args.kwargs
    assert kwargs["performance"] is True
    assert kwargs["budget"] == {"lcp_ms": 2500}
    assert kwargs["budget_fail"] is True


def test_locale_matrix_endpoint(temp_db: Path, tmp_path: Path) -> None:
    path, case = _case(tmp_path)
    now = datetime.now()
    profile = LocaleProfile(
        id="fr-fr",
        name="Français",
        locale="fr-FR",
        accept_language="fr-FR,fr;q=0.9",
        timezone_id="Europe/Paris",
        expected_language="fr",
    )
    matrix_result = LocaleMatrixResult(
        testcase_id=case.id,
        started_at=now,
        finished_at=now,
        locales=[],
        status="passed",
        exit_code=0,
    )
    with (
        patch("tracecase.ui.api.resolve_testcase_file", return_value=(path, case)),
        patch(
            "tracecase.localization.run_locale_matrix",
            new=AsyncMock(return_value=matrix_result),
        ) as run_matrix,
    ):
        response = TestClient(create_app()).post(
            "/api/testcases/tc_phase1/locales",
            json={"locales": ["fr-FR"], "device": "iphone_18", "expected_text": "Bonjour"},
        )
    assert response.status_code == 200
    assert response.json()["status"] == "passed"
    kwargs = run_matrix.await_args.kwargs
    assert kwargs["device"] == "iphone_18"
    assert kwargs["expected_text"] == "Bonjour"
    assert profile.locale == "fr-FR"


def test_recording_manager_forwards_emulation(tmp_path: Path) -> None:
    recording_manager.current_session = None
    recording_manager._recorder = None

    mock_rec = MagicMock()
    finish_event = asyncio.Event()

    async def mock_run() -> None:
        await finish_event.wait()

    mock_rec.run = mock_run
    mock_rec.stop_recording = MagicMock(side_effect=finish_event.set)
    mock_rec.ready_event = asyncio.Event()
    mock_rec.ready_event.set()
    mock_rec.emulation = EmulationConfig(device="iphone_18", locale="fr-FR")

    async def _start() -> None:
        with (
            patch("tracecase.ui.service.Recorder", return_value=mock_rec) as recorder_cls,
            patch("tracecase.streaming.get_streaming_session_manager") as stream_cls,
        ):
            stream_cls.return_value = MagicMock()
            session = await recording_manager.start(
                url="https://example.test",
                name="Emulated",
                output_dir=tmp_path / "rec",
                headless=True,
                emulation={"device": "iphone_18", "locale": "fr-FR"},
            )
            assert session["emulation"]["locale"] == "fr-FR"
            assert session["emulation"]["device"] == "iphone_18"
            assert recorder_cls.call_args.kwargs["emulation"] == {
                "device": "iphone_18",
                "locale": "fr-FR",
            }
            await recording_manager.stop()

    asyncio.run(_start())
