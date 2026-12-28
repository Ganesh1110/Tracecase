"""Tests for Phase 2: Local Model Runtime, discovery, policy, streaming & schema validation."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tracecase.ai.models import Message
from tracecase.ai.provider import OllamaProvider, OpenAICompatProvider, get_provider
from tracecase.ai.runtime import (
    GenerationConfig,
    ProviderRuntimeError,
    check_runtime_health,
    discover_models,
    infer_model_capabilities,
    is_local_or_private_host,
    list_provider_specs,
    validate_endpoint_policy,
    validate_json_schema,
)
from tracecase.ui.server import create_app


def _start_mock_server(get_fn: Any = None, post_fn: Any = None) -> tuple[ThreadingHTTPServer, str]:
    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            status_code, body = get_fn(self.path) if get_fn else (404, {"error": "not found"})
            raw = json.dumps(body).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            req_body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            if post_fn is None:
                self.send_response(404)
                self.end_headers()
                return
            status_code, content_type, payload = post_fn(self.path, req_body)
            self.send_response(status_code)
            self.send_header("Content-Type", content_type)
            raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, _format: str, *_args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def test_local_only_endpoint_policy() -> None:
    # Permitted local & private LAN targets
    assert is_local_or_private_host("http://127.0.0.1:11434") is True
    assert is_local_or_private_host("http://localhost:8000/v1") is True
    assert is_local_or_private_host("http://[::1]:8080/v1") is True
    assert is_local_or_private_host("http://192.168.1.50:11434") is True
    assert is_local_or_private_host("http://10.0.0.12:8000/v1") is True
    assert is_local_or_private_host("http://gpu-box.internal:8000/v1") is True
    assert is_local_or_private_host("http://my-llm.corp", allowed_hosts=["my-llm.corp"]) is True

    # Blocked public cloud endpoints
    for cloud_url in (
        "https://api.openai.com/v1",
        "https://api.anthropic.com/v1",
        "https://generativelanguage.googleapis.com/v1beta",
        "https://api.mistral.ai/v1",
        "https://openrouter.ai/api/v1",
        "https://chatbot.example.com/v1",
    ):
        assert is_local_or_private_host(cloud_url) is False
        with pytest.raises(ProviderRuntimeError) as exc_info:
            validate_endpoint_policy(cloud_url, local_only=True, provider="openai")
        assert exc_info.value.kind == "endpoint_blocked"


def test_provider_registry_and_capabilities() -> None:
    ids = {s.id for s in list_provider_specs()}
    assert {"ollama", "llamacpp", "vllm", "lmstudio", "openai", "null"} <= ids

    caps_tool = infer_model_capabilities("ollama", "qwen2.5-coder:7b")
    assert caps_tool.tool_calling is True
    caps_basic = infer_model_capabilities("ollama", "tinyllama:1.1b")
    assert caps_basic.tool_calling is False
    assert caps_basic.vision is False
    caps_vision = infer_model_capabilities("ollama", "llava:13b")
    assert caps_vision.vision is True

    # get_provider rejects cloud endpoint in local_only mode
    with pytest.raises(ProviderRuntimeError) as exc_info:
        get_provider("openai", base_url="https://api.openai.com/v1", model="gpt-4o", local_only=True)
    assert exc_info.value.kind == "endpoint_blocked"


def test_validate_json_schema() -> None:
    schema = {
        "type": "object",
        "required": ["verdict", "score"],
        "properties": {
            "verdict": {"type": "string", "enum": ["PASS", "FAIL"]},
            "score": {"type": "number", "minimum": 0, "maximum": 100},
            "tags": {"type": "array", "items": {"type": "string"}},
        },
    }
    assert validate_json_schema({"verdict": "PASS", "score": 95, "tags": ["ok"]}, schema) == []
    errs = validate_json_schema({"verdict": "MAYBE", "score": 150, "tags": [123]}, schema)
    assert len(errs) == 3
    assert validate_json_schema({"verdict": "PASS", "score": True}, schema)  # bool != number


@pytest.mark.asyncio
async def test_ollama_discovery_health_chat_and_stream() -> None:
    def _get(path: str) -> tuple[int, dict[str, Any]]:
        if path == "/api/tags":
            return 200, {
                "models": [
                    {"name": "llama3.1:8b", "size": 4700000000, "details": {"family": "llama"}}
                ]
            }
        return 404, {}

    def _post(_path: str, body: dict[str, Any]) -> tuple[int, str, Any]:
        if body.get("stream"):
            ndjson = (
                json.dumps({"message": {"content": "Hel"}}) + "\n"
                + json.dumps({"message": {"content": "lo!"}}) + "\n"
            ).encode("utf-8")
            return 200, "application/x-ndjson", ndjson
        return 200, "application/json", {
            "message": {"content": json.dumps({"verdict": "PASS"})}
        }

    server, base_url = _start_mock_server(_get, _post)
    try:
        models = discover_models("ollama", base_url, local_only=True)
        assert len(models) == 1
        assert models[0].id == "llama3.1:8b"
        assert models[0].capabilities.tool_calling is True

        health = check_runtime_health("ollama", base_url, model="llama3.1:8b", local_only=True)
        assert health.reachable is True
        assert health.endpoint_allowed is True
        assert health.latency_ms is not None

        provider = OllamaProvider(
            base_url=base_url,
            model="llama3.1:8b",
            config=GenerationConfig(context_length=8192, temperature=0.1, max_retries=0),
        )
        res = await provider.chat_raw(
            [Message(role="user", content="Return JSON")],
            schema={"type": "object", "required": ["verdict"]},
        )
        assert res["parsed"] == {"verdict": "PASS"}

        # Schema mismatch raises explicit ProviderRuntimeError
        with pytest.raises(ProviderRuntimeError) as exc_info:
            await provider.chat_raw(
                [Message(role="user", content="Return JSON")],
                schema={"type": "object", "required": ["missing_field"]},
            )
        assert exc_info.value.kind == "schema_validation_failed"

        # Streaming yields real chunks
        chunks = [c async for c in provider.chat_stream([Message(role="user", content="hi")])]
        assert "".join(chunks) == "Hello!"
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.asyncio
async def test_openai_compat_tool_calls_stream_and_error_classification() -> None:
    def _get(path: str) -> tuple[int, dict[str, Any]]:
        if path == "/models":
            return 200, {"data": [{"id": "qwen2.5-coder"}]}
        return 404, {}

    def _post(_path: str, body: dict[str, Any]) -> tuple[int, str, Any]:
        if body.get("stream"):
            sse = (
                b'data: {"choices":[{"delta":{"content":"Hi "}}]}\n\n'
                b'data: {"choices":[{"delta":{"content":"there"}}]}\n\n'
                b'data: [DONE]\n\n'
            )
            return 200, "text/event-stream", sse
        if "UNAUTHORIZED" in body["messages"][-1]["content"]:
            return 401, "application/json", {"error": "bad key"}
        return 200, "application/json", {
            "choices": [
                {
                    "message": {
                        "content": "",
                        "tool_calls": [
                            {"id": "t1", "function": {"name": "search_corpus", "arguments": "{}"}}
                        ],
                    }
                }
            ]
        }

    server, base_url = _start_mock_server(_get, _post)
    try:
        provider = OpenAICompatProvider(
            base_url=base_url,
            model="qwen2.5-coder",
            provider_name="llamacpp",
            config=GenerationConfig(max_retries=0),
        )
        models = provider.list_models()
        assert models[0].id == "qwen2.5-coder"

        res = await provider.chat_raw([Message(role="user", content="search")])
        assert res["tool_calls"][0]["function"]["name"] == "search_corpus"

        chunks = [c async for c in provider.chat_stream([Message(role="user", content="hi")])]
        assert "".join(chunks) == "Hi there"

        with pytest.raises(ProviderRuntimeError) as exc_info:
            await provider.chat_raw([Message(role="user", content="UNAUTHORIZED")])
        assert exc_info.value.kind == "auth_failed"
    finally:
        server.shutdown()
        server.server_close()


def test_runtime_api_endpoints_and_local_only_settings_guard() -> None:
    client = TestClient(create_app())

    providers_resp = client.get("/api/ai/runtime/providers")
    assert providers_resp.status_code == 200
    assert any(p["id"] == "llamacpp" for p in providers_resp.json())

    # Health check blocks public cloud endpoint in Local-Only mode
    health_resp = client.get(
        "/api/ai/runtime/health",
        params={"provider": "openai", "base_url": "https://api.openai.com/v1", "local_only": "true"},
    )
    assert health_resp.status_code == 200
    assert health_resp.json()["endpoint_allowed"] is False
    assert health_resp.json()["error_kind"] == "endpoint_blocked"

    # Saving a public cloud endpoint while Local-Only is enabled is rejected with 400
    put_resp = client.put(
        "/api/settings",
        json={
            "settings": {
                "ai_provider": "openai",
                "ai_api_base": "https://api.openai.com/v1",
                "ai_local_only": "true",
            }
        },
    )
    assert put_resp.status_code == 400
    assert "Local-Only" in put_resp.json()["detail"]
