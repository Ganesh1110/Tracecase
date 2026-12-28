"""Unit tests for the Selenium WebDriver adapter (Phase 2 / #7)."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from tracecase.engines.base import SessionRequest
from tracecase.engines.capabilities import BrowserChannel, CapabilityStatus, PlatformType
from tracecase.engines.registry import EngineRegistry
from tracecase.engines.selenium import (
    SeleniumEngineAdapter,
    SeleniumSession,
    build_selenium_options,
    create_webdriver,
    normalize_selenium_browser,
)
from tracecase.models import ElementInfo, Step, TestCase


def _fake_options_cls() -> type:
    class _FakeOptions:
        def __init__(self) -> None:
            self.arguments: list[str] = []
            self.capabilities: dict[str, object] = {}

        def add_argument(self, arg: str) -> None:
            self.arguments.append(arg)

        def set_capability(self, key: str, value: object) -> None:
            self.capabilities[key] = value

    return _FakeOptions


def _fake_selenium_mods(fake_driver: MagicMock | None = None) -> dict[str, object]:
    opts_cls = _fake_options_cls()
    fake_wd = SimpleNamespace(
        ChromeOptions=opts_cls,
        FirefoxOptions=opts_cls,
        EdgeOptions=opts_cls,
        SafariOptions=opts_cls,
        Chrome=MagicMock(return_value=fake_driver or MagicMock()),
        Firefox=MagicMock(return_value=fake_driver or MagicMock()),
        Edge=MagicMock(return_value=fake_driver or MagicMock()),
        Safari=MagicMock(return_value=fake_driver or MagicMock()),
        Remote=MagicMock(return_value=fake_driver or MagicMock()),
    )
    fake_by = SimpleNamespace(
        ID="id",
        NAME="name",
        CSS_SELECTOR="css selector",
        XPATH="xpath",
    )
    fake_keys = SimpleNamespace(ENTER="\\ue007", TAB="\\ue004", ESCAPE="\\ue00c")

    class _FakeSelect:
        def __init__(self, element: object) -> None:
            self.element = element

        def select_by_visible_text(self, text: str) -> None:
            self.element.select_text(text)  # type: ignore[attr-defined]

    return {
        "webdriver": fake_wd,
        "By": fake_by,
        "Keys": fake_keys,
        "Select": _FakeSelect,
    }


def _sample_testcase() -> TestCase:
    now = datetime.now()
    bbox = {"x": 0.0, "y": 0.0, "width": 100.0, "height": 32.0}
    btn = ElementInfo(
        tag_name="button",
        selector="#login",
        xpath="//button[@id='login']",
        attributes={"id": "login"},
        bounding_box=bbox,
    )
    email = ElementInfo(
        tag_name="input",
        selector="input[name='email']",
        attributes={"name": "email"},
        bounding_box=bbox,
    )
    country = ElementInfo(
        tag_name="select",
        selector="#country",
        attributes={"id": "country"},
        bounding_box=bbox,
    )
    return TestCase(
        id="tc_sel_01",
        name="Selenium Login",
        created_at=now,
        start_url="https://example.test/login",
        browser="chrome",
        viewport={"width": 1280, "height": 720},
        user_agent="Tracecase",
        steps=[
            Step(
                number=1,
                timestamp=now,
                action_type="navigate",
                url="https://example.test/login",
                description_short="Open login",
                description_detailed="Navigate to login page",
            ),
            Step(
                number=2,
                timestamp=now,
                action_type="input",
                element=email,
                input_value="qa@example.test",
                description_short="Enter email",
                description_detailed="Enter email address",
            ),
            Step(
                number=3,
                timestamp=now,
                action_type="select",
                element=country,
                input_value="India",
                description_short="Select country",
                description_detailed="Select India",
            ),
            Step(
                number=4,
                timestamp=now,
                action_type="click",
                element=btn,
                description_short="Click login",
                description_detailed="Click login button",
            ),
        ],
        total_duration=0.0,
        total_steps=4,
    )


def test_normalize_selenium_browser_aliases() -> None:
    assert normalize_selenium_browser("chromium") == "chrome"
    assert normalize_selenium_browser("google-chrome") == "chrome"
    assert normalize_selenium_browser("edge") == "msedge"
    assert normalize_selenium_browser("ff") == "firefox"
    assert normalize_selenium_browser("safari") == "safari"
    with pytest.raises(ValueError, match="Unsupported Selenium browser"):
        normalize_selenium_browser("opera_unknown")


def test_build_selenium_options_for_browsers() -> None:
    mods = _fake_selenium_mods()
    with patch("tracecase.engines.selenium.adapter._import_selenium_modules", return_value=mods):
        chrome_opts = build_selenium_options(
            "chromium",
            headless=True,
            viewport=(1440, 900),
            extra_options={"args": ["--lang=fr-FR"], "capabilities": {"acceptInsecureCerts": True}},
        )
        assert "--headless=new" in chrome_opts.arguments
        assert "--window-size=1440,900" in chrome_opts.arguments
        assert "--lang=fr-FR" in chrome_opts.arguments
        assert chrome_opts.capabilities["acceptInsecureCerts"] is True

        ff_opts = build_selenium_options("firefox", headless=True, viewport=(1280, 720))
        assert "-headless" in ff_opts.arguments
        assert "--width=1280" in ff_opts.arguments


def test_create_webdriver_local_and_remote_grid() -> None:
    fake_driver = MagicMock()
    mods = _fake_selenium_mods(fake_driver)
    with patch("tracecase.engines.selenium.adapter._import_selenium_modules", return_value=mods):
        driver_local = create_webdriver("chrome", headless=True, viewport=(1024, 768))
        assert driver_local is fake_driver
        mods["webdriver"].Chrome.assert_called_once()  # type: ignore[attr-defined]
        fake_driver.set_window_size.assert_called_with(1024, 768)

        driver_remote = create_webdriver(
            "firefox",
            headless=True,
            viewport=(1280, 720),
            remote_url="http://grid.local:4444/wd/hub",
        )
        assert driver_remote is fake_driver
        mods["webdriver"].Remote.assert_called_once()  # type: ignore[attr-defined]
        assert (
            mods["webdriver"].Remote.call_args.kwargs["command_executor"]  # type: ignore[attr-defined]
            == "http://grid.local:4444/wd/hub"
        )


@pytest.mark.asyncio
async def test_selenium_session_lifecycle_and_screenshot(tmp_path: Path) -> None:
    fake_driver = MagicMock()
    fake_driver.current_url = "https://example.test"
    fake_driver.title = "Example"
    fake_driver.get_screenshot_as_png.return_value = b"\x89PNG"

    session = SeleniumSession("sel_test", fake_driver, browser="chrome")
    await session.navigate("https://example.test")
    assert await session.get_url() == "https://example.test"
    assert await session.get_title() == "Example"

    out_png = tmp_path / "shot.png"
    raw = await session.take_screenshot(out_png)
    assert raw == b"\x89PNG"
    assert out_png.read_bytes() == b"\x89PNG"

    await session.close()
    await session.close()  # idempotent
    fake_driver.quit.assert_called_once()


@pytest.mark.asyncio
async def test_selenium_executor_replays_steps(tmp_path: Path) -> None:
    fake_el = MagicMock()
    fake_driver = MagicMock()
    fake_driver.find_element.return_value = fake_el
    fake_driver.get_screenshot_as_png.return_value = b"png"
    mods = _fake_selenium_mods(fake_driver)

    adapter = SeleniumEngineAdapter()
    with (
        patch("tracecase.engines.selenium.adapter._import_selenium_modules", return_value=mods),
        patch("tracecase.engines.selenium.adapter.create_webdriver", return_value=fake_driver),
    ):
        executor = adapter.create_executor()
        result = await executor.execute_testcase(
            _sample_testcase(),
            browser="chrome",
            headless=True,
            output_dir=tmp_path,
        )

    assert result["engine"] == "selenium"
    assert result["browser"] == "chrome"
    assert result["status"] == "passed"
    assert result["exit_code"] == 0
    assert len(result["steps"]) == 4
    assert all(step["status"] == "passed" for step in result["steps"])
    fake_el.send_keys.assert_called_with("qa@example.test")
    fake_el.select_text.assert_called_with("India")
    fake_el.click.assert_called()
    fake_driver.quit.assert_called_once()


@pytest.mark.asyncio
async def test_selenium_adapter_capabilities_installed_and_missing() -> None:
    adapter = SeleniumEngineAdapter()

    with patch("tracecase.engines.selenium.adapter.is_selenium_installed", return_value=False):
        caps_missing = await adapter.get_capabilities()
        assert caps_missing.is_operational is False
        assert caps_missing.platforms[PlatformType.DESKTOP_WEB.value] == CapabilityStatus.AVAILABLE_BUT_NOT_INSTALLED
        assert caps_missing.browsers[BrowserChannel.CHROME.value] == CapabilityStatus.AVAILABLE_BUT_NOT_INSTALLED

    with (
        patch("tracecase.engines.selenium.adapter.is_selenium_installed", return_value=True),
        patch("tracecase.engines.selenium.adapter.get_selenium_version", return_value="4.25.0"),
    ):
        caps_ok = await adapter.get_capabilities()
        assert caps_ok.is_operational is True
        assert caps_ok.version == "4.25.0"
        assert caps_ok.platforms[PlatformType.DESKTOP_WEB.value] == CapabilityStatus.SUPPORTED
        assert caps_ok.browsers[BrowserChannel.CHROME.value] == CapabilityStatus.SUPPORTED

    registry = EngineRegistry()
    with patch("tracecase.engines.selenium.adapter.is_selenium_installed", return_value=True):
        assert registry.is_engine_operational("selenium") is True
        assert isinstance(registry.get_engine("selenium"), SeleniumEngineAdapter)

    with patch("tracecase.engines.selenium.adapter.is_selenium_installed", return_value=False):
        assert registry.is_engine_operational("selenium") is False
        with pytest.raises(RuntimeError, match="tracecase\\[selenium\\]"):
            registry.get_engine("selenium")


@pytest.mark.asyncio
async def test_selenium_adapter_session_shutdown() -> None:
    fake_driver = MagicMock()
    adapter = SeleniumEngineAdapter()
    with patch("tracecase.engines.selenium.adapter.create_webdriver", return_value=fake_driver):
        session = await adapter.create_session(
            SessionRequest(url="https://example.test", browser="chrome", headless=True)
        )
        assert session.engine_id == "selenium"
        await adapter.shutdown()
        fake_driver.quit.assert_called_once()
