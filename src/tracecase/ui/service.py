"""Backend service layer for Tracecase Web Studio."""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from tracecase.codegen.pytest_exporter import generate_pytest_code
from tracecase.emulation import EmulationConfig
from tracecase.exporters.html_exporter import HTMLExporter
from tracecase.exporters.markdown_exporter import MarkdownExporter
from tracecase.models import ElementInfo, Step, TestCase
from tracecase.recorder import Recorder
from tracecase.replay.engine import ReplayEngine
from tracecase.replay.models import ReplayResult
from tracecase.replay.visual import VisualDiffResult, compare_images

logger = logging.getLogger("tracecase.ui.service")


class RecordingSessionManager:
    """Tracks active and recent recording sessions."""

    def __init__(self) -> None:
        self.current_session: dict[str, Any] | None = None
        self._lock = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None
        self._recorder: Recorder | None = None

    async def start(
        self,
        url: str,
        name: str | None = None,
        output_dir: Path | str | None = None,
        browser_type: str = "chromium",
        headless: bool = False,
        timeout: int = 0,
        project_id: str = "default_project",
        embedded: bool = True,
        emulation: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Start a new recording session."""
        if embedded and (timeout == 30000 or timeout is None):
            timeout = 0
        async with self._lock:
            if self.current_session and self.current_session.get("status") in ("recording", "paused"):
                raise RuntimeError("A recording session is already active.")

            session_id = f"rec_{uuid.uuid4().hex[:8]}"
            stream_token = secrets.token_urlsafe(32)
            safe_name = (
                name.strip()
                if name and name.strip()
                else f"Recorded Test {datetime.now().strftime('%Y-%m-%d %H:%M')}"
            )

            # Target output folder
            if output_dir:
                target_dir = Path(output_dir)
            else:
                slug = "".join(
                    c if c.isalnum() or c in ("-", "_") else "_" for c in safe_name.lower()
                )
                target_dir = Path("recordings") / f"{slug}_{session_id}"

            target_dir.mkdir(parents=True, exist_ok=True)
            (target_dir / "screenshots").mkdir(exist_ok=True)

            self.current_session = {
                "session_id": session_id,
                "stream_token": stream_token,
                "project_id": project_id,
                "name": safe_name,
                "url": url,
                "browser": browser_type,
                "status": "recording",
                "is_paused": False,
                "embedded": embedded,
                "output_dir": str(target_dir),
                "started_at": datetime.now().isoformat(),
                "completed_at": None,
                "error": None,
                "testcase_id": None,
                "steps": [],
                "console_errors_count": 0,
                "network_requests_count": 0,
                "emulation": emulation,
            }

            # Create and register recorder immediately
            from tracecase.streaming import get_streaming_session_manager

            stream_mgr = get_streaming_session_manager()
            recorder = Recorder(
                output_dir=target_dir,
                start_url=url,
                name=safe_name,
                browser_type=browser_type,
                headless=headless,
                viewport=(1280, 720),
                timeout=timeout,
                auto_start=True,
                embedded=embedded,
                session_id=session_id,
                stream_token=stream_token,
                project_id=project_id,
                emulation=emulation,
            )
            recorder_emulation = getattr(recorder, "emulation", None)
            if (
                isinstance(recorder_emulation, EmulationConfig)
                and self.current_session is not None
            ):
                self.current_session["emulation"] = recorder_emulation.summarize()
            stream_mgr.register_session(recorder)
            self._recorder = recorder

            # Spawn recording task
            self._task = asyncio.create_task(
                self._run_recorder_task(
                    recorder=recorder,
                    session_id=session_id,
                    target_dir=target_dir,
                    project_id=project_id,
                )
            )

            # Wait for recorder to be initialized and ready
            try:
                await asyncio.wait_for(recorder.ready_event.wait(), timeout=15.0)
            except TimeoutError:
                logger.warning("Recorder ready event timed out for session %s", session_id)

            return dict(self.current_session)

    async def _run_recorder_task(
        self,
        recorder: Recorder,
        session_id: str,
        target_dir: Path,
        project_id: str = "default_project",
    ) -> None:
        from tracecase.streaming import get_streaming_session_manager

        stream_mgr = get_streaming_session_manager()
        try:

            def on_step_recorded(step: Step) -> None:
                if (
                    not self.current_session
                    or self.current_session.get("session_id") != session_id
                    or self.current_session.get("is_paused")
                ):
                    return
                step_dict = step.model_dump(mode="json")
                self.current_session["steps"].append(step_dict)
                self.current_session["console_errors_count"] = len(recorder.page_errors)
                self.current_session["network_requests_count"] = len(recorder.network_requests)
                from tracecase.ui.broadcaster import broadcast_recording_event

                asyncio.create_task(
                    broadcast_recording_event(
                        session_id=session_id,
                        event_type="recording_step",
                        data={
                            "step": step_dict,
                            "total_steps": len(self.current_session["steps"]),
                            "console_errors_count": len(recorder.page_errors),
                            "network_requests_count": len(recorder.network_requests),
                        },
                    )
                )

            recorder.step_callback = on_step_recorded
            self._recorder = recorder
            await recorder.run()

            # Data preservation (BUG-012): If recording has steps but wasn't exported via Stop, export now
            tc_file = target_dir / "testcase.json"
            if not tc_file.exists() and recorder.steps:
                logger.info("Preserving %d recorded steps on session end (BUG-012)", len(recorder.steps))
                await recorder._export_testcase()

            # Find generated testcase.json
            testcase_id = None
            if tc_file.exists():
                try:
                    data = json.loads(tc_file.read_text(encoding="utf-8"))
                    testcase_id = data.get("id")
                    tc = TestCase.model_validate(data)
                    from tracecase.index.store import index_testcase
                    from tracecase.ui.db import sync_testcase_meta

                    sync_testcase_meta(tc, tc_file, project_id=project_id)
                    index_testcase(tc, tc_file)
                except Exception as exc:
                    logger.warning("Could not sync recorded test case to index: %s", exc)

            if self.current_session and self.current_session.get("session_id") == session_id:
                self.current_session["status"] = "completed"
                self.current_session["completed_at"] = datetime.now().isoformat()
                self.current_session["testcase_id"] = testcase_id

            from tracecase.ui.broadcaster import broadcast_recording_event

            await broadcast_recording_event(
                session_id=session_id,
                event_type="recording_completed",
                data={"status": "completed", "testcase_id": testcase_id},
            )
        except Exception as exc:
            logger.exception("Recording failed: %s", exc)
            if self.current_session and self.current_session.get("session_id") == session_id:
                self.current_session["status"] = "error"
                self.current_session["error"] = str(exc)
                self.current_session["completed_at"] = datetime.now().isoformat()

            from tracecase.ui.broadcaster import broadcast_recording_event

            await broadcast_recording_event(
                session_id=session_id,
                event_type="recording_error",
                data={"status": "error", "error": str(exc)},
            )
        finally:
            stream_mgr.unregister_session(session_id)
            self._recorder = None

    async def pause(self) -> dict[str, Any]:
        """Pause active recording."""
        async with self._lock:
            if not self.current_session or self.current_session.get("status") != "recording":
                return self.get_status()
            if self._recorder:
                await self._recorder.pause_recording()
            self.current_session["status"] = "paused"
            self.current_session["is_paused"] = True
            from tracecase.ui.broadcaster import broadcast_recording_event

            await broadcast_recording_event(
                session_id=self.current_session["session_id"],
                event_type="recording_paused",
                data={"status": "paused"},
            )
            return self.get_status()

    async def resume(self) -> dict[str, Any]:
        """Resume paused recording."""
        async with self._lock:
            if not self.current_session or self.current_session.get("status") != "paused":
                return self.get_status()
            if self._recorder:
                await self._recorder.resume_recording()
            self.current_session["status"] = "recording"
            self.current_session["is_paused"] = False
            from tracecase.ui.broadcaster import broadcast_recording_event

            await broadcast_recording_event(
                session_id=self.current_session["session_id"],
                event_type="recording_resumed",
                data={"status": "recording"},
            )
            return self.get_status()

    async def stop(self) -> dict[str, Any]:
        """Stop an active recording session and finalize test case generation."""
        async with self._lock:
            if not self.current_session or self.current_session.get("status") not in ("recording", "paused"):
                return self.get_status()

            if self._recorder:
                try:
                    await self._recorder.stop_recording()
                except Exception as exc:
                    logger.warning("Error stopping recorder: %s", exc)

            if self._task and not self._task.done():
                try:
                    await asyncio.wait_for(asyncio.shield(self._task), timeout=5.0)
                except Exception:
                    pass

            return self.get_status()

    def get_status(self) -> dict[str, Any]:
        """Return the current recorder session status with elapsed time."""
        if not self.current_session:
            return {"status": "idle"}
        res = dict(self.current_session)
        if res.get("started_at"):
            try:
                start_dt = datetime.fromisoformat(res["started_at"])
                end_dt = (
                    datetime.fromisoformat(res["completed_at"])
                    if res.get("completed_at")
                    else datetime.now()
                )
                res["elapsed_seconds"] = max(0, int((end_dt - start_dt).total_seconds()))
            except Exception:
                res["elapsed_seconds"] = 0
        res["steps_count"] = len(res.get("steps") or [])
        return res


# Singleton recording manager
recording_manager = RecordingSessionManager()


def find_testcase_files(search_paths: list[Path] | None = None) -> list[Path]:
    """Find all testcase.json files in designated directories."""
    if search_paths is None:
        search_paths = [Path("recordings"), Path(".")]

    found: list[Path] = []
    seen: set[str] = set()

    for base in search_paths:
        if not base.exists():
            continue
        # Scan for testcase.json
        for path in base.glob("**/testcase.json"):
            resolved = str(path.resolve())
            if resolved not in seen:
                seen.add(resolved)
                found.append(path)

    return found


def list_testcases(
    search_paths: list[Path] | None = None,
    project_id: str | None = None,
) -> list[dict[str, Any]]:
    """Scan and list all recorded test cases with summary metadata."""
    from tracecase.ui.db import get_connection
    meta_map = {}
    try:
        conn = get_connection()
        try:
            rows = conn.execute("SELECT id, project_id FROM testcases_meta").fetchall()
            meta_map = {r["id"]: r["project_id"] for r in rows}
        finally:
            conn.close()
    except Exception:
        pass

    files = find_testcase_files(search_paths)
    cases: list[dict[str, Any]] = []

    for f in files:
        try:
            content = f.read_text(encoding="utf-8")
            data = json.loads(content)
            case_id = data.get("id", f.parent.name)
            tc_proj_id = meta_map.get(case_id, "default_project")
            if project_id and tc_proj_id != project_id:
                continue

            name = data.get("name", f.parent.name)
            created_at = data.get("created_at", "")
            start_url = data.get("start_url", "")
            browser = data.get("browser", "chromium")
            steps = data.get("steps", [])
            total_steps = data.get("total_steps", len(steps))
            total_duration = data.get("total_duration", 0.0)

            # Locate first screenshot for preview
            thumbnail: str | None = None
            if steps:
                first_step = steps[0]
                shot = first_step.get("screenshot_path") or first_step.get(
                    "screenshot_with_highlight"
                )
                if shot:
                    thumbnail = str(Path(shot).name)

            cases.append(
                {
                    "id": case_id,
                    "project_id": tc_proj_id,
                    "name": name,
                    "created_at": created_at,
                    "start_url": start_url,
                    "browser": browser,
                    "total_steps": total_steps,
                    "total_duration": total_duration,
                    "folder": str(f.parent),
                    "file_path": str(f),
                    "thumbnail": thumbnail,
                }
            )
        except Exception as exc:
            logger.warning("Failed to parse testcase file %s: %s", f, exc)

    # Sort descending by created_at or name
    cases.sort(key=lambda x: str(x.get("created_at", "")), reverse=True)
    return cases


def resolve_testcase_file(
    identifier: str, search_paths: list[Path] | None = None
) -> tuple[Path, TestCase]:
    """Find and load a TestCase by ID, directory name, or direct path."""
    # Check if direct file path
    direct_path = Path(identifier)
    if direct_path.is_file() and direct_path.name == "testcase.json":
        data = json.loads(direct_path.read_text(encoding="utf-8"))
        return direct_path, TestCase.model_validate(data)
    if direct_path.is_dir() and (direct_path / "testcase.json").exists():
        target = direct_path / "testcase.json"
        data = json.loads(target.read_text(encoding="utf-8"))
        return target, TestCase.model_validate(data)

    # Search among all discovered test cases
    files = find_testcase_files(search_paths)
    for f in files:
        if f.parent.name == identifier:
            data = json.loads(f.read_text(encoding="utf-8"))
            return f, TestCase.model_validate(data)
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
            if data.get("id") == identifier:
                return f, TestCase.model_validate(data)
        except Exception:
            continue

    raise FileNotFoundError(f"Test case '{identifier}' not found.")


def get_screenshot_file(identifier: str, filename: str) -> Path:
    """Locate a screenshot inside a testcase's directory safely."""
    tc_file, _ = resolve_testcase_file(identifier)
    base_dir = tc_file.parent

    # Prevent path traversal
    safe_name = Path(filename).name
    candidate_1 = base_dir / "screenshots" / safe_name
    if candidate_1.exists():
        return candidate_1

    candidate_2 = base_dir / safe_name
    if candidate_2.exists():
        return candidate_2

    raise FileNotFoundError(f"Screenshot '{filename}' not found for test case '{identifier}'.")


async def execute_replay(
    identifier: str,
    browser_type: str | None = None,
    headed: bool = False,
    timeout: int = 30000,
    heal: bool = True,
    assertions_enabled: bool = True,
    visual_diff: bool = False,
    diff_threshold: float = 0.1,
    diff_fail: bool = False,
    emulation: dict[str, Any] | None = None,
    accessibility: bool = False,
    a11y_severity_filter: list[str] | None = None,
    a11y_min_severity: str | None = None,
    a11y_tags: list[str] | None = None,
    accessibility_fail: bool = False,
    performance: bool = False,
    budget: dict[str, Any] | None = None,
    budget_fail: bool = False,
    devtools: bool = False,
    verify_language: bool = False,
    expected_locale_text: str | None = None,
    capture_final_screenshot: bool = False,
) -> ReplayResult:
    """Run ReplayEngine on a test case and return the result."""
    tc_file, testcase = resolve_testcase_file(identifier)
    testcase_dir = tc_file.parent
    output_dir = testcase_dir / "replay_runs" / datetime.now().strftime("%Y%m%d_%H%M%S")
    output_dir.mkdir(parents=True, exist_ok=True)

    engine = ReplayEngine(
        testcase=testcase,
        browser_type=browser_type or testcase.browser,
        headless=not headed,
        timeout=timeout,
        heal=heal,
        assertions_enabled=assertions_enabled,
        visual_diff=visual_diff,
        diff_threshold=diff_threshold,
        visual_fail=diff_fail,
        output_dir=output_dir,
        testcase_dir=testcase_dir,
        emulation=emulation,
        accessibility=accessibility,
        a11y_severity_filter=a11y_severity_filter,
        a11y_min_severity=a11y_min_severity,
        a11y_tags=a11y_tags,
        accessibility_fail=accessibility_fail,
        performance=performance,
        budget=budget,
        budget_fail=budget_fail,
        devtools=devtools,
        verify_language=verify_language,
        expected_locale_text=expected_locale_text,
        capture_final_screenshot=capture_final_screenshot,
    )

    result = await engine.run()
    return result


def export_pytest_code(identifier: str) -> str:
    """Generate Playwright pytest code for a test case."""
    _, testcase = resolve_testcase_file(identifier)
    return generate_pytest_code(testcase)


def save_testcase(tc_file: Path, testcase: TestCase) -> None:
    """Persist updated TestCase to disk and refresh HTML/Markdown reports."""
    tc_file.write_text(testcase.model_dump_json(indent=2), encoding="utf-8")

    # Refresh HTML and Markdown reports
    try:
        HTMLExporter().export(testcase, tc_file.parent)
        MarkdownExporter().export(testcase, tc_file.parent)
    except Exception as exc:
        logger.warning("Could not refresh HTML/MD reports for %s: %s", tc_file, exc)


def update_testcase_step(
    identifier: str, step_number: int, update_data: dict[str, Any]
) -> TestCase:
    """Update fields of an existing step in a testcase."""
    tc_file, testcase = resolve_testcase_file(identifier)
    target_step: Step | None = None
    for s in testcase.steps:
        if s.number == step_number:
            target_step = s
            break

    if target_step is None:
        raise ValueError(f"Step {step_number} not found in test case {identifier}")

    if "action_type" in update_data and update_data["action_type"]:
        target_step.action_type = update_data["action_type"]
    if "input_value" in update_data:
        target_step.input_value = update_data["input_value"]
    if "key" in update_data:
        target_step.key = update_data["key"]
    if "url" in update_data:
        target_step.url = update_data["url"]
    if "description_short" in update_data and update_data["description_short"]:
        target_step.description_short = update_data["description_short"]
    if "description_detailed" in update_data and update_data["description_detailed"]:
        target_step.description_detailed = update_data["description_detailed"]

    # Update element info if provided
    if "element" in update_data and isinstance(update_data["element"], dict):
        elem_data = update_data["element"]
        if target_step.element is None:
            target_step.element = ElementInfo(
                selector=elem_data.get("selector", ""),
                xpath=elem_data.get("xpath"),
                tag_name=elem_data.get("tag_name", "button"),
                text=elem_data.get("text"),
                attributes=elem_data.get("attributes", {}),
                bounding_box=elem_data.get(
                    "bounding_box", {"x": 0, "y": 0, "width": 0, "height": 0}
                ),
            )
        else:
            if "selector" in elem_data:
                target_step.element.selector = elem_data["selector"]
            if "xpath" in elem_data:
                target_step.element.xpath = elem_data["xpath"]
            if "text" in elem_data:
                target_step.element.text = elem_data["text"]
            if "tag_name" in elem_data:
                target_step.element.tag_name = elem_data["tag_name"]

    save_testcase(tc_file, testcase)
    return testcase


def reorder_testcase_step(identifier: str, step_number: int, direction: str) -> TestCase:
    """Move a step up or down in the sequence and re-index numbers."""
    tc_file, testcase = resolve_testcase_file(identifier)
    idx = -1
    for i, s in enumerate(testcase.steps):
        if s.number == step_number:
            idx = i
            break

    if idx == -1:
        raise ValueError(f"Step {step_number} not found in test case {identifier}")

    if direction == "up" and idx > 0:
        testcase.steps[idx], testcase.steps[idx - 1] = testcase.steps[idx - 1], testcase.steps[idx]
    elif direction == "down" and idx < len(testcase.steps) - 1:
        testcase.steps[idx], testcase.steps[idx + 1] = testcase.steps[idx + 1], testcase.steps[idx]
    else:
        return testcase

    # Re-index all step numbers
    for i, step in enumerate(testcase.steps):
        step.number = i + 1

    save_testcase(tc_file, testcase)
    return testcase


def delete_testcase_step(identifier: str, step_number: int) -> TestCase:
    """Delete a step from the test case and re-index remaining steps."""
    tc_file, testcase = resolve_testcase_file(identifier)
    testcase.steps = [s for s in testcase.steps if s.number != step_number]

    # Re-index step numbers
    for i, step in enumerate(testcase.steps):
        step.number = i + 1

    testcase.total_steps = len(testcase.steps)
    save_testcase(tc_file, testcase)
    return testcase


def add_testcase_step(
    identifier: str, step_data: dict[str, Any], position: int | None = None
) -> TestCase:
    """Add a new step to the test case at the given position (1-based) or append."""
    tc_file, testcase = resolve_testcase_file(identifier)
    action_type = step_data.get("action_type", "click")
    selector = step_data.get("selector") or (
        step_data.get("element", {}).get("selector")
        if isinstance(step_data.get("element"), dict)
        else ""
    )

    elem: ElementInfo | None = None
    if selector:
        elem = ElementInfo(
            selector=selector,
            xpath=step_data.get("xpath"),
            tag_name=step_data.get("tag_name", "button"),
            text=step_data.get("text"),
            attributes={},
            bounding_box={"x": 0.0, "y": 0.0, "width": 0.0, "height": 0.0},
        )

    short_desc = step_data.get("description_short")
    if not short_desc:
        if action_type == "navigate":
            short_desc = f"Navigate to {step_data.get('url', '')}"
        elif action_type == "input":
            short_desc = f"Enter '{step_data.get('input_value', '')}' into {selector or 'field'}"
        else:
            short_desc = f"{action_type.capitalize()} on {selector or 'element'}"

    new_step = Step(
        number=len(testcase.steps) + 1,
        timestamp=datetime.now(),
        action_type=action_type,
        element=elem,
        url=step_data.get("url"),
        input_value=step_data.get("input_value"),
        key=step_data.get("key"),
        description_short=short_desc,
        description_detailed=step_data.get("description_detailed", short_desc),
    )

    if position is not None and 1 <= position <= len(testcase.steps):
        testcase.steps.insert(position - 1, new_step)
    else:
        testcase.steps.append(new_step)

    # Re-index
    for i, step in enumerate(testcase.steps):
        step.number = i + 1

    testcase.total_steps = len(testcase.steps)
    save_testcase(tc_file, testcase)
    return testcase


def add_custom_assertion(identifier: str, assertion_data: dict[str, Any]) -> TestCase:
    """Attach a user-defined assertion to a step in the testcase."""
    tc_file, testcase = resolve_testcase_file(identifier)
    new_assertion = {
        "kind": assertion_data["kind"],
        "target": assertion_data.get("target"),
        "expected": assertion_data.get("expected"),
        "step_number": int(assertion_data.get("step_number", 1)),
        "source": "manual",
        "confidence": 1.0,
        "enforced": bool(assertion_data.get("enforced", True)),
    }
    testcase.custom_assertions.append(new_assertion)
    save_testcase(tc_file, testcase)
    return testcase


def delete_custom_assertion(identifier: str, index: int) -> TestCase:
    """Remove a custom assertion by index."""
    tc_file, testcase = resolve_testcase_file(identifier)
    if 0 <= index < len(testcase.custom_assertions):
        testcase.custom_assertions.pop(index)
        save_testcase(tc_file, testcase)
    return testcase


def update_custom_assertion(
    identifier: str, index: int, assertion_data: dict[str, Any]
) -> TestCase:
    """Update an existing custom assertion by index."""
    tc_file, testcase = resolve_testcase_file(identifier)
    if not hasattr(testcase, "custom_assertions") or not testcase.custom_assertions:
        raise IndexError("No custom assertions found")
    if 0 <= index < len(testcase.custom_assertions):
        existing = testcase.custom_assertions[index]
        if "kind" in assertion_data and assertion_data["kind"]:
            existing["kind"] = assertion_data["kind"]
        if "target" in assertion_data:
            existing["target"] = assertion_data["target"]
        if "expected" in assertion_data:
            existing["expected"] = assertion_data["expected"]
        if "step_number" in assertion_data:
            existing["step_number"] = int(assertion_data["step_number"])
        if "enforced" in assertion_data:
            existing["enforced"] = bool(assertion_data["enforced"])
        save_testcase(tc_file, testcase)
    return testcase


def update_testcase_metadata(
    identifier: str,
    name: str | None = None,
    description: str | None = None,
    start_url: str | None = None,
) -> TestCase:
    """Update metadata for an existing test case and sync with SQLite."""
    tc_file, testcase = resolve_testcase_file(identifier)
    if name is not None and name.strip():
        testcase.name = name.strip()
    if description is not None:
        testcase.description = description.strip()
    if start_url is not None and start_url.strip():
        testcase.start_url = start_url.strip()

    save_testcase(tc_file, testcase)
    try:
        from tracecase.ui.db import sync_testcase_meta

        sync_testcase_meta(testcase, tc_file)
    except Exception:
        pass
    return testcase


def run_visual_diff_for_step(
    identifier: str,
    step_number: int,
    candidate_filename: str | None = None,
    threshold: float = 0.1,
) -> VisualDiffResult:
    """Compare baseline screenshot of a step against a candidate/replay screenshot."""
    tc_file, testcase = resolve_testcase_file(identifier)
    base_dir = tc_file.parent

    target_step = next((s for s in testcase.steps if s.number == step_number), None)
    if not target_step:
        raise ValueError(f"Step {step_number} not found in {identifier}")

    baseline_rel = target_step.screenshot_with_highlight or target_step.screenshot_path
    if not baseline_rel:
        raise FileNotFoundError(f"No baseline screenshot recorded for step {step_number}")

    baseline_path = (
        base_dir / baseline_rel if not Path(baseline_rel).is_absolute() else Path(baseline_rel)
    )
    if not baseline_path.exists():
        raise FileNotFoundError(f"Baseline screenshot not found at {baseline_path}")

    # Determine candidate image
    if candidate_filename:
        candidate_path = Path(candidate_filename)
        if not candidate_path.is_absolute():
            candidate_path = base_dir / candidate_filename
    else:
        # Check latest replay run for this step
        replay_candidates = sorted(
            base_dir.glob(f"replay_runs/**/{step_number:03d}_*.png"), reverse=True
        )
        candidate_path = replay_candidates[0] if replay_candidates else baseline_path

    diff_dir = base_dir / "diffs"
    diff_dir.mkdir(parents=True, exist_ok=True)
    diff_output = diff_dir / f"diff_step_{step_number:03d}.png"

    return compare_images(
        baseline=baseline_path,
        candidate=candidate_path,
        diff_output=diff_output,
        threshold_percent=threshold,
    )


def create_manual_testcase(
    name: str,
    start_url: str,
    browser: str = "chromium",
    description: str = "",
    project_id: str = "default_project",
) -> TestCase:
    """Create a new test case directory and initialize it with start navigation."""

    case_id = f"tc_{uuid.uuid4().hex[:8]}"
    slug = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in name.lower())
    target_dir = Path("recordings") / f"{slug}_{case_id}"
    target_dir.mkdir(parents=True, exist_ok=True)
    (target_dir / "screenshots").mkdir(exist_ok=True)

    initial_step = Step(
        number=1,
        timestamp=datetime.now(),
        action_type="navigate",
        url=start_url,
        description_short=f"Navigate to {start_url}",
        description_detailed=f"Open browser and navigate to {start_url}",
    )

    tc = TestCase(
        id=case_id,
        name=name,
        start_url=start_url,
        browser=browser,
        viewport={"width": 1280, "height": 720},
        user_agent="Tracecase Studio",
        steps=[initial_step],
        created_at=datetime.now(),
        total_steps=1,
        total_duration=0.0,
    )
    tc_file = target_dir / "testcase.json"
    save_testcase(tc_file, tc)

    from tracecase.ui.db import sync_testcase_meta

    sync_testcase_meta(tc, tc_file, project_id=project_id)
    try:
        from tracecase.index.store import index_testcase

        index_testcase(tc, tc_file)
    except Exception:
        pass
    return tc


