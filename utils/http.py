"""Safe HTTPS helpers built only on the Python standard library.

Every URL is validated before any connection is made: HTTPS only, an allowed
host, no userinfo/backslash/control characters/query/fragment, standard port
and no literal IP or loopback host. The keyword-only allow_insecure_loopback
switch exists solely as a test seam for local HTTP servers and is never read
from configuration, CLI arguments or environment variables.
"""

from __future__ import annotations

import http.client
import ipaddress
import json
import math
import random
import re
import ssl
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping as MappingABC
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Iterable, Mapping

from .text import sanitize_untrusted


USER_AGENT = "KnulliROM-Agent/1.0"

MAX_JSON_BODY_BYTES = 4 * 1024 * 1024
DEFAULT_ALLOWED_HOSTS = ("archive.org", "*.archive.org")

_BACKOFF_BASE_S = 0.5
_BACKOFF_MAX_S = 8.0
_RETRY_AFTER_MAX_S = 60.0

_RETRYABLE_STATUSES = frozenset({408, 409, 429})
_REDIRECT_CODES = frozenset({301, 302, 303, 307, 308})

_SENSITIVE_REQUEST_HEADERS = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "x-api-key",
        "api-key",
        "cookie",
        "x-auth-token",
        "x-access-token",
        "x-session-token",
        "x-csrf-token",
    }
)
_DROPPED_REDIRECT_HEADERS = frozenset(
    set(_SENSITIVE_REQUEST_HEADERS)
    | {"content-length", "content-type", "host", "transfer-encoding"}
)

_LOOPBACK_HTTP_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_LOCAL_HOSTNAMES = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "ip6-localhost",
        "ip6-loopback",
        "broadcasthost",
    }
)
_LEGACY_IPV4_RE = re.compile(
    r"(?:0x[0-9a-f]+|[0-9]+)(?:\.(?:0x[0-9a-f]+|[0-9]+))*", re.IGNORECASE
)

_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


class HttpError(Exception):
    """Safe, user-presentable HTTP error without raw headers or secrets."""

    def __init__(
        self,
        status: int | None,
        url: str | None,
        message: str,
        *,
        provider_error: bool = False,
    ) -> None:
        self.status = status
        self.url = sanitize_untrusted("" if url is None else str(url), max_len=1000)
        text = sanitize_untrusted(
            "" if message is None else str(message), max_len=500
        )
        if not text:
            text = (
                "request failed"
                if status is None
                else f"request failed with status {status}"
            )
        self.message = text
        self.provider_error = bool(provider_error)
        super().__init__(self._format())

    def _format(self) -> str:
        if self.status is None:
            if self.url:
                return f"{self.message} ({self.url})"
            return self.message
        if self.url:
            return f"HTTP {self.status}: {self.message} ({self.url})"
        return f"HTTP {self.status}: {self.message}"

    def __str__(self) -> str:
        return self._format()


@dataclass
class ProbeResult:
    """Outcome of an unauthenticated TLS + HEAD probe."""

    ok: bool
    status: int | None = None
    detail: str = ""


def _normalize_host(host: str) -> str | None:
    if not isinstance(host, str) or not host:
        return None
    for ch in host:
        code = ord(ch)
        if (
            ch.isspace()
            or code < 0x20
            or code == 0x7F
            or 0x80 <= code <= 0x9F
            or unicodedata.category(ch) in ("Cc", "Cf", "Cs")
        ):
            return None
    candidate = host
    if candidate.endswith("."):
        candidate = candidate[:-1]
    if not candidate or candidate.endswith("."):
        return None
    candidate = candidate.lower()
    if not candidate.isascii():
        try:
            candidate = candidate.encode("idna").decode("ascii")
        except (UnicodeError, ValueError):
            return None
    if not candidate or len(candidate) > 253:
        return None
    for label in candidate.split("."):
        if not label or not _LABEL_RE.match(label):
            return None
    return candidate


def _parse_allowed_pattern(pattern: object) -> tuple[str, str] | None:
    if not isinstance(pattern, str) or not pattern:
        return None
    if pattern.startswith("*."):
        if pattern.count("*") != 1:
            return None
        base = _normalize_host(pattern[2:])
        if base is None:
            return None
        return ("wildcard", base)
    if "*" in pattern:
        return None
    literal = _normalize_host(pattern)
    if literal is None:
        return None
    return ("literal", literal)


