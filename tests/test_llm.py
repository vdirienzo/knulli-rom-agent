"""Tests for the Anthropic-compatible LLM client and SSE protocol handling."""

from __future__ import annotations

import copy
import email.utils
import json
import logging
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable, Optional

import pytest

import core.llm as llm_module
from core.llm import AnthropicCompatibleClient, AnthropicError, normalize_base_url
from core.worker import OperationCancelled, OperationRunner

KEY = "sk-test-secret-key-0123456789"
ENDPOINT = "https://api.example.test/anthropic/v1/messages"


def make_client(
    opener: object,
    *,
    api_key: object = KEY,
    model: str = "test-model",
    timeout_s: float = 60,
    read_timeout_s: float = 10,
    retries: int = 2,
    anthropic_version: str = "2023-06-01",
    sleeper: Callable[[float], object] | None = None,
) -> AnthropicCompatibleClient:
    if sleeper is None:
        sleeps: list[float] = []

        def sleeper(delay: float) -> None:
            sleeps.append(delay)

    return AnthropicCompatibleClient(
        "https://api.example.test/anthropic",
        api_key,
        model,
        timeout_s=timeout_s,
        read_timeout_s=read_timeout_s,
        retries=retries,
        anthropic_version=anthropic_version,
        opener=opener,
        sleeper=sleeper,
    )


class FakeResponse:
    """Minimal response object exposing status, headers, read/readline and close."""

    def __init__(
        self,
        *,
        status: int = 200,
        headers: Optional[dict[str, str]] = None,
        chunks: Optional[Iterable[bytes | str]] = None,
        on_read: Optional[Callable[["FakeResponse", int], None]] = None,
        read_errors: Optional[dict[int, BaseException]] = None,
    ) -> None:
        self.status = status
        self.headers = dict(headers or {})
        self._chunks: deque[bytes] = deque()
        for chunk in chunks or []:
            if isinstance(chunk, str):
                chunk = chunk.encode("utf-8")
            self._chunks.append(bytes(chunk))
        self._pending = b""
        self.read_calls: list[int] = []
        self.closed = False
        self._on_read = on_read
        self._read_errors = dict(read_errors or {})

    def getcode(self) -> int:
        return self.status

    def read(self, size: int = -1) -> bytes:
        index = len(self.read_calls)
        self.read_calls.append(size)
        if self._on_read is not None:
            self._on_read(self, index)
        error = self._read_errors.get(index)
        if error is not None:
            raise error
        if size is None or size < 0:
            limit = 1 << 30
        else:
            limit = size
        if self._pending:
            data = self._pending[:limit]
            self._pending = self._pending[limit:]
            return data
        if not self._chunks:
            return b""
        chunk = self._chunks.popleft()
        if len(chunk) <= limit:
            return chunk
        self._pending = chunk[limit:]
        return chunk[:limit]

    def readline(self, limit: int = -1) -> bytes:
        line = bytearray()
        max_len = 1 << 30 if limit is None or limit < 0 else limit
        while len(line) < max_len:
            chunk = self.read(min(READ_TEST_CHUNK, max_len - len(line)))
            if not chunk:
                break
            line.extend(chunk)
            if b"\n" in chunk:
                break
        return bytes(line)

    def close(self) -> None:
        self.closed = True


READ_TEST_CHUNK = 65536


class FakeOpener:
    def __init__(self, responses: Iterable[object]) -> None:
        self.responses = deque(responses)
        self.requests: list[urllib.request.Request] = []
        self.timeouts: list[float] = []

    def open(self, request: urllib.request.Request, timeout: Optional[float] = None) -> object:
        self.requests.append(request)
        self.timeouts.append(timeout)
        if not self.responses:
            raise AssertionError("unexpected HTTP request")
        item = self.responses.popleft()
        if isinstance(item, BaseException):
            raise item
        if callable(item):
            return item(request, timeout)
        return item


def request_json(request: urllib.request.Request) -> dict[str, Any]:
    return json.loads(request.data.decode("utf-8"))


def request_headers(request: urllib.request.Request) -> dict[str, str]:
    return {key.lower(): value for key, value in request.header_items()}


def sse_event(event: str, data: object) -> bytes:
    payload = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
    return f"event: {event}\ndata: {payload}\n\n".encode("utf-8")


def text_stream(
    text: str = "Hello",
    *,
    stop_reason: str = "end_turn",
    stop_sequence: Optional[str] = None,
    input_tokens: int = 10,
    output_tokens: int = 5,
) -> bytes:
    return b"".join(
        [
            sse_event(
                "message_start",
                {
                    "type": "message_start",
                    "message": {
                        "id": "msg_1",
                        "model": "test-model",
                        "usage": {
                            "input_tokens": input_tokens,
                            "output_tokens": 0,
                        },
                    },
                },
            ),
            sse_event(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": ""},
                },
            ),
            sse_event(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": text},
                },
            ),
            sse_event(
                "content_block_stop",
                {"type": "content_block_stop", "index": 0},
            ),
            sse_event(
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": stop_reason, "stop_sequence": stop_sequence},
                    "usage": {"output_tokens": output_tokens},
                },
            ),
            sse_event("message_stop", {"type": "message_stop"}),
        ]
    )


def tool_stream(
    partial_json: Optional[str],
    *,
    initial_input: Optional[dict[str, Any]] = None,
    tool_id: str = "toolu_1",
    name: str = "search_roms",
    stop_reason: str = "tool_use",
    include_stop: bool = True,
) -> bytes:
    block: dict[str, Any] = {
        "type": "tool_use",
        "id": tool_id,
        "name": name,
        "input": {} if initial_input is None else initial_input,
    }
    events = [
        (
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": "msg_tool",
                    "model": "test-model",
                    "usage": {"input_tokens": 5, "output_tokens": 0},
                },
            },
        ),
        (
            "content_block_start",
            {"type": "content_block_start", "index": 0, "content_block": block},
        ),
    ]
    if partial_json is not None:
        events.append(
            (
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {
                        "type": "input_json_delta",
                        "partial_json": partial_json,
                    },
                },
            )
        )
    if include_stop:
        events.append(
            ("content_block_stop", {"type": "content_block_stop", "index": 0})
        )
    events.extend(
        [
            (
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": stop_reason, "stop_sequence": None},
                    "usage": {"output_tokens": 3},
                },
            ),
            ("message_stop", {"type": "message_stop"}),
        ]
    )
    return b"".join(sse_event(event, data) for event, data in events)


def sse_response(
    body: bytes = b"",
    *,
    status: int = 200,
    chunk_size: Optional[int] = None,
    on_read: Optional[Callable[[FakeResponse, int], None]] = None,
    read_errors: Optional[dict[int, BaseException]] = None,
    headers: Optional[dict[str, str]] = None,
) -> FakeResponse:
    merged = {"Content-Type": "text/event-stream"}
    if headers:
        merged.update(headers)
    if chunk_size:
        chunks = [
            body[offset : offset + chunk_size]
            for offset in range(0, len(body), chunk_size)
        ]
    else:
        chunks = [body] if body else []
    return FakeResponse(
        status=status,
        headers=merged,
        chunks=chunks,
        on_read=on_read,
        read_errors=read_errors,
    )


