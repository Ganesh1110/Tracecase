"""Localization testing support: locale profiles, matrix execution, and language checks."""

from __future__ import annotations

import hashlib
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, Field

from tracecase.emulation import EmulationConfig, derive_accept_language

if TYPE_CHECKING:
    from playwright.async_api import Page

    from tracecase.models import TestCase
    from tracecase.performance import PerformanceBudget


_RTL_LANGUAGES = {"ar", "he", "fa", "ur"}

_DEFAULT_TIMEZONES: dict[str, str] = {
    "en-US": "America/New_York",
    "en-GB": "Europe/London",
    "es-ES": "Europe/Madrid",
    "fr-FR": "Europe/Paris",
    "de-DE": "Europe/Berlin",
    "it-IT": "Europe/Rome",
    "pt-BR": "America/Sao_Paulo",
    "ja-JP": "Asia/Tokyo",
    "ko-KR": "Asia/Seoul",
    "zh-CN": "Asia/Shanghai",
    "zh-TW": "Asia/Taipei",
    "hi-IN": "Asia/Kolkata",
    "ar-SA": "Asia/Riyadh",
    "ru-RU": "Europe/Moscow",
}

_LOCALE_NAMES: dict[str, str] = {
    "en-US": "English (United States)",
    "en-GB": "English (United Kingdom)",
    "es-ES": "Español (España)",
    "fr-FR": "Français (France)",
    "de-DE": "Deutsch (Deutschland)",
    "it-IT": "Italiano (Italia)",
    "pt-BR": "Português (Brasil)",
    "ja-JP": "日本語 (日本)",
    "ko-KR": "한국어 (대한민국)",
    "zh-CN": "简体中文 (中国)",
    "hi-IN": "हिन्दी (भारत)",
    "ar-SA": "العربية (السعودية)",
    "ru-RU": "Русский (Россия)",
}

DEFAULT_LOCALE_MATRIX: list[str] = [
    "en-US",
    "es-ES",
    "fr-FR",
    "de-DE",
    "ja-JP",
    "ar-SA",
]


class LocaleProfile(BaseModel):
    """Normalized locale/context profile used for localization matrix runs."""

    id: str
    name: str
    locale: str
    accept_language: str
    timezone_id: str
    expected_language: str
    rtl: bool = False
    latitude: float | None = None
    longitude: float | None = None

    def to_emulation(self) -> EmulationConfig:
        payload: dict[str, Any] = {
            "locale": self.locale,
            "accept_language": self.accept_language,
            "timezone_id": self.timezone_id,
        }
        if self.latitude is not None and self.longitude is not None:
            payload["latitude"] = self.latitude
            payload["longitude"] = self.longitude
        return EmulationConfig.model_validate(payload)


class LanguageCheck(BaseModel):
    """Single language verification check."""

    name: str
    passed: bool
    expected: str | None = None
    actual: str | None = None
    message: str = ""


class LanguageVerificationResult(BaseModel):
    """Outcome of verifying that the page language matches the expected locale."""

    expected_locale: str
    expected_language: str
    expected_rtl: bool = False
    html_lang: str | None = None
    navigator_language: str | None = None
    navigator_languages: list[str] = Field(default_factory=list)
    direction: str | None = None
    title: str | None = None
    url: str | None = None
    text_sample: str = ""
    text_signature: str = ""
    matched: bool = False
    switched: bool | None = None
    expected_text_found: bool | None = None
    checks: list[LanguageCheck] = Field(default_factory=list)
    message: str = ""

    @property
    def passed(self) -> bool:
        return self.matched


class LocaleReplayOutcome(BaseModel):
    """Replay outcome for a single locale in a localization matrix."""

    locale: LocaleProfile
    status: Literal["passed", "failed", "error"] = "error"
    exit_code: int = 2
    total_duration_ms: float = 0.0
    language_verification: LanguageVerificationResult | None = None
    accessibility_violations: int = 0
    screenshot: str | None = None
    output_dir: str = ""
    replay_result: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None


