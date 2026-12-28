"""Browser context emulation configuration shared across Tracecase features.

Supports geolocation, timezone, locale, Accept-Language, user-agent, and device
emulation overrides for recording, replay, exploration, and Studio sessions.
"""

from __future__ import annotations

from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, model_validator

from tracecase.device_presets import DevicePresetNotFoundError, get_device_preset


class EmulationConfig(BaseModel):
    """Normalized browser context emulation overrides."""

    model_config = ConfigDict(extra="ignore")

    # Geolocation
    latitude: float | None = Field(default=None, ge=-90.0, le=90.0)
    longitude: float | None = Field(default=None, ge=-180.0, le=180.0)
    accuracy: float = Field(default=10.0, ge=0.0)

    # Localization
    timezone_id: str | None = None
    locale: str | None = None
    accept_language: str | None = None

    # Device/user agent
    device: str | None = None
    user_agent: str | None = None
    viewport: dict[str, int] | None = None
    device_scale_factor: float | None = Field(default=None, ge=0.1, le=10.0)
    is_mobile: bool | None = None
    has_touch: bool | None = None
    color_scheme: str | None = None

    # Permissions and headers
    permissions: list[str] = Field(default_factory=list)
    extra_headers: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_config(self) -> EmulationConfig:
        if (self.latitude is None) != (self.longitude is None):
            raise ValueError("Both latitude and longitude must be provided for geolocation.")
        if self.timezone_id:
            try:
                ZoneInfo(self.timezone_id)
            except ZoneInfoNotFoundError as exc:
                raise ValueError(f"Unknown timezone_id: {self.timezone_id}") from exc
        if self.device:
            try:
                get_device_preset(self.device)
            except DevicePresetNotFoundError as exc:
                raise ValueError(str(exc)) from exc
        return self

    @property
    def has_geolocation(self) -> bool:
        return self.latitude is not None and self.longitude is not None

    def merge(self, override: EmulationConfig | dict[str, Any] | None) -> EmulationConfig:
        """Return a new config with explicitly set override fields applied."""
        other = normalize_emulation(override)
        if other is None:
            return self.model_copy(deep=True)
        base = self.model_dump()
        delta = other.model_dump(exclude_unset=True)
        # Preserve explicitly provided nested collections rather than replacing defaults blindly.
        if "extra_headers" in delta and other.extra_headers:
            base["extra_headers"] = {**base.get("extra_headers", {}), **other.extra_headers}
        elif "extra_headers" in delta:
            base["extra_headers"] = {}
        base.update(delta)
        return EmulationConfig.model_validate(base)

    def resolved_context_kwargs(
        self,
        *,
        default_viewport: tuple[int, int] = (1280, 720),
        default_user_agent: str | None = None,
    ) -> dict[str, Any]:
        """Build keyword arguments suitable for Playwright's browser.new_context()."""
        kwargs: dict[str, Any] = {}

        preset: dict[str, Any] | None = None
        if self.device:
            preset = get_device_preset(self.device)

        viewport: dict[str, int]
        if self.viewport:
            viewport = {
                "width": int(self.viewport.get("width", default_viewport[0])),
                "height": int(self.viewport.get("height", default_viewport[1])),
            }
        elif preset:
            viewport = dict(preset["viewport"])
        else:
            viewport = {"width": int(default_viewport[0]), "height": int(default_viewport[1])}
        kwargs["viewport"] = viewport

        if preset:
            kwargs["device_scale_factor"] = float(preset.get("deviceScaleFactor", 1.0))
            kwargs["is_mobile"] = bool(preset.get("isMobile", False))
            kwargs["has_touch"] = bool(preset.get("hasTouch", False))
            preset_ua = preset.get("userAgent")
            if preset_ua:
                kwargs["user_agent"] = preset_ua

        if self.device_scale_factor is not None:
            kwargs["device_scale_factor"] = self.device_scale_factor
        if self.is_mobile is not None:
            kwargs["is_mobile"] = self.is_mobile
        if self.has_touch is not None:
            kwargs["has_touch"] = self.has_touch

        resolved_ua = self.user_agent or kwargs.get("user_agent") or default_user_agent
        if resolved_ua:
            kwargs["user_agent"] = resolved_ua

        if self.locale:
            kwargs["locale"] = self.locale
        if self.timezone_id:
            kwargs["timezone_id"] = self.timezone_id
        if self.color_scheme:
            kwargs["color_scheme"] = self.color_scheme

        if self.has_geolocation:
            kwargs["geolocation"] = {
                "latitude": float(self.latitude or 0.0),
                "longitude": float(self.longitude or 0.0),
                "accuracy": float(self.accuracy),
            }
            granted = list(self.permissions)
            if "geolocation" not in granted:
                granted.append("geolocation")
            kwargs["permissions"] = granted
        elif self.permissions:
            kwargs["permissions"] = list(self.permissions)

        headers = dict(self.extra_headers)
        accept_language = self.accept_language or derive_accept_language(self.locale)
        if accept_language:
            # Case-insensitive replacement of any custom Accept-Language header.
            for existing in list(headers):
                if existing.lower() == "accept-language":
                    headers.pop(existing)
            headers["Accept-Language"] = accept_language
        if headers:
            kwargs["extra_http_headers"] = headers

        return kwargs

    def summarize(self) -> dict[str, Any]:
        """Return a JSON-friendly summary of active overrides."""
        return self.model_dump(exclude_none=True, exclude_unset=False)


def derive_accept_language(locale: str | None) -> str | None:
    """Derive a reasonable Accept-Language header from a locale identifier."""
    if not locale:
        return None
    clean = locale.strip()
    if not clean:
        return None
    if "," in clean or ";" in clean:
        # Caller supplied a full Accept-Language header.
        return clean
    normalized = clean.replace("_", "-")
    language = normalized.split("-", 1)[0]
    if language and language.lower() != normalized.lower():
        return f"{normalized},{language};q=0.9"
    return normalized


def normalize_emulation(
    value: EmulationConfig | dict[str, Any] | None,
) -> EmulationConfig | None:
    """Coerce a dict or model instance into an EmulationConfig."""
    if value is None:
        return None
    if isinstance(value, EmulationConfig):
        return value
    if isinstance(value, dict):
        if not value:
            return None
        return EmulationConfig.model_validate(value)
    raise TypeError(f"Unsupported emulation config type: {type(value)!r}")


def emulation_from_kwargs(**kwargs: Any) -> EmulationConfig | None:
    """Build an EmulationConfig from loosely collected keyword arguments."""
    cleaned = {k: v for k, v in kwargs.items() if v is not None}
    if not cleaned:
        return None
    return EmulationConfig.model_validate(cleaned)
