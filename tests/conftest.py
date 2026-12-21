"""Shared pytest configuration and offline network guard.

All tests run with real network access disabled. Only loopback sockets,
local loopback HTTP requests and normal non-network subprocesses are allowed.
"""

from __future__ import annotations

import contextlib
import http.client
import importlib
import ipaddress
import os
import re
import shlex
import shutil
import socket
import subprocess
import urllib.parse
import urllib.request
from io import StringIO
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

import pytest


class NetworkBlockedError(RuntimeError):
    """Raised when test code attempts real external network activity."""

    def __init__(self, target: object, reason: str = "real network access is disabled in tests") -> None:
        self.target = target
        self.reason = reason
        super().__init__(f"{reason}: {target!r}")


_LOOPBACK_HOSTNAMES = frozenset({"localhost", "localhost."})
_BLOCKED_HELPERS = frozenset(
    {"curl", "wget", "rsync", "ssh", "scp", "sftp", "ftp", "nc", "ncat", "git"}
)
_HTTP_URL_RE = re.compile(r"https?://[^\s'\"<>]+", re.IGNORECASE)

_BLOCKED_PROXY_URL = "http://127.0.0.1:9"
_PROXY_ENV_KEYS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "FTP_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "ftp_proxy",
)
_LOOPBACK_NO_PROXY = "localhost,127.0.0.1,::1"


def _decode_host(host: object) -> str | None:
    if isinstance(host, bytes):
        try:
            return host.decode("ascii")
        except UnicodeDecodeError:
            try:
                return host.decode("utf-8")
            except UnicodeDecodeError:
                return None
    if isinstance(host, str):
        return host
    if isinstance(host, os.PathLike):
        return os.fsdecode(host)
    return None


def _is_loopback_host(host: object) -> bool:
    parsed_host = _decode_host(host)
    if parsed_host is None:
        return False
    candidate = parsed_host.strip()
    if not candidate:
        return False
    if candidate.startswith("[") and candidate.endswith("]"):
        candidate = candidate[1:-1]
    lowered = candidate.lower()
    if lowered in _LOOPBACK_HOSTNAMES:
        return True
    if "%" in lowered:
        lowered = lowered.split("%", 1)[0]
    try:
        address = ipaddress.ip_address(lowered)
    except ValueError:
        return False
    if address.is_loopback:
        return True
    if isinstance(address, ipaddress.IPv6Address):
        mapped = address.ipv4_mapped
        if mapped is not None and mapped.is_loopback:
            return True
    return False


def _check_sockaddr(sock: socket.socket, address: object) -> None:
    family = getattr(sock, "family", None)
    unix_family = getattr(socket, "AF_UNIX", None)
    if unix_family is not None and family == unix_family:
        return
    if isinstance(address, (tuple, list)) and address:
        host = address[0]
        if _is_loopback_host(host):
            return
        raise NetworkBlockedError(
            f"socket connection to {address!r}",
            "non-loopback socket connection blocked",
        )
    if family in (getattr(socket, "AF_INET", None), getattr(socket, "AF_INET6", None)):
        raise NetworkBlockedError(
            f"socket connection to {address!r}",
            "non-loopback or malformed socket address blocked",
        )


def _extract_url(value: object) -> str:
    full_url = getattr(value, "full_url", None)
    if full_url is not None:
        return str(full_url)
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    if isinstance(value, os.PathLike):
        return os.fsdecode(value)
    return str(value)


def _check_url(url: str) -> None:
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError as exc:
        raise NetworkBlockedError(url, "malformed URL blocked") from exc
    scheme = (parsed.scheme or "").lower()
    if scheme in ("file", "data"):
        return
    hostname = parsed.hostname
    if not scheme and not hostname:
        return
    if hostname is None or not _is_loopback_host(hostname):
        raise NetworkBlockedError(url, "non-local URL blocked")


def _helper_name(token: str) -> str:
    name = token.replace("\\", "/").rsplit("/", 1)[-1].lower()
    if name.endswith(".exe"):
        name = name[:-4]
    return name


