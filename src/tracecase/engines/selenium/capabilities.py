"""Selenium WebDriver capability specification (Platform Expansion A)."""

from __future__ import annotations

import shutil
import sys

from tracecase.engines.capabilities import (
    BrowserChannel,
    CapabilityStatus,
    EngineCapabilityProfile,
    FeatureCapability,
    PlatformType,
)


def get_selenium_capability_profile() -> EngineCapabilityProfile:
    """Return verified capabilities for Selenium WebDriver adapter on this host."""
    from tracecase.engines.selenium.adapter import get_selenium_version, is_selenium_installed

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
        BrowserChannel.FIREFOX.value: web_status,
        BrowserChannel.MSEDGE.value: web_status,
        BrowserChannel.SAFARI.value: safari_status,
        BrowserChannel.CHROMIUM.value: web_status,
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
        notes.append('Optional dependency missing. Install with: pip install "tracecase[selenium]"')

    return EngineCapabilityProfile(
        engine_id="selenium",
        display_name="Selenium WebDriver",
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