def host_allowed(host: str, allowed_hosts: Iterable[str]) -> bool:
    """Return True when host matches an allowlist literal or *.base wildcard."""
    normalized = _normalize_host(host) if isinstance(host, str) else None
    if normalized is None:
        return False
    if allowed_hosts is None:
        return False
    if isinstance(allowed_hosts, str):
        entries: Iterable[object] = (allowed_hosts,)
    else:
        try:
            entries = tuple(allowed_hosts)
        except TypeError:
            return False
    for pattern in entries:
        parsed = _parse_allowed_pattern(pattern)
        if parsed is None:
            continue
        kind, base = parsed
        if kind == "literal":
            if normalized == base:
                return True
            continue
        suffix = "." + base
        if normalized.endswith(suffix) and len(normalized) > len(suffix):
            prefix = normalized[: -len(suffix)]
            if prefix and not prefix.startswith(".") and not prefix.endswith("."):
                return True
    return False


def _materialize_allowed_hosts(value: object) -> object:
    if value is None or isinstance(value, str):
        return value
    try:
        return tuple(value)  # type: ignore[arg-type]
    except TypeError:
        return value


def _is_ip_literal(host: str) -> bool:
    candidate = host.strip("[]")
    if not candidate:
        return False
    try:
        ipaddress.ip_address(candidate)
        return True
    except ValueError:
        pass
    if ":" in candidate:
        return False
    if candidate.isdigit():
        return True
    return bool(_LEGACY_IPV4_RE.fullmatch(candidate))


def _is_local_hostname(host: str) -> bool:
    if host in _LOCAL_HOSTNAMES:
        return True
    return (
        host.endswith(".localhost")
        or host.endswith(".local")
        or host.endswith(".localdomain")
    )


def _safe_error(url: object, message: str, status: int | None = None) -> HttpError:
    url_text = url if isinstance(url, str) else ""
    return HttpError(status, url_text, message)


def _has_forbidden_url_char(url: str) -> bool:
    for ch in url:
        code = ord(ch)
        if ch == "\\":
            return True
        if ch.isspace():
            return True
        if code < 0x20 or code == 0x7F or 0x80 <= code <= 0x9F:
            return True
        if unicodedata.category(ch) in ("Cc", "Cf", "Cs"):
            return True
    return False


def _validate_url_internal(
    url: str,
    allowed_hosts: Iterable[str] | None,
    *,
    allow_insecure_loopback: bool = False,
    allow_query: bool = False,
    allow_any_public: bool = False,
) -> str:
    if not isinstance(url, str) or not url:
        raise _safe_error(url, "URL must be a non-empty string")
    if len(url) > 8192:
        raise _safe_error(url, "URL is too long")
    if _has_forbidden_url_char(url):
        raise _safe_error(url, "URL contains a forbidden control, whitespace or backslash")
    if "@" in url:
        raise _safe_error(url, "URL must not contain userinfo")
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        raise _safe_error(url, "URL is malformed") from None
    if parts.fragment or "#" in url:
        raise _safe_error(url, "URL must not contain a fragment")
    if not allow_query and (parts.query or "?" in url):
        raise _safe_error(url, "URL must not contain a query string")
    if not parts.netloc:
        raise _safe_error(url, "URL must include a host")
    try:
        port = parts.port
    except ValueError:
        raise _safe_error(url, "URL port is invalid") from None
    scheme = (parts.scheme or "").lower()
    hostname = parts.hostname
    if not hostname:
        raise _safe_error(url, "URL must include a host")

    if scheme == "http" and allow_insecure_loopback:
        loopback_host = hostname.lower()
        if loopback_host.endswith("."):
            loopback_host = loopback_host[:-1]
        if loopback_host not in _LOOPBACK_HTTP_HOSTS:
            raise _safe_error(
                url, "insecure loopback URLs may only target 127.0.0.1, localhost or [::1]"
            )
        if port is None or port < 1 or port > 65535:
            raise _safe_error(url, "loopback URL must include an explicit valid port")
        if ":" in parts.netloc and not parts.netloc.startswith("["):
            # Only a single host:port separator is allowed.
            if parts.netloc.count(":") != 1:
                raise _safe_error(url, "URL authority is malformed")
        host_out = f"[{loopback_host}]" if ":" in loopback_host else loopback_host
        path = parts.path or ""
        if path and not path.startswith("/"):
            raise _safe_error(url, "URL path is malformed")
        result = f"http://{host_out}:{port}{path}"
        if allow_query and parts.query:
            result += "?" + parts.query
        return result

    if scheme != "https":
        raise _safe_error(url, "only https URLs are allowed")

    if port is not None and port != 443:
        raise _safe_error(url, "URL port must be 443 or omitted")
    if _is_ip_literal(hostname):
        raise _safe_error(url, "literal IP addresses are not allowed")
    if ":" in parts.netloc and port is None:
        raise _safe_error(url, "URL authority is malformed")

    normalized_host = _normalize_host(hostname)
    if normalized_host is None:
        raise _safe_error(url, "URL host is invalid")
    if _is_local_hostname(normalized_host):
        raise _safe_error(url, "loopback or local hostnames are not allowed")
    if _is_ip_literal(normalized_host):
        raise _safe_error(url, "literal IP addresses are not allowed")

    if not allow_any_public:
        if allowed_hosts is None or not host_allowed(normalized_host, allowed_hosts):
            raise _safe_error(url, "URL host is not allowed")

    path = parts.path or ""
    result = f"https://{normalized_host}{path}"
    if allow_query and parts.query:
        result += "?" + parts.query
    return result