def assistant_message(
    content: list[dict[str, Any]],
    *,
    stop_reason: Optional[str] = "end_turn",
    stop_sequence: Optional[str] = None,
    usage: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    return {
        "id": "msg_json",
        "type": "message",
        "role": "assistant",
        "model": "test-model",
        "content": content,
        "stop_reason": stop_reason,
        "stop_sequence": stop_sequence,
        "usage": usage or {"input_tokens": 7, "output_tokens": 4},
    }


def json_response(
    obj: object = None,
    *,
    status: int = 200,
    body: Optional[bytes] = None,
    content_type: str = "application/json",
    headers: Optional[dict[str, str]] = None,
) -> FakeResponse:
    if body is None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    merged = {"Content-Type": content_type}
    if headers:
        merged.update(headers)
    return FakeResponse(status=status, headers=merged, chunks=[body])


def error_response(
    status: int,
    message: str = "provider error",
    *,
    error_type: str = "invalid_request_error",
    headers: Optional[dict[str, str]] = None,
) -> FakeResponse:
    body = json.dumps(
        {"type": "error", "error": {"type": error_type, "message": message}},
        ensure_ascii=False,
    ).encode("utf-8")
    merged = {"Content-Type": "application/json"}
    if headers:
        merged.update(headers)
    return FakeResponse(status=status, headers=merged, chunks=[body])


class FakeCancel:
    def __init__(self, *, flag: bool = False, wait_result: bool = False, has_wait: bool = True) -> None:
        self.flag = flag
        self.wait_result = wait_result
        self.waits: list[float] = []
        if not has_wait:
            self.wait = None  # type: ignore[assignment]

    def is_set(self) -> bool:
        return self.flag

    def wait(self, timeout: float) -> bool:
        self.waits.append(timeout)
        if self.wait_result:
            self.flag = True
            return True
        return False


class FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def monotonic(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class ApiKeyLike:
    def __init__(self, value: str) -> None:
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "<redacted>"


# ---------------------------------------------------------------------------
# normalize_base_url


@pytest.mark.parametrize(
    "raw, expected",
    [
        (
            "https://api.minimax.io/anthropic",
            "https://api.minimax.io/anthropic/v1/messages",
        ),
        (
            "https://api.minimax.io/anthropic/v1",
            "https://api.minimax.io/anthropic/v1/messages",
        ),
        (
            "  https://api.minimax.io/anthropic/v1/  ",
            "https://api.minimax.io/anthropic/v1/messages",
        ),
        (
            "https://api.minimax.io/anthropic/v1/messages",
            "https://api.minimax.io/anthropic/v1/messages",
        ),
        (
            "https://api.minimax.io/anthropic/v1/messages///",
            "https://api.minimax.io/anthropic/v1/messages",
        ),
        (
            "https://api.anthropic.com",
            "https://api.anthropic.com/v1/messages",
        ),
        (
            "https://api.anthropic.com/",
            "https://api.anthropic.com/v1/messages",
        ),
        (
            "HTTPS://API.EXAMPLE.TEST/",
            "https://api.example.test/v1/messages",
        ),
    ],
)
def test_normalize_base_url_variants(raw: str, expected: str) -> None:
    assert normalize_base_url(raw) == expected


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("http://127.0.0.1:8080", "http://127.0.0.1:8080/v1/messages"),
        ("http://localhost:8080/v1", "http://localhost:8080/v1/messages"),
        ("http://[::1]:9000/anthropic", "http://[::1]:9000/anthropic/v1/messages"),
    ],
)
def test_normalize_base_url_explicit_loopback_seam(raw: str, expected: str) -> None:
    assert normalize_base_url(raw, allow_insecure_loopback=True) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "http://127.0.0.1:8080",
        "http://localhost:8080/v1",
        "http://[::1]:9000",
    ],
)
def test_normalize_base_url_rejects_loopback_by_default(raw: str) -> None:
    with pytest.raises(ValueError):
        normalize_base_url(raw)


@pytest.mark.parametrize(
    "raw",
    [
        "http://127.0.0.1",
        "http://localhost",
        "http://[::1]",
        "http://example.com:8080",
        "http://10.0.0.1:8080",
        "https://user:pass@api.example.test",
        "https://user@api.example.test",
        "https://api.example.test?x=1",
        "https://api.example.test#frag",
        "https://api.example.test/path?x=1",
        "ftp://api.example.test",
        "not a url",
        "",
        "   ",
        "https://api.example.test/a b",
        "https://api.example.test/\n",
        "https://api.example.test/path\\evil",
    ],
)
def test_normalize_base_url_rejects_invalid(raw: str) -> None:
    with pytest.raises(ValueError):
        normalize_base_url(raw, allow_insecure_loopback=True)


def test_normalize_base_url_loopback_requires_port_and_loopback_host() -> None:
    with pytest.raises(ValueError):
        normalize_base_url("http://127.0.0.1", allow_insecure_loopback=True)
    with pytest.raises(ValueError):
        normalize_base_url("http://192.168.1.5:80", allow_insecure_loopback=True)


# ---------------------------------------------------------------------------
# Constructor validation and request construction


def test_client_validation_and_repr() -> None:
    opener = FakeOpener([])
    client = make_client(opener, api_key=ApiKeyLike(KEY))
    assert KEY not in repr(client)
    assert KEY not in str(client)
    assert client.endpoint == ENDPOINT

    for kwargs in [
        {"timeout_s": 0},
        {"timeout_s": 301},
        {"timeout_s": True},
        {"timeout_s": "60"},
        {"read_timeout_s": 4},
        {"read_timeout_s": 21},
        {"read_timeout_s": True},
        {"retries": -1},
        {"retries": 6},
        {"retries": True},
        {"retries": 2.0},
        {"model": ""},
        {"model": "m" * 129},
        {"model": "bad\nmodel"},
        {"anthropic_version": ""},
        {"anthropic_version": "v1\ninjected"},
        {"api_key": "bad\nkey"},
        {"api_key": "bad\x00key"},
    ]:
        with pytest.raises(ValueError):
            AnthropicCompatibleClient(
                "https://api.example.test",
                kwargs.pop("api_key", KEY),
                kwargs.pop("model", "test-model"),
                timeout_s=kwargs.pop("timeout_s", 60),
                read_timeout_s=kwargs.pop("read_timeout_s", 10),
                retries=kwargs.pop("retries", 2),
                anthropic_version=kwargs.pop("anthropic_version", "2023-06-01"),
                opener=opener,
                sleeper=lambda delay: None,
            )

    # Boundary values are accepted.
    make_client(opener, timeout_s=1, read_timeout_s=5, retries=0)
    make_client(opener, timeout_s=300, read_timeout_s=20, retries=5)


def test_create_message_request_headers_and_body_exact() -> None:
    response = sse_response(text_stream("Hi"))
    opener = FakeOpener([response])
    client = make_client(opener, model="test-model")
    system = "You are a test."
    messages = [{"role": "user", "content": "hello"}]
    tools = [{"name": "list_systems", "description": "list", "input_schema": {"type": "object"}}]

    result = client.create_message(system, messages, tools, max_tokens=2048)

    assert result["content"] == [{"type": "text", "text": "Hi"}]
    assert result["stop_reason"] == "end_turn"
    assert result["stop_sequence"] is None
    assert result["usage"] == {"input_tokens": 10, "output_tokens": 5}
    assert response.closed is True
    assert response.read_calls and all(size <= 65536 for size in response.read_calls)
    assert opener.timeouts == [10.0]

    request = opener.requests[0]
    assert request.full_url == ENDPOINT
    assert request.get_method() == "POST"
    headers = request_headers(request)
    assert headers["content-type"] == "application/json"
    assert headers["accept"] == "text/event-stream"
    assert headers["user-agent"] == "KnulliROM-Agent/1.0"
    assert headers["x-api-key"] == KEY
    assert headers["authorization"] == f"Bearer {KEY}"
    assert headers["anthropic-version"] == "2023-06-01"

    body = request_json(request)
    assert set(body) == {
        "model",
        "max_tokens",
        "system",
        "messages",
        "tools",
        "tool_choice",
        "stream",
        "thinking",
        "output_config",
    }
    assert body["model"] == "test-model"
    assert body["max_tokens"] == 2048
    assert body["system"] == system
    assert body["messages"] == messages
    assert body["tools"] == tools
    assert body["tool_choice"] == {"type": "auto"}
    assert body["stream"] is True
    assert body["thinking"] == {"type": "adaptive"}
    assert body["output_config"] == {"effort": "low"}
    for forbidden in ("temperature", "top_p", "top_k"):
        assert forbidden not in body
    assert KEY not in request.data.decode("utf-8")