class LocaleMatrixResult(BaseModel):
    """Aggregated result of replaying one test case across multiple locales."""

    testcase_id: str
    started_at: datetime
    finished_at: datetime
    locales: list[LocaleReplayOutcome] = Field(default_factory=list)
    distinct_text_signatures: int = 0
    language_switching_verified: bool = False
    passed_count: int = 0
    failed_count: int = 0
    status: Literal["passed", "failed", "error"] = "passed"
    exit_code: int = 0
    output_dir: str = ""


def _locale_id(locale: str) -> str:
    return locale.strip().replace("_", "-").lower()


def _language_code(locale: str) -> str:
    return locale.strip().replace("_", "-").split("-", 1)[0].lower()


def get_locale_profile(spec: str | LocaleProfile | dict[str, Any]) -> LocaleProfile:
    """Resolve a locale spec (e.g. 'fr-FR' or a dict) into a LocaleProfile."""
    if isinstance(spec, LocaleProfile):
        return spec
    if isinstance(spec, dict):
        locale_code = str(spec.get("locale") or spec.get("id") or "").strip()
        if not locale_code:
            raise ValueError("Locale profile requires a 'locale' value.")
        base = get_locale_profile(locale_code)
        data = base.model_dump()
        for key, value in spec.items():
            if value is not None and key in data:
                data[key] = value
        locale_code = str(data["locale"]).replace("_", "-")
        data["locale"] = locale_code
        data.setdefault("accept_language", derive_accept_language(locale_code) or locale_code)
        data.setdefault("timezone_id", _DEFAULT_TIMEZONES.get(locale_code, "UTC"))
        data.setdefault("expected_language", _language_code(locale_code))
        data.setdefault("rtl", _language_code(locale_code) in _RTL_LANGUAGES)
        return LocaleProfile.model_validate(data)

    raw = str(spec or "").strip()
    if not raw:
        raise ValueError("Locale specification cannot be empty.")
    # Allow compact "fr-FR|Europe/Paris|fr-FR,fr;q=0.9" declarations.
    parts = [part.strip() for part in raw.split("|")]
    locale_code = parts[0].replace("_", "-")
    language = _language_code(locale_code)
    accept_language = parts[2] if len(parts) > 2 and parts[2] else derive_accept_language(locale_code)
    timezone_id = parts[1] if len(parts) > 1 and parts[1] else _DEFAULT_TIMEZONES.get(locale_code, "UTC")
    return LocaleProfile(
        id=_locale_id(locale_code),
        name=_LOCALE_NAMES.get(locale_code, locale_code),
        locale=locale_code,
        accept_language=accept_language or locale_code,
        timezone_id=timezone_id,
        expected_language=language,
        rtl=language in _RTL_LANGUAGES,
    )


def build_locale_matrix(
    specs: list[str | dict[str, Any]] | None = None,
) -> list[LocaleProfile]:
    """Build deduplicated LocaleProfiles from strings, dicts, or names."""
    if not specs:
        specs = list(DEFAULT_LOCALE_MATRIX)
    seen: set[str] = set()
    profiles: list[LocaleProfile] = []
    for spec in specs:
        profile = get_locale_profile(spec)
        if profile.id in seen:
            continue
        seen.add(profile.id)
        profiles.append(profile)
    return profiles


def get_default_locale_matrix() -> list[LocaleProfile]:
    """Return the default multi-locale test matrix."""
    return build_locale_matrix(list(DEFAULT_LOCALE_MATRIX))


async def detect_language_state(page: Page) -> dict[str, Any]:
    """Read language-related state from a live page."""
    try:
        data = await page.evaluate(
            """() => {
                const html = document.documentElement;
                const bodyText = (document.body && document.body.innerText) || '';
                return {
                    htmlLang: html ? (html.lang || '') : '',
                    direction: html ? (html.dir || getComputedStyle(html).direction || '') : '',
                    navigatorLanguage: navigator.language || '',
                    navigatorLanguages: Array.from(navigator.languages || []),
                    title: document.title || '',
                    url: location.href,
                    textSample: bodyText.slice(0, 1000),
                };
            }"""
        )
    except Exception:
        data = {
            "htmlLang": "",
            "direction": "",
            "navigatorLanguage": "",
            "navigatorLanguages": [],
            "title": "",
            "url": str(getattr(page, "url", "")),
            "textSample": "",
        }
    sample = " ".join(str(data.get("textSample") or "").split())
    signature = hashlib.sha256(sample.encode("utf-8")).hexdigest()[:16]
    data["textSample"] = sample
    data["textSignature"] = signature
    return data


