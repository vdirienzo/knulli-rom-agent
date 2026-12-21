"""Tests for utils.http URL validation, redirects, JSON GET, HEAD and probes."""

from __future__ import annotations

import dataclasses
import email.message
import email.utils
import inspect
import io
import json
import threading
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Iterable

import pytest

import utils.http as http_module
from utils.http import (
    USER_AGENT,
    HttpError,
    ProbeResult,
    SafeRedirectHandler,
    head,
    host_allowed,
    http_get_json,
    open_stream,
    probe_https,
    validate_https_url,
)
from utils.http import _parse_retry_after


DEFAULT_HOSTS = ["archive.org", "*.archive.org"]


def _send(
    handler: BaseHTTPRequestHandler,
    status: int,
    body: bytes = b"",
    headers: dict[str, str] | None = None,
) -> None:
    response_headers = dict(headers or {})
    if not any(key.lower() == "content-length" for key in response_headers):
        response_headers["Content-Length"] = str(len(body))
    handler.send_response(status)
    for key, value in response_headers.items():
        handler.send_header(key, str(value))
    handler.end_headers()
    if handler.command != "HEAD" and body:
        try:
            handler.wfile.write(body)
        except OSError:
            pass


def _json_route(
    data: object,
    *,
    status: int = 200,
    headers: dict[str, str] | None = None,
) -> Callable[[BaseHTTPRequestHandler], None]:
    body = json.dumps(data, ensure_ascii=False).encode("utf-8")
    merged = {"Content-Type": "application/json"}
    if headers:
        merged.update(headers)

    def route(handler: BaseHTTPRequestHandler) -> None:
        _send(handler, status, body, merged)

    return route


class _LocalServer:
    """Loopback HTTP server recording request paths and headers."""

    def __init__(self, host: str = "127.0.0.1") -> None:
        self.host = host
        self.requests: list[dict[str, Any]] = []
        self._routes: dict[str, Callable[[BaseHTTPRequestHandler], None]] = {}
        self._lock = threading.Lock()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _dispatch(self) -> None:
                parsed = urllib.parse.urlsplit(self.path)
                headers = {key.lower(): value for key, value in self.headers.items()}
                with owner._lock:
                    owner.requests.append(
                        {"method": self.command, "path": self.path, "headers": headers}
                    )
                route = owner._routes.get(parsed.path)
                if route is None:
                    _send(self, 404, b"not found", {"Content-Type": "text/plain"})
                    return
                route(self)

            def do_GET(self) -> None:  # noqa: N802
                self._dispatch()

            def do_HEAD(self) -> None:  # noqa: N802
                self._dispatch()

            def log_message(self, format: str, *args: object) -> None:
                return

        self.server = ThreadingHTTPServer((host, 0), Handler)
        self.server.daemon_threads = True
        self.port = int(self.server.server_address[1])
        self.base = f"http://{host}:{self.port}"
        self.thread = threading.Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.01},
            daemon=True,
        )
        self.thread.start()

    def add(self, path: str, route: Callable[[BaseHTTPRequestHandler], None]) -> None:
        self._routes[path] = route

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


@pytest.fixture
def local_server() -> Iterable[_LocalServer]:
    server = _LocalServer()
    try:
        yield server
    finally:
        server.close()


class _FakeResponse:
    def __init__(
        self,
        status: int = 200,
        body: bytes = b"{}",
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status = status
        self._body = bytes(body)
        self.headers = dict(headers or {})
        self.closed = False
        self._position = 0

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            size = len(self._body) - self._position
        chunk = self._body[self._position : self._position + size]
        self._position += len(chunk)
        return chunk

    def getcode(self) -> int:
        return self.status

    def close(self) -> None:
        self.closed = True


class _OversizeResponse(_FakeResponse):
    def read(self, size: int = -1) -> bytes:
        return b"x" * 100


class _ScriptedOpener:
    def __init__(self, script: list[object]) -> None:
        self._script = list(script)
        self.requests: list[urllib.request.Request] = []
        self.timeouts: list[Any] = []

    def open(self, request: urllib.request.Request, timeout: Any = None) -> Any:
        self.requests.append(request)
        self.timeouts.append(timeout)
        if not self._script:
            raise AssertionError("unexpected extra request")
        if len(self._script) > 1:
            item = self._script.pop(0)
        else:
            item = self._script[0]
        if isinstance(item, BaseException):
            raise item
        if callable(item):
            return item(request)
        return item


def _make_http_error(
    status: int,
    headers: dict[str, str] | None = None,
    reason: str = "error",
) -> urllib.error.HTTPError:
    message = email.message.Message()
    for key, value in (headers or {}).items():
        message[key] = str(value)
    return urllib.error.HTTPError(
        "https://archive.org/x",
        status,
        reason,
        message,
        io.BytesIO(b""),
    )


# --- host_allowed -----------------------------------------------------------


def test_host_allowed_literal_exact_and_normalization() -> None:
    assert host_allowed("archive.org", ["archive.org"]) is True
    assert host_allowed("ARCHIVE.ORG.", ["archive.org"]) is True
    assert host_allowed("archive.org", ["ARCHIVE.ORG."]) is True
    assert host_allowed("sub.archive.org", ["archive.org"]) is False
    assert host_allowed("evilarchive.org", ["archive.org"]) is False


def test_host_allowed_wildcard_only_strict_subdomains() -> None:
    allowed = ["*.archive.org"]
    assert host_allowed("dn0abc.ca.archive.org", allowed) is True
    assert host_allowed("ia801.us.archive.org", allowed) is True
    assert host_allowed("DN0ABC.CA.ARCHIVE.ORG.", allowed) is True
    assert host_allowed("archive.org", allowed) is False
    assert host_allowed("archive.org.", allowed) is False
    assert host_allowed("evilarchive.org", allowed) is False
    assert host_allowed("archive.org.evil.com", allowed) is False
    assert host_allowed("sub.evilarchive.org", allowed) is False
    assert host_allowed(".archive.org", allowed) is False
    assert host_allowed("a..archive.org", allowed) is False
    assert host_allowed("archive.org", ["archive.org", "*.archive.org"]) is True
    assert host_allowed("sub.archive.org", ["archive.org", "*.archive.org"]) is True


@pytest.mark.parametrize(
    "pattern",
    [
        "",
        " ",
        "*",
        "*.",
        "*archive.org",
        "**.archive.org",
        "archive.*.org",
        ".archive.org",
        "https://archive.org",
        "archive.org:443",
        "archive.org/path",
        "archive.org ",
        "archive..org",
        "user@archive.org",
    ],
)
def test_host_allowed_rejects_invalid_patterns(pattern: str) -> None:
    assert host_allowed("archive.org", [pattern]) is False
    assert host_allowed("sub.archive.org", [pattern]) is False


@pytest.mark.parametrize(
    "host",
    [
        "",
        " ",
        "archive..org",
        "archive.org..",
        "-bad.archive.org",
        "bad-.archive.org",
        "archive_org",
        "archive.org/path",
        "archive.org:443",
        "archive.org@evil",
        "a" * 64 + ".org",
    ],
)
def test_host_allowed_rejects_malformed_hosts(host: str) -> None:
    assert host_allowed(host, ["archive.org", "*.archive.org"]) is False


# --- validate_https_url -----------------------------------------------------


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://archive.org", "https://archive.org"),
        ("https://ARCHIVE.ORG./metadata/foo", "https://archive.org/metadata/foo"),
        ("https://archive.org:443/x", "https://archive.org/x"),
        ("https://dn0abc.ca.archive.org/file.zip", "https://dn0abc.ca.archive.org/file.zip"),
        (
            "https://ia801.us.archive.org/download/item/name",
            "https://ia801.us.archive.org/download/item/name",
        ),
    ],
)
def test_validate_https_url_normalizes_valid_urls(url: str, expected: str) -> None:
    assert validate_https_url(url, DEFAULT_HOSTS) == expected


