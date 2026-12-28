"""AI provider protocol and local-first runtime implementations."""

from __future__ import annotations

import asyncio
import json
import os
import time
import urllib.error
import urllib.request
from collections.abc import AsyncIterator
from typing import Any, Protocol, runtime_checkable

from tracecase.ai.models import Message
from tracecase.ai.runtime import (
    GenerationConfig,
    ModelCapabilities,
    ModelInfo,
    ProviderRuntimeError,
    RuntimeHealthStatus,
    check_runtime_health,
    classify_http_error,
    discover_models,
    get_provider_spec,
    infer_model_capabilities,
    safe_urlopen,
    validate_endpoint_policy,
    validate_json_schema,
)

DEFAULT_AI_PROVIDER = os.getenv("TRACECASE_AI_PROVIDER", "ollama")
DEFAULT_AI_BASE_URL = os.getenv("TRACECASE_AI_BASE_URL", "http://127.0.0.1:11434")
DEFAULT_AI_MODEL = os.getenv("TRACECASE_AI_MODEL", "llama3")

STRUCTURED_JSON_SYSTEM_PROMPT = (
    "You are a precise QA analysis engine. Respond with a single valid JSON object only. "
    "Do not include markdown code fences, commentary, or any text outside the JSON object."
)

_REQUEST_TIMEOUT_S = 30
_MAX_ATTEMPTS = 3


def parse_json_content(text: str) -> dict[str, Any]:
    """Parse a JSON object from model output, tolerating markdown code fences."""
    if not isinstance(text, str):
        return {}
    cleaned = text.strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        return {"content": text}
    return parsed if isinstance(parsed, dict) else {"content": parsed}


def _extract_tool_calls(data: dict[str, Any]) -> list[dict[str, Any]]:
    if isinstance(data.get("choices"), list) and data["choices"]:
        msg = (data["choices"][0] or {}).get("message") or {}
        if isinstance(msg.get("tool_calls"), list):
            return [tc for tc in msg["tool_calls"] if isinstance(tc, dict)]
    if isinstance(data.get("message"), dict) and isinstance(data["message"].get("tool_calls"), list):
        return [tc for tc in data["message"]["tool_calls"] if isinstance(tc, dict)]
    return []


