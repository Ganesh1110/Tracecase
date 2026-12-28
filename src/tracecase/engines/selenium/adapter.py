"""Selenium WebDriver automation engine adapter for Tracecase (Platform Expansion A).

Supports local Chrome, Firefox, Microsoft Edge, native macOS Safari (via safaridriver),
and remote Selenium Grid hubs via ``SessionRequest.options["remote_url"]``.
"""

from __future__ import annotations

import asyncio
import importlib.util
import shutil
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from tracecase.engines.base import BaseAutomationEngine, BaseExecutor, BaseSession, SessionRequest
from tracecase.engines.capabilities import (
    BrowserChannel,
    CapabilityStatus,
    EngineCapabilityProfile,
    FeatureCapability,
    PlatformType,
)
from tracecase.models import Step, TestCase

_BROWSER_ALIASES: dict[str, str] = {
    "chrome": "chrome",
    "chromium": "chrome",
    "google-chrome": "chrome",
    "firefox": "firefox",
    "ff": "firefox",
    "edge": "msedge",
    "msedge": "msedge",
    "safari": "safari",
}


def is_selenium_installed() -> bool:
    """Return True if the optional ``selenium`` package is importable."""
    return importlib.util.find_spec("selenium") is not None


def get_selenium_version() -> str | None:
    """Return installed Selenium package version, or None if not installed."""
    if not is_selenium_installed():
        return None
    try:
        import selenium

        return getattr(selenium, "__version__", None)
    except Exception:
        return None


def normalize_selenium_browser(browser: str) -> str:
    """Normalize a browser name to a Selenium channel identifier."""
    norm = browser.lower().strip()
    if norm not in _BROWSER_ALIASES:
        supported = ", ".join(sorted(set(_BROWSER_ALIASES.values())))
        raise ValueError(f"Unsupported Selenium browser '{browser}'. Supported: {supported}")
    return _BROWSER_ALIASES[norm]


def _import_selenium_modules() -> dict[str, Any]:
    """Import Selenium submodules lazily so core Tracecase stays dependency-light."""
    if not is_selenium_installed():
        raise RuntimeError(
            "Selenium is not installed. Install it with: pip install \"tracecase[selenium]\""
        )
    from selenium import webdriver
    from selenium.webdriver.common.by import By
    from selenium.webdriver.common.keys import Keys
    from selenium.webdriver.support.ui import Select

    return {
        "webdriver": webdriver,
        "By": By,
        "Keys": Keys,
        "Select": Select,
    }


def build_selenium_options(
    browser: str,
    *,
    headless: bool = True,
    viewport: tuple[int, int] = (1280, 720),
    extra_options: dict[str, Any] | None = None,
) -> Any:
    """Construct Selenium WebDriver options for the target browser."""
    mods = _import_selenium_modules()
    webdriver = mods["webdriver"]
    channel = normalize_selenium_browser(browser)
    opts_dict = extra_options or {}
    width, height = viewport

    if channel == "chrome":
        options = webdriver.ChromeOptions()
        if headless:
            options.add_argument("--headless=new")
        options.add_argument(f"--window-size={width},{height}")
        options.add_argument("--no-sandbox")
        options.add_argument("--disable-dev-shm-usage")
    elif channel == "firefox":
        options = webdriver.FirefoxOptions()
        if headless:
            options.add_argument("-headless")
        options.add_argument(f"--width={width}")
        options.add_argument(f"--height={height}")
    elif channel == "msedge":
        options = webdriver.EdgeOptions()
        if headless:
            options.add_argument("--headless=new")
        options.add_argument(f"--window-size={width},{height}")
    elif channel == "safari":
        if sys.platform != "darwin" and not opts_dict.get("remote_url"):
            raise RuntimeError("Native Safari WebDriver requires macOS with safaridriver enabled.")
        options = webdriver.SafariOptions()
    else:
        raise ValueError(f"Unsupported Selenium browser channel: '{channel}'")

    for arg in opts_dict.get("args", []):
        if hasattr(options, "add_argument"):
            options.add_argument(str(arg))

    for key, value in opts_dict.get("capabilities", {}).items():
        if hasattr(options, "set_capability"):
            options.set_capability(str(key), value)

    return options