@pytest.mark.parametrize(
    "url",
    [
        "http://archive.org/x",
        "ftp://archive.org/x",
        "file:///etc/passwd",
        "data:application/json,{}",
        "https://user:pass@archive.org/x",
        "https://user@archive.org/x",
        "https://archive.org@evil.com/x",
        "https://archive.org\\evil/x",
        "https://archive.org/x y",
        "https://archive.org/x\n",
        "https://archive.org/x?q=1",
        "https://archive.org/x#frag",
        "https://archive.org:8443/x",
        "https://archive.org:80/x",
        "https://archive.org:0/x",
        "https://archive.org:65536/x",
        "https://archive.org:abc/x",
        "https://127.0.0.1/x",
        "https://8.8.8.8/x",
        "https://[::1]/x",
        "https://[2001:db8::1]/x",
        "https://localhost/x",
        "https://sub.localhost/x",
        "https://localhost.localdomain/x",
        "https://evilarchive.org/x",
        "https://archive.org.evil.com/x",
        "https://sub.evilarchive.org/x",
        "https://archive..org/x",
        "https://archive.org../x",
        "https:///x",
        "//archive.org/x",
        "https://",
        "https://archive.org/a\x1b[31mb",
        "https://archive.org/a\u202eb",
        "https://2130706433/x",
        "https://0x7f000001/x",
        "https://127.1/x",
    ],
)
def test_validate_https_url_rejects_unsafe_urls(url: str) -> None:
    with pytest.raises(HttpError) as info:
        validate_https_url(url, DEFAULT_HOSTS)
    assert info.value.provider_error is False


def test_validate_https_url_enforces_literal_and_wildcard_allowlist() -> None:
    with pytest.raises(HttpError):
        validate_https_url("https://sub.archive.org/x", ["archive.org"])
    with pytest.raises(HttpError):
        validate_https_url("https://archive.org/x", ["*.archive.org"])
    assert validate_https_url("https://archive.org/x", ["archive.org", "*.archive.org"]) == (
        "https://archive.org/x"
    )


def test_validate_https_url_default_rejects_insecure_loopback() -> None:
    with pytest.raises(HttpError):
        validate_https_url("http://127.0.0.1:8000/x", DEFAULT_HOSTS)
    with pytest.raises(HttpError):
        validate_https_url("http://localhost:8000/x", DEFAULT_HOSTS)
    with pytest.raises(HttpError):
        validate_https_url("http://[::1]:8000/x", DEFAULT_HOSTS)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http://127.0.0.1:8000/x", "http://127.0.0.1:8000/x"),
        ("http://LOCALHOST:8000/x", "http://localhost:8000/x"),
        ("http://localhost:8000", "http://localhost:8000"),
        ("http://[::1]:8000/x", "http://[::1]:8000/x"),
        ("http://127.0.0.1:1/", "http://127.0.0.1:1/"),
    ],
)
def test_validate_https_url_loopback_seam_accepts_explicit_loopback(
    url: str, expected: str
) -> None:
    assert (
        validate_https_url(url, ["archive.org"], allow_insecure_loopback=True) == expected
    )


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1",
        "http://localhost",
        "http://[::1]",
        "http://127.0.0.1:0/x",
        "http://127.0.0.1:70000/x",
        "http://127.0.0.1:abc/x",
        "http://127.0.0.2:8000/x",
        "http://[::2]:8000/x",
        "http://example.com:8000/x",
        "http://localhost.evil:8000/x",
        "http://user@127.0.0.1:8000/x",
        "http://127.0.0.1:8000/x?a=1",
        "http://127.0.0.1:8000/x#frag",
        "http://127.0.0.1:8000/a\\b",
        "http://127.0.0.1:8000/a\x01b",
        "http://127.0.0.1:8000/x y",
        "https://127.0.0.1:8000/x",
        "ftp://127.0.0.1:8000/x",
    ],
)
def test_validate_https_url_loopback_seam_rejects_everything_else(url: str) -> None:
    with pytest.raises(HttpError):
        validate_https_url(url, DEFAULT_HOSTS, allow_insecure_loopback=True)


