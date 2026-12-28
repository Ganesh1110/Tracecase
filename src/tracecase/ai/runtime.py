"""Local Model Runtime: provider registry, endpoint security policy, discovery, health & schema validation.

Supports local and explicitly configured private-LAN runtimes:
- Ollama
- llama.cpp server
- vLLM
- LM Studio
- Other local OpenAI-compatible inference servers

Enforces Local-Only mode by default: public cloud AI endpoints are rejected.
"""

from __future__ import annotations

import ipaddress
import json
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Literal

from pydantic import BaseModel, Field

ProviderErrorKind = Literal[
    "endpoint_blocked",
    "model_unavailable",
    "timeout",
    "auth_failed",
    "http_error",
    "invalid_json",
    "schema_validation_failed",
    "unsupported_capability",
    "cancelled",
]


class ProviderRuntimeError(RuntimeError):
    """Structured error raised by the Local Model Runtime."""

    def __init__(
        self,
        message: str,
        *,
        kind: ProviderErrorKind,
        provider: str = "unknown",
        endpoint: str = "",
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.provider = provider
        self.endpoint = endpoint
        self.status_code = status_code


class ModelCapabilities(BaseModel):
    """Declared or inferred capability profile for a local model."""

    chat: bool = True
    streaming: bool = True
    structured_json: bool = True
    json_schema: bool = False
    tool_calling: bool = False
    vision: bool = False
    context_length: int | None = None


class ModelInfo(BaseModel):
    """Metadata for a discovered model on a local runtime."""

    id: str
    name: str
    provider: str
    size_bytes: int | None = None
    family: str | None = None
    capabilities: ModelCapabilities = Field(default_factory=ModelCapabilities)


class GenerationConfig(BaseModel):
    """Configurable generation and transport parameters."""

    temperature: float = Field(default=0.2, ge=0.0, le=2.0)
    max_tokens: int | None = Field(default=None, ge=1)
    context_length: int | None = Field(default=None, ge=256)
    timeout_s: float = Field(default=30.0, gt=0.0)
    max_retries: int = Field(default=2, ge=0, le=5)


class ProviderSpec(BaseModel):
    """Static definition of a supported local inference runtime."""

    id: str
    display_name: str
    protocol: Literal["ollama", "openai_compat", "none"]
    default_base_url: str
    default_model: str
    supports_discovery: bool = True
    notes: str = ""


class RuntimeHealthStatus(BaseModel):
    """Result of a live health check against a configured model runtime."""

    provider: str
    base_url: str
    model: str | None = None
    local_only: bool = True
    endpoint_allowed: bool = True
    reachable: bool = False
    latency_ms: float | None = None
    error_kind: ProviderErrorKind | None = None
    error_message: str | None = None
    models: list[ModelInfo] = Field(default_factory=list)


LOCAL_PROVIDER_REGISTRY: dict[str, ProviderSpec] = {
    "ollama": ProviderSpec(
        id="ollama",
        display_name="Ollama (Local)",
        protocol="ollama",
        default_base_url="http://127.0.0.1:11434",
        default_model="llama3",
        notes="Local Ollama server via /api/chat and /api/tags.",
    ),
    "llamacpp": ProviderSpec(
        id="llamacpp",
        display_name="llama.cpp Server (Local)",
        protocol="openai_compat",
        default_base_url="http://127.0.0.1:8080/v1",
        default_model="default",
        notes="llama.cpp OpenAI-compatible HTTP server.",
    ),
    "vllm": ProviderSpec(
        id="vllm",
        display_name="vLLM (Local / Private LAN)",
        protocol="openai_compat",
        default_base_url="http://127.0.0.1:8000/v1",
        default_model="default",
        notes="vLLM OpenAI-compatible inference server.",
    ),
    "lmstudio": ProviderSpec(
        id="lmstudio",
        display_name="LM Studio (Local)",
        protocol="openai_compat",
        default_base_url="http://127.0.0.1:1234/v1",
        default_model="default",
        notes="LM Studio local OpenAI-compatible server.",
    ),
    "openai": ProviderSpec(
        id="openai",
        display_name="OpenAI-Compatible Local Server",
        protocol="openai_compat",
        default_base_url="http://127.0.0.1:8000/v1",
        default_model="default",
        notes="Any local or explicitly allowlisted private-LAN OpenAI-compatible endpoint.",
    ),
    "null": ProviderSpec(
        id="null",
        display_name="Offline Heuristics Only",
        protocol="none",
        default_base_url="",
        default_model="",
        supports_discovery=False,
        notes="Deterministic rule-based analysis with no model calls.",
    ),
}

_BLOCKED_CLOUD_HOST_SUFFIXES = (
    "openai.com",
    "anthropic.com",
    "googleapis.com",
    "mistral.ai",
    "groq.com",
    "openrouter.ai",
    "cohere.ai",
    "cohere.com",
    "together.xyz",
    "fireworks.ai",
    "perplexity.ai",
    "huggingface.co",
    "bedrock.amazonaws.com",
    "azure.com",
)


def list_provider_specs() -> list[ProviderSpec]:
    return list(LOCAL_PROVIDER_REGISTRY.values())


def get_provider_spec(provider_name: str) -> ProviderSpec:
    norm = (provider_name or "null").lower().strip()
    if norm in LOCAL_PROVIDER_REGISTRY:
        return LOCAL_PROVIDER_REGISTRY[norm]
    if norm in ("llama.cpp", "llama_cpp"):
        return LOCAL_PROVIDER_REGISTRY["llamacpp"]
    return LOCAL_PROVIDER_REGISTRY["null"]


_BLOCKED_METADATA_HOSTS = {
    "metadata.google.internal",
    "metadata.goog",
    "metadata",
}

_BLOCKED_METADATA_IPS = {
    ipaddress.ip_address("169.254.169.254"),  # AWS/GCP/Azure IMDS
    ipaddress.ip_address("169.254.170.2"),    # AWS ECS task metadata
    ipaddress.ip_address("169.254.169.253"),  # AWS Time Sync / DNS metadata
    ipaddress.ip_address("100.100.100.200"),  # Alibaba Cloud metadata
    ipaddress.ip_address("fd00:ec2::254"),    # AWS IPv6 IMDS
}


def _is_ip_allowed_local(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip in _BLOCKED_METADATA_IPS:
        return False
    # Explicitly block the entire 169.254.169.0/24 and 169.254.170.0/24 metadata ranges
    if isinstance(ip, ipaddress.IPv4Address):
        if ip in ipaddress.ip_network("169.254.169.0/24") or ip in ipaddress.ip_network("169.254.170.0/24"):
            return False
    return ip.is_loopback or ip.is_private or ip.is_link_local


def is_local_or_private_host(url: str, allowed_hosts: list[str] | None = None) -> bool:
    """Return True if ``url`` targets loopback, a private LAN IP, or an allowlisted private host."""
    if not url or not url.strip():
        return False
    parsed = urllib.parse.urlparse(url.strip())
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower().strip()
    if not host:
        return False

    # Always block known cloud metadata hostnames even if an internal suffix matches
    if host in _BLOCKED_METADATA_HOSTS or host.endswith(".metadata.google.internal"):
        return False

    # Explicit private allowlist (exact hostname match)
    if allowed_hosts:
        normalized_allow = {h.lower().strip() for h in allowed_hosts if h.strip()}
        if host in normalized_allow:
            return True

    # Explicitly reject known public cloud AI domains
    for suffix in _BLOCKED_CLOUD_HOST_SUFFIXES:
        if host == suffix or host.endswith(f".{suffix}"):
            return False

    # Check IP address literals (unwrap IPv4-mapped IPv6 like ::ffff:8.8.8.8)
    try:
        ip = ipaddress.ip_address(host)
        return _is_ip_allowed_local(ip)
    except ValueError:
        pass

    # Loopback / mDNS / internal hostnames
    if host in ("localhost", "host.docker.internal") or host.endswith((".local", ".internal")):
        return True

    # Public/external domain name not in allowlist
    return False


def _resolve_and_pin_ip(
    url: str,
    *,
    provider: str = "unknown",
    allowed_hosts: list[str] | None = None,
) -> tuple[str, int, str]:
    """Resolve DNS once, verify EVERY address against Local-Only policy, and return ``(host, port, pinned_ip)``."""
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower().strip()
    if not host:
        raise ProviderRuntimeError(
            f"Invalid model endpoint URL: '{url}'.",
            kind="endpoint_blocked",
            provider=provider,
            endpoint=url,
        )
    port = parsed.port or (443 if parsed.scheme == "https" else 80)

    # Literal IP check
    try:
        ip = ipaddress.ip_address(host)
        if not _is_ip_allowed_local(ip):
            raise ProviderRuntimeError(
                f"Endpoint IP '{ip}' blocked by Local-Only mode.",
                kind="endpoint_blocked",
                provider=provider,
                endpoint=url,
            )
        return host, port, str(ip)
    except ValueError:
        pass

    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        # Offline/sandbox: if explicitly allowlisted allow hostname fallback
        if allowed_hosts and host in {h.lower().strip() for h in allowed_hosts if h.strip()}:
            return host, port, host
        raise ProviderRuntimeError(
            f"Could not resolve hostname '{host}' to verify Local-Only policy.",
            kind="model_unavailable",
            provider=provider,
            endpoint=url,
        ) from None

    if not infos:
        raise ProviderRuntimeError(
            f"Hostname '{host}' resolved to no addresses.",
            kind="model_unavailable",
            provider=provider,
            endpoint=url,
        )

    allow_set = {h.lower().strip() for h in (allowed_hosts or []) if h.strip()}
    pinned_ip: str | None = None
    for info in infos:
        addr = info[4][0]
        try:
            resolved_ip = ipaddress.ip_address(addr)
        except ValueError:
            continue
        if host not in allow_set and not _is_ip_allowed_local(resolved_ip):
            raise ProviderRuntimeError(
                f"Endpoint '{url}' resolved to disallowed IP '{resolved_ip}' in Local-Only mode.",
                kind="endpoint_blocked",
                provider=provider,
                endpoint=url,
            )
        if pinned_ip is None:
            pinned_ip = str(resolved_ip)

    return host, port, pinned_ip or host


def _validate_resolved_ips(
    url: str,
    *,
    provider: str = "unknown",
    allowed_hosts: list[str] | None = None,
) -> None:
    """Resolve DNS for ``url`` and reject any destination that resolves to a public or metadata IP."""
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower().strip()
    if not host:
        raise ProviderRuntimeError(
            f"Invalid model endpoint URL: '{url}'.",
            kind="endpoint_blocked",
            provider=provider,
            endpoint=url,
        )
    if allowed_hosts:
        normalized_allow = {h.lower().strip() for h in allowed_hosts if h.strip()}
        if host in normalized_allow:
            return
    try:
        ip = ipaddress.ip_address(host)
        if not _is_ip_allowed_local(ip):
            raise ProviderRuntimeError(
                f"Endpoint IP '{ip}' blocked by Local-Only mode.",
                kind="endpoint_blocked",
                provider=provider,
                endpoint=url,
            )
        return
    except ValueError:
        pass

    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        return
    for info in infos:
        addr = info[4][0]
        try:
            resolved_ip = ipaddress.ip_address(addr)
        except ValueError:
            continue
        if not _is_ip_allowed_local(resolved_ip):
            raise ProviderRuntimeError(
                f"Endpoint '{url}' resolved to disallowed IP '{resolved_ip}' in Local-Only mode.",
                kind="endpoint_blocked",
                provider=provider,
                endpoint=url,
            )


def validate_endpoint_policy(
    base_url: str,
    *,
    local_only: bool = True,
    provider: str = "unknown",
    allowed_hosts: list[str] | None = None,
) -> str:
    """Validate that an endpoint URL complies with Local-Only policy."""
    cleaned = (base_url or "").strip().rstrip("/")
    if not cleaned:
        raise ProviderRuntimeError(
            "Model endpoint URL cannot be empty.",
            kind="endpoint_blocked",
            provider=provider,
            endpoint=cleaned,
        )
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ProviderRuntimeError(
            f"Invalid model endpoint URL: '{base_url}'. Must start with http:// or https://.",
            kind="endpoint_blocked",
            provider=provider,
            endpoint=cleaned,
        )
    if local_only and not is_local_or_private_host(cleaned, allowed_hosts=allowed_hosts):
        raise ProviderRuntimeError(
            f"Endpoint '{cleaned}' blocked by Local-Only mode. Only localhost, private LAN IPs, "
            "or explicitly allowlisted private hosts are permitted.",
            kind="endpoint_blocked",
            provider=provider,
            endpoint=cleaned,
        )
    if local_only:
        _validate_resolved_ips(cleaned, provider=provider, allowed_hosts=allowed_hosts)
    return cleaned


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Reject automatic HTTP redirects unless explicitly validated against Local-Only policy."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


class _PinnedHTTPConnection(urllib.request.http.client.HTTPConnection):  # type: ignore[name-defined]
    """HTTPConnection subclass that connects to a pre-validated pinned IP to prevent DNS rebinding."""

    def __init__(self, host: str, port: int | None = None, pinned_ip: str | None = None, **kwargs: Any) -> None:
        super().__init__(host, port=port, **kwargs)
        self._pinned_ip = pinned_ip

    def connect(self) -> None:
        target_host = self._pinned_ip or self.host
        self.sock = self._create_connection(
            (target_host, self.port), self.timeout, self.source_address
        )
        if self._tunnel_host:
            self._tunnel()


def safe_urlopen(
    req: urllib.request.Request,
    *,
    timeout: float,
    local_only: bool = True,
    provider: str = "unknown",
    allowed_hosts: list[str] | None = None,
    max_redirects: int = 3,
) -> Any:
    """Open a URL while enforcing Local-Only policy on initial target, pinned IP, and every redirect hop."""
    current_req = req
    opener = urllib.request.build_opener(_NoRedirectHandler())

    for hop in range(max_redirects + 1):
        validate_endpoint_policy(
            current_req.full_url,
            local_only=local_only,
            provider=provider,
            allowed_hosts=allowed_hosts,
        )
        # Re-verify resolved IP right at connect time and keep pinned reference
        if local_only:
            _host, _port, pinned_ip = _resolve_and_pin_ip(
                current_req.full_url,
                provider=provider,
                allowed_hosts=allowed_hosts,
            )
            try:
                ip_obj = ipaddress.ip_address(pinned_ip)
                if not _is_ip_allowed_local(ip_obj):
                    raise ProviderRuntimeError(
                        f"Pinned IP '{pinned_ip}' blocked by Local-Only mode.",
                        kind="endpoint_blocked",
                        provider=provider,
                        endpoint=current_req.full_url,
                    )
            except ValueError:
                pass
        try:
            return opener.open(current_req, timeout=timeout)
        except urllib.error.HTTPError as exc:
            if exc.code in (301, 302, 303, 307, 308):
                location = exc.headers.get("Location") if exc.headers else None
                if not location:
                    raise
                if hop >= max_redirects:
                    raise ProviderRuntimeError(
                        f"Too many redirects ({max_redirects}) from {current_req.full_url}.",
                        kind="endpoint_blocked",
                        provider=provider,
                        endpoint=current_req.full_url,
                        status_code=exc.code,
                    ) from exc
                next_url = urllib.parse.urljoin(current_req.full_url, location)
                # Validate redirect destination BEFORE issuing the next request
                validate_endpoint_policy(
                    next_url,
                    local_only=local_only,
                    provider=provider,
                    allowed_hosts=allowed_hosts,
                )
                method = current_req.get_method()
                data = current_req.data
                if exc.code == 303 or (exc.code in (301, 302) and method == "POST"):
                    method = "GET"
                    data = None
                current_req = urllib.request.Request(
                    next_url,
                    data=data,
                    headers=dict(current_req.header_items()),
                    method=method,
                )
                continue
            raise
    raise ProviderRuntimeError(
        f"Redirect limit exceeded for {req.full_url}.",
        kind="endpoint_blocked",
        provider=provider,
        endpoint=req.full_url,
    )


def classify_http_error(
    status_code: int,
    body: str,
    *,
    provider: str,
    endpoint: str,
) -> ProviderRuntimeError:
    preview = (body or "").strip()[:300]
    if status_code in (401, 403):
        return ProviderRuntimeError(
            f"Authentication failed ({status_code}) at {endpoint}: {preview}",
            kind="auth_failed",
            provider=provider,
            endpoint=endpoint,
            status_code=status_code,
        )
    if status_code == 408 or status_code == 504:
        return ProviderRuntimeError(
            f"Request timed out ({status_code}) at {endpoint}: {preview}",
            kind="timeout",
            provider=provider,
            endpoint=endpoint,
            status_code=status_code,
        )
    return ProviderRuntimeError(
        f"Provider HTTP error ({status_code}) at {endpoint}: {preview}",
        kind="http_error",
        provider=provider,
        endpoint=endpoint,
        status_code=status_code,
    )


def infer_model_capabilities(
    provider_name: str,
    model_name: str,
    metadata: dict[str, Any] | None = None,
) -> ModelCapabilities:
    """Conservatively infer model capabilities without over-claiming support."""
    lower = (model_name or "").lower()
    meta = metadata or {}
    protocol = get_provider_spec(provider_name).protocol

    tool_calling = any(
        hint in lower
        for hint in ("qwen2.5", "qwen3", "llama3.1", "llama3.2", "llama3.3", "mistral-nemo", "tool", "hermes", "gemma-3", "gemma-4")
    )
    vision = any(hint in lower for hint in ("llava", "vision", "-vl", "gemma-3", "gemma-4", "qwen2-vl"))
    ctx = meta.get("context_length") if isinstance(meta.get("context_length"), int) else None

    return ModelCapabilities(
        chat=protocol != "none",
        streaming=protocol != "none",
        structured_json=protocol != "none",
        json_schema=(protocol == "openai_compat" or protocol == "ollama"),
        tool_calling=tool_calling,
        vision=vision,
        context_length=ctx,
    )


def validate_json_schema(data: Any, schema: dict[str, Any], path: str = "$") -> list[str]:
    """Lightweight pure-Python JSON Schema validator for structured model outputs."""
    errors: list[str] = []
    if not isinstance(schema, dict):
        return errors

    expected_type = schema.get("type")
    if expected_type:
        type_map: dict[str, tuple[type, ...]] = {
            "object": (dict,),
            "array": (list,),
            "string": (str,),
            "boolean": (bool,),
            "integer": (int,),
            "number": (int, float),
            "null": (type(None),),
        }
        allowed = type_map.get(expected_type)
        if allowed:
            # In Python bool is a subclass of int
            if expected_type in ("integer", "number") and isinstance(data, bool):
                errors.append(f"{path}: expected {expected_type}, got boolean")
                return errors
            if not isinstance(data, allowed):
                errors.append(f"{path}: expected {expected_type}, got {type(data).__name__}")
                return errors

    if "enum" in schema and data not in schema["enum"]:
        errors.append(f"{path}: value {data!r} not in enum {schema['enum']!r}")

    if isinstance(data, (int, float)) and not isinstance(data, bool):
        if "minimum" in schema and data < schema["minimum"]:
            errors.append(f"{path}: {data} < minimum {schema['minimum']}")
        if "maximum" in schema and data > schema["maximum"]:
            errors.append(f"{path}: {data} > maximum {schema['maximum']}")

    if isinstance(data, dict):
        for req_key in schema.get("required", []):
            if req_key not in data:
                errors.append(f"{path}.{req_key}: missing required field")
        props = schema.get("properties") or {}
        for key, prop_schema in props.items():
            if key in data:
                errors.extend(validate_json_schema(data[key], prop_schema, f"{path}.{key}"))

    if isinstance(data, list) and "items" in schema:
        item_schema = schema["items"]
        for idx, item in enumerate(data):
            errors.extend(validate_json_schema(item, item_schema, f"{path}[{idx}]"))

    return errors


def _get_json(
    url: str,
    headers: dict[str, str],
    *,
    timeout: float,
    provider: str,
    local_only: bool = True,
    allowed_hosts: list[str] | None = None,
) -> dict[str, Any]:
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with safe_urlopen(
            req,
            timeout=timeout,
            local_only=local_only,
            provider=provider,
            allowed_hosts=allowed_hosts,
        ) as resp:
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        raise classify_http_error(exc.code, body, provider=provider, endpoint=url) from exc
    except (TimeoutError,) as exc:
        raise ProviderRuntimeError(
            f"Timed out connecting to {url}: {exc}",
            kind="timeout",
            provider=provider,
            endpoint=url,
        ) from exc
    except (urllib.error.URLError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise ProviderRuntimeError(
            f"Model runtime unreachable at {url}: {reason}",
            kind="model_unavailable",
            provider=provider,
            endpoint=url,
        ) from exc

    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ProviderRuntimeError(
            f"Invalid JSON returned from {url}: {exc}",
            kind="invalid_json",
            provider=provider,
            endpoint=url,
        ) from exc

    if not isinstance(parsed, dict):
        raise ProviderRuntimeError(
            f"Expected JSON object from {url}.",
            kind="invalid_json",
            provider=provider,
            endpoint=url,
        )
    return parsed


def discover_models(
    provider_name: str,
    base_url: str,
    *,
    api_key: str | None = None,
    local_only: bool = True,
    allowed_hosts: list[str] | None = None,
    timeout: float = 5.0,
) -> list[ModelInfo]:
    """Discover available models from Ollama (``/api/tags``) or OpenAI-compatible (``/models``)."""
    spec = get_provider_spec(provider_name)
    if spec.protocol == "none":
        return []

    clean_base = validate_endpoint_policy(
        base_url or spec.default_base_url,
        local_only=local_only,
        provider=spec.id,
        allowed_hosts=allowed_hosts,
    )
    headers = {"Accept": "application/json"}
    if api_key and api_key != "none":
        headers["Authorization"] = f"Bearer {api_key}"

    if spec.protocol == "ollama":
        data = _get_json(
            f"{clean_base}/api/tags",
            headers,
            timeout=timeout,
            provider=spec.id,
            local_only=local_only,
            allowed_hosts=allowed_hosts,
        )
        models: list[ModelInfo] = []
        for item in data.get("models") or []:
            if not isinstance(item, dict) or not item.get("name"):
                continue
            name = str(item["name"])
            details = item.get("details") if isinstance(item.get("details"), dict) else {}
            models.append(
                ModelInfo(
                    id=name,
                    name=name,
                    provider=spec.id,
                    size_bytes=item.get("size") if isinstance(item.get("size"), int) else None,
                    family=details.get("family"),
                    capabilities=infer_model_capabilities(spec.id, name, details),
                )
            )
        return models

    # OpenAI-compatible /models
    data = _get_json(
        f"{clean_base}/models",
        headers,
        timeout=timeout,
        provider=spec.id,
        local_only=local_only,
        allowed_hosts=allowed_hosts,
    )
    models = []
    for item in data.get("data") or []:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        model_id = str(item["id"])
        models.append(
            ModelInfo(
                id=model_id,
                name=model_id,
                provider=spec.id,
                capabilities=infer_model_capabilities(spec.id, model_id, item),
            )
        )
    return models


def check_runtime_health(
    provider_name: str,
    base_url: str,
    *,
    model: str | None = None,
    api_key: str | None = None,
    local_only: bool = True,
    allowed_hosts: list[str] | None = None,
    timeout: float = 5.0,
) -> RuntimeHealthStatus:
    """Perform a live health and discovery check against a local model runtime."""
    spec = get_provider_spec(provider_name)
    if spec.protocol == "none":
        return RuntimeHealthStatus(
            provider=spec.id,
            base_url="",
            model=None,
            local_only=local_only,
            endpoint_allowed=True,
            reachable=True,
            latency_ms=0.0,
        )

    effective_base = (base_url or spec.default_base_url).strip().rstrip("/")
    try:
        validate_endpoint_policy(
            effective_base,
            local_only=local_only,
            provider=spec.id,
            allowed_hosts=allowed_hosts,
        )
    except ProviderRuntimeError as exc:
        return RuntimeHealthStatus(
            provider=spec.id,
            base_url=effective_base,
            model=model,
            local_only=local_only,
            endpoint_allowed=False,
            reachable=False,
            error_kind=exc.kind,
            error_message=str(exc),
        )

    t0 = time.perf_counter()
    try:
        models = discover_models(
            spec.id,
            effective_base,
            api_key=api_key,
            local_only=local_only,
            allowed_hosts=allowed_hosts,
            timeout=timeout,
        )
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return RuntimeHealthStatus(
            provider=spec.id,
            base_url=effective_base,
            model=model,
            local_only=local_only,
            endpoint_allowed=True,
            reachable=True,
            latency_ms=latency_ms,
            models=models,
        )
    except ProviderRuntimeError as exc:
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return RuntimeHealthStatus(
            provider=spec.id,
            base_url=effective_base,
            model=model,
            local_only=local_only,
            endpoint_allowed=True,
            reachable=False,
            latency_ms=latency_ms,
            error_kind=exc.kind,
            error_message=str(exc),
        )