def create_webdriver(
    browser: str = "chrome",
    *,
    headless: bool = True,
    viewport: tuple[int, int] = (1280, 720),
    remote_url: str | None = None,
    extra_options: dict[str, Any] | None = None,
) -> Any:
    """Instantiate a local or remote Selenium WebDriver instance."""
    mods = _import_selenium_modules()
    webdriver = mods["webdriver"]
    channel = normalize_selenium_browser(browser)
    options = build_selenium_options(
        channel,
        headless=headless,
        viewport=viewport,
        extra_options={**(extra_options or {}), **({"remote_url": remote_url} if remote_url else {})},
    )

    if remote_url:
        driver = webdriver.Remote(command_executor=remote_url, options=options)
    elif channel == "chrome":
        driver = webdriver.Chrome(options=options)
    elif channel == "firefox":
        driver = webdriver.Firefox(options=options)
    elif channel == "msedge":
        driver = webdriver.Edge(options=options)
    elif channel == "safari":
        driver = webdriver.Safari(options=options)
    else:
        raise ValueError(f"Unsupported Selenium browser channel: '{channel}'")

    try:
        driver.set_window_size(viewport[0], viewport[1])
    except Exception:
        pass
    return driver


class SeleniumSession(BaseSession):
    """Async wrapper around a Selenium WebDriver session."""

    def __init__(
        self,
        session_id: str,
        driver: Any,
        *,
        browser: str = "chrome",
        remote_url: str | None = None,
    ) -> None:
        super().__init__(session_id=session_id, engine_id="selenium")
        self.driver = driver
        self.browser = browser
        self.remote_url = remote_url
        self._closed = False

    async def navigate(self, url: str) -> None:
        await asyncio.to_thread(self.driver.get, url)

    async def get_url(self) -> str:
        return str(await asyncio.to_thread(lambda: self.driver.current_url))

    async def get_title(self) -> str:
        return str(await asyncio.to_thread(lambda: self.driver.title))

    async def take_screenshot(self, path: Path | str | None = None) -> bytes:
        raw_bytes: bytes = await asyncio.to_thread(self.driver.get_screenshot_as_png)
        if path:
            p = Path(path)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(raw_bytes)
        return raw_bytes

    async def execute_script(self, script: str, *args: Any) -> Any:
        return await asyncio.to_thread(self.driver.execute_script, script, *args)

    async def find_element(self, step: Step) -> Any:
        """Resolve an element using fallback strategies (ID -> name -> CSS -> XPath)."""
        mods = _import_selenium_modules()
        by_cls = mods["By"]
        el = step.element
        if el is None:
            raise ValueError(f"Step {step.number} has no element metadata.")

        candidates: list[tuple[Any, str]] = []
        if el.attributes.get("id"):
            candidates.append((by_cls.ID, str(el.attributes["id"])))
        if el.attributes.get("name"):
            candidates.append((by_cls.NAME, str(el.attributes["name"])))
        if el.selector:
            candidates.append((by_cls.CSS_SELECTOR, el.selector))
        if el.xpath:
            candidates.append((by_cls.XPATH, el.xpath))

        if not candidates:
            raise ValueError(f"Step {step.number} has no usable selector, id, name, or xpath.")

        last_err: Exception | None = None
        for by, value in candidates:
            try:
                return await asyncio.to_thread(self.driver.find_element, by, value)
            except Exception as exc:
                last_err = exc
        raise RuntimeError(
            f"Unable to locate element for step {step.number} using {candidates}"
        ) from last_err

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        await asyncio.to_thread(self.driver.quit)