def test_loopback_seam_is_not_read_from_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for key in (
        "KNULLI_ALLOW_INSECURE_LOOPBACK",
        "ALLOW_INSECURE_LOOPBACK",
        "KNULLI_HTTP_ALLOW_INSECURE_LOOPBACK",
    ):
        monkeypatch.setenv(key, "1")
    with pytest.raises(HttpError):
        validate_https_url("http://127.0.0.1:8000/x", DEFAULT_HOSTS)


def test_http_error_attributes_and_sanitized_message() -> None:
    error = HttpError(
        429,
        "https://archive.org/x",
        "Too many\n\x1b[31mrequests\x1b[0m",
    )
    assert error.status == 429
    assert error.url == "https://archive.org/x"
    assert error.message == "Too many requests"
    assert error.provider_error is False
    rendered = str(error)
    assert "429" in rendered
    assert "\x1b" not in rendered
    assert "\n" not in rendered

    provider = HttpError(200, "https://archive.org/x", "bad thing", provider_error=True)
    assert provider.provider_error is True
    assert provider.status == 200
    with pytest.raises(TypeError):
        HttpError(200, "https://archive.org/x", "bad", True)  # type: ignore[misc]


# --- SafeRedirectHandler ----------------------------------------------------


def test_redirect_handler_rejects_disallowed_targets_before_network() -> None:
    handler = SafeRedirectHandler(DEFAULT_HOSTS)
    request = urllib.request.Request("https://archive.org/start")
    bad_targets = [
        "https://evilarchive.org/x",
        "https://archive.org.evil.com/x",
        "https://sub.evilarchive.org/x",
        "http://archive.org/x",
        "http://127.0.0.1:8000/x",
        "https://archive.org:8443/x",
        "https://user:pass@archive.org/x",
        "https://127.0.0.1/x",
        "https://archive.org/x#frag",
        "https://archive.org/a\\b",
        "https://archive.org/a\x01b",
        "/relative#frag",
    ]
    for target in bad_targets:
        with pytest.raises(urllib.error.HTTPError):
            handler.redirect_request(request, None, 302, "Found", {}, target)


def test_redirect_handler_preserves_get_and_strips_sensitive_headers() -> None:
    handler = SafeRedirectHandler(DEFAULT_HOSTS)
    request = urllib.request.Request(
        "https://archive.org/start",
        headers={
            "Authorization": "Bearer secret",
            "Proxy-Authorization": "Basic secret",
            "x-api-key": "key",
            "Cookie": "sid=1",
            "X-Custom": "keep",
            "User-Agent": USER_AGENT,
        },
        method="GET",
    )
    redirected = handler.redirect_request(
        request,
        None,
        302,
        "Found",
        {},
        "https://ia801.us.archive.org/file",
    )
    assert redirected is not None
    assert redirected.full_url == "https://ia801.us.archive.org/file"
    assert redirected.get_method() == "GET"
    headers = {key.lower(): value for key, value in redirected.headers.items()}
    for sensitive in ("authorization", "proxy-authorization", "x-api-key", "cookie"):
        assert sensitive not in headers
    assert headers["x-custom"] == "keep"
    assert headers["user-agent"] == USER_AGENT


def test_redirect_handler_resolves_relative_and_allows_redirect_query() -> None:
    handler = SafeRedirectHandler(DEFAULT_HOSTS)
    request = urllib.request.Request("https://archive.org/dir/page")
    redirected = handler.redirect_request(
        request, None, 302, "Found", {}, "next?x=1"
    )
    assert redirected is not None
    assert redirected.full_url == "https://archive.org/dir/next?x=1"
    assert redirected.get_method() == "GET"


def test_redirect_handler_detects_loops_and_max_redirects() -> None:
    handler = SafeRedirectHandler(DEFAULT_HOSTS, max_redirects=2)
    same = urllib.request.Request("https://archive.org/a")
    redirected = handler.redirect_request(same, None, 302, "Found", {}, "b")
    assert redirected is not None
    with pytest.raises(urllib.error.HTTPError):
        handler.redirect_request(redirected, None, 302, "Found", {}, "a")

    counted = urllib.request.Request("https://archive.org/a")
    counted._safe_redirect_count = 2  # type: ignore[attr-defined]
    with pytest.raises(urllib.error.HTTPError):
        handler.redirect_request(counted, None, 302, "Found", {}, "https://archive.org/b")

    zero = SafeRedirectHandler(DEFAULT_HOSTS, max_redirects=0)
    with pytest.raises(urllib.error.HTTPError):
        zero.redirect_request(same, None, 302, "Found", {}, "https://archive.org/b")


def test_redirect_handler_seam_and_constructor_validation() -> None:
    request = urllib.request.Request("https://archive.org/start")
    strict = SafeRedirectHandler(DEFAULT_HOSTS)
    with pytest.raises(urllib.error.HTTPError):
        strict.redirect_request(request, None, 302, "Found", {}, "http://127.0.0.1:8000/next")

    seam = SafeRedirectHandler(DEFAULT_HOSTS, allow_insecure_loopback=True)
    redirected = seam.redirect_request(
        request, None, 302, "Found", {}, "http://127.0.0.1:8000/next"
    )
    assert redirected is not None
    assert redirected.full_url == "http://127.0.0.1:8000/next"

    string_hosts = SafeRedirectHandler("archive.org")
    assert string_hosts.redirect_request(
        request, None, 302, "Found", {}, "https://archive.org/b"
    ) is not None
    with pytest.raises(ValueError):
        SafeRedirectHandler(DEFAULT_HOSTS, max_redirects=-1)


