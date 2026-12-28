"""LT Debug-style DevTools inspector for live recording and replay sessions."""

from __future__ import annotations

import fnmatch
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

ThrottleProfile = Literal["offline", "slow-3g", "fast-3g", "4g", "no-throttle"]

THROTTLE_PROFILES: dict[str, dict[str, Any]] = {
    "slow-3g": {"offline": False, "latency_ms": 2000.0, "download_kbps": 500.0, "upload_kbps": 500.0},
    "fast-3g": {"offline": False, "latency_ms": 562.5, "download_kbps": 1800.0, "upload_kbps": 750.0},
    "4g": {"offline": False, "latency_ms": 70.0, "download_kbps": 10000.0, "upload_kbps": 5000.0},
    "no-throttle": {"offline": False, "latency_ms": 0.0, "download_kbps": -1.0, "upload_kbps": -1.0},
    "offline": {"offline": True, "latency_ms": 0.0, "download_kbps": 0.0, "upload_kbps": 0.0},
}


class DevToolsConsoleEntry(BaseModel):
    level: str = "log"
    text: str = ""
    location: str | None = None
    timestamp: datetime = Field(default_factory=datetime.now)


class DevToolsNetworkEntry(BaseModel):
    method: str = "GET"
    url: str = ""
    status: int | None = None
    resource_type: str = ""
    duration_ms: float | None = None
    failed: bool = False
    error_text: str | None = None
    request_headers: dict[str, str] = Field(default_factory=dict)
    response_headers: dict[str, str] = Field(default_factory=dict)
    timestamp: datetime = Field(default_factory=datetime.now)


class DomSnapshot(BaseModel):
    url: str = ""
    title: str = ""
    captured_at: datetime = Field(default_factory=datetime.now)
    html: str = ""
    text: str = ""
    node_count: int = 0
    truncated: bool = False


class StorageSnapshot(BaseModel):
    url: str = ""
    origin: str = ""
    local_storage: dict[str, str] = Field(default_factory=dict)
    session_storage: dict[str, str] = Field(default_factory=dict)
    indexed_db: list[str] = Field(default_factory=list)
    captured_at: datetime = Field(default_factory=datetime.now)


class ThrottleConfig(BaseModel):
    profile: str | None = None
    offline: bool | None = None
    latency_ms: float | None = Field(default=None, ge=0.0)
    download_kbps: float | None = None
    upload_kbps: float | None = None

    def resolved(self) -> dict[str, Any]:
        base: dict[str, Any] = {
            "profile": self.profile or "custom",
            "offline": False,
            "latency_ms": 0.0,
            "download_kbps": -1.0,
            "upload_kbps": -1.0,
        }
        if self.profile and self.profile in THROTTLE_PROFILES:
            base.update(THROTTLE_PROFILES[self.profile])
        for field in ("offline", "latency_ms", "download_kbps", "upload_kbps"):
            value = getattr(self, field)
            if value is not None:
                base[field] = value
        return base


class BlockRuleResult(BaseModel):
    patterns: list[str] = Field(default_factory=list)
    blocked_count: int = 0
    active: bool = False


def _match_pattern(url: str, pattern: str) -> bool:
    if not pattern:
        return False
    normalized = url.lower()
    target = pattern.lower()
    if "*" in target or "?" in target:
        return fnmatch.fnmatch(normalized, target)
    return target in normalized