def validate_https_url(
    url: str,
    allowed_hosts: Iterable[str],
    *,
    allow_insecure_loopback: bool = False,
) -> str:
    """Validate and normalize an HTTPS URL against allowed_hosts.

    Raises HttpError when the URL is not acceptable. With
    allow_insecure_loopback=True only http://127.0.0.1:<port>,
    http://localhost:<port> and http://[::1]:<port> are additionally allowed.
    """
    return _validate_url_internal(
        url,
        allowed_hosts,
        allow_insecure_loopback=allow_insecure_loopback,
        allow_query=False,
        allow_any_public=False,
    )


def _redirect_error(
    req: urllib.request.Request,
    code: int,
    headers: object,
    fp: object,
    message: str,
) -> urllib.error.HTTPError:
    reason = sanitize_untrusted(message, max_len=300) or "redirect rejected"
    return urllib.error.HTTPError(
        req.full_url,
        code,
        f"Redirect rejected: {reason}",
        headers,  # type: ignore[arg-type]
        fp,  # type: ignore[arg-type]
    )


class SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Redirect handler that validates each hop before touching the network."""

    def __init__(
        self,
        allowed_hosts: Iterable[str] | str | None,
        max_redirects: int = 5,
        *,
        allow_insecure_loopback: bool = False,
    ) -> None:
        if isinstance(max_redirects, bool) or not isinstance(max_redirects, int) or max_redirects < 0:
            raise ValueError("max_redirects must be a non-negative integer")
        if isinstance(allowed_hosts, str):
            hosts: tuple[str, ...] = (allowed_hosts,)
        elif allowed_hosts is None:
            hosts = ()
        else:
            hosts = tuple(allowed_hosts)
        self.allowed_hosts = hosts
        self.max_redirects = max_redirects
        self.allow_insecure_loopback = bool(allow_insecure_loopback)
        # Keep base-class limits aligned as a second line of defence.
        self.max_redirections = max_redirects
        self.max_repeats = max_redirects + 1
        super().__init__()

    def redirect_request(  # type: ignore[override]
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        if code not in _REDIRECT_CODES:
            return None
        method = req.get_method()
        if method not in ("GET", "HEAD"):
            raise _redirect_error(
                req, code, headers, fp, f"redirects are not allowed for method {method}"
            )
        if not isinstance(newurl, str) or not newurl:
            raise _redirect_error(req, code, headers, fp, "missing redirect location")

        count = int(getattr(req, "_safe_redirect_count", 0))
        if count >= self.max_redirects:
            raise _redirect_error(req, code, headers, fp, "too many redirects")

        try:
            resolved = urllib.parse.urljoin(req.full_url, newurl)
        except ValueError:
            raise _redirect_error(req, code, headers, fp, "invalid redirect location") from None
        try:
            normalized = _validate_url_internal(
                resolved,
                self.allowed_hosts,
                allow_insecure_loopback=self.allow_insecure_loopback,
                allow_query=True,
                allow_any_public=False,
            )
        except HttpError as exc:
            raise _redirect_error(req, code, headers, fp, exc.message) from None

        seen = set(getattr(req, "_safe_redirect_seen", ()))
        if not seen:
            seen.add(req.full_url)
        if resolved in seen or normalized in seen:
            raise _redirect_error(req, code, headers, fp, "redirect loop detected")
        seen.add(resolved)
        seen.add(normalized)

        new_headers: dict[str, str] = {}
        for key, value in req.headers.items():
            if key.lower() in _DROPPED_REDIRECT_HEADERS:
                continue
            new_headers[key] = value
        new_method = "HEAD" if method == "HEAD" else "GET"
        new_request = urllib.request.Request(
            normalized,
            headers=new_headers,
            method=new_method,
            origin_req_host=req.origin_req_host,
            unverifiable=True,
        )
        new_request._safe_redirect_count = count + 1  # type: ignore[attr-defined]
        new_request._safe_redirect_seen = seen  # type: ignore[attr-defined]
        return new_request


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(  # type: ignore[override]
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        return None


def _build_opener(redirect_handler: urllib.request.BaseHandler) -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        redirect_handler,
    )


def _merge_headers(
    defaults: Mapping[str, str],
    extra: Mapping[str, str] | None,
    url: str,
) -> dict[str, str]:
    merged = dict(defaults)
    if extra is None:
        return merged
    try:
        items = extra.items()
    except AttributeError:
        raise _safe_error(url, "headers must be a mapping") from None
    for raw_key, raw_value in items:
        key = str(raw_key)
        value = str(raw_value)
        if not key or any(ch in "\r\n\x00" for ch in key):
            raise _safe_error(url, "invalid HTTP header name")
        if any(ch in "\r\n\x00" for ch in value):
            raise _safe_error(url, "invalid HTTP header value")
        for existing in [k for k in merged if k.lower() == key.lower()]:
            del merged[existing]
        merged[key] = value
    return merged


def _set_header(headers: dict[str, str], key: str, value: str) -> None:
    for existing in [k for k in headers if k.lower() == key.lower()]:
        del headers[existing]
    headers[key] = value


def _close_quietly(target: object) -> None:
    close = getattr(target, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


def _network_error_message(exc: BaseException) -> str:
    reason = getattr(exc, "reason", None)
    if reason is not None and not isinstance(reason, BaseException):
        raw = str(reason)
    elif isinstance(reason, BaseException):
        raw = str(reason) or reason.__class__.__name__
    else:
        raw = str(exc) or exc.__class__.__name__
    text = sanitize_untrusted(raw, max_len=300)
    return text or "network request failed"


def _open_with_timeout(
    opener: Any,
    request: urllib.request.Request,
    timeout: float | int,
    url: str,
) -> Any:
    try:
        return opener.open(request, timeout=timeout)
    except HttpError:
        raise
    except urllib.error.HTTPError:
        raise
    except urllib.error.URLError as exc:
        raise HttpError(None, url, _network_error_message(exc)) from None
    except (TimeoutError, OSError, http.client.HTTPException, ssl.SSLError, ValueError) as exc:
        raise HttpError(None, url, _network_error_message(exc)) from None


def open_stream(
    url: str,
    *,
    allowed_hosts: Iterable[str],
    headers: Mapping[str, str] | None = None,
    timeout_s: float | int = 20,
    max_redirects: int = 5,
    opener: Any = None,
    allow_insecure_loopback: bool = False,
) -> Any:
    """Open a validated stream; redirects are validated before each hop.

    The caller owns the returned response and must read it in bounded chunks
    and close it in a finally block.
    """
    hosts = _materialize_allowed_hosts(allowed_hosts)
    normalized = validate_https_url(
        url,
        hosts,  # type: ignore[arg-type]
        allow_insecure_loopback=allow_insecure_loopback,
    )
    merged = _merge_headers(
        {
            "User-Agent": USER_AGENT,
            "Accept-Encoding": "identity",
            "Connection": "close",
        },
        headers,
        normalized,
    )
    _set_header(merged, "Accept-Encoding", "identity")
    _set_header(merged, "Connection", "close")
    request = urllib.request.Request(normalized, headers=merged, method="GET")
    active_opener = opener
    if active_opener is None:
        handler = SafeRedirectHandler(
            hosts,  # type: ignore[arg-type]
            max_redirects=max_redirects,
            allow_insecure_loopback=allow_insecure_loopback,
        )
        active_opener = _build_opener(handler)
    return _open_with_timeout(active_opener, request, timeout_s, normalized)


def head(
    url: str,
    *,
    allowed_hosts: Iterable[str] | None = None,
    timeout: float | int = 4,
    opener: Any = None,
    allow_insecure_loopback: bool = False,
) -> tuple[int, dict[str, str]]:
    """Send an unauthenticated HEAD request and return (status, headers).

    Redirects are not followed. HTTP 3xx/4xx/5xx responses are returned
    normally instead of raising; network and validation failures raise
    HttpError.
    """
    if allowed_hosts is None:
        normalized = _validate_url_internal(
            url,
            None,
            allow_insecure_loopback=allow_insecure_loopback,
            allow_query=False,
            allow_any_public=True,
        )
    else:
        normalized = validate_https_url(
            url,
            allowed_hosts,
            allow_insecure_loopback=allow_insecure_loopback,
        )
    merged = _merge_headers(
        {
            "User-Agent": USER_AGENT,
            "Accept": "*/*",
            "Accept-Encoding": "identity",
            "Connection": "close",
        },
        None,
        normalized,
    )
    request = urllib.request.Request(normalized, headers=merged, method="HEAD")
    active_opener = opener if opener is not None else _build_opener(_NoRedirectHandler())
    try:
        response = active_opener.open(request, timeout=timeout)
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        response_headers = _lowercase_headers(
            getattr(exc, "headers", None) or getattr(exc, "hdrs", None)
        )
        _close_quietly(exc)
        return status, response_headers
    except HttpError:
        raise
    except urllib.error.URLError as exc:
        raise HttpError(None, normalized, _network_error_message(exc)) from None
    except (TimeoutError, OSError, http.client.HTTPException, ssl.SSLError, ValueError) as exc:
        raise HttpError(None, normalized, _network_error_message(exc)) from None
    try:
        status = _response_status(response)
        response_headers = _lowercase_headers(getattr(response, "headers", None))
        return status, response_headers
    finally:
        _close_quietly(response)


def probe_https(
    url: str,
    timeout: float | int = 4,
    *,
    opener: Any = None,
) -> ProbeResult:
    """Probe a public HTTPS endpoint with TLS verification and HEAD.

    Never raises and never permits loopback/insecure URLs. ok is True when
    the server answered with an HTTP status below 400.
    """
    try:
        status, _headers = head(
            url,
            allowed_hosts=None,
            timeout=timeout,
            opener=opener,
            allow_insecure_loopback=False,
        )
    except Exception as exc:
        try:
            raw_detail = str(exc)
        except Exception:
            raw_detail = ""
        detail = sanitize_untrusted(raw_detail or exc.__class__.__name__, max_len=200)
        return ProbeResult(False, None, detail or "probe failed")
    except BaseException:
        raise
    return ProbeResult(status < 400, status, f"HTTP {status}")


def _lowercase_headers(headers: object) -> dict[str, str]:
    result: dict[str, str] = {}
    if headers is None:
        return result
    items = getattr(headers, "items", None)
    if callable(items):
        for key, value in items():
            result[str(key).lower()] = str(value)
    elif isinstance(headers, MappingABC):
        for key, value in headers.items():
            result[str(key).lower()] = str(value)
    return result


def _get_header(headers: object, name: str) -> str | None:
    if headers is None:
        return None
    getter = getattr(headers, "get", None)
    if callable(getter):
        try:
            value = getter(name)
        except Exception:
            value = None
        if value is None:
            try:
                value = getter(name.lower())
            except Exception:
                value = None
        if value is not None:
            return str(value)
    items = getattr(headers, "items", None)
    if callable(items):
        target = name.lower()
        for key, value in items():
            if str(key).lower() == target:
                return str(value)
    if isinstance(headers, MappingABC):
        target = name.lower()
        for key, value in headers.items():
            if str(key).lower() == target:
                return str(value)
    return None


def _response_status(response: object) -> int:
    status = getattr(response, "status", None)
    if status is None:
        getcode = getattr(response, "getcode", None)
        if callable(getcode):
            status = getcode()
    if status is None:
        return 200
    try:
        return int(status)
    except (TypeError, ValueError):
        return 200


def _is_retryable_status(status: int) -> bool:
    return status in _RETRYABLE_STATUSES or 500 <= status <= 599


def _should_retry_header(headers: object) -> bool:
    value = _get_header(headers, "x-should-retry")
    if value is None:
        return True
    return value.strip().lower() != "false"


def _parse_retry_after(value: object, now: float | None = None) -> float | None:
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
        parsed = parsedate_to_datetime(raw)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    current = (
        datetime.fromtimestamp(now, tz=timezone.utc)
        if now is not None
        else datetime.now(timezone.utc)
    )
    delta = (parsed - current).total_seconds()
    if delta < 0:
        return 0.0
    return min(delta, _RETRY_AFTER_MAX_S)


def _backoff_delay(attempt_index: int) -> float:
    base = min(_BACKOFF_MAX_S, _BACKOFF_BASE_S * (2 ** attempt_index))
    jittered = base * random.uniform(1.0, 1.25)
    return min(_BACKOFF_MAX_S, jittered)


def _retry_delay(headers: object, attempt_index: int) -> float:
    retry_after = _parse_retry_after(_get_header(headers, "retry-after"))
    if retry_after is not None:
        return retry_after
    return _backoff_delay(attempt_index)


def _cancelled_error() -> BaseException:
    try:
        from core.worker import OperationCancelled  # type: ignore[import-not-found]
    except Exception:
        class OperationCancelled(Exception):
            """Fallback used when core.worker is not importable yet."""

        return OperationCancelled("Operation cancelled")
    return OperationCancelled("Operation cancelled")


def _check_cancel(cancel: object | None) -> None:
    if cancel is None:
        return
    is_set = getattr(cancel, "is_set", None)
    if callable(is_set) and is_set():
        raise _cancelled_error()


def _sleep_with_cancel(
    delay: float,
    sleep: Callable[[float], object],
    cancel: object | None,
) -> None:
    _check_cancel(cancel)
    if delay <= 0:
        return
    if cancel is not None:
        wait = getattr(cancel, "wait", None)
        if callable(wait):
            wait(delay)
        else:
            sleep(delay)
    else:
        sleep(delay)
    _check_cancel(cancel)


def _read_bounded_body(
    response: object,
    max_bytes: int,
    url: str,
    status: int,
) -> bytes:
    headers = getattr(response, "headers", None)
    content_length = _get_header(headers, "content-length")
    if content_length is not None:
        try:
            declared = int(content_length.strip())
        except (TypeError, ValueError):
            declared = None
        if declared is not None and declared > max_bytes:
            raise HttpError(status, url, "response body exceeds the size limit")

    chunks: list[bytes] = []
    total = 0
    while True:
        remaining = max_bytes + 1 - total
        if remaining <= 0:
            raise HttpError(status, url, "response body exceeds the size limit")
        try:
            chunk = response.read(min(65536, remaining))  # type: ignore[attr-defined]
        except TypeError:
            chunk = response.read()  # type: ignore[attr-defined]
        if not chunk:
            break
        if not isinstance(chunk, (bytes, bytearray, memoryview)):
            raise HttpError(status, url, "response body is not bytes")
        raw_chunk = bytes(chunk)
        total += len(raw_chunk)
        if total > max_bytes:
            raise HttpError(status, url, "response body exceeds the size limit")
        chunks.append(raw_chunk)
    return b"".join(chunks)


def _provider_error_message(error_value: object) -> str:
    message = ""
    if isinstance(error_value, str):
        message = error_value
    elif isinstance(error_value, MappingABC):
        for key in ("message", "error", "detail", "reason"):
            value = error_value.get(key)
            if isinstance(value, str) and value.strip():
                message = value
                break
    text = sanitize_untrusted(message, max_len=300)
    return text or "provider returned an error"


def _parse_json_body(body: bytes, status: int, url: str) -> dict[str, Any] | list[Any]:
    if body.startswith(b"\xef\xbb\xbf"):
        body = body[3:]
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        raise HttpError(status, url, "response body is not valid UTF-8") from None
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        raise HttpError(status, url, "response body is not valid JSON") from None
    if not isinstance(data, (dict, list)):
        raise HttpError(status, url, "JSON response must be an object or array")
    if isinstance(data, dict) and "error" in data:
        error_value = data.get("error")
        if error_value is not None and error_value != "":
            raise HttpError(
                status,
                url,
                _provider_error_message(error_value),
                provider_error=True,
            )
    return data


def http_get_json(
    url: str,
    params: Mapping[str, object] | Iterable[tuple[str, object]] | None = None,
    timeout: float | int = 20,
    retries: int = 2,
    headers: Mapping[str, str] | None = None,
    sleep: Callable[[float], object] = time.sleep,
    cancel: object | None = None,
    *,
    opener: Any = None,
    allow_insecure_loopback: bool = False,
    allowed_hosts: Iterable[str] | None = None,
) -> dict[str, Any] | list[Any]:
    """GET a JSON object/array with strict URL validation and bounded retries."""
    effective_hosts = (
        DEFAULT_ALLOWED_HOSTS
        if allowed_hosts is None
        else _materialize_allowed_hosts(allowed_hosts)
    )
    normalized = validate_https_url(
        url,
        effective_hosts,  # type: ignore[arg-type]
        allow_insecure_loopback=allow_insecure_loopback,
    )
    request_url = normalized
    if params is not None:
        encoded = urllib.parse.urlencode(params, doseq=True)
        if encoded:
            request_url = f"{normalized}?{encoded}"

    merged = _merge_headers(
        {
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
            "Accept-Encoding": "identity",
            "Connection": "close",
        },
        headers,
        normalized,
    )
    _set_header(merged, "Accept-Encoding", "identity")
    _set_header(merged, "Connection", "close")
    request = urllib.request.Request(request_url, headers=merged, method="GET")

    active_opener = opener
    if active_opener is None:
        handler = SafeRedirectHandler(
            effective_hosts,
            max_redirects=5,
            allow_insecure_loopback=allow_insecure_loopback,
        )
        active_opener = _build_opener(handler)

    try:
        attempt_count = max(1, int(retries) + 1)
    except (TypeError, ValueError):
        attempt_count = 1

    pending_delay: float | None = None
    for attempt in range(attempt_count):
        if pending_delay is not None:
            _sleep_with_cancel(pending_delay, sleep, cancel)
            pending_delay = None
        _check_cancel(cancel)
        response = None
        body = b""
        status = 0
        try:
            try:
                response = active_opener.open(request, timeout=timeout)
            except urllib.error.HTTPError as exc:
                error_status = int(exc.code)
                error_headers = getattr(exc, "headers", None) or getattr(exc, "hdrs", None)
                reason = getattr(exc, "reason", None) or getattr(exc, "msg", "")
                _close_quietly(exc)
                if (
                    _is_retryable_status(error_status)
                    and _should_retry_header(error_headers)
                    and attempt < attempt_count - 1
                ):
                    pending_delay = _retry_delay(error_headers, attempt)
                    continue
                reason_text = sanitize_untrusted(str(reason), max_len=200)
                message = reason_text or "request failed"
                raise HttpError(error_status, request_url, message) from None
            except HttpError:
                raise
            except (
                urllib.error.URLError,
                TimeoutError,
                OSError,
                http.client.HTTPException,
                ssl.SSLError,
            ) as exc:
                if attempt < attempt_count - 1:
                    pending_delay = _backoff_delay(attempt)
                    continue
                raise HttpError(None, request_url, _network_error_message(exc)) from None

            status = _response_status(response)
            response_headers = getattr(response, "headers", None)
            if 300 <= status < 400:
                raise HttpError(status, request_url, "unexpected redirect response")
            if status >= 400:
                if (
                    _is_retryable_status(status)
                    and _should_retry_header(response_headers)
                    and attempt < attempt_count - 1
                ):
                    pending_delay = _retry_delay(response_headers, attempt)
                    continue
                raise HttpError(status, request_url, "request failed")
            if not 200 <= status < 300:
                raise HttpError(status, request_url, f"unexpected HTTP status {status}")
            try:
                body = _read_bounded_body(
                    response,
                    MAX_JSON_BODY_BYTES,
                    request_url,
                    status,
                )
            except (TimeoutError, OSError, http.client.HTTPException, ssl.SSLError) as exc:
                if attempt < attempt_count - 1:
                    pending_delay = _backoff_delay(attempt)
                    continue
                raise HttpError(None, request_url, _network_error_message(exc)) from None
        finally:
            if response is not None:
                _close_quietly(response)
        return _parse_json_body(body, status, request_url)

    raise HttpError(None, request_url, "request failed")
