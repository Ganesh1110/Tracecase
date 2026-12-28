"""Unit tests for Phase 1 emulation, localization, axe, performance, and DevTools core."""

from __future__ import annotations

import asyncio
from datetime import datetime

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from tracecase.accessibility import (
    AccessibilityAudit,
    AccessibilityNode,
    AccessibilityViolation,
    AxeCoreRunner,
    filter_violations,
    summarize_audits,
)
from tracecase.cli import app
from tracecase.device_presets import (
    DevicePresetNotFoundError,
    expand_device_matrix,
    get_default_device_matrix,
    get_device_preset,
    get_mobile_emulation_presets,
    get_responsive_breakpoints,
    list_device_presets,
)
from tracecase.devtools import DevToolsConsoleEntry, DevToolsInspector, DevToolsNetworkEntry
from tracecase.emulation import (
    EmulationConfig,
    derive_accept_language,
    emulation_from_kwargs,
    normalize_emulation,
)
from tracecase.localization import (
    build_locale_matrix,
    get_locale_profile,
    verify_language_switch,
)
from tracecase.models import TestCase
from tracecase.performance import (
    PerformanceBudget,
    ResourceTiming,
    WebVitalsMetrics,
    budget_from_thresholds,
    evaluate_budget,
)

runner = CliRunner()


class FakeLanguagePage:
    def __init__(self, state: dict[str, object]) -> None:
        self.state = state
        self.url = str(state.get("url", "https://example.test/"))

    async def evaluate(self, _script: str) -> dict[str, object]:
        return dict(self.state)


def test_device_presets_and_matrix() -> None:
    preset = get_device_preset("iPhone_18")
    assert preset["viewport"] == {"width": 402, "height": 874}
    assert preset["isMobile"] is True

    all_ids = {item["id"] for item in list_device_presets()}
    assert {"iphone_16_pro_max", "pixel_8_pro", "galaxy_s24_ultra"} <= all_ids
    assert "laptop" in all_ids
    assert {item["category"] for item in get_responsive_breakpoints()} >= {
        "mobile",
        "tablet",
        "desktop",
    }

    matrix = get_default_device_matrix()
    assert {item["category"] for item in matrix} == {"mobile", "tablet", "desktop"}
    assert len(expand_device_matrix(["iphone_18", "laptop"])) == 2
    assert len(get_mobile_emulation_presets()) >= 4

    with pytest.raises(DevicePresetNotFoundError):
        get_device_preset("does_not_exist")


def test_emulation_resolution_and_merge() -> None:
    config = normalize_emulation(
        {
            "device": "iphone_18",
            "latitude": 35.6762,
            "longitude": 139.6503,
            "timezone_id": "Asia/Tokyo",
            "locale": "fr-FR",
        }
    )
    assert config is not None
    kwargs = config.resolved_context_kwargs()
    assert kwargs["viewport"] == {"width": 402, "height": 874}
    assert kwargs["is_mobile"] is True
    assert kwargs["has_touch"] is True
    assert "iPhone" in kwargs["user_agent"]
    assert kwargs["locale"] == "fr-FR"
    assert kwargs["timezone_id"] == "Asia/Tokyo"
    assert kwargs["geolocation"]["latitude"] == pytest.approx(35.6762)
    assert "geolocation" in kwargs["permissions"]
    assert kwargs["extra_http_headers"]["Accept-Language"].startswith("fr-FR")

    merged = config.merge({"locale": "de-DE", "extra_headers": {"X-Test": "1"}})
    assert merged.device == "iphone_18"
    assert merged.locale == "de-DE"
    assert merged.latitude == pytest.approx(35.6762)
    assert merged.extra_headers["X-Test"] == "1"
    merged_kwargs = merged.resolved_context_kwargs()
    assert merged_kwargs["extra_http_headers"]["X-Test"] == "1"
    assert merged_kwargs["extra_http_headers"]["Accept-Language"].startswith("de-DE")

    with pytest.raises(ValidationError):
        normalize_emulation({"latitude": 10.0})
    with pytest.raises(ValidationError):
        normalize_emulation({"timezone_id": "Not/A_Zone"})
    with pytest.raises(ValidationError):
        normalize_emulation({"device": "unknown-device"})
    with pytest.raises(TypeError):
        normalize_emulation("fr-FR")  # type: ignore[arg-type]

    assert normalize_emulation({}) is None
    assert emulation_from_kwargs() is None
    assert emulation_from_kwargs(locale="fr-FR").locale == "fr-FR"
    assert derive_accept_language("fr-FR") == "fr-FR,fr;q=0.9"
    assert derive_accept_language("fr-FR,fr;q=0.9") == "fr-FR,fr;q=0.9"
    assert derive_accept_language("en") == "en"