def test_create_message_omits_null_optional_fields_and_sends_disabled() -> None:
    opener = FakeOpener(
        [
            sse_response(text_stream("A")),
            sse_response(text_stream("B")),
        ]
    )
    client = make_client(opener)
    messages = [{"role": "user", "content": "hi"}]
    tools: list[dict[str, Any]] = []

    client.create_message("sys", messages, tools, thinking=None, effort=None)
    body = request_json(opener.requests[0])
    assert "thinking" not in body
    assert "output_config" not in body
    assert body["tool_choice"] == {"type": "auto"}
    assert body["stream"] is True

    client.create_message("sys", messages, tools, thinking="disabled", effort="medium")
    body = request_json(opener.requests[1])
    assert body["thinking"] == {"type": "disabled"}
    assert body["output_config"] == {"effort": "medium"}


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_tokens": 1023},
        {"max_tokens": 16385},
        {"max_tokens": True},
        {"max_tokens": 4096.0},
        {"max_tokens": "4096"},
        {"thinking": "enabled"},
        {"thinking": 1},
        {"effort": "minimal"},
        {"effort": 2},
    ],
)
def test_create_message_argument_validation(kwargs: dict[str, Any]) -> None:
    opener = FakeOpener([])
    client = make_client(opener)
    with pytest.raises(ValueError):
        client.create_message(
            "sys",
            [{"role": "user", "content": "hi"}],
            [],
            **kwargs,
        )
    assert opener.requests == []


def test_create_message_accepts_max_tokens_bounds() -> None:
    opener = FakeOpener([sse_response(text_stream("a")), sse_response(text_stream("b"))])
    client = make_client(opener)
    messages = [{"role": "user", "content": "hi"}]
    for value in (1024, 16384):
        result = client.create_message("sys", messages, [], max_tokens=value)
        assert result["stop_reason"] == "end_turn"
    assert [request_json(req)["max_tokens"] for req in opener.requests] == [1024, 16384]


def test_missing_api_key_makes_no_request() -> None:
    opener = FakeOpener([])
    for key in ("", "   ", None, ApiKeyLike("")):
        client = make_client(opener, api_key=key)
        with pytest.raises(AnthropicError) as info:
            client.create_message("sys", [{"role": "user", "content": "hi"}], [])
        assert info.value.code == "missing_api_key"
        assert info.value.retryable is False
        assert info.value.status is None
    assert opener.requests == []


def test_opener_callable_function_is_supported() -> None:
    calls: list[tuple[str, Optional[float]]] = []

    def opener(request: urllib.request.Request, timeout: Optional[float] = None) -> FakeResponse:
        calls.append((request.full_url, timeout))
        return sse_response(text_stream("Hi"))

    client = AnthropicCompatibleClient(
        "https://api.example.test/anthropic",
        KEY,
        "test-model",
        opener=opener,
        sleeper=lambda delay: None,
    )
    result = client.create_message("sys", [{"role": "user", "content": "hi"}], [])
    assert result["content"][0]["text"] == "Hi"
    assert calls == [(ENDPOINT, 10.0)]


# ---------------------------------------------------------------------------
# SSE assembly


def test_sse_assembly_preserves_raw_blocks_and_order() -> None:
    events = [
        (
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": "msg_1",
                    "model": "test-model",
                    "usage": {"input_tokens": 12, "output_tokens": 1},
                },
            },
        ),
        (
            "content_block_start",
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {
                    "type": "text",
                    "text": "",
                    "cache_control": {"type": "ephemeral"},
                },
            },
        ),
        (
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "Hello"},
            },
        ),
        (
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": " world"},
            },
        ),
        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
        (
            "content_block_start",
            {
                "type": "content_block_start",
                "index": 1,
                "content_block": {"type": "thinking", "thinking": ""},
            },
        ),
        (
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "thinking_delta", "thinking": "Let me think"},
            },
        ),
        (
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "signature_delta", "signature": "sig-1"},
            },
        ),
        (
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "signature_delta", "signature": "sig-2"},
            },
        ),
        ("content_block_stop", {"type": "content_block_stop", "index": 1}),
        (
            "content_block_start",
            {
                "type": "content_block_start",
                "index": 2,
                "content_block": {
                    "type": "redacted_thinking",
                    "data": "opaque-data",
                },
            },
        ),
        ("content_block_stop", {"type": "content_block_stop", "index": 2}),
        (
            "content_block_start",
            {
                "type": "content_block_start",
                "index": 3,
                "content_block": {
                    "type": "tool_use",
                    "id": "toolu_1",
                    "name": "search_roms",
                    "input": {},
                    "extra": "kept",
                },
            },
        ),
        (
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 3,
                "delta": {"type": "input_json_delta", "partial_json": '{"query":'},
            },
        ),
        (
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 3,
                "delta": {"type": "input_json_delta", "partial_json": '"mario"}'},
            },
        ),
        ("content_block_stop", {"type": "content_block_stop", "index": 3}),
        (
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": "tool_use", "stop_sequence": None},
                "usage": {"output_tokens": 42},
            },
        ),
        ("message_stop", {"type": "message_stop"}),
    ]
    prefix = (
        b": this is a comment\n\n"
        b"event: ping\ndata: {}\n\n"
        b"event: future_event\ndata: not-json-at-all\n\n"
    )
    body = prefix + b"".join(sse_event(name, data) for name, data in events)
    response = sse_response(body, chunk_size=37)
    opener = FakeOpener([response])
    client = make_client(opener)
    emitted: list[tuple[str, dict[str, Any]]] = []

    result = client.create_message(
        "sys",
        [{"role": "user", "content": "hi"}],
        [],
        emit=lambda stage, payload: emitted.append((stage, payload)),
    )

    assert set(result) == {"role", "content", "stop_reason", "stop_sequence", "usage"}
    assert result["role"] == "assistant"
    assert result["content"] == [
        {
            "type": "text",
            "text": "Hello world",
            "cache_control": {"type": "ephemeral"},
        },
        {"type": "thinking", "thinking": "Let me think", "signature": "sig-1sig-2"},
        {"type": "redacted_thinking", "data": "opaque-data"},
        {
            "type": "tool_use",
            "id": "toolu_1",
            "name": "search_roms",
            "input": {"query": "mario"},
            "extra": "kept",
        },
    ]
    assert result["stop_reason"] == "tool_use"
    assert result["stop_sequence"] is None
    assert result["usage"] == {"input_tokens": 12, "output_tokens": 42}
    assert response.closed is True
    assert opener.requests and len(opener.requests) == 1

    stages = [stage for stage, _ in emitted]
    assert stages.count("llm_text") == 2
    assert stages.count("llm_thinking") == 1
    assert "llm_progress" in stages
    assert "".join(payload["text"] for stage, payload in emitted if stage == "llm_text") == "Hello world"
    assert KEY not in json.dumps(emitted, ensure_ascii=False)


def test_sse_tool_use_initial_input_without_deltas() -> None:
    body = tool_stream(None, initial_input={"query": "zelda"})
    opener = FakeOpener([sse_response(body)])
    client = make_client(opener)
    result = client.create_message("sys", [{"role": "user", "content": "hi"}], [])
    assert result["stop_reason"] == "tool_use"
    assert result["content"] == [
        {
            "type": "tool_use",
            "id": "toolu_1",
            "name": "search_roms",
            "input": {"query": "zelda"},
        }
    ]


def test_sse_tool_use_missing_initial_input_defaults_to_empty_object() -> None:
    body = b"".join(
        [
            sse_event(
                "message_start",
                {
                    "type": "message_start",
                    "message": {
                        "id": "m",
                        "model": "test-model",
                        "usage": {},
                    },
                },
            ),
            sse_event(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {
                        "type": "tool_use",
                        "id": "toolu_x",
                        "name": "list_systems",
                    },
                },
            ),
            sse_event("content_block_stop", {"type": "content_block_stop", "index": 0}),
            sse_event(
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "tool_use"},
                    "usage": {},
                },
            ),
            sse_event("message_stop", {"type": "message_stop"}),
        ]
    )
    opener = FakeOpener([sse_response(body)])
    result = make_client(opener).create_message(
        "sys", [{"role": "user", "content": "hi"}], []
    )
    assert result["content"][0]["input"] == {}


@pytest.mark.parametrize(
    "partial_json",
    [
        '{"a":',
        "[1, 2]",
        '"text"',
        "42",
        "null",
        "true",
        "",
    ],
)
def test_sse_invalid_tool_use_json_is_protocol_error(partial_json: str) -> None:
    response = sse_response(tool_stream(partial_json))
    opener = FakeOpener([response, sse_response(text_stream("should not be used"))])
    client = make_client(opener, retries=2)
    with pytest.raises(AnthropicError) as info:
        client.create_message("sys", [{"role": "user", "content": "hi"}], [])
    error = info.value
    assert error.code == "protocol_error"
    assert error.retryable is False
    assert error.status is None
    assert len(opener.requests) == 1
    assert response.closed is True