def _shell_tokens(command: str) -> list[str]:
    try:
        return shlex.split(command, posix=True)
    except ValueError:
        return command.split()


def _check_urls_in_text(text: str) -> None:
    for match in _HTTP_URL_RE.finditer(text):
        _check_url(match.group(0))


def _is_fake_helper_script(command: str, path_value: str | None) -> bool:
    """Treat a non-ELF executable found via PATH as a test-provided script."""
    resolved = shutil.which(command, path=path_value)
    if resolved is None:
        return False
    try:
        with open(resolved, "rb") as handle:
            magic = handle.read(4)
    except OSError:
        return False
    return magic != b"\x7fELF"


def _block_if_real_helper(command: str, path_value: str | None, label: str) -> None:
    if _helper_name(command) not in _BLOCKED_HELPERS:
        return
    if _is_fake_helper_script(command, path_value):
        return
    raise NetworkBlockedError(
        command,
        f"{label} blocked in tests",
    )


def _check_subprocess_command(args: object, shell: bool, executable: object, env: object) -> None:
    tokens: list[str] = []
    if isinstance(args, (str, bytes, os.PathLike)):
        command = os.fsdecode(args)
        tokens = _shell_tokens(command) if shell else [command]
        check_texts = [command]
    else:
        tokens = [os.fsdecode(item) for item in args]  # type: ignore[arg-type]
        check_texts = tokens

    path_value: str | None = None
    if isinstance(env, Mapping):
        raw_path = env.get("PATH")
        if raw_path is None:
            raw_path = env.get(b"PATH")  # type: ignore[arg-type]
        if raw_path is not None:
            path_value = os.fsdecode(raw_path)
    if path_value is None:
        path_value = os.environ.get("PATH", os.defpath)

    if executable is not None:
        executable_text = os.fsdecode(executable)
        _block_if_real_helper(executable_text, path_value, "network helper executable")
        tokens.append(executable_text)

    if tokens:
        first = tokens[0].strip()
        if first.lower() in ("env", "command", "sudo", "nohup"):
            remaining = [token for token in tokens[1:] if not token.startswith("-") and "=" not in token]
            if remaining:
                first = remaining[0]
        _block_if_real_helper(first, path_value, "network helper command")

    for text in check_texts:
        _check_urls_in_text(text)