class DevToolsInspector:
    """Collects DOM, storage, console/network traffic, and applies traffic rules."""

    def __init__(self) -> None:
        self.page: Any | None = None
        self.context: Any | None = None
        self._attached_pages: set[int] = set()
        self._console: list[DevToolsConsoleEntry] = []
        self._network: list[DevToolsNetworkEntry] = []
        self._pending: dict[Any, tuple[float, DevToolsNetworkEntry]] = {}
        self._cdp_session: Any | None = None
        self._throttle_config: dict[str, Any] = {
            "profile": "no-throttle",
            "offline": False,
            "latency_ms": 0.0,
            "download_kbps": -1.0,
            "upload_kbps": -1.0,
        }
        self._blocked_patterns: list[str] = []
        self._block_handler: Any | None = None
        self._blocked_requests: list[dict[str, Any]] = []
        self._blocking_active = False

    # -- lifecycle ---------------------------------------------------------
    def attach(self, page: Any, context: Any | None = None) -> DevToolsInspector:
        """Attach listeners to a page (and optionally its context)."""
        self.page = page
        self.context = context or getattr(page, "context", None)
        self._attach_page(page)
        return self

    def attach_page(self, page: Any) -> None:
        """Attach listeners to a page without changing the primary page."""
        self._attach_page(page)

    def _attach_page(self, page: Any) -> None:
        if page is None:
            return
        key = id(page)
        if key in self._attached_pages:
            return
        self._attached_pages.add(key)
        try:
            page.on("console", lambda message: self._on_console(message))
            page.on("pageerror", lambda error: self._on_pageerror(error))
            page.on("request", lambda request: self._on_request(request))
            page.on("response", lambda response: self._on_response(response))
            page.on("requestfailed", lambda request: self._on_request_failed(request))
        except Exception:
            pass

    def attach_context(self) -> None:
        """Ensure newly created pages in the context are instrumented."""
        if self.context is None:
            return

        def _on_page(page: Any) -> None:
            self._attach_page(page)
            if self.page is None:
                self.page = page

        try:
            self.context.on("page", _on_page)
        except Exception:
            pass

    def _on_console(self, message: Any) -> None:
        try:
            level = str(getattr(message, "type", "log"))
            text = str(getattr(message, "text", ""))
            location_obj = getattr(message, "location", None)
            location: str | None = None
            if isinstance(location_obj, dict):
                url = location_obj.get("url")
                line = location_obj.get("lineNumber")
                column = location_obj.get("columnNumber")
                if url:
                    location = f"{url}:{line}:{column}"
            self._console.append(DevToolsConsoleEntry(level=level, text=text, location=location))
        except Exception:
            pass

    def _on_pageerror(self, error: Any) -> None:
        self._console.append(
            DevToolsConsoleEntry(level="error", text=f"Uncaught: {error}", location=None)
        )

    def _on_request(self, request: Any) -> None:
        try:
            entry = DevToolsNetworkEntry(
                method=str(getattr(request, "method", "GET")),
                url=str(getattr(request, "url", "")),
                resource_type=str(getattr(request, "resource_type", "")),
                request_headers=dict(getattr(request, "headers", {}) or {}),
            )
            self._pending[request] = (time.monotonic(), entry)
        except Exception:
            pass

    def _on_response(self, response: Any) -> None:
        try:
            request = getattr(response, "request", None)
            pending = self._pending.pop(request, None)
            if pending is None:
                entry = DevToolsNetworkEntry(
                    method=str(getattr(request, "method", "GET")) if request else "GET",
                    url=str(getattr(response, "url", "")),
                    resource_type=str(getattr(request, "resource_type", "")) if request else "",
                )
            else:
                started, entry = pending
                entry.duration_ms = round((time.monotonic() - started) * 1000.0, 2)
            entry.url = str(getattr(response, "url", entry.url))
            entry.status = getattr(response, "status", entry.status)
            try:
                entry.response_headers = {
                    str(k): str(v) for k, v in (response.headers or {}).items()
                }
            except Exception:
                pass
            self._network.append(entry)
        except Exception:
            pass

    def _on_request_failed(self, request: Any) -> None:
        try:
            pending = self._pending.pop(request, None)
            if pending is None:
                entry = DevToolsNetworkEntry(
                    method=str(getattr(request, "method", "GET")),
                    url=str(getattr(request, "url", "")),
                    resource_type=str(getattr(request, "resource_type", "")),
                )
            else:
                started, entry = pending
                entry.duration_ms = round((time.monotonic() - started) * 1000.0, 2)
            entry.failed = True
            try:
                entry.error_text = str(request.failure)
            except Exception:
                entry.error_text = "Request failed"
            self._network.append(entry)
        except Exception:
            pass

    # -- filtering ---------------------------------------------------------
    def get_console(
        self,
        *,
        level: str | None = None,
        levels: list[str] | None = None,
        contains: str | None = None,
        exclude: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Return filtered console entries."""
        entries = list(self._console)
        if level:
            entries = [e for e in entries if e.level.lower() == level.lower()]
        if levels:
            allowed = {item.lower() for item in levels}
            entries = [e for e in entries if e.level.lower() in allowed]
        if contains:
            needle = contains.lower()
            entries = [e for e in entries if needle in e.text.lower()]
        if exclude:
            needle = exclude.lower()
            entries = [e for e in entries if needle not in e.text.lower()]
        if limit is not None:
            entries = entries[-limit:]
        return [entry.model_dump(mode="json") for entry in entries]

    def get_network(
        self,
        *,
        method: str | None = None,
        status: int | None = None,
        status_min: int | None = None,
        status_max: int | None = None,
        resource_type: str | None = None,
        contains: str | None = None,
        exclude: str | None = None,
        failed_only: bool = False,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Return filtered network requests."""
        entries = list(self._network)
        if method:
            entries = [e for e in entries if e.method.upper() == method.upper()]
        if status is not None:
            entries = [e for e in entries if e.status == status]
        if status_min is not None:
            entries = [e for e in entries if e.status is not None and e.status >= status_min]
        if status_max is not None:
            entries = [e for e in entries if e.status is not None and e.status <= status_max]
        if resource_type:
            entries = [e for e in entries if e.resource_type.lower() == resource_type.lower()]
        if contains:
            needle = contains.lower()
            entries = [e for e in entries if needle in e.url.lower()]
        if exclude:
            needle = exclude.lower()
            entries = [e for e in entries if needle not in e.url.lower()]
        if failed_only:
            entries = [e for e in entries if e.failed]
        if limit is not None:
            entries = entries[-limit:]
        return [entry.model_dump(mode="json") for entry in entries]

    # -- snapshots ---------------------------------------------------------
    async def dom_snapshot(self, *, max_length: int = 250_000) -> DomSnapshot:
        """Capture a DOM snapshot of the active page."""
        if self.page is None:
            return DomSnapshot()
        try:
            raw = await self.page.evaluate(
                """() => {
                    const html = document.documentElement ? document.documentElement.outerHTML : '';
                    const text = (document.body && document.body.innerText) || '';
                    return {
                        url: location.href,
                        title: document.title || '',
                        html,
                        text,
                        node_count: document.getElementsByTagName('*').length,
                    };
                }"""
            )
        except Exception as exc:
            return DomSnapshot(url=str(getattr(self.page, "url", "")), text=f"Snapshot error: {exc}")
        html = str(raw.get("html") or "")
        text = str(raw.get("text") or "")
        truncated = False
        if len(html) > max_length:
            html = html[:max_length]
            truncated = True
        if len(text) > max_length:
            text = text[:max_length]
            truncated = True
        return DomSnapshot(
            url=str(raw.get("url") or ""),
            title=str(raw.get("title") or ""),
            html=html,
            text=text,
            node_count=int(raw.get("node_count", 0) or 0),
            truncated=truncated,
        )

    async def get_cookies(
        self,
        *,
        urls: list[str] | None = None,
        name: str | None = None,
        domain: str | None = None,
        include_http_only: bool = True,
    ) -> list[dict[str, Any]]:
        """Return cookies from the browser context with optional filtering."""
        context = self.context or (getattr(self.page, "context", None) if self.page else None)
        if context is None:
            return []
        try:
            cookies = await context.cookies(urls=urls) if urls else await context.cookies()
        except Exception:
            return []
        result: list[dict[str, Any]] = []
        for cookie in cookies:
            if not include_http_only and cookie.get("httpOnly"):
                continue
            if name and cookie.get("name") != name:
                continue
            if domain and domain.lower() not in str(cookie.get("domain", "")).lower():
                continue
            result.append(dict(cookie))
        return result

    async def get_storage(self) -> StorageSnapshot:
        """Capture localStorage, sessionStorage, and IndexedDB names for the page."""
        if self.page is None:
            return StorageSnapshot()
        try:
            raw = await self.page.evaluate(
                """async () => {
                    const local = {};
                    const session = {};
                    try {
                        for (let i = 0; i < localStorage.length; i++) {
                            const key = localStorage.key(i);
                            local[key] = localStorage.getItem(key);
                        }
                    } catch (e) {}
                    try {
                        for (let i = 0; i < sessionStorage.length; i++) {
                            const key = sessionStorage.key(i);
                            session[key] = sessionStorage.getItem(key);
                        }
                    } catch (e) {}
                    let databases = [];
                    try {
                        if (indexedDB && indexedDB.databases) {
                            const dbs = await indexedDB.databases();
                            databases = dbs.map(db => db.name || '');
                        }
                    } catch (e) {}
                    return {
                        url: location.href,
                        origin: location.origin || '',
                        local,
                        session,
                        indexedDB: databases,
                    };
                }"""
            )
        except Exception as exc:
            return StorageSnapshot(url=str(getattr(self.page, "url", "")), local_storage={"__error__": str(exc)})
        return StorageSnapshot(
            url=str(raw.get("url") or ""),
            origin=str(raw.get("origin") or ""),
            local_storage={str(k): str(v) for k, v in (raw.get("local") or {}).items()},
            session_storage={str(k): str(v) for k, v in (raw.get("session") or {}).items()},
            indexed_db=[str(name) for name in (raw.get("indexedDB") or [])],
        )

    async def snapshot(
        self,
        *,
        include_html: bool = True,
        console_limit: int = 200,
        network_limit: int = 200,
    ) -> dict[str, Any]:
        """Capture a combined DevTools inspector snapshot."""
        dom = await self.dom_snapshot()
        dom_data = dom.model_dump(mode="json")
        if not include_html:
            dom_data["html"] = ""
        storage = await self.get_storage()
        cookies = await self.get_cookies()
        return {
            "dom": dom_data,
            "storage": storage.model_dump(mode="json"),
            "cookies": cookies,
            "console": self.get_console(limit=console_limit),
            "network": self.get_network(limit=network_limit),
            "throttle": dict(self._throttle_config),
            "blocked_patterns": list(self._blocked_patterns),
            "blocked_requests": list(self._blocked_requests[-50:]),
        }

    # -- throttling & blocking -------------------------------------------
    async def set_network_throttle(self, config: ThrottleConfig | dict[str, Any]) -> dict[str, Any]:
        """Apply network throttling/offline emulation to the active page."""
        if isinstance(config, dict):
            config = ThrottleConfig.model_validate(config)
        resolved = config.resolved()
        self._throttle_config = resolved

        page = self.page
        context = self.context or (getattr(page, "context", None) if page else None)
        if page is None or context is None:
            return {"applied": False, "reason": "No active page", **resolved}

        offline = bool(resolved.get("offline"))
        if offline:
            try:
                await context.set_offline(True)
            except Exception:
                pass
        else:
            try:
                await context.set_offline(False)
            except Exception:
                pass

        applied = False
        try:
            if self._cdp_session is None:
                self._cdp_session = await context.new_cdp_session(page)
            latency_ms = float(resolved.get("latency_ms") or 0.0)
            download_kbps = float(resolved.get("download_kbps") or 0.0)
            upload_kbps = float(resolved.get("upload_kbps") or 0.0)
            if download_kbps < 0:
                download_bps = -1
            else:
                download_bps = int(download_kbps * 1000 / 8)
            if upload_kbps < 0:
                upload_bps = -1
            else:
                upload_bps = int(upload_kbps * 1000 / 8)
            await self._cdp_session.send(
                "Network.emulateNetworkConditions",
                {
                    "offline": offline,
                    "latency": latency_ms,
                    "downloadThroughput": download_bps,
                    "uploadThroughput": upload_bps,
                },
            )
            applied = True
        except Exception as exc:
            resolved["transport_error"] = str(exc)

        return {"applied": applied, **resolved}

    async def block_requests(self, patterns: list[str]) -> BlockRuleResult:
        """Block requests whose URL matches any pattern (substring or glob)."""
        self._blocked_patterns = [str(pattern) for pattern in patterns if str(pattern).strip()]
        context = self.context or (getattr(self.page, "context", None) if self.page else None)
        if context is None:
            return BlockRuleResult(patterns=list(self._blocked_patterns), active=False)

        if not self._blocking_active:
            async def _handler(route: Any) -> None:
                url = str(getattr(route.request, "url", ""))
                matched = next(
                    (pattern for pattern in self._blocked_patterns if _match_pattern(url, pattern)),
                    None,
                )
                if matched:
                    self._blocked_requests.append(
                        {
                            "url": url,
                            "pattern": matched,
                            "blocked_at": datetime.now().isoformat(),
                        }
                    )
                    try:
                        await route.abort("blockedbyclient")
                    except Exception:
                        pass
                    return
                try:
                    if hasattr(route, "fallback"):
                        await route.fallback()
                    else:
                        await route.continue_()
                except Exception:
                    pass

            try:
                await context.route("**/*", _handler)
                self._block_handler = _handler
                self._blocking_active = True
            except Exception:
                self._blocking_active = False

        return BlockRuleResult(
            patterns=list(self._blocked_patterns),
            blocked_count=len(self._blocked_requests),
            active=self._blocking_active,
        )

    async def clear_blocking(self) -> BlockRuleResult:
        """Remove all request blocking rules."""
        context = self.context or (getattr(self.page, "context", None) if self.page else None)
        if context is not None and self._block_handler is not None:
            try:
                await context.unroute("**/*", self._block_handler)
            except Exception:
                pass
        self._block_handler = None
        self._blocking_active = False
        self._blocked_patterns = []
        return BlockRuleResult(patterns=[], blocked_count=len(self._blocked_requests), active=False)

    def get_blocking_state(self) -> BlockRuleResult:
        return BlockRuleResult(
            patterns=list(self._blocked_patterns),
            blocked_count=len(self._blocked_requests),
            active=self._blocking_active,
        )

    def get_throttle_state(self) -> dict[str, Any]:
        return dict(self._throttle_config)

    async def write_snapshot(
        self, path: str | Path, *, include_html: bool = False
    ) -> Path:
        """Persist a snapshot JSON artifact."""
        import json

        output = Path(path)
        output.parent.mkdir(parents=True, exist_ok=True)
        data = await self.snapshot(include_html=include_html)
        output.write_text(json.dumps(data, indent=2), encoding="utf-8")
        return output
