"""Extended browser channel profiles (Opera, Yandex, macOS / Golden Gate, IE mode)."""

from __future__ import annotations

import os
import platform
import shutil
from typing import Any

from pydantic import BaseModel, Field

from tracecase.engines.capabilities import CapabilityStatus


class ExtendedBrowserProfile(BaseModel):
    """Metadata and host readiness for extended browser channels."""

    id: str
    display_name: str
    base_engine: str
    status: CapabilityStatus
    executable_path: str | None = None
    requires_remote_grid: bool = False
    playwright_launch_kwargs: dict[str, Any] = Field(default_factory=dict)
    selenium_capabilities: dict[str, Any] = Field(default_factory=dict)
    notes: list[str] = Field(default_factory=list)


def _find_executable(mac_paths: list[str], linux_bins: list[str]) -> str | None:
    system = platform.system()
    if system == "Darwin":
        for p in mac_paths:
            if os.path.exists(p):
                return p
    elif system == "Linux":
        for b in linux_bins:
            found = shutil.which(b)
            if found:
                return found
    return None


def get_opera_profile() -> ExtendedBrowserProfile:
    exe = _find_executable(
        ["/Applications/Opera.app/Contents/MacOS/Opera"],
        ["opera", "opera-stable"],
    )
    return ExtendedBrowserProfile(
        id="opera",
        display_name="Opera",
        base_engine="chromium",
        status=CapabilityStatus.SUPPORTED if exe else CapabilityStatus.AVAILABLE_BUT_NOT_INSTALLED,
        executable_path=exe,
        playwright_launch_kwargs={"executable_path": exe} if exe else {},
        selenium_capabilities={"browserName": "chrome", "goog:chromeOptions": {"binary": exe}} if exe else {"browserName": "chrome"},
        notes=["Chromium-based browser; launched via custom executable_path or remote grid node."],
    )


def get_yandex_profile() -> ExtendedBrowserProfile:
    exe = _find_executable(
        ["/Applications/Yandex.app/Contents/MacOS/Yandex"],
        ["yandex-browser", "yandex-browser-stable"],
    )
    return ExtendedBrowserProfile(
        id="yandex",
        display_name="Yandex Browser",
        base_engine="chromium",
        status=CapabilityStatus.SUPPORTED if exe else CapabilityStatus.AVAILABLE_BUT_NOT_INSTALLED,
        executable_path=exe,
        playwright_launch_kwargs={"executable_path": exe} if exe else {},
        selenium_capabilities={"browserName": "chrome", "goog:chromeOptions": {"binary": exe}} if exe else {"browserName": "chrome"},
        notes=["Chromium-based browser; launched via custom executable_path or remote grid node."],
    )


def get_golden_gate_profile() -> ExtendedBrowserProfile:
    is_mac = platform.system() == "Darwin"
    safari_driver = shutil.which("safaridriver") if is_mac else None
    return ExtendedBrowserProfile(
        id="golden_gate",
        display_name="macOS Golden Gate (Safari / WebKit)",
        base_engine="safari",
        status=(
            CapabilityStatus.SUPPORTED
            if (is_mac and safari_driver)
            else CapabilityStatus.REQUIRES_EXTERNAL_INFRASTRUCTURE
        ),
        executable_path=safari_driver,
        requires_remote_grid=not is_mac,
        selenium_capabilities={"browserName": "safari", "platformName": "macOS"},
        notes=[
            "Maps macOS Golden Gate profile to native Safari via safaridriver on macOS.",
            "Requires a macOS host or remote macOS Selenium Grid node on non-macOS systems.",
        ],
    )


def get_internet_explorer_profile() -> ExtendedBrowserProfile:
    return ExtendedBrowserProfile(
        id="internet_explorer",
        display_name="Internet Explorer (via Edge IE Mode)",
        base_engine="msedge",
        status=CapabilityStatus.REQUIRES_EXTERNAL_INFRASTRUCTURE,
        requires_remote_grid=True,
        selenium_capabilities={
            "browserName": "internet explorer",
            "platformName": "Windows",
            "se:ieOptions": {
                "attachToEdgeChrome": True,
                "ignoreZoomSetting": True,
                "ie.ensureCleanSession": True,
            },
        },
        notes=[
            "Internet Explorer 11 is end-of-life (EOL) and cannot run natively on macOS/Linux.",
            "Mapped to Microsoft Edge IE Mode on a Windows remote Selenium Grid node.",
        ],
    )


def list_extended_browser_channels() -> list[ExtendedBrowserProfile]:
    """Return all extended browser channel profiles with host readiness."""
    return [
        get_opera_profile(),
        get_yandex_profile(),
        get_golden_gate_profile(),
        get_internet_explorer_profile(),
    ]


def get_extended_channel(channel_id: str) -> ExtendedBrowserProfile | None:
    """Look up an extended browser channel profile by ID or alias."""
    norm = channel_id.lower().strip()
    aliases = {
        "ie": "internet_explorer",
        "ie11": "internet_explorer",
        "internet-explorer": "internet_explorer",
        "golden-gate": "golden_gate",
        "macos_golden_gate": "golden_gate",
    }
    target = aliases.get(norm, norm)
    for profile in list_extended_browser_channels():
        if profile.id == target:
            return profile
    return None