@contextlib.contextmanager
def network_guard() -> Iterator[None]:
    """Install the offline network guard and restore all patches afterwards."""
    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex
    original_create_connection = socket.create_connection
    original_getaddrinfo = socket.getaddrinfo
    original_urlopen = urllib.request.urlopen
    original_opener_open = urllib.request.OpenerDirector.open
    original_http_connect = http.client.HTTPConnection.connect
    original_popen_init = subprocess.Popen.__init__

    def guarded_connect(self: socket.socket, address: object) -> Any:
        _check_sockaddr(self, address)
        return original_connect(self, address)

    def guarded_connect_ex(self: socket.socket, address: object) -> Any:
        _check_sockaddr(self, address)
        return original_connect_ex(self, address)

    def guarded_create_connection(address: object, *args: Any, **kwargs: Any) -> Any:
        if not isinstance(address, (tuple, list)) or not address:
            raise NetworkBlockedError(address, "malformed connection address blocked")
        host = address[0]
        if not _is_loopback_host(host):
            raise NetworkBlockedError(
                f"create_connection to {address!r}",
                "non-loopback socket connection blocked",
            )
        return original_create_connection(address, *args, **kwargs)

    def guarded_getaddrinfo(
        host: object,
        port: object,
        family: int = 0,
        type: int = 0,
        proto: int = 0,
        flags: int = 0,
    ) -> Any:
        if host not in (None, "", b""):
            if not _is_loopback_host(host):
                raise NetworkBlockedError(
                    f"getaddrinfo({host!r}, {port!r})",
                    "non-loopback name resolution blocked",
                )
        return original_getaddrinfo(host, port, family, type, proto, flags)

    def guarded_urlopen(url: object, *args: Any, **kwargs: Any) -> Any:
        _check_url(_extract_url(url))
        return original_urlopen(url, *args, **kwargs)

    def guarded_opener_open(self: urllib.request.OpenerDirector, fullurl: object, *args: Any, **kwargs: Any) -> Any:
        _check_url(_extract_url(fullurl))
        return original_opener_open(self, fullurl, *args, **kwargs)

    def guarded_http_connect(self: http.client.HTTPConnection) -> Any:
        if not _is_loopback_host(self.host):
            raise NetworkBlockedError(
                f"HTTPConnection to {self.host!r}:{self.port!r}",
                "non-loopback HTTP connection blocked",
            )
        return original_http_connect(self)

    def guarded_popen_init(self: subprocess.Popen, args: object, *popenargs: Any, **kwargs: Any) -> Any:
        positional = list(popenargs)
        if "shell" in kwargs:
            shell = bool(kwargs["shell"])
        elif len(positional) > 7:
            shell = bool(positional[7])
        else:
            shell = False
        if "executable" in kwargs:
            executable = kwargs["executable"]
        elif len(positional) > 1:
            executable = positional[1]
        else:
            executable = None
        if "env" in kwargs:
            child_env = kwargs["env"]
        elif len(positional) > 9:
            child_env = positional[9]
        else:
            child_env = None
        _check_subprocess_command(args, shell, executable, child_env)
        return original_popen_init(self, args, *popenargs, **kwargs)

    socket.socket.connect = guarded_connect  # type: ignore[method-assign]
    socket.socket.connect_ex = guarded_connect_ex  # type: ignore[method-assign]
    socket.create_connection = guarded_create_connection  # type: ignore[assignment]
    socket.getaddrinfo = guarded_getaddrinfo  # type: ignore[assignment]
    urllib.request.urlopen = guarded_urlopen  # type: ignore[assignment]
    urllib.request.OpenerDirector.open = guarded_opener_open  # type: ignore[method-assign]
    http.client.HTTPConnection.connect = guarded_http_connect  # type: ignore[method-assign]
    subprocess.Popen.__init__ = guarded_popen_init  # type: ignore[method-assign]
    try:
        yield
    finally:
        socket.socket.connect = original_connect  # type: ignore[method-assign]
        socket.socket.connect_ex = original_connect_ex  # type: ignore[method-assign]
        socket.create_connection = original_create_connection  # type: ignore[assignment]
        socket.getaddrinfo = original_getaddrinfo  # type: ignore[assignment]
        urllib.request.urlopen = original_urlopen  # type: ignore[assignment]
        urllib.request.OpenerDirector.open = original_opener_open  # type: ignore[method-assign]
        http.client.HTTPConnection.connect = original_http_connect  # type: ignore[method-assign]
        subprocess.Popen.__init__ = original_popen_init  # type: ignore[method-assign]


@pytest.fixture(scope="session", autouse=True)
def block_real_network() -> Iterator[None]:
    """Block all real external network access for the entire test session."""
    with network_guard():
        yield


@pytest.fixture
def isolated_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Change the current working directory to a fresh temporary directory."""
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _apply_offline_env(env: dict[str, str]) -> dict[str, str]:
    env.pop("ANTHROPIC_API_KEY", None)
    for key in _PROXY_ENV_KEYS:
        env[key] = _BLOCKED_PROXY_URL
    env["NO_PROXY"] = _LOOPBACK_NO_PROXY
    env["no_proxy"] = _LOOPBACK_NO_PROXY
    if "PATH" not in env:
        env["PATH"] = os.defpath
    return env


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> Mapping[str, str]:
    """Mutate the process environment for offline tests and restore afterwards."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    for key in _PROXY_ENV_KEYS:
        monkeypatch.setenv(key, _BLOCKED_PROXY_URL)
    monkeypatch.setenv("NO_PROXY", _LOOPBACK_NO_PROXY)
    monkeypatch.setenv("no_proxy", _LOOPBACK_NO_PROXY)
    return os.environ