# --- local server: http_get_json -------------------------------------------


def test_http_get_json_decodes_utf8_and_lists_without_charset(local_server: _LocalServer) -> None:
    local_server.add(
        "/utf8",
        lambda h: _send(
            h,
            200,
            json.dumps({"text": "caf\u00e9"}).encode("utf-8"),
            {"Content-Type": "application/json"},
        ),
    )
    local_server.add(
        "/charset-lie",
        lambda h: _send(
            h,
            200,
            json.dumps({"text": "caf\u00e9"}).encode("utf-8"),
            {"Content-Type": "application/json; charset=iso-8859-1"},
        ),
    )
    local_server.add("/list", _json_route([1, 2, 3]))
    local_server.add(
        "/bom",
        lambda h: _send(
            h,
            200,
            b"\xef\xbb\xbf" + b'{"ok": true}',
            {"Content-Type": "application/json"},
        ),
    )

    assert http_get_json(local_server.base + "/utf8", allow_insecure_loopback=True) == {
        "text": "caf\u00e9"
    }
    assert http_get_json(local_server.base + "/charset-lie", allow_insecure_loopback=True) == {
        "text": "caf\u00e9"
    }
    assert http_get_json(local_server.base + "/list", allow_insecure_loopback=True) == [1, 2, 3]
    assert http_get_json(local_server.base + "/bom", allow_insecure_loopback=True) == {
        "ok": True
    }


def test_http_get_json_provider_error_with_200(local_server: _LocalServer) -> None:
    local_server.add(
        "/provider-error",
        _json_route({"error": {"message": "bad \x1b[31mthing\x1b[0m\nline"}}),
    )
    with pytest.raises(HttpError) as info:
        http_get_json(local_server.base + "/provider-error", allow_insecure_loopback=True)
    error = info.value
    assert error.status == 200
    assert error.provider_error is True
    assert error.message == "bad thing line"
    assert "\x1b" not in str(error)
    assert "\n" not in str(error)

    local_server.add("/provider-string", _json_route({"error": "plain provider failure"}))
    with pytest.raises(HttpError) as info2:
        http_get_json(local_server.base + "/provider-string", allow_insecure_loopback=True)
    assert info2.value.provider_error is True
    assert "plain provider failure" in info2.value.message


def test_http_get_json_params_and_headers(local_server: _LocalServer) -> None:
    def echo(handler: BaseHTTPRequestHandler) -> None:
        payload = {
            "method": handler.command,
            "path": handler.path,
            "headers": {key.lower(): value for key, value in handler.headers.items()},
        }
        _send(
            handler,
            200,
            json.dumps(payload).encode("utf-8"),
            {"Content-Type": "application/json"},
        )

    local_server.add("/echo", echo)
    result = http_get_json(
        local_server.base + "/echo",
        params={"q": "a b", "fl[]": ["identifier", "title"], "output": "json"},
        headers={"X-Custom": "value"},
        allow_insecure_loopback=True,
    )
    assert isinstance(result, dict)
    assert result["method"] == "GET"
    parsed = urllib.parse.urlsplit(result["path"])
    assert parsed.path == "/echo"
    query = urllib.parse.parse_qs(parsed.query)
    assert query == {
        "q": ["a b"],
        "fl[]": ["identifier", "title"],
        "output": ["json"],
    }
    headers = result["headers"]
    assert headers["user-agent"] == USER_AGENT
    assert headers["accept"] == "application/json"
    assert headers["accept-encoding"] == "identity"
    assert headers["connection"] == "close"
    assert headers["x-custom"] == "value"


def test_http_get_json_retries_5xx_with_backoff_and_fake_sleep(
    local_server: _LocalServer,
) -> None:
    attempts = {"count": 0}

    def flaky(handler: BaseHTTPRequestHandler) -> None:
        attempts["count"] += 1
        if attempts["count"] <= 2:
            _send(handler, 500, b"server error")
        else:
            _send(
                handler,
                200,
                b'{"ok": true}',
                {"Content-Type": "application/json"},
            )

    local_server.add("/flaky", flaky)
    sleeps: list[float] = []
    result = http_get_json(
        local_server.base + "/flaky",
        retries=2,
        sleep=sleeps.append,
        allow_insecure_loopback=True,
    )
    assert result == {"ok": True}
    assert attempts["count"] == 3
    assert len(sleeps) == 2
    assert all(0.5 <= delay <= 8.0 for delay in sleeps)


def test_http_get_json_retries_429_retry_after_and_429_exhaustion(
    local_server: _LocalServer,
) -> None:
    attempts = {"count": 0}

    def limited(handler: BaseHTTPRequestHandler) -> None:
        attempts["count"] += 1
        if attempts["count"] == 1:
            _send(handler, 429, b"slow down", {"Retry-After": "3"})
        else:
            _send(handler, 200, b'{"ok": true}', {"Content-Type": "application/json"})

    local_server.add("/limited", limited)
    sleeps: list[float] = []
    result = http_get_json(
        local_server.base + "/limited",
        retries=1,
        sleep=sleeps.append,
        allow_insecure_loopback=True,
    )
    assert result == {"ok": True}
    assert attempts["count"] == 2
    assert sleeps == [pytest.approx(3.0)]

    local_server.add(
        "/always-limit",
        lambda h: _send(h, 429, b"slow down", {"Retry-After": "1"}),
    )
    sleeps.clear()
    with pytest.raises(HttpError) as info:
        http_get_json(
            local_server.base + "/always-limit",
            retries=1,
            sleep=sleeps.append,
            allow_insecure_loopback=True,
        )
    assert info.value.status == 429
    assert len(sleeps) == 1
    assert sleeps[0] == pytest.approx(1.0)