def test_sse_invalid_json_event_is_protocol_error() -> None:
    response = sse_response(b"event: message_start\ndata: {broken\n\n")
    opener = FakeOpener([response])
    client = make_client(opener, retries=2)
    with pytest.raises(AnthropicError) as info:
        client.create_message("sys", [{"role": "user", "content": "hi"}], [])
    assert info.value.code == "protocol_error"
    assert info.value.retryable is False
    assert len(opener.requests) == 1
    assert response.closed is True


def test_sse_stream_ending_without_completion_is_protocol_error() -> None:
    body = b"".join(
        [
            sse_event(
                "message_start",
                {
                    "type": "message_start",
                    "message": {"id": "m", "model": "test-model", "usage": {}},
                },
            ),
            sse_event(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": ""},
                },
            ),
            sse_event(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": "partial"},
                },
            ),
        ]
    )
    response = sse_response(body)
    opener = FakeOpener([response])
    client = make_client(opener, retries=2)
    with pytest.raises(AnthropicError) as info:
        client.create_message("sys", [{"role": "user", "content": "hi"}], [])
    assert info.value.code == "protocol_error"
    assert info.value.retryable is False
    assert len(opener.requests) == 1
    assert response.closed is True


def test_sse_error_event_becomes_anthropic_error() -> None:
    body = b"".join(
        [
            sse_event(
                "message_start",
                {
                    "type": "message_start",
                    "message": {"id": "m", "model": "test-model", "usage": {}},
                },
            ),
            sse_event(
                "error",
                {
                    "type": "error",
                    "error": {
                        "type": "overloaded_error",
                        "message": f"overloaded key {KEY}",
                    },
                },
            ),
        ]
    )
    response = sse_response(body)
    opener = FakeOpener([response, sse_response(text_stream("nope"))])
    client = make_client(opener, retries=2)
    with pytest.raises(AnthropicError) as info:
        client.create_message("sys", [{"role": "user", "content": "hi"}], [])
    error = info.value
    assert error.code == "overloaded"
    assert error.retryable is False
    assert KEY not in error.message
    assert len(opener.requests) == 1
    assert response.closed is True


def test_sse_stream_cut_after_partial_content_is_not_retried() -> None:
    first = sse_event(
        "message_start",
        {
            "type": "message_start",
            "message": {"id": "m", "model": "test-model", "usage": {}},
        },
    )
    second = sse_event(
        "content_block_start",
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "text", "text": ""},
        },
    )
    third = sse_event(
        "content_block_delta",
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": "partial"},
        },
    )
    response = FakeResponse(
        status=200,
        headers={"Content-Type": "text/event-stream"},
        chunks=[first, second, third],
        read_errors={3: ConnectionResetError("connection reset")},
    )
    opener = FakeOpener([response, sse_response(text_stream("must not run"))])
    client = make_client(opener, retries=2)
    with pytest.raises(AnthropicError) as info:
        client.create_message("sys", [{"role": "user", "content": "hi"}], [])
    error = info.value
    assert error.code == "network_error"
    assert error.retryable is False
    assert len(opener.requests) == 1
    assert response.closed is True


# ---------------------------------------------------------------------------
# Flat JSON fallback


def test_flat_json_response_is_parsed_with_raw_blocks() -> None:
    content = [
        {"type": "text", "text": "Hello"},
        {"type": "thinking", "thinking": "think", "signature": "sig"},
        {"type": "redacted_thinking", "data": "opaque"},
        {
            "type": "tool_use",
            "id": "toolu_1",
            "name": "list_systems",
            "input": {"limit": 3},
        },
    ]
    message = assistant_message(content, stop_reason="tool_use", stop_sequence=None)
    response = json_response(
        message,
        content_type="application/json; charset=utf-8",
    )
    opener = FakeOpener([response])
    client = make_client(opener)
    emitted: list[tuple[str, dict[str, Any]]] = []
    result = client.create_message(
        "sys",
        [{"role": "user", "content": "hi"}],
        [],
        emit=lambda stage, payload: emitted.append((stage, payload)),
    )
    assert result == {
        "role": "assistant",
        "content": content,
        "stop_reason": "tool_use",
        "stop_sequence": None,
        "usage": {"input_tokens": 7, "output_tokens": 4},
    }
    assert response.closed is True
    assert any(stage == "llm_text" and payload == {"text": "Hello"} for stage, payload in emitted)
    assert any(stage == "llm_thinking" for stage, _ in emitted)
    assert any(stage == "llm_progress" for stage, _ in emitted)


@pytest.mark.parametrize(
    "response_factory",
    [
        lambda: json_response(body=b"{broken"),
        lambda: json_response(body=b"[]"),
        lambda: json_response(body=b"not json at all"),
        lambda: json_response(
            assistant_message(
                [
                    {
                        "type": "tool_use",
                        "id": "toolu_1",
                        "name": "list_systems",
                        "input": "not-an-object",
                    }
                ]
            )
        ),
        lambda: json_response(
            assistant_message(
                [
                    {
                        "type": "tool_use",
                        "id": "toolu_1",
                        "name": "list_systems",
                        "input": ["array"],
                    }
                ]
            )
        ),
        lambda: json_response(
            assistant_message(
                [
                    {
                        "type": "tool_use",
                        "id": "toolu_1",
                        "name": "list_systems",
                        "input": None,
                    }
                ]
            )
        ),
    ],
)
def test_flat_json_malformed_or_invalid_tool_input_is_protocol_error(
    response_factory: Callable[[], FakeResponse],
) -> None:
    response = response_factory()
    opener = FakeOpener([response])
    client = make_client(opener, retries=2)
    with pytest.raises(AnthropicError) as info:
        client.create_message("sys", [{"role": "user", "content": "hi"}], [])
    assert info.value.code == "protocol_error"
    assert info.value.retryable is False
    assert len(opener.requests) == 1
    assert response.closed is True


def test_flat_json_missing_content_list_is_protocol_error() -> None:
    response = json_response({"role": "assistant", "stop_reason": "end_turn"})
    opener = FakeOpener([response])
    client = make_client(opener)
    with pytest.raises(AnthropicError) as info:
        client.create_message("sys", [{"role": "user", "content": "hi"}], [])
    assert info.value.code == "protocol_error"


# ---------------------------------------------------------------------------
# Optional field and stream fallbacks with capability caching


def test_optional_parameter_400_fallback_and_capability_cache() -> None:
    opener = FakeOpener(
        [
            error_response(400, "thinking: unsupported parameter"),
            sse_response(text_stream("first")),
            sse_response(text_stream("second")),
        ]
    )
    client = make_client(opener)
    messages = [{"role": "user", "content": "hi"}]
    tools: list[dict[str, Any]] = []

    result = client.create_message("sys", messages, tools, max_tokens=2048)
    assert result["content"][0]["text"] == "first"
    assert len(opener.requests) == 2
    first_body = request_json(opener.requests[0])
    second_body = request_json(opener.requests[1])
    assert first_body["thinking"] == {"type": "adaptive"}
    assert first_body["output_config"] == {"effort": "low"}
    assert "thinking" not in second_body
    assert "output_config" not in second_body
    assert second_body["stream"] is True

    result = client.create_message("sys", messages, tools, max_tokens=2048)
    assert result["content"][0]["text"] == "second"
    assert len(opener.requests) == 3
    third_body = request_json(opener.requests[2])
    assert "thinking" not in third_body
    assert "output_config" not in third_body


@pytest.mark.parametrize(
    "status, message, thinking, effort",
    [
        (422, "output_config.effort is not supported", "adaptive", "low"),
        (400, "unsupported effort value", "adaptive", "high"),
        (400, "invalid request", "disabled", "low"),
        (422, "bad request payload", "disabled", None),
        (400, "parameter thinking is invalid", None, "low"),
    ],
)
def test_optional_parameter_rejection_variants(
    status: int,
    message: str,
    thinking: Optional[str],
    effort: Optional[str],
) -> None:
    opener = FakeOpener(
        [
            error_response(status, message),
            sse_response(text_stream("ok")),
        ]
    )
    client = make_client(opener)
    result = client.create_message(
        "sys",
        [{"role": "user", "content": "hi"}],
        [],
        thinking=thinking,
        effort=effort,
    )
    assert result["content"][0]["text"] == "ok"
    assert len(opener.requests) == 2
    body = request_json(opener.requests[1])
    assert "thinking" not in body
    assert "output_config" not in body