def test_emulation_serializes_in_testcase() -> None:
    case = TestCase(
        id="tc_emulation",
        name="Emulation",
        created_at=datetime.now(),
        start_url="https://example.test",
        browser="chromium",
        viewport={"width": 1280, "height": 720},
        user_agent="Tracecase",
        emulation=EmulationConfig(locale="fr-FR", timezone_id="Europe/Paris"),
        total_duration=0.0,
        total_steps=0,
    )
    restored = TestCase.model_validate_json(case.model_dump_json())
    assert restored.emulation is not None
    assert restored.emulation.locale == "fr-FR"
    assert restored.emulation.timezone_id == "Europe/Paris"


def test_locale_profiles_and_matrix() -> None:
    fr = get_locale_profile("fr-FR")
    assert fr.locale == "fr-FR"
    assert fr.expected_language == "fr"
    assert fr.timezone_id == "Europe/Paris"
    assert fr.to_emulation().locale == "fr-FR"

    ar = get_locale_profile("ar_SA")
    assert ar.locale == "ar-SA"
    assert ar.rtl is True

    custom = get_locale_profile({"locale": "en-GB", "name": "UK"})
    assert custom.name == "UK"
    assert custom.timezone_id == "Europe/London"

    matrix = build_locale_matrix(["en-US", "en-US", "fr-FR"])
    assert [profile.locale for profile in matrix] == ["en-US", "fr-FR"]
    assert len(build_locale_matrix(None)) >= 6
    with pytest.raises(ValueError):
        get_locale_profile("   ")


def test_language_verification_rules() -> None:
    state = {
        "htmlLang": "fr-FR",
        "direction": "ltr",
        "navigatorLanguage": "fr-FR",
        "navigatorLanguages": ["fr-FR", "fr"],
        "title": "Bonjour",
        "url": "https://example.test/fr",
        "textSample": "Bonjour le monde",
    }
    page = FakeLanguagePage(state)
    result = asyncio.run(verify_language_switch(page, "fr-FR"))
    assert result.matched is True
    assert result.expected_language == "fr"
    assert result.html_lang == "fr-FR"
    assert result.text_signature

    mismatch = asyncio.run(verify_language_switch(FakeLanguagePage(state), "de-DE"))
    assert mismatch.matched is False

    wrong_html = dict(state, htmlLang="en")
    assert asyncio.run(verify_language_switch(FakeLanguagePage(wrong_html), "fr-FR")).matched is False

    missing_html = dict(state, htmlLang="")
    assert asyncio.run(verify_language_switch(FakeLanguagePage(missing_html), "fr-FR")).matched is True

    no_switch = asyncio.run(
        verify_language_switch(FakeLanguagePage(state), "fr-FR", previous_signature=result.text_signature)
    )
    assert no_switch.matched is False
    assert no_switch.switched is False

    expected_text = asyncio.run(
        verify_language_switch(FakeLanguagePage(state), "fr-FR", expected_text="missing phrase")
    )
    assert expected_text.matched is False
    assert expected_text.expected_text_found is False

    rtl_state = dict(state, htmlLang="ar-SA", navigatorLanguage="ar-SA", direction="ltr")
    rtl_result = asyncio.run(verify_language_switch(FakeLanguagePage(rtl_state), "ar-SA"))
    assert rtl_result.matched is False