@pytest.fixture
def subprocess_env() -> dict[str, str]:
    """Return a copy of the environment suitable for offline subprocesses."""
    return _apply_offline_env(dict(os.environ))


@pytest.fixture
def roms_root(tmp_path: Path) -> Path:
    """Provide a fresh writable ROMs root directory."""
    path = tmp_path / "roms"
    path.mkdir()
    return path


@pytest.fixture
def state_dir(tmp_path: Path) -> Path:
    """Provide a fresh writable state directory."""
    path = tmp_path / "state"
    path.mkdir()
    return path


@pytest.fixture
def tmp(tmp_path: Path) -> Path:
    """Provide a fresh writable temporary working directory."""
    path = tmp_path / "tmp"
    path.mkdir()
    return path


class FakeClock:
    """Deterministic clock whose sleep advances virtual time without waiting."""

    def __init__(self, start: float = 0.0) -> None:
        self._now = float(start)
        self.sleeps: list[float] = []

    def now(self) -> float:
        return self._now

    def time(self) -> float:
        return self._now

    def monotonic(self) -> float:
        return self._now

    def __call__(self) -> float:
        return self._now

    def sleep(self, seconds: float) -> None:
        amount = float(seconds)
        if amount < 0:
            raise ValueError("sleep duration must be non-negative")
        self.sleeps.append(amount)
        self._now += amount

    def advance(self, seconds: float) -> float:
        amount = float(seconds)
        if amount < 0:
            raise ValueError("advance duration must be non-negative")
        self._now += amount
        return self._now

    def set(self, value: float) -> float:
        self._now = float(value)
        return self._now


@pytest.fixture
def fake_clock() -> FakeClock:
    """Provide a fresh FakeClock starting at time zero."""
    return FakeClock()


@pytest.fixture
def scripted_console() -> Any:
    """Return a factory building recorded rich Consoles with fixed geometry."""
    console_module = importlib.import_module("rich.console")

    def make(width: int = 80, height: int = 24) -> Any:
        return console_module.Console(
            file=StringIO(),
            force_terminal=True,
            width=width,
            height=height,
            record=True,
        )

    return make


def feed_keys(ui: object, keys: Sequence[object] | str) -> object:
    """Feed a sequence of key tokens to a UI object using its key seam."""
    for key in keys:
        for method_name in ("feed_key", "handle_key", "on_key", "process_key", "press"):
            handler = getattr(ui, method_name, None)
            if callable(handler):
                handler(key)
                break
        else:
            if callable(ui):
                ui(key)
            else:
                raise TypeError("ui does not expose a callable key handling method")
    return ui


@pytest.fixture(name="feed_keys")
def feed_keys_fixture() -> Any:
    """Expose the feed_keys helper as a fixture for tests that prefer it."""
    return feed_keys


class _NoRichEnv(dict):
    """Subprocess environment mapping whose PYTHONPATH shadows rich with ImportError."""

    def __init__(self, root: Path, env: Mapping[str, str]) -> None:
        super().__init__(env)
        self.path = root
        self.pythonpath = str(root)

    @property
    def env(self) -> dict[str, str]:
        return dict(self)

    def run(self, args: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        kwargs.setdefault("env", dict(self))
        kwargs.setdefault("capture_output", True)
        kwargs.setdefault("text", True)
        return subprocess.run(args, **kwargs)


@pytest.fixture
def no_rich(tmp_path: Path, subprocess_env: dict[str, str]) -> _NoRichEnv:
    """Build a subprocess environment where importing rich raises ImportError."""
    root = tmp_path / "no_rich"
    package = root / "rich"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text(
        'raise ImportError("rich is unavailable in this test")\n',
        encoding="utf-8",
    )
    env = dict(subprocess_env)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(root) if not existing else f"{root}{os.pathsep}{existing}"
    return _NoRichEnv(root, env)