class SeleniumExecutor(BaseExecutor):
    """Replay Tracecase TestCase definitions through Selenium WebDriver."""

    def __init__(self, adapter: SeleniumEngineAdapter) -> None:
        self.adapter = adapter

    async def execute_testcase(
        self,
        testcase: TestCase,
        browser: str = "chrome",
        headless: bool = True,
        **kwargs: Any,
    ) -> dict[str, Any]:
        remote_url: str | None = kwargs.get("remote_url")
        output_dir = Path(kwargs["output_dir"]) if kwargs.get("output_dir") else None
        timeout_ms = int(kwargs.get("timeout_ms", 30000))
        capture_screenshots = bool(kwargs.get("capture_screenshots", output_dir is not None))

        started_at = datetime.now()
        viewport_w = int(testcase.viewport.get("width", 1280))
        viewport_h = int(testcase.viewport.get("height", 720))

        session = await self.adapter.create_session(
            SessionRequest(
                url=testcase.start_url,
                browser=browser,
                headless=headless,
                viewport=(viewport_w, viewport_h),
                timeout_ms=timeout_ms,
                options={"remote_url": remote_url} if remote_url else {},
            )
        )
        assert isinstance(session, SeleniumSession)

        step_results: list[dict[str, Any]] = []
        status = "passed"
        error_msg: str | None = None

        try:
            for step in testcase.steps:
                t0 = time.perf_counter()
                step_status = "passed"
                step_error: str | None = None
                screenshot_name: str | None = None
                try:
                    await self._run_step(session, step)
                except Exception as exc:
                    step_status = "failed"
                    step_error = str(exc)
                    status = "failed"
                    if error_msg is None:
                        error_msg = step_error

                if capture_screenshots and output_dir is not None:
                    shot_name = f"selenium_{step.number:03d}.png"
                    try:
                        await session.take_screenshot(output_dir / shot_name)
                        screenshot_name = shot_name
                    except Exception:
                        pass

                step_results.append(
                    {
                        "step_number": step.number,
                        "action": str(step.action_type),
                        "status": step_status,
                        "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                        "error": step_error,
                        "screenshot": screenshot_name,
                    }
                )
                if step_status == "failed" and kwargs.get("stop_on_failure", True):
                    break
        finally:
            await session.close()

        finished_at = datetime.now()
        return {
            "engine": "selenium",
            "browser": normalize_selenium_browser(browser),
            "remote_url": remote_url,
            "testcase_id": testcase.id,
            "status": status,
            "exit_code": 0 if status == "passed" else 1,
            "started_at": started_at.isoformat(),
            "finished_at": finished_at.isoformat(),
            "error": error_msg,
            "steps": step_results,
        }

    async def _run_step(self, session: SeleniumSession, step: Step) -> None:
        action = step.action_type
        if action == "navigate":
            target_url = step.url or step.input_value
            if not target_url:
                raise ValueError(f"Navigate step {step.number} is missing url/input_value.")
            await session.navigate(str(target_url))
            return

        element = await session.find_element(step)
        if action in ("click", "dblclick"):
            await asyncio.to_thread(element.click)
        elif action == "input":
            await asyncio.to_thread(element.clear)
            if step.input_value is not None:
                await asyncio.to_thread(element.send_keys, str(step.input_value))
        elif action == "select":
            mods = _import_selenium_modules()
            sel = mods["Select"](element)
            await asyncio.to_thread(sel.select_by_visible_text, str(step.input_value or ""))
        elif action in ("check", "uncheck"):
            is_selected = await asyncio.to_thread(element.is_selected)
            want_selected = action == "check"
            if bool(is_selected) != want_selected:
                await asyncio.to_thread(element.click)
        elif action == "keypress":
            mods = _import_selenium_modules()
            keys_cls = mods["Keys"]
            key_name = (step.key or step.input_value or "").upper()
            key_val = getattr(keys_cls, key_name, step.key or step.input_value or "")
            await asyncio.to_thread(element.send_keys, key_val)
        else:
            await asyncio.to_thread(element.click)