def test_accessibility_filtering_and_summary() -> None:
    violations = [
        AccessibilityViolation(
            id="image-alt",
            impact="critical",
            tags=["wcag2a", "wcag111"],
            nodes=[AccessibilityNode(target=["img"])],
        ),
        AccessibilityViolation(
            id="color-contrast",
            impact="serious",
            tags=["wcag2aa", "wcag143"],
            nodes=[AccessibilityNode(target=["p"]), AccessibilityNode(target=["span"])],
        ),
        AccessibilityViolation(id="minor-rule", impact="minor", tags=["best-practice"]),
    ]
    assert [v.id for v in filter_violations(violations, severities=["critical"])] == ["image-alt"]
    assert [v.id for v in filter_violations(violations, min_severity="serious")] == [
        "image-alt",
        "color-contrast",
    ]
    assert [v.id for v in filter_violations(violations, tags=["wcag143"])] == [
        "color-contrast"
    ]

    audit = AccessibilityAudit(url="https://example.test", violations=violations, passes=7, incomplete=2)
    summary = summarize_audits([audit, AccessibilityAudit(url="https://example.test/2", passes=3)])
    assert summary["audits"] == 2
    assert summary["total_violations"] == 3
    assert summary["node_violations"] == 4
    assert summary["total_passes"] == 10
    assert summary["total_incomplete"] == 2
    assert summary["severity_counts"]["critical"] == 1
    assert summary["rule_counts"]["image-alt"] == 1
    assert summary["passed"] is False

    runner_script = AxeCoreRunner().load_script()
    assert runner_script is not None
    assert "axe" in runner_script.lower()


def test_performance_budget_evaluation() -> None:
    metrics = WebVitalsMetrics(
        url="https://example.test",
        lcp_ms=2500.0,
        cls=0.2,
        inp_ms=180.0,
        ttfb_ms=600.0,
        fcp_ms=1200.0,
        resource_count=12,
        total_transfer_size_bytes=123456,
        resources=[ResourceTiming(name="https://example.test/app.js", transfer_size_bytes=1000)],
    )
    assert evaluate_budget(metrics, None).passed is True
    assert budget_from_thresholds() is None

    budget = budget_from_thresholds(lcp_ms=2000.0, cls=0.1, ttfb_ms=800.0)
    assert budget is not None
    result = evaluate_budget(metrics, budget)
    assert result.passed is False
    assert {breach.metric for breach in result.breaches} == {"lcp_ms", "cls"}
    assert len(result.checks) == 3

    passing = evaluate_budget(metrics, PerformanceBudget(lcp_ms=3000.0, cls=0.5))
    assert passing.passed is True
    assert passing.breaches == []


def test_devtools_filters_and_states() -> None:
    inspector = DevToolsInspector()
    inspector._console = [
        DevToolsConsoleEntry(level="info", text="app ready"),
        DevToolsConsoleEntry(level="error", text="boom happened"),
    ]
    inspector._network = [
        DevToolsNetworkEntry(method="GET", url="https://api.test/items", status=200, resource_type="xhr"),
        DevToolsNetworkEntry(
            method="POST",
            url="https://api.test/fail",
            status=500,
            resource_type="fetch",
            failed=True,
        ),
    ]
    assert [e["text"] for e in inspector.get_console(level="error")] == ["boom happened"]
    assert [e["text"] for e in inspector.get_console(contains="ready")] == ["app ready"]
    assert [e["url"] for e in inspector.get_network(contains="fail")] == ["https://api.test/fail"]
    assert len(inspector.get_network(status_min=400, failed_only=True)) == 1
    assert inspector.get_network(status=200)[0]["method"] == "GET"
    assert inspector.get_throttle_state()["profile"] == "no-throttle"
    assert inspector.get_blocking_state().active is False


def test_cli_devices_and_help_surface() -> None:
    devices_result = runner.invoke(app, ["devices"])
    assert devices_result.exit_code == 0
    assert "iphone_18" in devices_result.stdout
    assert "Responsive Breakpoints" in devices_result.stdout

    replay_help = runner.invoke(app, ["replay", "--help"])
    assert replay_help.exit_code == 0
    for flag in ("--device", "--locale", "--a11y", "--perf", "--devtools", "--verify-language"):
        assert flag in replay_help.stdout

    record_help = runner.invoke(app, ["record", "--help"])
    assert record_help.exit_code == 0
    for flag in ("--device", "--latitude", "--timezone", "--locale"):
        assert flag in record_help.stdout

    locales_help = runner.invoke(app, ["locales", "--help"])
    assert locales_help.exit_code == 0
    assert "--locales" in locales_help.stdout
