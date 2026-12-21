"""Anthropic-compatible HTTP client with streaming SSE support.

The client uses only the Python standard library (urllib) and never depends on
the official Anthropic SDK. It sends requests with ``stream: true`` by default,
assembles raw assistant content blocks in order, and keeps every error message
sanitized so that API keys and raw provider bodies never leave the client.
"""

from __future__ import annotations

import copy
import email.utils
import http.client
import json
import math
import random
import re
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from core.worker import OperationCancelled
from utils.text import sanitize_untrusted


USER_AGENT = "KnulliROM-Agent/1.0"
DEFAULT_ANTHROPIC_VERSION = "2023-06-01"

READ_CHUNK_BYTES = 64 * 1024
MAX_SSE_LINE_BYTES = 1024 * 1024
MAX_SSE_EVENT_BYTES = 1024 * 1024
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
ERROR_BODY_LIMIT = 64 * 1024

_BACKOFF_BASE_S = 0.5
_BACKOFF_MAX_S = 8.0
_RETRY_AFTER_MAX_S = 60.0

_ALLOWED_THINKING = ("adaptive", "disabled")
_ALLOWED_EFFORT = ("low", "medium", "high", "xhigh", "max")

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def _has_control_chars(text: str) -> bool:
    return bool(_CONTROL_RE.search(text))