def test_optional_parameter_fallback_only_once_then_raises() -> None:
    opener = FakeOpener(
        [
            error_response(400, "thinking is not supported"),
            error_response(400, "thinking is still rejected"),
        ]
    )
    sleeps: list[float] = []
    client = make_client(opener, retries=2, sleeper=sleeps.append)
    with pytest.raises(AnthropicError) as info:
        client.create_message("sys", [{"role": "user", "content": "hi"}], [])
    assert info.value.status == 400
    assert info.value.code == "invalid_request"
    assert info.value.retryable is False
    assert len(opener.requests) == 2
    assert sleeps == []


def test_generic_400_without_optional_rejection_does_not_fallback_or_retry() -> None:
    response = error_response(400, "invalid model name")
    opener = FakeOpener([response])
    sleeps: list[float] = []
    client = make_client(opener, retries=2, sleeper=sleeps.append)
    with pytest.raises(AnthropicError) as info:
        client.create_message("sys", [{"role": "user", "content": "hi"}], [])
    assert info.value.status == 400
    assert info.value.code == "invalid_request"
    assert info.value.retryable is False
    assert len(opener.requests) == 1
    assert sleeps == []
    assert response.closed is True


def test_optional_fields_absent_never_triggers_optional_fallback() -> None:
    opener = FakeOpener(
        [
            error_response(400, "thinking is not supported"),
        ]
    )
    client = make_client(opener)
    with pytest.raises(AnthropicError) as info:
        client.create_message(
            "sys",
            [{"role": "user", "content": "hi"}],
            [],
            thinking=None,
            effort=None,
        )
    assert info.value.status == 400
    assert len(opener.requests) == 1


def test_stream_rejection_falls_back_to_stream_false_and_caches() -> None:
    flat = json_response(assistant_message([{"type": "text", "text": "flat"}]))
    opener = FakeOpener(
        [
            error_response(400, "stream is not supported"),
            flat,
            json_response(assistant_message([{"type": "text", "text": "cached"}])),
        ]
    )
    client = make_client(opener)
    messages = [{"role": "user", "content": "hi"}]
    tools: list[dict[str, Any]] = []

    result = client.create_message("sys", messages, tools)
    assert result["content"][0]["text"] == "flat"
    assert len(opener.requests) == 2
    first = request_json(opener.requests[0])
    second = request_json(opener.requests[1])
    assert first["stream"] is True
    assert second["stream"] is False
    assert "thinking" in second and "output_config" in second
    assert request_headers(opener.requests[1])["accept"] == "text/event-stream"

    result = client.create_message("sys", messages, tools)
    assert result["content"][0]["text"] == "cached"
    assert len(opener.requests) == 3
    third = request_json(opener.requests[2])
    assert third["stream"] is False


def test_stream_rejection_422_also_falls_back() -> None:
    flat = json_response(assistant_message([{"type": "text", "text": "flat"}]))
    opener = FakeOpener([error_response(422, "streaming unsupported"), flat])
    client = make_client(opener)
    result = client.create_message("sys", [{"role": "user", "content": "hi"}], [])
    assert result["content"][0]["text"] == "flat"
    assert request_json(opener.requests[1])["stream"] is False


def test_provider_message_for_400_is_sanitized_in_exception() -> None:
    response = FakeResponse(
        status=400,
        headers={"Content-Type": "application/json"},
        chunks=[
            json.dumps(
                {
                    "type": "error",
                    "error": {
                        "type": "invalid_request_error",
                        "message": f"bad request with {KEY} \x1b[31mred\x1b[0m",
                    },
                }
            )
        ],
    )
    opener = FakeOpener([response])
    client = make_client(opener)
    with pytest.raises(AnthropicError) as info:
        client.create_message("sys", [{"role": "user", "content": "hi"}], [])
    error = info.value
    assert KEY not in error.message
    assert "\x1b" not in error.message
    assert "bad request" in error.message


# ---------------------------------------------------------------------------
# Redirects and unretryable status codes


def test_3xx_redirect_is_rejected_without_follow_up_request() -> None:
    response = FakeResponse(
        status=302,
        headers={"Location": "https://evil.example/collect", "Content-Type": "text/html"},
        chunks=[b""],
    )
    opener = FakeOpener([response, sse_response(text_stream("must not happen"))])
    sleeps: list[float] = []
    client = make_client(opener, retries=2, sleeper=sleeps.append)
    with pytest.raises(AnthropicError) as info:
        client.create_message("sys", [{"role": "user", "content": "hi"}], [])
    error = info.value
    assert error.status == 302
    assert error.code == "redirect"
    assert error.retryable is False
    assert "evil.example" not in error.message
    assert KEY not in error.message
    assert len(opener.requests) == 1
    assert sleeps == []
    assert response.closed is True


def test_default_opener_rejects_redirect_without_location_request() -> None:
    default_opener = llm_module._build_default_opener()
    assert any(
        isinstance(handler, llm_module._RejectRedirectHandler)
        for handler in default_opener.handlers
    )
    handler = llm_module._RejectRedirectHandler()
    request = urllib.request.Request("https://api.example.test/v1/messages", method="POST")
    with pytest.raises(AnthropicError) as info:
        handler.redirect_request(
            request, None, 307, "Temporary Redirect", {}, "https://evil.example/steal"
        )
    assert info.value.code == "redirect"
    assert info.value.retryable is False
    assert "evil.example" not in info.value.message


def test_3xx_raised_as_http_error_is_rejected() -> None:
    opener = FakeOpener(
        [urllib.error.HTTPError("https://api.example.test", 301, "Moved", {}, None)]
    )
    client = make_client(opener, retries=2)
    with pytest.raises(AnthropicError) as info:
        client.create_message("sys", [{"role": "user", "content": "hi"}], [])
    assert info.value.status == 301
    assert info.value.code == "redirect"
    assert info.value.retryable is False
    assert len(opener.requests) == 1


@pytest.mark.parametrize(
    "status, code",
    [
        (400, "invalid_request"),
        (401, "authentication"),
        (403, "permission"),
        (404, "config"),
        (413, "payload_too_large"),
        (422, "invalid_request"),
        (418, "invalid_request"),
    ],
)
def test_non_retryable_statuses(status: int, code: str) -> None:
    response = error_response(status, "request was rejected")
    opener = FakeOpener([response, sse_response(text_stream("must not happen"))])
    sleeps: list[float] = []
    client = make_client(opener, retries=2, sleeper=sleeps.append)
    with pytest.raises(AnthropicError) as info:
        client.create_message("sys", [{"role": "user", "content": "hi"}], [])
    error = info.value
    assert error.status == status
    assert error.code == code
    assert error.retryable is False
    assert error.hint
    assert "request was rejected" in error.message or status in (401, 403, 404, 413)
    assert len(opener.requests) == 1
    assert sleeps == []
    assert response.closed is True


def test_error_message_sanitization_redacts_secret_and_controls(caplog: pytest.LogCaptureFixture) -> None:
    raw_message = (
        f"denied for key {KEY} with Authorization: Bearer {KEY} "
        f"and x-api-key: {KEY} \x1b[31mred\x1b[0m \u202eabc\x07 \x9b31m "
        + "y" * 900
    )
    response = error_response(401, raw_message, error_type="authentication_error")
    # Simulate a broken raw body as well; only the safe provider message is used.
    response_body = json.dumps(
        {
            "type": "error",
            "error": {"type": "authentication_error", "message": raw_message},
            "debug": {"headers": {"Authorization": f"Bearer {KEY}"}},
        }
    ).encode("utf-8")
    response = FakeResponse(
        status=401,
        headers={"Content-Type": "application/json"},
        chunks=[response_body],
    )
    opener = FakeOpener([response])
    client = make_client(opener, retries=2)
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(AnthropicError) as info:
            client.create_message("sys", [{"role": "user", "content": "hi"}], [])
    error = info.value
    text = f"{error.message} {error.hint} {error!r} {error}"
    assert KEY not in text
    assert "x-api-key" not in error.message.lower() or "[redacted]" in error.message
    assert "\x1b" not in error.message
    assert "\x07" not in error.message
    assert "\u202e" not in error.message
    assert "\n" not in error.message
    assert len(error.message) <= 500
    assert error.hint
    assert key_absent_from_logs(caplog)