def test_http_get_json_does_not_retry_non_retryable_or_disabled(
    local_server: _LocalServer,
) -> None:
    local_server.add("/not-found", lambda h: _send(h, 404, b"missing"))
    sleeps: list[float] = []
    with pytest.raises(HttpError) as not_found:
        http_get_json(
            local_server.base + "/not-found",
            retries=2,
            sleep=sleeps.append,
            allow_insecure_loopback=True,
        )
    assert not_found.value.status == 404
    assert sleeps == []
    assert len(local_server.requests) == 1

    local_server.add(
        "/no-retry",
        lambda h: _send(h, 503, b"unavailable", {"x-should-retry": "false"}),
    )
    with pytest.raises(HttpError) as no_retry:
        http_get_json(
            local_server.base + "/no-retry",
            retries=2,
            sleep=sleeps.append,
            allow_insecure_loopback=True,
        )
    assert no_retry.value.status == 503
    assert sleeps == []
    assert [r["path"] for r in local_server.requests].count("/no-retry") == 1

    local_server.add("/always-500", lambda h: _send(h, 500, b"fail"))
    with pytest.raises(HttpError) as exhausted:
        http_get_json(
            local_server.base + "/always-500",
            retries=2,
            sleep=sleeps.append,
            allow_insecure_loopback=True,
        )
    assert exhausted.value.status == 500
    assert len(sleeps) == 2
    assert [r["path"] for r in local_server.requests].count("/always-500") == 3

    sleeps.clear()
    local_server.add("/zero-retries", lambda h: _send(h, 500, b"fail"))
    with pytest.raises(HttpError):
        http_get_json(
            local_server.base + "/zero-retries",
            retries=0,
            sleep=sleeps.append,
            allow_insecure_loopback=True,
        )
    assert sleeps == []
    assert [r["path"] for r in local_server.requests].count("/zero-retries") == 1