def delete_testcase(identifier: str) -> bool:
    """Delete a test case folder and clear its records from SQLite."""
    import shutil

    from tracecase.ui.db import get_connection

    tc_file, testcase = resolve_testcase_file(identifier)
    parent_dir = tc_file.parent
    if "recordings" in parent_dir.parts:
        shutil.rmtree(parent_dir, ignore_errors=True)
    elif tc_file.exists():
        tc_file.unlink(missing_ok=True)

    conn = get_connection()
    try:
        with conn:
            conn.execute("DELETE FROM testcases_meta WHERE id = ?", (testcase.id,))
            conn.execute("DELETE FROM execution_runs WHERE testcase_id = ?", (testcase.id,))
    finally:
        conn.close()

    try:
        from tracecase.index.store import init_db
        c_conn = init_db()
        with c_conn:
            c_conn.execute("DELETE FROM testcases WHERE id = ?", (testcase.id,))
            c_conn.execute("DELETE FROM steps_fts WHERE testcase_id = ?", (testcase.id,))
        c_conn.close()
    except Exception:
        pass
    return True


def persist_generated_testcase(
    testcase: TestCase, project_id: str = "default_project"
) -> TestCase:
    """Save an AI-generated or mutated test case to disk and register in the database."""
    slug = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in testcase.name.lower())
    target_dir = Path("recordings") / f"{slug}_{testcase.id}"
    target_dir.mkdir(parents=True, exist_ok=True)
    (target_dir / "screenshots").mkdir(exist_ok=True)

    tc_file = target_dir / "testcase.json"
    save_testcase(tc_file, testcase)

    from tracecase.ui.db import sync_testcase_meta

    sync_testcase_meta(testcase, tc_file, project_id=project_id)
    try:
        from tracecase.index.store import index_testcase

        index_testcase(testcase, tc_file)
    except Exception:
        pass
    return testcase