def key_absent_from_logs(caplog: pytest.LogCaptureFixture) -> bool:
    return all(KEY not in record.getMessage() for record in caplog.records)


def test_provider_error_body_is_never_returned_raw() -> None:
    raw_body = b"RAW-INTERNAL-BODY-MARKER not json " + KEY.encode("ascii")
    response = FakeResponse(
        status=500,
        headers={"Content-Type": "text/plain"},
        chunks=[raw_body],
    )
    opener = FakeOpener([response])
    client = make_client(opener, retries=0)
    with pytest.raises(AnthropicError) as info:
        client.create_message("sys", [{"role": "user", "content": "hi"}], [])
    assert "RAW-INTERNAL-BODY-MARKER" not in str(info.value)
    assert KEY not in str(info.value)
    assert info.value.status == 500
    assert info.value.code == "server_error"


# ---------------------------------------------------------------------------
# Retries, backoff, Retry-After, x-should-retry and cancellation


def test_retry_429_and_503_then_success_with_fake_sleeper() -> None:
    sleeps: list[float] = []
    opener = FakeOpener(
        [
            error_response(429, "slow down", error_type="rate_limit_error"),
            error_response(503, "temporarily unavailable", error_type="api_error"),
            sse_response(text_stream("recovered")),
        ]
    )
    client = make_client(opener, retries=2, sleeper=sleeps.append)
    result = client.create_message("sys", [{"role": "user", "content": "hi"}], [])
    assert result["content"][0]["text"] == "recovered"
    assert len(opener.requests) == 3
    assert len(sleeps) == 2
    assert 0.5 <= sleeps[0] <= 0.65
    assert 1.0 <= sleeps[1] <= 1.3
    assert all(0.5 <= delay <= 8.0 for delay in sleeps)


@pytest.mark.parametrize("status", [408, 409, 429, 500, 502, 503, 504, 529])
def test_retryable_statuses_retry_once_then_succeed(status: int) -> None:
    sleeps: list[float] = []
    opener = FakeOpener([error_response(status, "try later"), sse_response(text_stream("ok"))])
    client = make_client(opener, retries=1, sleeper=sleeps.append)
    result = client.create_message("sys", [{"role": "user", "content": "hi"}], [])
    assert result["content"][0]["text"] == "ok"
    assert len(opener.requests) == 2
    assert len(sleeps) == 1
    assert 0.5 <= sleeps[0] <= 0.65


def test_retries_exhausted_raises_retryable_server_error() -> None:
    sleeps: list[float] = []
    opener = FakeOpener(
        [
            error_response(503, "still down"),
            error_response(503, "still down again"),
        ]
    )
    client = make_client(opener, retries=1, sleeper=sleeps.append)
    with pytest.raises(AnthropicError) as info:
        client.create_message("sys", [{"role": "user", "content": "hi"}], [])
    assert info.value.status == 503
    assert info.value.code == "server_error"
    assert info.value.retryable is True
    assert len(opener.requests) == 2
    assert len(sleeps) == 1


def test_retry_after_seconds_header_is_honored() -> None:
    sleeps: list[float] = []
    opener = FakeOpener(
        [
            error_response(
                429,
                "slow down",
                headers={"Retry-After": "2"},
            ),
            sse_response(text_stream("ok")),
        ]
    )
    client = make_client(opener, retries=1, sleeper=sleeps.append)
    result = client.create_message("sys", [{"role": "user", "content": "hi"}], [])
    assert result["content"][0]["text"] == "ok"
    assert sleeps == [2.0]


def test_retry_after_is_capped() -> None:
    sleeps: list[float] = []
    opener = FakeOpener(
        [
            error_response(429, "slow down", headers={"Retry-After": "999"}),
            sse_response(text_stream("ok")),
        ]
    )
    client = make_client(opener, retries=1, sleeper=sleeps.append)
    client.create_message("sys", [{"role": "user", "content": "hi"}], [])
    assert len(sleeps) == 1
    assert 0 < sleeps[0] <= 60.0


def test_retry_after_http_date_is_honored() -> None:
    sleeps: list[float] = []
    target = datetime.now(timezone.utc) + timedelta(seconds=30)
    opener = FakeOpener(
        [
            error_response(
                503,
                "try later",
                headers={"Retry-After": email.utils.format_datetime(target)},
            ),
            sse_response(text_stream("ok")),
        ]
    )
    client = make_client(opener, retries=1, sleeper=sleeps.append)
    client.create_message("sys", [{"role": "user", "content": "hi"}], [])
    assert len(sleeps) == 1
    assert 0 < sleeps[0] <= 60.0


def test_retry_after_invalid_falls_back_to_backoff() -> None:
    sleeps: list[float] = []
    opener = FakeOpener(
        [
            error_response(429, "slow down", headers={"Retry-After": "not-a-date"}),
            sse_response(text_stream("ok")),
        ]
    )
    client = make_client(opener, retries=1, sleeper=sleeps.append)
    client.create_message("sys", [{"role": "user", "content": "hi"}], [])
    assert len(sleeps) == 1
    assert 0.5 <= sleeps[0] <= 0.65


def test_x_should_retry_false_disables_retry() -> None:
    sleeps: list[float] = []
    response = error_response(
        429,
        "no retry",
        headers={"x-should-retry": "false", "Retry-After": "2"},
    )
    opener = FakeOpener([response, sse_response(text_stream("must not happen"))])
    client = make_client(opener, retries=3, sleeper=sleeps.append)
    with pytest.raises(AnthropicError) as info:
        client.create_message("sys", [{"role": "user", "content": "hi"}], [])
    assert info.value.status == 429
    assert info.value.retryable is False
    assert len(opener.requests) == 1
    assert sleeps == []
    assert response.closed is True


def test_network_timeout_retries_then_succeeds() -> None:
    sleeps: list[float] = []
    opener = FakeOpener(
        [
            TimeoutError("timed out"),
            sse_response(text_stream("ok")),
        ]
    )
    client = make_client(opener, retries=1, sleeper=sleeps.append)
    result = client.create_message("sys", [{"role": "user", "content": "hi"}], [])
    assert result["content"][0]["text"] == "ok"
    assert len(opener.requests) == 2
    assert len(sleeps) == 1


def test_network_error_exhausted_reports_timeout() -> None:
    sleeps: list[float] = []
    opener = FakeOpener(
        [
            urllib.error.URLError(TimeoutError("timed out")),
            urllib.error.URLError(TimeoutError("still timed out")),
        ]
    )
    client = make_client(opener, retries=1, sleeper=sleeps.append)
    with pytest.raises(AnthropicError) as info:
        client.create_message("sys", [{"role": "user", "content": "hi"}], [])
    assert info.value.code == "timeout"
    assert info.value.status is None
    assert info.value.retryable is True
    assert len(opener.requests) == 2
    assert len(sleeps) == 1


def test_connection_error_is_retryable_network_error() -> None:
    sleeps: list[float] = []
    opener = FakeOpener(
        [
            urllib.error.URLError(ConnectionRefusedError("refused")),
            urllib.error.URLError(ConnectionResetError("reset")),
        ]
    )
    client = make_client(opener, retries=1, sleeper=sleeps.append)
    with pytest.raises(AnthropicError) as info:
        client.create_message("sys", [{"role": "user", "content": "hi"}], [])
    assert info.value.code == "network_error"
    assert info.value.retryable is True
    assert len(opener.requests) == 2


def test_retry_sleep_uses_cancel_wait_and_cancels() -> None:
    sleeps: list[float] = []
    cancel = FakeCancel(wait_result=True)
    response = error_response(429, "slow down")
    opener = FakeOpener([response, sse_response(text_stream("must not happen"))])
    client = make_client(opener, retries=2, sleeper=sleeps.append)
    with pytest.raises(OperationCancelled):
        client.create_message(
            "sys",
            [{"role": "user", "content": "hi"}],
            [],
            cancel=cancel,
        )
    assert len(opener.requests) == 1
    assert len(cancel.waits) == 1
    assert 0.5 <= cancel.waits[0] <= 0.65
    assert sleeps == []
    assert response.closed is True