async def verify_language_switch(
    page: Page,
    locale: str | LocaleProfile,
    *,
    expected_text: str | None = None,
    previous_signature: str | None = None,
    check_direction: bool = True,
) -> LanguageVerificationResult:
    """Verify the page's declared and runtime language for a target locale."""
    profile = locale if isinstance(locale, LocaleProfile) else get_locale_profile(locale)
    state = await detect_language_state(page)

    html_lang = str(state.get("htmlLang") or "").strip()
    navigator_language = str(state.get("navigatorLanguage") or "").strip()
    navigator_languages = list(state.get("navigatorLanguages") or [])
    direction = str(state.get("direction") or "").strip().lower()
    text_sample = str(state.get("textSample") or "")
    text_signature = str(state.get("textSignature") or "")

    expected_lang = profile.expected_language.lower()
    html_lang_match = bool(html_lang) and _language_code(html_lang) == expected_lang
    navigator_match = (
        bool(navigator_language) and _language_code(navigator_language) == expected_lang
    ) or any(_language_code(str(item)) == expected_lang for item in navigator_languages)

    checks: list[LanguageCheck] = [
        LanguageCheck(
            name="html_lang",
            passed=html_lang_match,
            expected=profile.locale,
            actual=html_lang or None,
            message="Document <html lang> matches expected locale"
            if html_lang_match
            else "Document <html lang> does not match expected locale",
        ),
        LanguageCheck(
            name="navigator_language",
            passed=navigator_match,
            expected=profile.locale,
            actual=navigator_language or None,
            message="navigator.language matches expected locale"
            if navigator_match
            else "navigator.language does not match expected locale",
        ),
    ]

    if check_direction:
        direction_matches = (direction == "rtl") == profile.rtl if direction else not profile.rtl
        checks.append(
            LanguageCheck(
                name="text_direction",
                passed=direction_matches,
                expected="rtl" if profile.rtl else "ltr",
                actual=direction or None,
                message="Page direction matches locale expectations"
                if direction_matches
                else "Page direction does not match locale expectations",
            )
        )

    expected_text_found: bool | None = None
    if expected_text:
        expected_text_found = expected_text.lower() in text_sample.lower()
        checks.append(
            LanguageCheck(
                name="expected_text",
                passed=expected_text_found,
                expected=expected_text,
                actual=text_sample[:120],
                message="Expected localized text found on page"
                if expected_text_found
                else "Expected localized text was not found on page",
            )
        )

    switched: bool | None = None
    if previous_signature:
        switched = text_signature != previous_signature
        checks.append(
            LanguageCheck(
                name="language_switched",
                passed=switched,
                expected=f"different from {previous_signature}",
                actual=text_signature,
                message="Page content changed compared to previous locale"
                if switched
                else "Page content did not change compared to previous locale",
            )
        )

    language_declared = html_lang_match if html_lang else navigator_match
    matched = language_declared and (
        expected_text_found is not False
    ) and (switched is not False)
    if check_direction and profile.rtl and direction and direction != "rtl":
        matched = False

    return LanguageVerificationResult(
        expected_locale=profile.locale,
        expected_language=profile.expected_language,
        expected_rtl=profile.rtl,
        html_lang=html_lang or None,
        navigator_language=navigator_language or None,
        navigator_languages=navigator_languages,
        direction=direction or None,
        title=str(state.get("title") or ""),
        url=str(state.get("url") or getattr(page, "url", "")),
        text_sample=text_sample[:300],
        text_signature=text_signature,
        matched=matched,
        switched=switched,
        expected_text_found=expected_text_found,
        checks=checks,
        message="Language verification passed" if matched else "Language verification failed",
    )