def test_http_get_json_invalid_json_and_bounded_body(
    local_server: _LocalServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    local_server.add("/invalid-json", lambda h: _send(h, 200, b"not json"))
    with pytest.raises(HttpError) as bad_json:
        http_get_json(local_server.base + "/invalid-json", allow_insecure_loopback=True)
    assert bad_json.value.status == 200
    assert bad_json.value.provider_error is False
    assert "JSON" in bad_json.value.message

    local_server.add("/scalar", lambda h: _send(h, 200, b"123"))
    with pytest.raises(HttpError):
        http_get_json(local_server.base + "/scalar", allow_insecure_loopback=True)

    local_server.add("/bad-utf8", lambda h: _send(h, 200, b'{"x":"\xff"}'))
    with pytest.raises(HttpError):
        http_get_json(local_server.base + "/bad-utf8", allow_insecure_loopback=True)

    local_server.add("/large", lambda h: _send(h, 200, b"x" * 200))
    monkeypatch.setattr(http_module, "MAX_JSON_BODY_BYTES", 64)
    with pytest.raises(HttpError) as too_large:
        http_get_json(local_server.base + "/large", allow_insecure_loopback=True)
    assert too_large.value.status == 200
    assert "size" in too_large.value.message.lower()

    response = _OversizeResponse(200, b"", {"Content-Type": "application/json"})
    opener = _ScriptedOpener([response])
    with pytest.raises(HttpError):
        http_get_json("https://archive.org/x", opener=opener, sleep=lambda delay: None)
    assert response.closed is True
    assert len(opener.requests) == 1


def test_http_get_json_redirects_relative_query_and_rejections(
    local_server: _LocalServer,
) -> None:
    local_server.add("/rel", lambda h: _send(h, 302, b"", {"Location": "/target"}))
    local_server.add("/target", _json_route({"ok": True}))
    assert http_get_json(
        local_server.base + "/rel", allow_insecure_loopback=True
    ) == {"ok": True}
    assert [r["path"] for r in local_server.requests] == ["/rel", "/target"]

    local_server.add(
        "/to-query",
        lambda h: _send(h, 302, b"", {"Location": "/echo?passed=1"}),
    )
    local_server.add(
        "/echo",
        lambda h: _send(
            h,
            200,
            json.dumps({"path": h.path}).encode("utf-8"),
            {"Content-Type": "application/json"},
        ),
    )
    assert http_get_json(
        local_server.base + "/to-query",
        retries=0,
        sleep=lambda delay: None,
        allow_insecure_loopback=True,
    ) == {"path": "/echo?passed=1"}

    local_server.requests.clear()
    local_server.add("/loop", lambda h: _send(h, 302, b"", {"Location": "/loop"}))
    with pytest.raises(HttpError) as loop_error:
        http_get_json(
            local_server.base + "/loop",
            retries=0,
            sleep=lambda delay: None,
            allow_insecure_loopback=True,
        )
    assert loop_error.value.status == 302
    assert [r["path"] for r in local_server.requests] == ["/loop"]

    local_server.requests.clear()
    local_server.add(
        "/to-evil",
        lambda h: _send(h, 302, b"", {"Location": "https://evilarchive.org/steal"}),
    )
    with pytest.raises(HttpError) as evil_error:
        http_get_json(
            local_server.base + "/to-evil",
            retries=0,
            sleep=lambda delay: None,
            allow_insecure_loopback=True,
        )
    assert evil_error.value.status == 302
    assert [r["path"] for r in local_server.requests] == ["/to-evil"]

    local_server.requests.clear()
    local_server.add(
        "/to-downgrade",
        lambda h: _send(h, 302, b"", {"Location": "http://archive.org/data"}),
    )
    with pytest.raises(HttpError) as downgrade:
        http_get_json(
            local_server.base + "/to-downgrade",
            retries=0,
            sleep=lambda delay: None,
            allow_insecure_loopback=True,
        )
    assert downgrade.value.status == 302
    assert [r["path"] for r in local_server.requests] == ["/to-downgrade"]


def test_disallowed_redirect_target_never_receives_request(
    local_server: _LocalServer,
) -> None:
    try:
        other = _LocalServer(host="127.0.0.2")
    except OSError:
        pytest.skip("127.0.0.2 loopback binding is unavailable")
    try:
        local_server.add(
            "/to-neighbor",
            lambda h: _send(h, 302, b"", {"Location": other.base + "/hit"}),
        )
        other.add("/hit", _json_route({"ok": True}))
        with pytest.raises(HttpError) as info:
            http_get_json(
                local_server.base + "/to-neighbor",
                retries=0,
                sleep=lambda delay: None,
                allow_insecure_loopback=True,
            )
        assert info.value.status == 302
        assert [r["path"] for r in local_server.requests] == ["/to-neighbor"]
        assert other.requests == []
    finally:
        other.close()


def test_http_get_json_injected_opener_and_initial_validation() -> None:
    response = _FakeResponse(
        200,
        b'{"a": 1}',
        {"Content-Type": "application/json"},
    )
    opener = _ScriptedOpener([response])
    result = http_get_json(
        "https://ARCHIVE.ORG./advancedsearch.php",
        params={"q": "mario", "fl[]": ["identifier", "title"]},
        headers={"X-Custom": "v"},
        opener=opener,
        sleep=lambda delay: None,
    )
    assert result == {"a": 1}
    assert len(opener.requests) == 1
    request = opener.requests[0]
    assert request.get_method() == "GET"
    assert request.full_url.startswith("https://archive.org/advancedsearch.php?")
    assert "q=mario" in request.full_url
    assert "fl%5B%5D=identifier" in request.full_url
    headers = {key.lower(): value for key, value in request.headers.items()}
    assert headers["user-agent"] == USER_AGENT
    assert headers["accept"] == "application/json"
    assert headers["accept-encoding"] == "identity"
    assert headers["connection"] == "close"
    assert headers["x-custom"] == "v"
    assert opener.timeouts == [20]
    assert response.closed is True

    unused = _ScriptedOpener([])
    with pytest.raises(HttpError):
        http_get_json("http://127.0.0.1:9/x", opener=unused, sleep=lambda delay: None)
    with pytest.raises(HttpError):
        http_get_json("https://evil.example/x", opener=unused, sleep=lambda delay: None)
    assert unused.requests == []

    allowed_response = _FakeResponse(200, b'{"ok": true}')
    allowed_opener = _ScriptedOpener([allowed_response])
    assert http_get_json(
        "https://example.com/data",
        allowed_hosts=("example.com",),
        opener=allowed_opener,
        sleep=lambda delay: None,
    ) == {"ok": True}


def test_http_get_json_retries_network_errors_with_injected_opener() -> None:
    sleeps: list[float] = []
    opener = _ScriptedOpener(
        [
            urllib.error.URLError("temporary"),
            urllib.error.URLError("temporary"),
            _FakeResponse(200, b'{"ok": true}'),
        ]
    )
    result = http_get_json(
        "https://archive.org/x",
        retries=2,
        sleep=sleeps.append,
        opener=opener,
    )
    assert result == {"ok": True}
    assert len(opener.requests) == 3
    assert len(sleeps) == 2
    assert all(0.5 <= delay <= 8.0 for delay in sleeps)

    sleeps.clear()
    failing = _ScriptedOpener([urllib.error.URLError("still down")])
    with pytest.raises(HttpError) as info:
        http_get_json(
            "https://archive.org/x",
            retries=2,
            sleep=sleeps.append,
            opener=failing,
        )
    assert info.value.status is None
    assert "still down" in info.value.message
    assert len(failing.requests) == 3
    assert len(sleeps) == 2


def test_http_get_json_200_error_response_from_injected_opener_can_retry() -> None:
    sleeps: list[float] = []
    opener = _ScriptedOpener(
        [
            _FakeResponse(503, b"busy", {"Retry-After": "2", "X-Should-Retry": "true"}),
            _FakeResponse(200, b'{"ok": true}'),
        ]
    )
    result = http_get_json(
        "https://archive.org/x",
        retries=1,
        sleep=sleeps.append,
        opener=opener,
    )
    assert result == {"ok": True}
    assert sleeps == [pytest.approx(2.0)]
    assert len(opener.requests) == 2


def test_parse_retry_after_seconds_and_dates() -> None:
    assert _parse_retry_after("2") == 2.0
    assert _parse_retry_after(" 3 ") == 3.0
    assert _parse_retry_after("999") == 60.0
    assert _parse_retry_after(None) is None
    assert _parse_retry_after("garbage") is None
    date_value = email.utils.format_datetime(
        datetime.fromtimestamp(1015, tz=timezone.utc), usegmt=True
    )
    assert _parse_retry_after(date_value, now=1000) == pytest.approx(15.0)
    past_value = email.utils.format_datetime(
        datetime.fromtimestamp(900, tz=timezone.utc), usegmt=True
    )
    assert _parse_retry_after(past_value, now=1000) == 0.0


def test_http_get_json_cancellation_before_request_and_during_wait() -> None:
    cancel = threading.Event()
    cancel.set()
    opener = _ScriptedOpener([_FakeResponse(200, b"{}")])
    with pytest.raises(Exception) as info:
        http_get_json(
            "https://archive.org/x",
            opener=opener,
            cancel=cancel,
            sleep=lambda delay: None,
        )
    assert info.value.__class__.__name__ == "OperationCancelled"
    assert opener.requests == []

    class _CancelAfterWait:
        def __init__(self) -> None:
            self.flag = False
            self.waits: list[float] = []

        def is_set(self) -> bool:
            return self.flag

        def wait(self, delay: float) -> bool:
            self.waits.append(delay)
            self.flag = True
            return True

    cancel_after = _CancelAfterWait()
    sleeps: list[float] = []
    retry_opener = _ScriptedOpener(
        [_make_http_error(500), _FakeResponse(200, b'{"ok": true}')]
    )
    with pytest.raises(Exception) as wait_info:
        http_get_json(
            "https://archive.org/x",
            retries=2,
            opener=retry_opener,
            cancel=cancel_after,
            sleep=sleeps.append,
        )
    assert wait_info.value.__class__.__name__ == "OperationCancelled"
    assert len(retry_opener.requests) == 1
    assert len(cancel_after.waits) == 1
    assert sleeps == []


# --- open_stream ------------------------------------------------------------


def test_open_stream_local_with_custom_headers(local_server: _LocalServer) -> None:
    local_server.add(
        "/stream",
        lambda h: _send(
            h,
            200,
            b"hello",
            {"Content-Type": "text/plain", "X-From": "server"},
        ),
    )
    response = open_stream(
        local_server.base + "/stream",
        allowed_hosts=["archive.org"],
        headers={"X-Test": "1"},
        timeout_s=2,
        allow_insecure_loopback=True,
    )
    try:
        assert response.status == 200
        assert response.read() == b"hello"
    finally:
        response.close()
    assert len(local_server.requests) == 1
    request = local_server.requests[0]
    assert request["path"] == "/stream"
    assert request["headers"]["x-test"] == "1"
    assert request["headers"]["user-agent"] == USER_AGENT
    assert request["headers"]["accept-encoding"] == "identity"
    assert request["headers"]["connection"] == "close"


def test_open_stream_rejects_by_default_and_with_injected_opener(
    local_server: _LocalServer,
) -> None:
    local_server.add("/stream", lambda h: _send(h, 200, b"hello"))
    with pytest.raises(HttpError):
        open_stream(
            local_server.base + "/stream",
            allowed_hosts=["archive.org"],
            allow_insecure_loopback=False,
        )
    assert local_server.requests == []

    fake = _FakeResponse(200, b"data")
    opener = _ScriptedOpener([fake])
    response = open_stream(
        "https://Archive.Org./file",
        allowed_hosts=["archive.org"],
        headers={"X-Test": "1"},
        timeout_s=5,
        opener=opener,
    )
    assert response is fake
    assert len(opener.requests) == 1
    asserted = opener.requests[0]
    assert asserted.full_url == "https://archive.org/file"
    assert asserted.get_method() == "GET"
    headers = {key.lower(): value for key, value in asserted.headers.items()}
    assert headers["x-test"] == "1"
    assert headers["user-agent"] == USER_AGENT
    assert opener.timeouts == [5]

    bad_opener = _ScriptedOpener([])
    with pytest.raises(HttpError):
        open_stream(
            "https://evil.example/file",
            allowed_hosts=["archive.org"],
            opener=bad_opener,
        )
    assert bad_opener.requests == []


def test_open_stream_redirect_chain_respects_max_redirects(
    local_server: _LocalServer,
) -> None:
    local_server.add("/r0", lambda h: _send(h, 302, b"", {"Location": "/r1"}))
    local_server.add("/r1", lambda h: _send(h, 302, b"", {"Location": "/final"}))
    local_server.add("/final", lambda h: _send(h, 200, b"done"))
    response = open_stream(
        local_server.base + "/r0",
        allowed_hosts=["archive.org"],
        timeout_s=2,
        max_redirects=2,
        allow_insecure_loopback=True,
    )
    try:
        assert response.read() == b"done"
    finally:
        response.close()
    assert [r["path"] for r in local_server.requests] == ["/r0", "/r1", "/final"]

    local_server.requests.clear()
    local_server.add("/s0", lambda h: _send(h, 302, b"", {"Location": "/s1"}))
    local_server.add("/s1", lambda h: _send(h, 302, b"", {"Location": "/s2"}))
    local_server.add("/s2", lambda h: _send(h, 302, b"", {"Location": "/final"}))
    with pytest.raises(urllib.error.HTTPError) as info:
        open_stream(
            local_server.base + "/s0",
            allowed_hosts=["archive.org"],
            timeout_s=2,
            max_redirects=2,
            allow_insecure_loopback=True,
        )
    assert info.value.code == 302
    assert [r["path"] for r in local_server.requests] == ["/s0", "/s1", "/s2"]


def test_open_stream_redirect_strips_sensitive_headers(local_server: _LocalServer) -> None:
    local_server.add("/from", lambda h: _send(h, 302, b"", {"Location": "/to"}))
    local_server.add("/to", lambda h: _send(h, 200, b"ok"))
    response = open_stream(
        local_server.base + "/from",
        allowed_hosts=["archive.org"],
        headers={
            "Authorization": "Bearer secret",
            "x-api-key": "key",
            "Cookie": "sid=1",
            "Proxy-Authorization": "Basic secret",
            "X-Custom": "keep",
        },
        timeout_s=2,
        allow_insecure_loopback=True,
    )
    try:
        assert response.read() == b"ok"
    finally:
        response.close()
    assert [r["path"] for r in local_server.requests] == ["/from", "/to"]
    first = local_server.requests[0]["headers"]
    second = local_server.requests[1]["headers"]
    assert first["authorization"] == "Bearer secret"
    assert first["x-api-key"] == "key"
    assert first["cookie"] == "sid=1"
    for name in ("authorization", "x-api-key", "cookie", "proxy-authorization"):
        assert name not in second
    assert second["x-custom"] == "keep"
    assert second["user-agent"] == USER_AGENT


# --- head and probe_https ---------------------------------------------------


def test_head_returns_lowercase_headers_without_raising(
    local_server: _LocalServer,
) -> None:
    local_server.add(
        "/head-ok",
        lambda h: _send(
            h,
            200,
            b"ignored",
            {"Content-Type": "text/plain", "X-Test": "Yes"},
        ),
    )
    local_server.add(
        "/head-404",
        lambda h: _send(h, 404, b"missing", {"X-Missing": "1"}),
    )
    local_server.add(
        "/head-302",
        lambda h: _send(h, 302, b"", {"Location": "/head-ok"}),
    )

    status, headers = head(
        local_server.base + "/head-ok",
        allowed_hosts=["archive.org"],
        timeout=2,
        allow_insecure_loopback=True,
    )
    assert status == 200
    assert headers["x-test"] == "Yes"
    assert headers["content-type"] == "text/plain"
    assert "X-Test" not in headers
    assert all(key == key.lower() for key in headers)

    status_404, headers_404 = head(
        local_server.base + "/head-404",
        allowed_hosts=["archive.org"],
        timeout=2,
        allow_insecure_loopback=True,
    )
    assert status_404 == 404
    assert headers_404["x-missing"] == "1"

    status_302, headers_302 = head(
        local_server.base + "/head-302",
        allowed_hosts=["archive.org"],
        timeout=2,
        allow_insecure_loopback=True,
    )
    assert status_302 == 302
    assert headers_302["location"] == "/head-ok"
    assert [r["path"] for r in local_server.requests] == [
        "/head-ok",
        "/head-404",
        "/head-302",
    ]
    assert all(request["method"] == "HEAD" for request in local_server.requests)


def test_head_rejects_loopback_by_default_and_validates_injected_opener(
    local_server: _LocalServer,
) -> None:
    local_server.add("/head-ok", lambda h: _send(h, 200, b""))
    with pytest.raises(HttpError):
        head(local_server.base + "/head-ok", allowed_hosts=["archive.org"])
    assert local_server.requests == []

    response = _FakeResponse(
        200,
        b"",
        {"Content-Type": "application/json", "X-Thing": "1"},
    )
    opener = _ScriptedOpener([response])
    status, headers = head("https://pypi.org/simple/", opener=opener)
    assert status == 200
    assert headers["content-type"] == "application/json"
    assert headers["x-thing"] == "1"
    assert opener.requests[0].get_method() == "HEAD"
    assert opener.requests[0].full_url == "https://pypi.org/simple/"
    assert opener.timeouts == [4]
    assert response.closed is True

    unused = _ScriptedOpener([])
    with pytest.raises(HttpError):
        head("http://example.com/", opener=unused)
    assert unused.requests == []

    failing = _ScriptedOpener([urllib.error.URLError("offline")])
    with pytest.raises(HttpError) as network_error:
        head("https://archive.org/", opener=failing)
    assert network_error.value.status is None


def test_probe_https_never_raises_and_reports_result() -> None:
    ok_opener = _ScriptedOpener(
        [_FakeResponse(200, b"", {"Content-Type": "text/html"})]
    )
    result = probe_https("https://archive.org/", timeout=2, opener=ok_opener)
    assert isinstance(result, ProbeResult)
    assert result.ok is True
    assert result.status == 200
    assert result.detail
    assert ok_opener.timeouts == [2]
    assert ok_opener.requests[0].get_method() == "HEAD"

    not_found = probe_https(
        "https://archive.org/",
        opener=_ScriptedOpener([_FakeResponse(404, b"")]),
    )
    assert not_found.ok is False
    assert not_found.status == 404
    assert not_found.detail == "HTTP 404"

    offline = probe_https(
        "https://archive.org/",
        opener=_ScriptedOpener([urllib.error.URLError("offline")]),
    )
    assert offline.ok is False
    assert offline.status is None
    assert "offline" in offline.detail

    class _BoomOpener:
        def open(self, request: object, timeout: Any = None) -> Any:
            raise RuntimeError("boom")

    crashed = probe_https("https://archive.org/", opener=_BoomOpener())
    assert crashed.ok is False
    assert crashed.status is None
    assert "boom" in crashed.detail

    loopback = probe_https("http://127.0.0.1:8000/x")
    assert loopback.ok is False
    assert loopback.status is None


def test_signatures_constants_and_probe_result_fields() -> None:
    assert USER_AGENT == "KnulliROM-Agent/1.0"

    validate_params = inspect.signature(validate_https_url).parameters
    assert validate_params["allow_insecure_loopback"].default is False
    assert validate_params["allow_insecure_loopback"].kind is inspect.Parameter.KEYWORD_ONLY

    open_params = inspect.signature(open_stream).parameters
    assert open_params["allowed_hosts"].kind is inspect.Parameter.KEYWORD_ONLY
    assert open_params["timeout_s"].default == 20
    assert open_params["max_redirects"].default == 5
    assert open_params["allow_insecure_loopback"].default is False
    assert open_params["allow_insecure_loopback"].kind is inspect.Parameter.KEYWORD_ONLY

    get_params = inspect.signature(http_get_json).parameters
    assert get_params["timeout"].default == 20
    assert get_params["retries"].default == 2
    assert get_params["allow_insecure_loopback"].default is False
    assert get_params["allow_insecure_loopback"].kind is inspect.Parameter.KEYWORD_ONLY
    assert get_params["opener"].kind is inspect.Parameter.KEYWORD_ONLY

    head_params = inspect.signature(head).parameters
    assert head_params["allowed_hosts"].default is None
    assert head_params["timeout"].default == 4
    assert head_params["allow_insecure_loopback"].default is False
    assert head_params["allow_insecure_loopback"].kind is inspect.Parameter.KEYWORD_ONLY

    probe_params = inspect.signature(probe_https).parameters
    assert probe_params["timeout"].default == 4
    assert probe_params["opener"].kind is inspect.Parameter.KEYWORD_ONLY

    init_params = inspect.signature(SafeRedirectHandler.__init__).parameters
    assert init_params["max_redirects"].default == 5
    assert init_params["allow_insecure_loopback"].default is False
    assert init_params["allow_insecure_loopback"].kind is inspect.Parameter.KEYWORD_ONLY

    assert [field.name for field in dataclasses.fields(ProbeResult)] == [
        "ok",
        "status",
        "detail",
    ]