class SeleniumEngineAdapter(BaseAutomationEngine):
    """Operational Selenium WebDriver adapter when ``selenium`` is installed."""

    def __init__(self) -> None:
        self._active_sessions: dict[str, SeleniumSession] = {}

    @property
    def engine_id(self) -> str:
        return "selenium"

    @property
    def display_name(self) -> str:
        return "Selenium WebDriver"

    @property
    def is_operational(self) -> bool:
        return is_selenium_installed()

    async def get_capabilities(self) -> EngineCapabilityProfile:
        installed = is_selenium_installed()
        is_mac = sys.platform == "darwin"
        has_safaridriver = bool(shutil.which("safaridriver")) if is_mac else False

        web_status = (
            CapabilityStatus.SUPPORTED if installed else CapabilityStatus.AVAILABLE_BUT_NOT_INSTALLED
        )
        if not is_mac:
            safari_status = CapabilityStatus.UNSUPPORTED
        elif installed and has_safaridriver:
            safari_status = CapabilityStatus.SUPPORTED
        else:
            safari_status = CapabilityStatus.REQUIRES_EXTERNAL_INFRASTRUCTURE

        platforms = {
            PlatformType.DESKTOP_WEB.value: web_status,
            PlatformType.MOBILE_WEB.value: web_status,
            PlatformType.ANDROID_NATIVE.value: CapabilityStatus.UNSUPPORTED,
            PlatformType.IOS_NATIVE.value: CapabilityStatus.UNSUPPORTED,
        }

        browsers = {
            BrowserChannel.CHROME.value: web_status,
            BrowserChannel.CHROMIUM.value: web_status,
            BrowserChannel.FIREFOX.value: web_status,
            BrowserChannel.MSEDGE.value: web_status,
            BrowserChannel.SAFARI.value: safari_status,
            BrowserChannel.WEBKIT.value: CapabilityStatus.UNSUPPORTED,
        }

        features = {
            FeatureCapability.RECORDING.value: CapabilityStatus.NOT_YET_IMPLEMENTED,
            FeatureCapability.REPLAY.value: web_status,
            FeatureCapability.NETWORK_INSPECTION.value: CapabilityStatus.UNSUPPORTED,
            FeatureCapability.CONSOLE_LOGS.value: CapabilityStatus.UNSUPPORTED,
            FeatureCapability.CDP_TRACING.value: CapabilityStatus.UNSUPPORTED,
            FeatureCapability.MOBILE_EMULATION.value: web_status,
            FeatureCapability.REAL_DEVICE.value: CapabilityStatus.UNSUPPORTED,
            FeatureCapability.HEADLESS.value: web_status,
            FeatureCapability.VISUAL_DIFF.value: web_status,
        }

        notes = [
            "Selenium WebDriver adapter implemented (Platform Expansion A).",
            "Supports local Chrome, Firefox, Microsoft Edge, native macOS Safari (safaridriver), and remote Selenium Grid URLs.",
        ]
        if not installed:
            notes.append(
                'Optional dependency missing. Install with: pip install "tracecase[selenium]"'
            )

        return EngineCapabilityProfile(
            engine_id=self.engine_id,
            display_name=self.display_name,
            version=get_selenium_version(),
            is_operational=installed,
            roadmap_phase=(
                "Platform Expansion A (Active Operational)"
                if installed
                else "Platform Expansion A (Install Required)"
            ),
            platforms=platforms,
            browsers=browsers,
            features=features,
            notes=notes,
        )

    async def create_session(self, request: SessionRequest) -> BaseSession:
        remote_url = request.options.get("remote_url") if request.options else None
        channel = normalize_selenium_browser(request.browser)
        driver = await asyncio.to_thread(
            create_webdriver,
            channel,
            headless=request.headless,
            viewport=request.viewport,
            remote_url=remote_url,
            extra_options=request.options,
        )
        session_id = f"sel_sess_{uuid.uuid4().hex[:8]}"
        session = SeleniumSession(
            session_id=session_id,
            driver=driver,
            browser=channel,
            remote_url=remote_url,
        )
        if request.timeout_ms > 0:
            try:
                await asyncio.to_thread(driver.implicitly_wait, request.timeout_ms / 1000.0)
            except Exception:
                pass
        if request.url:
            await session.navigate(request.url)
        self._active_sessions[session_id] = session
        return session

    def create_executor(self) -> SeleniumExecutor:
        return SeleniumExecutor(self)

    async def shutdown(self) -> None:
        for session in list(self._active_sessions.values()):
            try:
                await session.close()
            except Exception:
                pass
        self._active_sessions.clear()