async def run_locale_matrix(
    testcase: TestCase,
    locales: list[str | dict[str, Any]] | None = None,
    *,
    output_dir: Path,
    browser_type: str | None = None,
    headless: bool = True,
    timeout: int = 30000,
    heal: bool = True,
    assertions_enabled: bool = True,
    visual_diff: bool = False,
    diff_threshold: float = 0.1,
    visual_fail: bool = False,
    accessibility: bool = False,
    a11y_severity_filter: list[str] | None = None,
    performance: bool = False,
    budget: PerformanceBudget | None = None,
    expected_text: str | None = None,
    device: str | None = None,
    step_callback: Any = None,
) -> LocaleMatrixResult:
    """Replay a test case across a locale matrix with per-locale screenshots."""
    from tracecase.replay.engine import ReplayEngine

    profiles = build_locale_matrix(locales)
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    started_at = datetime.now()
    outcomes: list[LocaleReplayOutcome] = []
    signatures: list[str] = []
    previous_signature: str | None = None

    for profile in profiles:
        locale_dir = output_dir / profile.id
        locale_dir.mkdir(parents=True, exist_ok=True)
        emulation_override = profile.to_emulation()
        if device:
            emulation_override = emulation_override.merge({"device": device})
        try:
            engine = ReplayEngine(
                testcase=testcase,
                browser_type=browser_type,
                headless=headless,
                timeout=timeout,
                heal=heal,
                output_dir=locale_dir,
                assertions_enabled=assertions_enabled,
                visual_diff=visual_diff,
                diff_threshold=diff_threshold,
                visual_fail=visual_fail,
                accessibility=accessibility,
                a11y_severity_filter=a11y_severity_filter,
                performance=performance,
                budget=budget,
                emulation=emulation_override,
                verify_language=True,
                previous_language_signature=previous_signature,
                expected_locale_text=expected_text,
                capture_final_screenshot=True,
                step_callback=step_callback,
            )
            replay_result = await engine.run()
            verification = replay_result.language_verification
            if verification and verification.text_signature:
                signatures.append(verification.text_signature)
                previous_signature = verification.text_signature
            a11y_count = sum(
                len(step.accessibility.violations)
                for step in replay_result.steps
                if getattr(step, "accessibility", None)
            )
            if verification is not None and not verification.matched:
                outcomes.append(
                    LocaleReplayOutcome(
                        locale=profile,
                        status="failed" if replay_result.status != "error" else "error",
                        exit_code=1 if replay_result.exit_code == 0 else replay_result.exit_code,
                        total_duration_ms=replay_result.total_duration_ms,
                        language_verification=verification,
                        accessibility_violations=a11y_count,
                        screenshot=replay_result.final_screenshot,
                        output_dir=str(locale_dir),
                        replay_result=replay_result.model_dump(mode="json"),
                        error=None if replay_result.status != "error" else "Replay error",
                    )
                )
                continue
            outcomes.append(
                LocaleReplayOutcome(
                    locale=profile,
                    status=replay_result.status,
                    exit_code=replay_result.exit_code,
                    total_duration_ms=replay_result.total_duration_ms,
                    language_verification=verification,
                    accessibility_violations=a11y_count,
                    screenshot=replay_result.final_screenshot,
                    output_dir=str(locale_dir),
                    replay_result=replay_result.model_dump(mode="json"),
                )
            )
        except Exception as exc:
            outcomes.append(
                LocaleReplayOutcome(
                    locale=profile,
                    status="error",
                    exit_code=2,
                    output_dir=str(locale_dir),
                    error=str(exc),
                )
            )

    distinct_signatures = len(set(signatures))
    switching_verified = distinct_signatures > 1 if len(profiles) > 1 else True
    passed_count = sum(1 for outcome in outcomes if outcome.status == "passed")
    failed_count = len(outcomes) - passed_count
    if any(outcome.status == "error" for outcome in outcomes):
        status: Literal["passed", "failed", "error"] = "error"
        exit_code = 2
    elif failed_count:
        status = "failed"
        exit_code = 1
    else:
        status = "passed"
        exit_code = 0

    result = LocaleMatrixResult(
        testcase_id=testcase.id,
        started_at=started_at,
        finished_at=datetime.now(),
        locales=outcomes,
        distinct_text_signatures=distinct_signatures,
        language_switching_verified=switching_verified,
        passed_count=passed_count,
        failed_count=failed_count,
        status=status,
        exit_code=exit_code,
        output_dir=str(output_dir),
    )

    (output_dir / "locale_matrix.json").write_text(
        result.model_dump_json(indent=2), encoding="utf-8"
    )
    return result
