"""Unit tests for extended browser channel profiles (Phase 2 / #14)."""

from __future__ import annotations

from unittest.mock import patch

from fastapi.testclient import TestClient

from tracecase.engines.capabilities import CapabilityStatus
from tracecase.engines.channels import (
    get_extended_channel,
    get_internet_explorer_profile,
    get_opera_profile,
    list_extended_browser_channels,
)
from tracecase.ui.server import create_app


def test_list_extended_browser_channels_and_aliases() -> None:
    profiles = list_extended_browser_channels()
    ids = {p.id for p in profiles}
    assert {"opera", "yandex", "golden_gate", "internet_explorer"} <= ids

    assert get_extended_channel("ie11") is not None
    assert get_extended_channel("ie11").id == "internet_explorer"  # type: ignore[union-attr]
    assert get_extended_channel("golden-gate") is not None
    assert get_extended_channel("golden-gate").id == "golden_gate"  # type: ignore[union-attr]
    assert get_extended_channel("nonexistent_browser") is None


def test_ie_mode_maps_to_windows_edge_grid() -> None:
    ie = get_internet_explorer_profile()
    assert ie.status == CapabilityStatus.REQUIRES_EXTERNAL_INFRASTRUCTURE
    assert ie.requires_remote_grid is True
    assert ie.base_engine == "msedge"
    assert ie.selenium_capabilities["se:ieOptions"]["attachToEdgeChrome"] is True


def test_opera_profile_detects_binary() -> None:
    with patch("tracecase.engines.channels._find_executable", return_value="/Applications/Opera.app/Contents/MacOS/Opera"):
        opera = get_opera_profile()
    assert opera.status == CapabilityStatus.SUPPORTED
    assert opera.playwright_launch_kwargs["executable_path"] == "/Applications/Opera.app/Contents/MacOS/Opera"

    with patch("tracecase.engines.channels._find_executable", return_value=None):
        opera_missing = get_opera_profile()
    assert opera_missing.status == CapabilityStatus.AVAILABLE_BUT_NOT_INSTALLED


def test_extended_channels_api_endpoint() -> None:
    client = TestClient(create_app())
    resp = client.get("/api/engines/channels")
    assert resp.status_code == 200
    ids = {item["id"] for item in resp.json()}
    assert {"opera", "yandex", "golden_gate", "internet_explorer"} <= ids