def test_retry_sleep_without_wait_uses_sleeper_and_checks_cancel() -> None:
    sleeps: list[float] = []
    cancel = FakeCancel(has_wait=False)

    def sleeper(delay: float) -> None:
        sleeps.append(delay)
        cancel.flag = True

    response = error_response(429, "slow down")
    opener = FakeOpener([response, sse_response(text_stream("must not happen"))])
    client = make_client(opener, retries=2, sleeper=sleeper)
    with pytest.raises(OperationCancelled):
        client.create_message(
            "sys",
            [{"role": "user", "content": "hi"}],
            [],
            cancel=cancel,
        )
    assert len(opener.requests) == 1
    assert len(sleeps) == 1
    assert response.closed is True


def test_pre_cancelled_client_makes_no_request() -> None:
    cancel = FakeCancel(flag=True)
    opener = FakeOpener([])
    client = make_client(opener)
    with pytest.raises(OperationCancelled):
        client.create_message(
            "sys",
            [{"role": "user", "content": "hi"}],
            [],
            cancel=cancel,
        )
    assert opener.requests == []


# ---------------------------------------------------------------------------
# Cancellation between chunks, size caps, timeouts


def test_cancel_between_chunks_raises_and_closes_response() -> None:
    cancel = FakeCancel()
    first = sse_event(
        "message_start",
        {
            "type": "message_start",
            "message": {"id": "m", "model": "test-model", "usage": {}},
        },
    ) + sse_event(
        "content_block_start",
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "text", "text": ""},
        },
    ) + sse_event(
        "content_block_delta",
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": "first chunk"},
        },
    )
    second = sse_event(
        "content_block_delta",
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": "second chunk"},
        },
    )

    def on_read(response: FakeResponse, index: int) -> None:
        if index == 1:
            cancel.flag = True

    response = FakeResponse(
        status=200,
        headers={"Content-Type": "text/event-stream"},
        chunks=[first, second],
        on_read=on_read,
    )
    opener = FakeOpener([response])
    client = make_client(opener, retries=2)
    emitted: list[tuple[str, dict[str, Any]]] = []
    with pytest.raises(OperationCancelled):
        client.create_message(
            "sys",
            [{"role": "user", "content": "hi"}],
            [],
            cancel=cancel,
            emit=lambda stage, payload: emitted.append((stage, payload)),
        )
    assert response.closed is True
    assert len(opener.requests) == 1
    texts = [payload["text"] for stage, payload in emitted if stage == "llm_text"]
    assert texts == ["first chunk"]


def test_sse_line_size_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(llm_module, "MAX_SSE_LINE_BYTES", 128)
    body = b"event: message_start\ndata: " + b"x" * 300 + b"\n\n"
    response = sse_response(body, chunk_size=40)
    opener = FakeOpener([response])
    client = make_client(opener, retries=2)
    with pytest.raises(AnthropicError) as info:
        client.create_message("sys", [{"role": "user", "content": "hi"}], [])
    assert info.value.code == "protocol_error"
    assert info.value.retryable is False
    assert len(opener.requests) == 1
    assert response.closed is True


def test_sse_event_size_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(llm_module, "MAX_SSE_LINE_BYTES", 4096)
    monkeypatch.setattr(llm_module, "MAX_SSE_EVENT_BYTES", 100)
    body = b"event: message_start\n" + (b"data: " + b"a" * 60 + b"\n") * 3 + b"\n"
    response = sse_response(body)
    opener = FakeOpener([response])
    client = make_client(opener, retries=2)
    with pytest.raises(AnthropicError) as info:
        client.create_message("sys", [{"role": "user", "content": "hi"}], [])
    assert info.value.code == "protocol_error"
    assert len(opener.requests) == 1
    assert response.closed is True


def test_response_size_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(llm_module, "MAX_RESPONSE_BYTES", 256)
    body = (b": " + b"a" * 50 + b"\n") * 10
    response = sse_response(body, chunk_size=128)
    opener = FakeOpener([response])
    client = make_client(opener, retries=2)
    with pytest.raises(AnthropicError) as info:
        client.create_message("sys", [{"role": "user", "content": "hi"}], [])
    assert info.value.code == "protocol_error"
    assert len(opener.requests) == 1
    assert response.closed is True


def test_flat_json_response_size_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(llm_module, "MAX_RESPONSE_BYTES", 128)
    response = json_response(body=b'{"content":["' + b"a" * 500 + b'"]}')
    opener = FakeOpener([response])
    client = make_client(opener, retries=2)
    with pytest.raises(AnthropicError) as info:
        client.create_message("sys", [{"role": "user", "content": "hi"}], [])
    assert info.value.code == "protocol_error"
    assert len(opener.requests) == 1
    assert response.closed is True


def test_protocol_size_constants() -> None:
    assert llm_module.READ_CHUNK_BYTES == 64 * 1024
    assert llm_module.MAX_SSE_LINE_BYTES == 1024 * 1024
    assert llm_module.MAX_SSE_EVENT_BYTES == 1024 * 1024
    assert llm_module.MAX_RESPONSE_BYTES == 4 * 1024 * 1024


def test_timeout_and_read_timeout_values_are_used(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = FakeClock(1000.0)
    monkeypatch.setattr(llm_module.time, "monotonic", clock.monotonic)
    opener = FakeOpener([sse_response(text_stream("ok"))])
    client = make_client(opener, timeout_s=5, read_timeout_s=20)
    client.create_message("sys", [{"role": "user", "content": "hi"}], [])
    # The socket timeout is capped by the remaining per-attempt deadline.
    assert opener.timeouts == [5.0]

    opener2 = FakeOpener([sse_response(text_stream("ok"))])
    client2 = make_client(opener2, timeout_s=60, read_timeout_s=10)
    client2.create_message("sys", [{"role": "user", "content": "hi"}], [])
    assert opener2.timeouts == [10.0]


def test_deadline_exceeded_before_stream_content_is_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = FakeClock(1000.0)
    monkeypatch.setattr(llm_module.time, "monotonic", clock.monotonic)

    def on_read(response: FakeResponse, index: int) -> None:
        if index == 0:
            clock.advance(6.0)

    response = sse_response(text_stream("ok"), on_read=on_read)
    opener = FakeOpener([response])
    sleeps: list[float] = []
    client = make_client(
        opener,
        timeout_s=5,
        read_timeout_s=20,
        retries=0,
        sleeper=sleeps.append,
    )
    with pytest.raises(AnthropicError) as info:
        client.create_message("sys", [{"role": "user", "content": "hi"}], [])
    assert info.value.code == "timeout"
    assert info.value.retryable is True
    assert response.closed is True


def test_deadline_exceeded_during_stream_after_partial_is_not_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = FakeClock(1000.0)
    monkeypatch.setattr(llm_module.time, "monotonic", clock.monotonic)
    first = sse_event(
        "message_start",
        {
            "type": "message_start",
            "message": {"id": "m", "model": "test-model", "usage": {}},
        },
    )
    second = sse_event(
        "content_block_start",
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "text", "text": ""},
        },
    )

    def on_read(response: FakeResponse, index: int) -> None:
        if index == 1:
            clock.advance(10.0)

    response = FakeResponse(
        status=200,
        headers={"Content-Type": "text/event-stream"},
        chunks=[first, second],
        on_read=on_read,
    )
    opener = FakeOpener([response, sse_response(text_stream("must not happen"))])
    sleeps: list[float] = []
    client = make_client(
        opener,
        timeout_s=5,
        read_timeout_s=20,
        retries=2,
        sleeper=sleeps.append,
    )
    with pytest.raises(AnthropicError) as info:
        client.create_message("sys", [{"role": "user", "content": "hi"}], [])
    assert info.value.code == "timeout"
    assert info.value.retryable is False
    assert len(opener.requests) == 1
    assert sleeps == []
    assert response.closed is True