def _post_json_strict(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    *,
    provider: str,
    timeout: float = _REQUEST_TIMEOUT_S,
    attempts: int = _MAX_ATTEMPTS,
    local_only: bool = True,
    allowed_hosts: list[str] | None = None,
) -> tuple[dict[str, Any], float]:
    """POST JSON with bounded retries; raises ``ProviderRuntimeError`` on failure."""
    body = json.dumps(payload).encode("utf-8")
    last_error: ProviderRuntimeError | None = None

    for attempt in range(1, max(1, attempts) + 1):
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        t0 = time.perf_counter()
        try:
            with safe_urlopen(
                req,
                timeout=timeout,
                local_only=local_only,
                provider=provider,
                allowed_hosts=allowed_hosts,
            ) as resp:
                raw = resp.read().decode("utf-8")
                latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                parsed = json.loads(raw)
                if not isinstance(parsed, dict):
                    raise ProviderRuntimeError(
                        f"Expected JSON object from {url}.",
                        kind="invalid_json",
                        provider=provider,
                        endpoint=url,
                    )
                return parsed, latency_ms
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            last_error = classify_http_error(exc.code, err_body, provider=provider, endpoint=url)
            if exc.code not in (408, 429) and exc.code < 500:
                raise last_error from exc
        except json.JSONDecodeError as exc:
            raise ProviderRuntimeError(
                f"Invalid JSON from {url}: {exc}",
                kind="invalid_json",
                provider=provider,
                endpoint=url,
            ) from exc
        except TimeoutError as exc:
            last_error = ProviderRuntimeError(
                f"Request timed out at {url}: {exc}",
                kind="timeout",
                provider=provider,
                endpoint=url,
            )
        except (urllib.error.URLError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            last_error = ProviderRuntimeError(
                f"Model runtime unreachable at {url}: {reason}",
                kind="model_unavailable",
                provider=provider,
                endpoint=url,
            )

        if attempt < attempts:
            time.sleep(0.2 * attempt)

    assert last_error is not None
    raise last_error


def _post_json(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    *,
    timeout: int = _REQUEST_TIMEOUT_S,
    attempts: int = _MAX_ATTEMPTS,
) -> dict[str, Any]:
    """Legacy wrapper returning {} on failure for backward-compatible callers."""
    try:
        data, _ = _post_json_strict(
            url, payload, headers, provider="legacy", timeout=timeout, attempts=attempts
        )
        return data
    except ProviderRuntimeError:
        return {}


@runtime_checkable
class Provider(Protocol):
    """Protocol for AI language model providers."""

    @property
    def name(self) -> str: ...

    @property
    def model(self) -> str | None: ...

    async def chat(
        self,
        messages: list[Message],
        schema: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Send chat messages and return parsed JSON payload."""
        ...


class NullProvider:
    """Offline heuristic provider returning empty structures."""

    name: str = "null"
    model: str | None = None
    base_url: str = ""
    local_only: bool = True

    def get_capabilities(self) -> ModelCapabilities:
        return infer_model_capabilities("null", "")

    def health_check(self) -> RuntimeHealthStatus:
        return check_runtime_health("null", "")

    def list_models(self) -> list[ModelInfo]:
        return []

    async def chat(
        self,
        messages: list[Message],
        schema: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return {}

    async def chat_raw(
        self,
        messages: list[Message],
        *,
        schema: dict[str, Any] | None = None,
        tools: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        raise ProviderRuntimeError(
            "Offline heuristic provider ('null') cannot perform LLM inference.",
            kind="unsupported_capability",
            provider="null",
        )


class OllamaProvider:
    """Provider connecting to a local or private-LAN Ollama server."""

    name: str = "ollama"

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:11434",
        model: str = "llama3",
        *,
        local_only: bool = True,
        allowed_hosts: list[str] | None = None,
        config: GenerationConfig | None = None,
    ) -> None:
        self.base_url = validate_endpoint_policy(
            base_url, local_only=local_only, provider="ollama", allowed_hosts=allowed_hosts
        )
        self.model: str | None = model
        self.local_only = local_only
        self.allowed_hosts = allowed_hosts
        self.config = config or GenerationConfig()

    def get_capabilities(self) -> ModelCapabilities:
        return infer_model_capabilities(self.name, self.model or "")

    def health_check(self, timeout: float = 5.0) -> RuntimeHealthStatus:
        return check_runtime_health(
            self.name,
            self.base_url,
            model=self.model,
            local_only=self.local_only,
            allowed_hosts=self.allowed_hosts,
            timeout=timeout,
        )

    def list_models(self, timeout: float = 5.0) -> list[ModelInfo]:
        return discover_models(
            self.name,
            self.base_url,
            local_only=self.local_only,
            allowed_hosts=self.allowed_hosts,
            timeout=timeout,
        )

    def _build_payload(
        self,
        messages: list[Message],
        *,
        stream: bool = False,
        schema: dict[str, Any] | None = None,
        tools: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        options: dict[str, Any] = {"temperature": self.config.temperature}
        if self.config.context_length:
            options["num_ctx"] = self.config.context_length
        if self.config.max_tokens:
            options["num_predict"] = self.config.max_tokens

        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [{"role": m.role, "content": m.content} for m in messages],
            "stream": stream,
            "options": options,
        }
        if schema is not None:
            payload["format"] = "json"
        if tools:
            payload["tools"] = tools
        return payload

    async def chat_raw(
        self,
        messages: list[Message],
        *,
        schema: dict[str, Any] | None = None,
        tools: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        validate_endpoint_policy(
            self.base_url, local_only=self.local_only, provider=self.name, allowed_hosts=self.allowed_hosts
        )
        payload = self._build_payload(messages, stream=False, schema=schema, tools=tools)
        data, latency_ms = await asyncio.to_thread(
            _post_json_strict,
            f"{self.base_url}/api/chat",
            payload,
            {"Content-Type": "application/json"},
            provider=self.name,
            timeout=self.config.timeout_s,
            attempts=max(1, self.config.max_retries + 1),
            local_only=self.local_only,
            allowed_hosts=self.allowed_hosts,
        )
        content = data.get("message", {}).get("content", "")
        parsed = parse_json_content(content) if isinstance(content, str) and schema is not None else None
        if schema is not None and parsed is not None:
            errors = validate_json_schema(parsed, schema)
            if errors:
                raise ProviderRuntimeError(
                    f"Model output failed JSON Schema validation: {'; '.join(errors)}",
                    kind="schema_validation_failed",
                    provider=self.name,
                    endpoint=self.base_url,
                )
        return {
            "content": content if isinstance(content, str) else json.dumps(content),
            "parsed": parsed,
            "tool_calls": _extract_tool_calls(data),
            "latency_ms": latency_ms,
            "provider": self.name,
            "model": self.model,
            "raw": data,
        }

    async def chat_stream(
        self,
        messages: list[Message],
    ) -> AsyncIterator[str]:
        validate_endpoint_policy(
            self.base_url, local_only=self.local_only, provider=self.name, allowed_hosts=self.allowed_hosts
        )
        payload = self._build_payload(messages, stream=True)
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}/api/chat",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )

        def _read_lines() -> list[str]:
            chunks: list[str] = []
            with safe_urlopen(
                req,
                timeout=self.config.timeout_s,
                local_only=self.local_only,
                provider=self.name,
                allowed_hosts=self.allowed_hosts,
            ) as resp:
                for raw_line in resp:
                    line = raw_line.decode("utf-8").strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    piece = (obj.get("message") or {}).get("content")
                    if piece:
                        chunks.append(str(piece))
            return chunks

        for chunk in await asyncio.to_thread(_read_lines):
            yield chunk

    async def chat(
        self,
        messages: list[Message],
        schema: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        try:
            res = await self.chat_raw(messages, schema=schema)
        except ProviderRuntimeError:
            return {}
        if res["parsed"] is not None:
            return res["parsed"]
        return parse_json_content(res["content"])


class OpenAICompatProvider:
    """Provider connecting to local/private-LAN OpenAI-compatible servers (vLLM, llama.cpp, LM Studio)."""

    name: str = "openai"

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8000/v1",
        model: str = "default",
        api_key: str = "none",
        *,
        provider_name: str = "openai",
        local_only: bool = True,
        allowed_hosts: list[str] | None = None,
        config: GenerationConfig | None = None,
    ) -> None:
        self.name = provider_name
        self.base_url = validate_endpoint_policy(
            base_url, local_only=local_only, provider=self.name, allowed_hosts=allowed_hosts
        )
        self.model: str | None = model
        self.api_key = api_key or "none"
        self.local_only = local_only
        self.allowed_hosts = allowed_hosts
        self.config = config or GenerationConfig()

    def _headers(self) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}",
        }

    def get_capabilities(self) -> ModelCapabilities:
        return infer_model_capabilities(self.name, self.model or "")

    def health_check(self, timeout: float = 5.0) -> RuntimeHealthStatus:
        return check_runtime_health(
            self.name,
            self.base_url,
            model=self.model,
            api_key=self.api_key,
            local_only=self.local_only,
            allowed_hosts=self.allowed_hosts,
            timeout=timeout,
        )

    def list_models(self, timeout: float = 5.0) -> list[ModelInfo]:
        return discover_models(
            self.name,
            self.base_url,
            api_key=self.api_key,
            local_only=self.local_only,
            allowed_hosts=self.allowed_hosts,
            timeout=timeout,
        )

    def _build_payload(
        self,
        messages: list[Message],
        *,
        stream: bool = False,
        schema: dict[str, Any] | None = None,
        tools: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [{"role": m.role, "content": m.content} for m in messages],
            "temperature": self.config.temperature,
            "stream": stream,
        }
        if self.config.max_tokens:
            payload["max_tokens"] = self.config.max_tokens
        if schema is not None:
            payload["response_format"] = {"type": "json_object"}
        if tools:
            payload["tools"] = tools
        return payload

    async def chat_raw(
        self,
        messages: list[Message],
        *,
        schema: dict[str, Any] | None = None,
        tools: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        validate_endpoint_policy(
            self.base_url, local_only=self.local_only, provider=self.name, allowed_hosts=self.allowed_hosts
        )
        payload = self._build_payload(messages, stream=False, schema=schema, tools=tools)
        data, latency_ms = await asyncio.to_thread(
            _post_json_strict,
            f"{self.base_url}/chat/completions",
            payload,
            self._headers(),
            provider=self.name,
            timeout=self.config.timeout_s,
            attempts=max(1, self.config.max_retries + 1),
            local_only=self.local_only,
            allowed_hosts=self.allowed_hosts,
        )
        choices = data.get("choices") or []
        content = ""
        if choices and isinstance(choices[0], dict):
            msg = choices[0].get("message") or {}
            content = msg.get("content") or ""
        parsed = parse_json_content(content) if isinstance(content, str) and schema is not None else None
        if schema is not None and parsed is not None:
            errors = validate_json_schema(parsed, schema)
            if errors:
                raise ProviderRuntimeError(
                    f"Model output failed JSON Schema validation: {'; '.join(errors)}",
                    kind="schema_validation_failed",
                    provider=self.name,
                    endpoint=self.base_url,
                )
        return {
            "content": content if isinstance(content, str) else json.dumps(content),
            "parsed": parsed,
            "tool_calls": _extract_tool_calls(data),
            "latency_ms": latency_ms,
            "provider": self.name,
            "model": self.model,
            "raw": data,
        }

    async def chat_stream(
        self,
        messages: list[Message],
    ) -> AsyncIterator[str]:
        validate_endpoint_policy(
            self.base_url, local_only=self.local_only, provider=self.name, allowed_hosts=self.allowed_hosts
        )
        payload = self._build_payload(messages, stream=True)
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=body,
            headers=self._headers(),
            method="POST",
        )

        def _read_sse() -> list[str]:
            chunks: list[str] = []
            with safe_urlopen(
                req,
                timeout=self.config.timeout_s,
                local_only=self.local_only,
                provider=self.name,
                allowed_hosts=self.allowed_hosts,
            ) as resp:
                for raw_line in resp:
                    line = raw_line.decode("utf-8").strip()
                    if not line or not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    if data_str == "[DONE]":
                        break
                    try:
                        obj = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue
                    choices = obj.get("choices") or []
                    if choices and isinstance(choices[0], dict):
                        delta = choices[0].get("delta") or {}
                        piece = delta.get("content")
                        if piece:
                            chunks.append(str(piece))
            return chunks

        for chunk in await asyncio.to_thread(_read_sse):
            yield chunk

    async def chat(
        self,
        messages: list[Message],
        schema: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        try:
            res = await self.chat_raw(messages, schema=schema)
        except ProviderRuntimeError:
            return {}
        if res["parsed"] is not None:
            return res["parsed"]
        return parse_json_content(res["content"])


def get_provider(
    name: str = "null",
    base_url: str | None = None,
    model: str | None = None,
    api_key: str | None = None,
    *,
    local_only: bool = True,
    allowed_hosts: list[str] | None = None,
    config: GenerationConfig | None = None,
) -> Provider:
    """Factory creating a configured local AI provider by name."""
    spec = get_provider_spec(name)
    if spec.protocol == "ollama":
        return OllamaProvider(
            base_url=base_url or spec.default_base_url,
            model=model or spec.default_model,
            local_only=local_only,
            allowed_hosts=allowed_hosts,
            config=config,
        )
    if spec.protocol == "openai_compat":
        return OpenAICompatProvider(
            base_url=base_url or spec.default_base_url,
            model=model or spec.default_model,
            api_key=api_key or "none",
            provider_name=spec.id,
            local_only=local_only,
            allowed_hosts=allowed_hosts,
            config=config,
        )
    return NullProvider()