def _validated_number(
    name: str,
    value: object,
    low: float,
    high: float,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number")
    number = float(value)
    if not math.isfinite(number) or number < low or number > high:
        raise ValueError(f"{name} must be between {low:g} and {high:g}")
    return number


def _validated_retries(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("retries must be an integer")
    if value < 0 or value > 5:
        raise ValueError("retries must be between 0 and 5")
    return value


def _validated_model(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("model must be a string")
    if _has_control_chars(value):
        raise ValueError("model must not contain control characters")
    model = value.strip()
    if not model or len(model) > 128:
        raise ValueError("model must be between 1 and 128 characters")
    return model


def _validated_version(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("anthropic_version must be a string")
    if _has_control_chars(value):
        raise ValueError("anthropic_version must not contain control characters")
    version = value.strip()
    if not version:
        raise ValueError("anthropic_version must not be empty")
    return version


def _validated_api_key(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        raw = value
    else:
        reveal = getattr(value, "reveal", None)
        if not callable(reveal):
            raise TypeError("api_key must be a string or expose reveal()")
        raw = reveal()
        if raw is None:
            return ""
        if not isinstance(raw, str):
            raise TypeError("api_key reveal() must return a string")
    if _has_control_chars(raw):
        raise ValueError("API key must not contain control characters")
    return raw.strip(" ")


def normalize_base_url(url: str, *, allow_insecure_loopback: bool = False) -> str:
    """Validate and normalize a provider base URL to the messages endpoint.

    Trailing spaces and slashes are removed. A path ending in ``/v1`` gets
    ``/messages`` appended; a path ending in ``/v1/messages`` is kept as is;
    any other path gets ``/v1/messages`` appended. Userinfo, query strings and
    fragments are rejected. HTTPS is required except for explicit loopback HTTP
    URLs when ``allow_insecure_loopback=True`` is passed by a test.
    """
    if not isinstance(url, str):
        raise ValueError("base_url must be a string")
    if any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for ch in url):
        raise ValueError("base_url must not contain control characters")
    raw = url.strip()
    if not raw:
        raise ValueError("base_url must not be empty")
    if len(raw) > 8192:
        raise ValueError("base_url is too long")
    if any(ch.isspace() for ch in raw):
        raise ValueError("base_url must not contain whitespace")
    if "\\" in raw:
        raise ValueError("base_url must not contain backslashes")
    if "?" in raw:
        raise ValueError("base_url must not contain a query string")
    if "#" in raw:
        raise ValueError("base_url must not contain a fragment")
    try:
        parts = urllib.parse.urlsplit(raw)
    except ValueError:
        raise ValueError("base_url is malformed") from None
    if "@" in parts.netloc or parts.username is not None or parts.password is not None:
        raise ValueError("base_url must not include userinfo")
    if not parts.netloc:
        raise ValueError("base_url must include a host")
    try:
        port = parts.port
    except ValueError:
        raise ValueError("base_url port is invalid") from None
    if parts.netloc.endswith(":"):
        raise ValueError("base_url port is invalid")
    hostname = parts.hostname
    if not hostname:
        raise ValueError("base_url must include a host")
    scheme = (parts.scheme or "").lower()
    if scheme == "http":
        if allow_insecure_loopback is not True:
            raise ValueError("base_url must use https://")
        if hostname.lower() not in _LOOPBACK_HOSTS:
            raise ValueError(
                "insecure loopback URLs may only target 127.0.0.1, localhost or [::1]"
            )
        if port is None or port < 1 or port > 65535:
            raise ValueError("loopback base_url must include an explicit valid port")
        if ":" in parts.netloc and not parts.netloc.startswith("["):
            if parts.netloc.count(":") != 1:
                raise ValueError("base_url authority is malformed")
    elif scheme != "https":
        raise ValueError("base_url must use https:// or an allowed loopback http:// URL")

    if port is not None and (port < 1 or port > 65535):
        raise ValueError("base_url port is invalid")
    host = hostname.lower()
    host_part = f"[{host}]" if ":" in host else host
    netloc = host_part if port is None else f"{host_part}:{port}"

    path = parts.path or ""
    if path and not path.startswith("/"):
        raise ValueError("base_url path is malformed")
    path = path.rstrip("/")
    if path.endswith("/v1/messages"):
        endpoint_path = path
    elif path.endswith("/v1"):
        endpoint_path = path + "/messages"
    else:
        endpoint_path = path + "/v1/messages"
    return f"{scheme}://{netloc}{endpoint_path}"


# ---------------------------------------------------------------------------
# Sanitization helpers


def _fallback_redact(text: str, secret: str | None) -> str:
    result = text
    if isinstance(secret, str) and secret:
        result = result.replace(secret, "[redacted]")
    result = re.sub(
        r"(?i)\b(authorization|proxy-authorization|x-api-key|api_key|api-key)\b"
        r"(\s*[:=]\s*)([^\r\n]+)",
        lambda match: f"{match.group(1)}{match.group(2)}[redacted]",
        result,
    )
    result = re.sub(
        r'(?i)("?(?:api[_-]?key|authorization|x-api-key)"?\s*[:=]\s*")([^"]*)(")',
        lambda match: f"{match.group(1)}[redacted]{match.group(3)}",
        result,
    )
    result = re.sub(
        r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+",
        "Bearer [redacted]",
        result,
    )
    return result


def _redact(text: str, secret: str | None) -> str:
    try:
        from core.logging import redact_secret as core_redact_secret
    except Exception:
        return _fallback_redact(text, secret)
    try:
        redacted = core_redact_secret(text, secret or None)
    except Exception:
        return _fallback_redact(text, secret)
    if not isinstance(redacted, str):
        return _fallback_redact(text, secret)
    return redacted


def _sanitize(text: object, secret: str | None = "", max_len: int = 500) -> str:
    if text is None:
        return ""
    if not isinstance(text, str):
        text = str(text)
    try:
        redacted = _redact(text, secret)
    except Exception:
        redacted = _fallback_redact(text, secret)
    try:
        cleaned = sanitize_untrusted(redacted, max_len=max_len)
    except Exception:
        cleaned = redacted
        cleaned = " ".join(cleaned.split())
        if len(cleaned) > max_len:
            cleaned = cleaned[:max_len]
    try:
        cleaned = _redact(cleaned, secret)
    except Exception:
        pass
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len]
    return cleaned


class AnthropicError(Exception):
    """Sanitized error raised for LLM transport, API and protocol failures."""

    def __init__(
        self,
        status: Optional[int],
        message: str,
        retryable: bool,
        *,
        hint: str = "",
        code: str = "api_error",
    ) -> None:
        self.status = status
        self.message = _sanitize(message, "", 500) or "LLM request failed"
        self.retryable = bool(retryable)
        self.hint = _sanitize(hint, "", 300) if hint else ""
        self.code = code or "api_error"
        super().__init__(self.message)


# ---------------------------------------------------------------------------
# URL / header / response helpers


def _get_header(headers: object, name: str) -> Optional[str]:
    if headers is None:
        return None
    target = name.lower()

    def _convert(value: object) -> Optional[str]:
        if value is None:
            return None
        if isinstance(value, bytes):
            return value.decode("latin-1", errors="replace")
        if isinstance(value, (list, tuple)):
            if not value:
                return None
            return _convert(value[0])
        return str(value)

    if isinstance(headers, (list, tuple)):
        for item in headers:
            if isinstance(item, (list, tuple)) and len(item) == 2:
                key, value = item
                if isinstance(key, str) and key.lower() == target:
                    return _convert(value)
        return None

    items = getattr(headers, "items", None)
    if callable(items):
        try:
            for key, value in items():
                if isinstance(key, str) and key.lower() == target:
                    return _convert(value)
        except Exception:
            pass
    getter = getattr(headers, "get", None)
    if callable(getter):
        for candidate in (name, name.lower(), target, target.capitalize(), name.upper()):
            try:
                value = getter(candidate)
            except Exception:
                value = None
            if value is not None:
                return _convert(value)
    return None


def _response_status(response: object) -> Optional[int]:
    status = getattr(response, "status", None)
    if status is None:
        getcode = getattr(response, "getcode", None)
        if callable(getcode):
            try:
                status = getcode()
            except Exception:
                status = None
    if status is None:
        status = getattr(response, "code", None)
    if isinstance(status, bool):
        return None
    if status is None:
        return None
    try:
        return int(status)
    except (TypeError, ValueError):
        return None


def _response_headers(response: object) -> object:
    headers = getattr(response, "headers", None)
    if headers is None:
        headers = getattr(response, "hdrs", None)
    if headers is None:
        headers = getattr(response, "msg", None)
    return headers


def _close_response(response: object) -> None:
    if response is None:
        return
    close = getattr(response, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


def _select_reader(response: object) -> Optional[Callable[[int], Any]]:
    read1 = getattr(response, "read1", None)
    if callable(read1):
        return read1
    read = getattr(response, "read", None)
    if callable(read):
        return read
    readline = getattr(response, "readline", None)
    if callable(readline):
        return readline
    return None


def _maybe_set_socket_timeout(response: object, timeout: float) -> None:
    timeout = max(0.001, float(timeout))
    fp = getattr(response, "fp", None)
    candidates = []
    if fp is not None:
        candidates.append(fp)
        raw = getattr(fp, "raw", None)
        if raw is not None:
            candidates.append(raw)
            sock = getattr(raw, "_sock", None)
            if sock is not None:
                candidates.append(sock)
        sock = getattr(fp, "_sock", None)
        if sock is not None:
            candidates.append(sock)
    for candidate in candidates:
        setter = getattr(candidate, "settimeout", None)
        if callable(setter):
            try:
                setter(timeout)
                return
            except Exception:
                continue


def _is_timeout_exception(exc: BaseException) -> bool:
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return True
    if isinstance(exc, urllib.error.URLError):
        reason = exc.reason
        if isinstance(reason, (TimeoutError, socket.timeout)):
            return True
        if isinstance(reason, str) and "timed out" in reason.lower():
            return True
    try:
        if "timed out" in str(exc).lower():
            return True
    except Exception:
        pass
    return False


def _parse_retry_after(value: object) -> Optional[float]:
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    try:
        seconds = float(raw)
    except ValueError:
        seconds = None
    if seconds is not None:
        if not math.isfinite(seconds) or seconds < 0:
            return None
        return min(seconds, _RETRY_AFTER_MAX_S)
    try:
        parsed = email.utils.parsedate_to_datetime(raw)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    delta = (parsed - datetime.now(timezone.utc)).total_seconds()
    if delta < 0:
        return 0.0
    return min(delta, _RETRY_AFTER_MAX_S)


def _backoff_delay(attempt_index: int) -> float:
    base = min(_BACKOFF_MAX_S, _BACKOFF_BASE_S * (2 ** attempt_index))
    jittered = base * random.uniform(1.0, 1.25)
    return min(_BACKOFF_MAX_S, jittered)


def _detection_keywords(text: object) -> str:
    """Keep only fallback capability keywords, never raw provider text."""
    lowered = str(text).lower() if text is not None else ""
    found = [
        token
        for token in ("stream", "thinking", "output_config", "effort")
        if token in lowered
    ]
    return " ".join(found)


def _extract_error_fields(
    obj: object,
) -> tuple[Optional[str], Optional[str], Optional[str], Optional[str]]:
    message = None
    err_type = None
    param = None
    code = None
    if isinstance(obj, dict):
        err = obj.get("error")
        if isinstance(err, dict):
            if isinstance(err.get("message"), str):
                message = err["message"]
            if isinstance(err.get("type"), str):
                err_type = err["type"]
            if isinstance(err.get("param"), str):
                param = err["param"]
            raw_code = err.get("code")
            if isinstance(raw_code, str):
                code = raw_code
            elif isinstance(raw_code, (int, float)) and not isinstance(raw_code, bool):
                code = str(raw_code)
        elif isinstance(err, str):
            message = err
        if message is None and isinstance(obj.get("message"), str):
            message = obj["message"]
        if err_type is None:
            raw_type = obj.get("type")
            if isinstance(raw_type, str) and raw_type != "error":
                err_type = raw_type
        if code is None:
            raw_code = obj.get("code")
            if isinstance(raw_code, str):
                code = raw_code
            elif isinstance(raw_code, (int, float)) and not isinstance(raw_code, bool):
                code = str(raw_code)
        if param is None and isinstance(obj.get("param"), str):
            param = obj["param"]
    return message, err_type, param, code


def _error_metadata_for_status(status: int) -> tuple[str, str, str]:
    if 300 <= status < 400:
        return (
            "redirect",
            "Set llm.base_url to the final endpoint URL so it does not redirect.",
            "The endpoint must not redirect",
        )
    if status == 400:
        return (
            "invalid_request",
            "Check the request parameters and model configuration.",
            "The provider rejected the request",
        )
    if status == 401:
        return (
            "authentication",
            "Check the API key in llm.api_key_env or .env.",
            "Authentication failed",
        )
    if status == 403:
        return (
            "permission",
            "Use an API key that has permission for this model and endpoint.",
            "Permission denied by the provider",
        )
    if status == 404:
        return (
            "config",
            "Check llm.model and llm.base_url.",
            "The provider could not find the requested model or endpoint",
        )
    if status == 408:
        return (
            "timeout",
            "Check network connectivity and try again.",
            "The provider timed out the request",
        )
    if status == 409:
        return (
            "conflict",
            "Retry the request.",
            "The provider reported a request conflict",
        )
    if status == 413:
        return (
            "payload_too_large",
            "Shorten the conversation or tool output and try again.",
            "The request payload is too large for the provider",
        )
    if status == 422:
        return (
            "invalid_request",
            "Check the request parameters and omit unsupported optional fields.",
            "The provider could not process the request parameters",
        )
    if status == 429:
        return (
            "rate_limit",
            "Wait briefly and try again, or reduce the request rate.",
            "The provider rate-limited the request",
        )
    if 500 <= status <= 599:
        return (
            "server_error",
            "The provider is temporarily unavailable; try again later.",
            "The provider returned a server error",
        )
    if 400 <= status <= 499:
        return (
            "invalid_request",
            "Check the request and provider configuration.",
            f"The provider rejected the request (HTTP {status})",
        )
    return (
        "api_error",
        "Check the provider endpoint and configuration.",
        f"The provider returned HTTP {status}",
    )


_TYPE_METADATA = {
    "overloaded_error": (
        "overloaded",
        True,
        "The provider is temporarily overloaded; try again later.",
    ),
    "rate_limit_error": (
        "rate_limit",
        True,
        "Wait briefly and try again, or reduce the request rate.",
    ),
    "api_error": (
        "api_error",
        True,
        "The provider reported an internal error; try again later.",
    ),
    "timeout_error": (
        "timeout",
        True,
        "Check network connectivity and try again.",
    ),
    "authentication_error": (
        "authentication",
        False,
        "Check the API key in llm.api_key_env or .env.",
    ),
    "permission_error": (
        "permission",
        False,
        "Use an API key that has permission for this model and endpoint.",
    ),
    "invalid_request_error": (
        "invalid_request",
        False,
        "Check the request parameters and model configuration.",
    ),
    "not_found_error": (
        "config",
        False,
        "Check llm.model and llm.base_url.",
    ),
    "request_too_large": (
        "payload_too_large",
        False,
        "Shorten the conversation or tool output and try again.",
    ),
}


class _RejectRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Redirect handler that refuses every redirect without following it."""

    def redirect_request(  # type: ignore[override]
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> Optional[urllib.request.Request]:
        status = code if isinstance(code, int) and not isinstance(code, bool) else None
        raise AnthropicError(
            status,
            "The LLM endpoint returned a redirect; redirects are not allowed",
            False,
            hint="Set llm.base_url to the final endpoint URL so it does not redirect.",
            code="redirect",
        )


def _build_default_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_RejectRedirectHandler())


def _invoke_with_timeout(
    function: Callable[..., Any],
    request: urllib.request.Request,
    timeout: float,
) -> Any:
    try:
        return function(request, timeout=timeout)
    except TypeError as exc:
        message = str(exc)
        if "timeout" in message and (
            "keyword" in message or "argument" in message or "positional" in message
        ):
            return function(request)
        raise


# ---------------------------------------------------------------------------
# SSE parser


class _SSEParser:
    def __init__(
        self,
        client: "AnthropicCompatibleClient",
        cancel: object | None,
        emit: object | None,
    ) -> None:
        self.client = client
        self.cancel = cancel
        self.emit = emit
        self.buffer = bytearray()
        self._event_name: Optional[str] = None
        self._data_parts: list[str] = []
        self._data_bytes = 0
        self._first_line = True
        self.started = False
        self.has_content = False
        self.stopped = False
        self.message_id: Optional[str] = None
        self.model: Optional[str] = None
        self.usage: dict[str, Any] = {}
        self.stop_reason: Optional[str] = None
        self.stop_sequence: Optional[str] = None
        self.blocks: dict[int, dict[str, Any]] = {}
        self.states: dict[int, dict[str, Any]] = {}

    def feed(self, chunk: bytes) -> None:
        if self.stopped:
            return
        self.buffer.extend(chunk)
        while not self.stopped:
            newline = self.buffer.find(b"\n")
            if newline < 0:
                if len(self.buffer) > MAX_SSE_LINE_BYTES:
                    raise self.client._protocol_error("SSE line exceeds the size limit")
                break
            line_bytes = bytes(self.buffer[:newline])
            del self.buffer[: newline + 1]
            if len(line_bytes) > MAX_SSE_LINE_BYTES:
                raise self.client._protocol_error("SSE line exceeds the size limit")
            if line_bytes.endswith(b"\r"):
                line_bytes = line_bytes[:-1]
            self._process_line_bytes(line_bytes)

    def eof(self) -> None:
        if self.stopped:
            return
        if self.buffer:
            line_bytes = bytes(self.buffer)
            self.buffer.clear()
            if len(line_bytes) > MAX_SSE_LINE_BYTES:
                raise self.client._protocol_error("SSE line exceeds the size limit")
            if line_bytes.endswith(b"\r"):
                line_bytes = line_bytes[:-1]
            if line_bytes:
                self._process_line_bytes(line_bytes)
        if not self.stopped and self._data_parts:
            self._dispatch()

    def finish(self) -> dict[str, Any]:
        if not self.stopped and self.stop_reason is None:
            raise self.client._protocol_error(
                "The provider stream ended before completion"
            )
        content = [self.blocks[index] for index in sorted(self.blocks)]
        return {
            "role": "assistant",
            "content": content,
            "stop_reason": self.stop_reason,
            "stop_sequence": self.stop_sequence,
            "usage": copy.deepcopy(self.usage),
        }

    def _process_line_bytes(self, line_bytes: bytes) -> None:
        self.client._check_cancel(self.cancel)
        try:
            line = line_bytes.decode("utf-8")
        except UnicodeDecodeError:
            raise self.client._protocol_error("SSE stream is not valid UTF-8") from None
        if self._first_line:
            self._first_line = False
            if line.startswith("\ufeff"):
                line = line[1:]
        if line == "":
            self._dispatch()
            return
        if line.startswith(":"):
            return
        if ":" in line:
            field, value = line.split(":", 1)
            if value.startswith(" "):
                value = value[1:]
        else:
            field, value = line, ""
        if field == "event":
            self._event_name = value or None
        elif field == "data":
            self._data_parts.append(value)
            self._data_bytes += len(value.encode("utf-8"))
            if self._data_bytes > MAX_SSE_EVENT_BYTES:
                raise self.client._protocol_error("SSE event exceeds the size limit")

    def _dispatch(self) -> None:
        event_name = self._event_name or "message"
        parts = self._data_parts
        self._event_name = None
        self._data_parts = []
        self._data_bytes = 0
        if not parts:
            return
        if event_name == "ping":
            return
        self.client._check_cancel(self.cancel)
        data_text = "\n".join(parts)
        if not data_text.strip():
            return
        if event_name == "error":
            self._handle_event_error(data_text)
            return
        known = {
            "message",
            "message_start",
            "content_block_start",
            "content_block_delta",
            "content_block_stop",
            "message_delta",
            "message_stop",
        }
        if event_name not in known:
            return
        try:
            payload = json.loads(data_text)
        except Exception:
            raise self.client._protocol_error("SSE event contains invalid JSON") from None
        if not isinstance(payload, dict):
            raise self.client._protocol_error("SSE event payload is not a JSON object")
        payload_type = payload.get("type")
        if isinstance(payload_type, str) and payload_type:
            event_type = payload_type
        elif event_name != "message":
            event_type = event_name
        else:
            return
        if event_type == "ping":
            return
        if event_type == "error":
            self._handle_event_error_object(payload)
            return
        if event_type == "message_start":
            self._on_message_start(payload)
        elif event_type == "content_block_start":
            self._on_content_block_start(payload)
        elif event_type == "content_block_delta":
            self._on_content_block_delta(payload)
        elif event_type == "content_block_stop":
            self._on_content_block_stop(payload)
        elif event_type == "message_delta":
            self._on_message_delta(payload)
        elif event_type == "message_stop":
            self._on_message_stop(payload)
        # Unknown event types are ignored tolerantly.

    def _handle_event_error(self, data_text: str) -> None:
        parsed: object = None
        try:
            parsed = json.loads(data_text)
        except Exception:
            parsed = None
        if isinstance(parsed, dict):
            error = self.client._provider_error_from_obj(
                parsed, status=None, stream_error=True
            )
        else:
            error = self.client._provider_error_from_obj(
                None, status=None, stream_error=True
            )
        self._mark_stream_error(error)
        raise error

    def _handle_event_error_object(self, payload: dict[str, Any]) -> None:
        error = self.client._provider_error_from_obj(
            payload, status=None, stream_error=True
        )
        self._mark_stream_error(error)
        raise error

    def _mark_stream_error(self, error: AnthropicError) -> None:
        partial = self.started or self.has_content
        error._partial = partial
        if partial:
            error.retryable = False

    def _on_message_start(self, payload: dict[str, Any]) -> None:
        if self.started:
            raise self.client._protocol_error("Duplicate message_start event")
        message = payload.get("message")
        if not isinstance(message, dict):
            raise self.client._protocol_error("message_start is missing the message")
        usage = message.get("usage")
        if usage is None:
            usage_dict: dict[str, Any] = {}
        elif isinstance(usage, dict):
            usage_dict = copy.deepcopy(usage)
        else:
            raise self.client._protocol_error("message_start usage is invalid")
        self.started = True
        message_id = message.get("id")
        if isinstance(message_id, str):
            self.message_id = message_id
        model = message.get("model")
        if isinstance(model, str):
            self.model = model
        self.usage = usage_dict
        self.blocks = {}
        self.states = {}

    def _require_index(self, value: object) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise self.client._protocol_error("Content block index is invalid")
        return value

    def _on_content_block_start(self, payload: dict[str, Any]) -> None:
        index = self._require_index(payload.get("index"))
        if index in self.blocks:
            raise self.client._protocol_error("Duplicate content block index")
        block = payload.get("content_block")
        if not isinstance(block, dict):
            raise self.client._protocol_error("content_block_start is missing a block")
        raw = copy.deepcopy(block)
        block_type = raw.get("type")
        if not isinstance(block_type, str) or not block_type:
            raise self.client._protocol_error("Content block is missing a type")
        if block_type == "tool_use":
            if not isinstance(raw.get("id"), str) or not raw.get("id"):
                raise self.client._protocol_error("tool_use block is missing an id")
            if not isinstance(raw.get("name"), str) or not raw.get("name"):
                raise self.client._protocol_error("tool_use block is missing a name")
            if "input" in raw and not isinstance(raw["input"], dict):
                raise self.client._protocol_error(
                    "tool_use input must be a JSON object"
                )
        self.blocks[index] = raw
        self.states[index] = {"tool_json": "", "has_delta": False, "closed": False}
        self.has_content = True
        if block_type == "tool_use":
            self.client._emit_event(
                self.emit,
                "llm_progress",
                {"phase": "tool_use", "name": raw["name"]},
            )

    def _on_content_block_delta(self, payload: dict[str, Any]) -> None:
        index = self._require_index(payload.get("index"))
        block = self.blocks.get(index)
        if block is None:
            raise self.client._protocol_error("Delta references an unknown content block")
        delta = payload.get("delta")
        if not isinstance(delta, dict):
            raise self.client._protocol_error("content_block_delta is missing the delta")
        delta_type = delta.get("type")
        if delta_type == "text_delta":
            text = delta.get("text")
            if not isinstance(text, str):
                raise self.client._protocol_error("text_delta is missing text")
            existing = block.get("text", "")
            if not isinstance(existing, str):
                raise self.client._protocol_error("text block has invalid text")
            block["text"] = existing + text
            self.client._emit_event(self.emit, "llm_text", {"text": text})
        elif delta_type == "thinking_delta":
            thinking = delta.get("thinking")
            if not isinstance(thinking, str):
                raise self.client._protocol_error("thinking_delta is missing thinking")
            existing = block.get("thinking", "")
            if not isinstance(existing, str):
                raise self.client._protocol_error("thinking block has invalid thinking")
            block["thinking"] = existing + thinking
            self.client._emit_event(self.emit, "llm_thinking", {"text": thinking})
        elif delta_type == "signature_delta":
            signature = delta.get("signature")
            if not isinstance(signature, str):
                raise self.client._protocol_error("signature_delta is missing signature")
            existing = block.get("signature", "")
            if not isinstance(existing, str):
                raise self.client._protocol_error("Block has invalid signature")
            block["signature"] = existing + signature
        elif delta_type == "input_json_delta":
            partial = delta.get("partial_json")
            if not isinstance(partial, str):
                raise self.client._protocol_error(
                    "input_json_delta is missing partial_json"
                )
            state = self.states[index]
            state["tool_json"] += partial
            state["has_delta"] = True
        # Unknown delta types are ignored tolerantly.

    def _on_content_block_stop(self, payload: dict[str, Any]) -> None:
        index = self._require_index(payload.get("index"))
        block = self.blocks.get(index)
        if block is None:
            raise self.client._protocol_error("Stop references an unknown content block")
        state = self.states[index]
        if block.get("type") == "tool_use":
            if state["has_delta"]:
                raw_json = state["tool_json"]
                try:
                    parsed = json.loads(raw_json)
                except Exception:
                    raise self.client._protocol_error(
                        "tool_use input is not valid JSON"
                    ) from None
                if not isinstance(parsed, dict):
                    raise self.client._protocol_error(
                        "tool_use input must be a JSON object"
                    )
                block["input"] = parsed
            else:
                if "input" in block:
                    if not isinstance(block["input"], dict):
                        raise self.client._protocol_error(
                            "tool_use input must be a JSON object"
                        )
                else:
                    block["input"] = {}
        state["closed"] = True

    def _on_message_delta(self, payload: dict[str, Any]) -> None:
        delta = payload.get("delta")
        if delta is None:
            delta_dict: dict[str, Any] = {}
        elif isinstance(delta, dict):
            delta_dict = delta
        else:
            raise self.client._protocol_error("message_delta delta is invalid")
        if "stop_reason" in delta_dict:
            value = delta_dict.get("stop_reason")
            if value is not None and not isinstance(value, str):
                raise self.client._protocol_error("stop_reason is invalid")
            if value is not None:
                self.stop_reason = value
        elif "stop_reason" in payload:
            value = payload.get("stop_reason")
            if value is not None and not isinstance(value, str):
                raise self.client._protocol_error("stop_reason is invalid")
            if value is not None:
                self.stop_reason = value
        if "stop_sequence" in delta_dict:
            value = delta_dict.get("stop_sequence")
            if value is not None and not isinstance(value, str):
                raise self.client._protocol_error("stop_sequence is invalid")
            self.stop_sequence = value
        elif "stop_sequence" in payload:
            value = payload.get("stop_sequence")
            if value is not None and not isinstance(value, str):
                raise self.client._protocol_error("stop_sequence is invalid")
            self.stop_sequence = value
        usage = payload.get("usage")
        if usage is not None:
            if not isinstance(usage, dict):
                raise self.client._protocol_error("message_delta usage is invalid")
            self.usage.update(copy.deepcopy(usage))

    def _on_message_stop(self, payload: dict[str, Any]) -> None:
        self.stopped = True


# ---------------------------------------------------------------------------
# Response reader


class _ResponseReader:
    def __init__(
        self,
        client: "AnthropicCompatibleClient",
        response: object,
        cancel: object | None,
        deadline: float,
        max_total: Optional[int],
        partial_check: Optional[Callable[[], bool]] = None,
    ) -> None:
        self.client = client
        self.response = response
        self.cancel = cancel
        self.deadline = deadline
        self.max_total = max_total
        self.partial_check = partial_check or (lambda: False)
        self.reader = _select_reader(response)
        self.total = 0

    def _partial(self) -> bool:
        try:
            return bool(self.partial_check())
        except Exception:
            return False

    def read_chunk(self) -> bytes:
        client = self.client
        client._check_cancel(self.cancel)
        now = time.monotonic()
        if now >= self.deadline:
            raise client._timeout_error(partial=self._partial())
        remaining = self.deadline - now
        timeout = min(client.read_timeout_s, remaining)
        if timeout <= 0:
            raise client._timeout_error(partial=self._partial())
        _maybe_set_socket_timeout(self.response, timeout)
        if self.reader is None:
            raise client._protocol_error("The provider response is not readable")
        start = time.monotonic()
        try:
            chunk = self.reader(READ_CHUNK_BYTES)
        except OperationCancelled:
            raise
        except AnthropicError:
            raise
        except (TimeoutError, socket.timeout) as exc:
            raise client._network_error(exc, partial=self._partial()) from None
        except (OSError, http.client.HTTPException, ssl.SSLError) as exc:
            raise client._network_error(exc, partial=self._partial()) from None
        client._check_cancel(self.cancel)
        end = time.monotonic()
        if chunk is None:
            chunk = b""
        elif isinstance(chunk, str):
            chunk = chunk.encode("utf-8")
        elif isinstance(chunk, (bytearray, memoryview)):
            chunk = bytes(chunk)
        elif not isinstance(chunk, bytes):
            raise client._protocol_error(
                "The provider response returned an invalid chunk"
            )
        if end - start > timeout:
            raise client._timeout_error(partial=self._partial())
        if end >= self.deadline:
            raise client._timeout_error(partial=self._partial())
        if chunk:
            self.total += len(chunk)
            if self.max_total is not None and self.total > self.max_total:
                raise client._protocol_error(
                    "The provider response exceeds the size limit"
                )
        return chunk


# ---------------------------------------------------------------------------
# Client


class AnthropicCompatibleClient:
    """Minimal Anthropic Messages API client over urllib with SSE streaming."""

    def __init__(
        self,
        base_url: str,
        api_key: object,
        model: str,
        timeout_s: float = 60,
        read_timeout_s: float = 10,
        retries: int = 2,
        anthropic_version: str = DEFAULT_ANTHROPIC_VERSION,
        opener: object | None = None,
        sleeper: Callable[[float], object] = time.sleep,
    ) -> None:
        endpoint = normalize_base_url(base_url)
        self.base_url = endpoint
        self.endpoint = endpoint
        self._api_key = _validated_api_key(api_key)
        self.model = _validated_model(model)
        self.timeout_s = _validated_number("timeout_s", timeout_s, 1, 300)
        self.read_timeout_s = _validated_number("read_timeout_s", read_timeout_s, 5, 20)
        self.retries = _validated_retries(retries)
        self.anthropic_version = _validated_version(anthropic_version)
        if opener is None:
            self.opener: object = _build_default_opener()
        else:
            if not (
                callable(getattr(opener, "open", None)) or callable(opener)
            ):
                raise TypeError("opener must be callable or expose open()")
            self.opener = opener
        if not callable(sleeper):
            raise TypeError("sleeper must be callable")
        self.sleeper = sleeper
        self._capabilities: dict[str, dict[str, bool]] = {}

    def __repr__(self) -> str:
        return (
            f"AnthropicCompatibleClient(base_url={self.endpoint!r}, "
            f"model={self.model!r}, api_key=<redacted>)"
        )

    # -- validation / helpers -------------------------------------------------

    def _capability(self) -> dict[str, bool]:
        profile = self._capabilities.get(self.model)
        if profile is None:
            profile = {"optional": True, "stream": True}
            self._capabilities[self.model] = profile
        return profile

    def _require_key(self) -> str:
        if not self._api_key:
            raise AnthropicError(
                None,
                "API key is not configured",
                False,
                hint="Set the API key in llm.api_key_env, .env, or the configuration.",
                code="missing_api_key",
            )
        return self._api_key

    @staticmethod
    def _check_cancel(cancel: object | None) -> None:
        if cancel is None:
            return
        is_set = getattr(cancel, "is_set", None)
        if callable(is_set):
            try:
                cancelled = bool(is_set())
            except Exception:
                cancelled = False
            if cancelled:
                raise OperationCancelled("Operation cancelled")

    def _wait_with_cancel(self, delay: float, cancel: object | None) -> None:
        self._check_cancel(cancel)
        if delay > 0:
            wait = getattr(cancel, "wait", None) if cancel is not None else None
            if callable(wait):
                result = wait(delay)
                if result is True or result == 1:
                    raise OperationCancelled("Operation cancelled")
            else:
                self.sleeper(delay)
        self._check_cancel(cancel)

    def _sanitize_provider_message(self, text: object) -> str:
        return _sanitize(text, self._api_key, 500)

    def _protocol_error(self, message: str) -> AnthropicError:
        error = AnthropicError(
            None,
            message,
            False,
            hint="The provider returned an invalid or incomplete response.",
            code="protocol_error",
        )
        error._http_status = None  # type: ignore[attr-defined]
        error._detection_text = ""  # type: ignore[attr-defined]
        error._partial = False  # type: ignore[attr-defined]
        error._retry_after = None  # type: ignore[attr-defined]
        error._x_should_retry = True  # type: ignore[attr-defined]
        return error

    def _timeout_error(self, partial: bool) -> AnthropicError:
        error = AnthropicError(
            None,
            "LLM request timed out",
            not partial,
            hint="Check network connectivity and the provider status, then try again.",
            code="timeout",
        )
        error._http_status = None  # type: ignore[attr-defined]
        error._detection_text = ""  # type: ignore[attr-defined]
        error._partial = bool(partial)  # type: ignore[attr-defined]
        error._retry_after = None  # type: ignore[attr-defined]
        error._x_should_retry = True  # type: ignore[attr-defined]
        return error

    def _network_error(self, exc: BaseException, partial: bool) -> AnthropicError:
        is_timeout = _is_timeout_exception(exc)
        if is_timeout:
            message = "LLM request timed out"
            code = "timeout"
            hint = "Check network connectivity and the provider status, then try again."
        else:
            message = "Network error contacting the LLM endpoint"
            code = "network_error"
            hint = "Check network connectivity and llm.base_url."
        error = AnthropicError(
            None,
            message,
            not partial,
            hint=hint,
            code=code,
        )
        error._http_status = None  # type: ignore[attr-defined]
        error._detection_text = ""  # type: ignore[attr-defined]
        error._partial = bool(partial)  # type: ignore[attr-defined]
        error._retry_after = None  # type: ignore[attr-defined]
        error._x_should_retry = True  # type: ignore[attr-defined]
        return error

    def _redirect_error(self, status: int) -> AnthropicError:
        code, hint, default = _error_metadata_for_status(status)
        error = AnthropicError(status, default, False, hint=hint, code=code)
        error._http_status = status  # type: ignore[attr-defined]
        error._detection_text = ""  # type: ignore[attr-defined]
        error._partial = False  # type: ignore[attr-defined]
        error._retry_after = None  # type: ignore[attr-defined]
        error._x_should_retry = True  # type: ignore[attr-defined]
        return error

    def _status_error(
        self,
        status: int,
        headers: object,
        body_bytes: bytes,
    ) -> AnthropicError:
        raw = ""
        if body_bytes:
            try:
                raw = body_bytes.decode("utf-8", errors="replace")
            except Exception:
                raw = ""
        parsed: object = None
        if raw.strip():
            try:
                parsed = json.loads(raw)
            except Exception:
                parsed = None
        provider_msg, provider_type, param, provider_code = _extract_error_fields(parsed)
        code, hint, default_message = _error_metadata_for_status(status)
        safe_message = self._sanitize_provider_message(provider_msg) if provider_msg else ""
        if not safe_message:
            safe_message = default_message
        retryable = status in (408, 409, 429) or 500 <= status <= 599
        should_retry_header = _get_header(headers, "x-should-retry")
        if (
            should_retry_header is not None
            and str(should_retry_header).strip().lower() == "false"
        ):
            retryable = False
        detection_parts = [raw[:16384]]
        for part in (provider_msg, provider_type, param, provider_code):
            if part:
                detection_parts.append(part)
        detection_text = _detection_keywords(" ".join(detection_parts))
        error = AnthropicError(
            status,
            safe_message,
            retryable,
            hint=hint,
            code=code,
        )
        error._http_status = status  # type: ignore[attr-defined]
        error._detection_text = detection_text  # type: ignore[attr-defined]
        error._partial = False  # type: ignore[attr-defined]
        error._retry_after = _get_header(headers, "retry-after")  # type: ignore[attr-defined]
        error._x_should_retry = retryable  # type: ignore[attr-defined]
        return error

    def _provider_error_from_obj(
        self,
        obj: object,
        *,
        status: Optional[int],
        stream_error: bool = False,
    ) -> AnthropicError:
        provider_msg, provider_type, param, provider_code = _extract_error_fields(obj)
        mapped = _TYPE_METADATA.get(provider_type or "")
        if mapped is not None:
            code, _type_retryable, hint = mapped
        elif stream_error:
            code = "stream_error"
            hint = "The provider reported an error during streaming."
        else:
            code = "api_error"
            hint = "The provider returned an error."
        retryable = False
        default_message = (
            "The provider reported a stream error"
            if stream_error
            else "The provider returned an error"
        )
        safe_message = self._sanitize_provider_message(provider_msg) if provider_msg else ""
        if not safe_message:
            safe_message = default_message
        detection_parts = [part for part in (provider_msg, provider_type, param, provider_code) if part]
        error = AnthropicError(
            status,
            safe_message,
            retryable,
            hint=hint,
            code=code,
        )
        error._http_status = status  # type: ignore[attr-defined]
        error._detection_text = _detection_keywords(" ".join(detection_parts))  # type: ignore[attr-defined]
        error._partial = False  # type: ignore[attr-defined]
        error._retry_after = None  # type: ignore[attr-defined]
        error._x_should_retry = True  # type: ignore[attr-defined]
        return error

    def _emit_event(
        self,
        emit: object | None,
        stage: str,
        payload: dict[str, Any],
    ) -> None:
        if not callable(emit):
            return
        safe_payload = dict(payload)
        text = safe_payload.get("text")
        if isinstance(text, str) and self._api_key and self._api_key in text:
            safe_payload["text"] = text.replace(self._api_key, "[redacted]")
        try:
            emit(stage, safe_payload)
        except Exception:
            pass

    # -- request sending ------------------------------------------------------

    def _open(
        self,
        request: urllib.request.Request,
        timeout: float,
    ) -> object:
        opener = self.opener
        open_method = getattr(opener, "open", None)
        if callable(open_method):
            return _invoke_with_timeout(open_method, request, timeout)
        if callable(opener):
            return _invoke_with_timeout(opener, request, timeout)
        raise TypeError("opener must be callable or expose open()")

    def _read_error_body(
        self,
        response: object,
        deadline: float,
        cancel: object | None,
    ) -> bytes:
        reader = _ResponseReader(
            self,
            response,
            cancel,
            deadline,
            None,
            partial_check=None,
        )
        chunks: list[bytes] = []
        total = 0
        try:
            while total < ERROR_BODY_LIMIT:
                chunk = reader.read_chunk()
                if not chunk:
                    break
                take = chunk[: ERROR_BODY_LIMIT - total]
                chunks.append(take)
                total += len(take)
                if total >= ERROR_BODY_LIMIT:
                    break
        except OperationCancelled:
            raise
        except AnthropicError:
            pass
        except Exception:
            pass
        return b"".join(chunks)

    def _read_body_bounded(
        self,
        response: object,
        deadline: float,
        cancel: object | None,
        max_total: int,
        partial_check: Optional[Callable[[], bool]] = None,
    ) -> bytes:
        reader = _ResponseReader(
            self,
            response,
            cancel,
            deadline,
            max_total,
            partial_check=partial_check,
        )
        chunks: list[bytes] = []
        while True:
            self._check_cancel(cancel)
            chunk = reader.read_chunk()
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)

    def _consume_sse(
        self,
        response: object,
        parser: _SSEParser,
        deadline: float,
        cancel: object | None,
    ) -> dict[str, Any]:
        reader = _ResponseReader(
            self,
            response,
            cancel,
            deadline,
            MAX_RESPONSE_BYTES,
            partial_check=lambda: parser.started or parser.has_content,
        )
        while not parser.stopped:
            self._check_cancel(cancel)
            chunk = reader.read_chunk()
            if not chunk:
                parser.eof()
                break
            parser.feed(chunk)
            if parser.stopped:
                break
        return parser.finish()

    def _parse_flat_message(self, body: bytes) -> dict[str, Any]:
        try:
            text = body.decode("utf-8")
        except UnicodeDecodeError:
            raise self._protocol_error("The provider returned invalid UTF-8") from None
        try:
            obj = json.loads(text)
        except Exception:
            raise self._protocol_error("The provider returned invalid JSON") from None
        if not isinstance(obj, dict):
            raise self._protocol_error("The provider response is not a JSON object")
        if obj.get("type") == "error" or ("error" in obj and "content" not in obj):
            error = self._provider_error_from_obj(obj, status=None, stream_error=False)
            raise error
        content = obj.get("content")
        if not isinstance(content, list):
            raise self._protocol_error("The provider response has no content list")
        blocks: list[dict[str, Any]] = []
        for item in content:
            if not isinstance(item, dict):
                raise self._protocol_error("The provider returned an invalid content block")
            block = copy.deepcopy(item)
            block_type = block.get("type")
            if not isinstance(block_type, str) or not block_type:
                raise self._protocol_error("Content block is missing a type")
            if block_type == "tool_use":
                if "input" not in block:
                    block["input"] = {}
                if not isinstance(block["input"], dict):
                    raise self._protocol_error(
                        "The provider returned a tool_use input that is not a JSON object"
                    )
                if not isinstance(block.get("id"), str) or not block.get("id"):
                    raise self._protocol_error("tool_use block is missing an id")
                if not isinstance(block.get("name"), str) or not block.get("name"):
                    raise self._protocol_error("tool_use block is missing a name")
            blocks.append(block)
        stop_reason = obj.get("stop_reason")
        if stop_reason is not None and not isinstance(stop_reason, str):
            raise self._protocol_error("The provider returned an invalid stop_reason")
        stop_sequence = obj.get("stop_sequence")
        if stop_sequence is not None and not isinstance(stop_sequence, str):
            raise self._protocol_error("The provider returned an invalid stop_sequence")
        usage = obj.get("usage")
        if usage is None:
            usage_dict: dict[str, Any] = {}
        elif isinstance(usage, dict):
            usage_dict = copy.deepcopy(usage)
        else:
            raise self._protocol_error("The provider returned invalid usage")
        return {
            "role": "assistant",
            "content": blocks,
            "stop_reason": stop_reason,
            "stop_sequence": stop_sequence,
            "usage": usage_dict,
        }

    def _perform_http(
        self,
        body: dict[str, Any],
        cancel: object | None,
        emit: object | None,
    ) -> dict[str, Any]:
        key = self._require_key()
        try:
            payload = json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (TypeError, ValueError):
            raise ValueError("Request body is not JSON serializable") from None
        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            "User-Agent": USER_AGENT,
            "x-api-key": key,
            "Authorization": f"Bearer {key}",
            "anthropic-version": self.anthropic_version,
        }
        request = urllib.request.Request(
            self.endpoint,
            data=payload,
            headers=headers,
            method="POST",
        )
        deadline = time.monotonic() + self.timeout_s
        response: object | None = None
        try:
            self._check_cancel(cancel)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise self._timeout_error(partial=False)
            timeout = min(self.read_timeout_s, remaining)
            try:
                response = self._open(request, timeout)
            except urllib.error.HTTPError as exc:
                response = exc
            except AnthropicError:
                raise
            except OperationCancelled:
                raise
            except (TimeoutError, socket.timeout) as exc:
                raise self._network_error(exc, partial=False) from None
            except urllib.error.URLError as exc:
                raise self._network_error(exc, partial=False) from None
            except (OSError, http.client.HTTPException, ssl.SSLError) as exc:
                raise self._network_error(exc, partial=False) from None
            self._check_cancel(cancel)
            if response is None:
                raise self._protocol_error("The provider returned no response")
            status = _response_status(response)
            if status is None:
                raise self._protocol_error("The provider response has no status code")
            if 300 <= status < 400:
                raise self._redirect_error(status)
            if not (200 <= status < 300):
                body_bytes = self._read_error_body(response, deadline, cancel)
                raise self._status_error(
                    status,
                    _response_headers(response),
                    body_bytes,
                )
            response_headers = _response_headers(response)
            content_type = _get_header(response_headers, "content-type") or ""
            if "application/json" in content_type.lower():
                data = self._read_body_bounded(
                    response,
                    deadline,
                    cancel,
                    MAX_RESPONSE_BYTES,
                    partial_check=lambda: False,
                )
                self._check_cancel(cancel)
                result = self._parse_flat_message(data)
                for block in result["content"]:
                    block_type = block.get("type")
                    if block_type == "text":
                        text = block.get("text")
                        if isinstance(text, str) and text:
                            self._emit_event(emit, "llm_text", {"text": text})
                    elif block_type == "thinking":
                        thinking = block.get("thinking")
                        if isinstance(thinking, str) and thinking:
                            self._emit_event(emit, "llm_thinking", {"text": thinking})
                    elif block_type == "tool_use":
                        name = block.get("name")
                        if isinstance(name, str):
                            self._emit_event(
                                emit,
                                "llm_progress",
                                {"phase": "tool_use", "name": name},
                            )
                return result
            parser = _SSEParser(self, cancel, emit)
            return self._consume_sse(response, parser, deadline, cancel)
        finally:
            _close_response(response)

    def _request_with_retries(
        self,
        system: object,
        messages: object,
        tools: object,
        max_tokens: int,
        thinking: Optional[str],
        effort: Optional[str],
        cancel: object | None,
        emit: object | None,
    ) -> dict[str, Any]:
        retry_index = 0
        fallback_count = 0
        while True:
            self._check_cancel(cancel)
            profile = self._capability()
            effective_thinking = thinking if profile.get("optional", True) else None
            effective_effort = effort if profile.get("optional", True) else None
            stream_flag = bool(profile.get("stream", True))
            body: dict[str, Any] = {
                "model": self.model,
                "max_tokens": max_tokens,
                "system": system,
                "messages": messages,
                "tools": tools,
                "tool_choice": {"type": "auto"},
                "stream": stream_flag,
            }
            if effective_thinking is not None:
                body["thinking"] = {"type": effective_thinking}
            if effective_effort is not None:
                body["output_config"] = {"effort": effective_effort}
            try:
                return self._perform_http(body, cancel, emit)
            except AnthropicError as exc:
                status = getattr(exc, "_http_status", exc.status)
                if status in (400, 422) and fallback_count < 4:
                    detection = str(getattr(exc, "_detection_text", "") or "").lower()
                    if (
                        profile.get("stream", True)
                        and stream_flag
                        and "stream" in detection
                    ):
                        profile["stream"] = False
                        fallback_count += 1
                        continue
                    optional_present = (
                        effective_thinking is not None or effective_effort is not None
                    )
                    mentions_optional = any(
                        token in detection
                        for token in ("thinking", "output_config", "effort")
                    )
                    if (
                        profile.get("optional", True)
                        and optional_present
                        and (mentions_optional or effective_thinking == "disabled")
                    ):
                        profile["optional"] = False
                        fallback_count += 1
                        continue
                    raise
                partial = bool(getattr(exc, "_partial", False))
                if exc.retryable and not partial and retry_index < self.retries:
                    retry_after_value = getattr(exc, "_retry_after", None)
                    delay = (
                        _parse_retry_after(retry_after_value)
                        if retry_after_value is not None
                        else None
                    )
                    if delay is None:
                        delay = _backoff_delay(retry_index)
                    retry_index += 1
                    self._wait_with_cancel(delay, cancel)
                    continue
                raise

    def create_message(
        self,
        system: object,
        messages: object,
        tools: object,
        max_tokens: int = 8192,
        thinking: Optional[str] = "adaptive",
        effort: Optional[str] = "low",
        *,
        cancel: object | None = None,
        emit: object | None = None,
    ) -> dict[str, Any]:
        if (
            isinstance(max_tokens, bool)
            or not isinstance(max_tokens, int)
            or max_tokens < 1024
            or max_tokens > 16384
        ):
            raise ValueError("max_tokens must be an integer between 1024 and 16384")
        if thinking is not None and thinking not in _ALLOWED_THINKING:
            raise ValueError("thinking must be None, 'adaptive' or 'disabled'")
        if effort is not None and effort not in _ALLOWED_EFFORT:
            raise ValueError(
                "effort must be None, 'low', 'medium', 'high', 'xhigh' or 'max'"
            )
        if not isinstance(messages, (list, tuple)):
            raise ValueError("messages must be a list")
        if not isinstance(tools, (list, tuple)):
            raise ValueError("tools must be a list")
        if not (
            system is None
            or isinstance(system, (str, list, tuple))
        ):
            raise ValueError("system must be a string or a list of content blocks")
        self._check_cancel(cancel)
        self._require_key()
        current_max_tokens = max_tokens
        max_tokens_retried = False
        pause_turn_retried = False
        while True:
            result = self._request_with_retries(
                system,
                messages,
                tools,
                current_max_tokens,
                thinking,
                effort,
                cancel,
                emit,
            )
            reason = result.get("stop_reason")
            if reason == "max_tokens":
                if not max_tokens_retried and current_max_tokens < 16384:
                    max_tokens_retried = True
                    current_max_tokens = min(current_max_tokens * 2, 16384)
                    continue
                return result
            if reason == "pause_turn":
                if not pause_turn_retried:
                    pause_turn_retried = True
                    continue
                raise AnthropicError(
                    None,
                    "The provider paused the turn twice without completing it",
                    False,
                    hint="Retry with a shorter or simpler request.",
                    code="protocol_error",
                )
            return result