def test_read_timeout_per_block_is_enforced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = FakeClock(1000.0)
    monkeypatch.setattr(llm_module.time, "monotonic", clock.monotonic)
    first = sse_event(
        "message_start",
        {
            "type": "message_start",
            "message": {"id": "m", "model": "test-model", "usage": {}},
        },
    )
    second = sse_event(
        "content_block_start",
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "text", "text": ""},
        },
    )

    def on_read(response: FakeResponse, index: int) -> None:
        if index == 1:
            clock.advance(11.0)

    response = FakeResponse(
        status=200,
        headers={"Content-Type": "text/event-stream"},
        chunks=[first, second],
        on_read=on_read,
    )
    opener = FakeOpener([response, sse_response(text_stream("must not happen"))])
    sleeps: list[float] = []
    client = make_client(
        opener,
        timeout_s=60,
        read_timeout_s=10,
        retries=2,
        sleeper=sleeps.append,
    )
    with pytest.raises(AnthropicError) as info:
        client.create_message("sys", [{"role": "user", "content": "hi"}], [])
    assert info.value.code == "timeout"
    assert info.value.retryable is False
    assert len(opener.requests) == 1
    assert response.closed is True


def test_timeout_before_message_start_is_retryable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = FakeClock(1000.0)
    monkeypatch.setattr(llm_module.time, "monotonic", clock.monotonic)

    def on_read(response: FakeResponse, index: int) -> None:
        if index == 0:
            clock.advance(11.0)

    response = FakeResponse(
        status=200,
        headers={"Content-Type": "text/event-stream"},
        chunks=[sse_event("message_start", {"type": "message_start"})],
        on_read=on_read,
    )
    sleeps: list[float] = []
    opener = FakeOpener([response, sse_response(text_stream("ok"))])
    client = make_client(
        opener,
        timeout_s=60,
        read_timeout_s=10,
        retries=1,
        sleeper=sleeps.append,
    )
    result = client.create_message("sys", [{"role": "user", "content": "hi"}], [])
    assert result["content"][0]["text"] == "ok"
    assert response.closed is True
    assert len(opener.requests) == 2
    assert len(sleeps) == 1


def test_read_raising_socket_timeout_is_retried_before_content() -> None:
    response = FakeResponse(
        status=200,
        headers={"Content-Type": "text/event-stream"},
        chunks=[],
        read_errors={0: TimeoutError("read timed out")},
    )
    sleeps: list[float] = []
    opener = FakeOpener([response, sse_response(text_stream("ok"))])
    client = make_client(opener, retries=1, sleeper=sleeps.append)
    result = client.create_message("sys", [{"role": "user", "content": "hi"}], [])
    assert result["content"][0]["text"] == "ok"
    assert response.closed is True
    assert len(opener.requests) == 2


# ---------------------------------------------------------------------------
# stop_reason handling


@pytest.mark.parametrize(
    "reason, sequence",
    [
        ("end_turn", None),
        ("tool_use", None),
        ("refusal", None),
        ("stop_sequence", "END"),
        ("model_context_window_exceeded", None),
        ("some_unknown_reason", None),
    ],
)
def test_stop_reasons_are_returned_to_agent(
    reason: str, sequence: Optional[str]
) -> None:
    body = text_stream("answer", stop_reason=reason, stop_sequence=sequence)
    opener = FakeOpener([sse_response(body)])
    client = make_client(opener)
    result = client.create_message("sys", [{"role": "user", "content": "hi"}], [])
    assert result["stop_reason"] == reason
    assert result["stop_sequence"] == sequence
    assert result["content"][0]["text"] == "answer"
    assert len(opener.requests) == 1


def test_max_tokens_retries_once_with_doubled_limit() -> None:
    opener = FakeOpener(
        [
            sse_response(text_stream("truncated", stop_reason="max_tokens")),
            sse_response(text_stream("complete", stop_reason="end_turn")),
        ]
    )
    client = make_client(opener)
    result = client.create_message(
        "sys",
        [{"role": "user", "content": "hi"}],
        [{"name": "x"}],
        max_tokens=4096,
    )
    assert result["stop_reason"] == "end_turn"
    assert result["content"][0]["text"] == "complete"
    assert len(opener.requests) == 2
    assert request_json(opener.requests[0])["max_tokens"] == 4096
    assert request_json(opener.requests[1])["max_tokens"] == 8192
    first_body = request_json(opener.requests[0])
    second_body = request_json(opener.requests[1])
    assert first_body["messages"] == second_body["messages"]
    assert first_body["tools"] == second_body["tools"]
    assert first_body["system"] == second_body["system"]


def test_max_tokens_retry_caps_at_16384() -> None:
    opener = FakeOpener(
        [
            sse_response(text_stream("truncated", stop_reason="max_tokens")),
            sse_response(text_stream("complete", stop_reason="end_turn")),
        ]
    )
    client = make_client(opener)
    result = client.create_message(
        "sys", [{"role": "user", "content": "hi"}], [], max_tokens=12000
    )
    assert result["stop_reason"] == "end_turn"
    assert request_json(opener.requests[1])["max_tokens"] == 16384


def test_max_tokens_at_16384_does_not_retry() -> None:
    opener = FakeOpener(
        [
            sse_response(text_stream("truncated", stop_reason="max_tokens")),
            sse_response(text_stream("must not happen")),
        ]
    )
    client = make_client(opener)
    result = client.create_message(
        "sys", [{"role": "user", "content": "hi"}], [], max_tokens=16384
    )
    assert result["stop_reason"] == "max_tokens"
    assert len(opener.requests) == 1


def test_max_tokens_second_truncation_returns_message() -> None:
    opener = FakeOpener(
        [
            sse_response(text_stream("truncated one", stop_reason="max_tokens")),
            sse_response(text_stream("truncated two", stop_reason="max_tokens")),
            sse_response(text_stream("must not happen")),
        ]
    )
    client = make_client(opener)
    result = client.create_message(
        "sys", [{"role": "user", "content": "hi"}], [], max_tokens=2048
    )
    assert result["stop_reason"] == "max_tokens"
    assert result["content"][0]["text"] == "truncated two"
    assert len(opener.requests) == 2
    assert request_json(opener.requests[1])["max_tokens"] == 4096


def test_pause_turn_resends_once_then_returns() -> None:
    first_body = text_stream("paused", stop_reason="pause_turn")
    second_body = text_stream("done", stop_reason="end_turn")
    opener = FakeOpener([sse_response(first_body), sse_response(second_body)])
    client = make_client(opener)
    result = client.create_message("sys", [{"role": "user", "content": "hi"}], [])
    assert result["stop_reason"] == "end_turn"
    assert result["content"][0]["text"] == "done"
    assert len(opener.requests) == 2
    assert request_json(opener.requests[0]) == request_json(opener.requests[1])


def test_pause_turn_twice_raises_protocol_error() -> None:
    opener = FakeOpener(
        [
            sse_response(text_stream("paused once", stop_reason="pause_turn")),
            sse_response(text_stream("paused twice", stop_reason="pause_turn")),
            sse_response(text_stream("must not happen")),
        ]
    )
    client = make_client(opener)
    with pytest.raises(AnthropicError) as info:
        client.create_message("sys", [{"role": "user", "content": "hi"}], [])
    assert info.value.code == "protocol_error"
    assert info.value.retryable is False
    assert len(opener.requests) == 2


# ---------------------------------------------------------------------------
# emit integration with OperationRunner


def test_emit_from_worker_queues_events_and_callbacks_run_on_main_thread() -> None:
    opener = FakeOpener([sse_response(text_stream("streamed"))])
    client = make_client(opener)
    runner = OperationRunner()
    events = []
    callback_threads: list[int] = []
    main_thread = threading.get_ident()

    def work(emit: Callable[[str, dict[str, Any]], None], cancel: threading.Event) -> Any:
        return client.create_message(
            "sys",
            [{"role": "user", "content": "hi"}],
            [],
            cancel=cancel,
            emit=emit,
        )

    def on_event(event: Any) -> None:
        callback_threads.append(threading.get_ident())
        events.append(event)

    try:
        result = runner.run("llm", work, on_event=on_event)
    finally:
        runner.close()
    assert result.status == "ok"
    assert result.value["content"][0]["text"] == "streamed"
    assert events
    assert all(thread == main_thread for thread in callback_threads)
    assert any(event.stage == "llm_text" for event in events)
    assert all(KEY not in json.dumps(event.payload) for event in events)
