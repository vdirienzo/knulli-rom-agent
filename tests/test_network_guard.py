"""Self-tests for the session-wide offline network guard."""

from __future__ import annotations

import http.client
import os
import socket
import subprocess
import sys
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Iterator

import pytest

import importlib
NetworkBlockedError = importlib.import_module("conftest").NetworkBlockedError


RESERVED_EXTERNAL_HOST = "192.0.2.1"
RESERVED_EXTERNAL_URL = f"http://{RESERVED_EXTERNAL_HOST}/guard"
BLOCKED_HELPERS = [
    "curl",
    "wget",
    "rsync",
    "ssh",
    "scp",
    "sftp",
    "ftp",
    "nc",
    "ncat",
    "git",
]


class _LocalHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        body = b"local-ok"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        return


@pytest.fixture
def local_http_server() -> Iterator[int]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _LocalHandler)
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.01},
        daemon=True,
    )
    thread.start()
    try:
        yield int(server.server_address[1])
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_external_socket_connect_blocked() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.05)
        with pytest.raises(NetworkBlockedError):
            sock.connect((RESERVED_EXTERNAL_HOST, 80))


def test_external_socket_connect_ex_blocked() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.05)
        with pytest.raises(NetworkBlockedError):
            sock.connect_ex((RESERVED_EXTERNAL_HOST, 80))


def test_external_create_connection_blocked() -> None:
    with pytest.raises(NetworkBlockedError):
        socket.create_connection((RESERVED_EXTERNAL_HOST, 80), timeout=0.05)


def test_external_getaddrinfo_blocked() -> None:
    with pytest.raises(NetworkBlockedError):
        socket.getaddrinfo(RESERVED_EXTERNAL_HOST, 443, flags=socket.AI_NUMERICHOST)


def test_external_urlopen_blocked() -> None:
    with pytest.raises(NetworkBlockedError):
        urllib.request.urlopen(RESERVED_EXTERNAL_URL, timeout=0.05)


def test_external_opener_open_blocked() -> None:
    opener = urllib.request.build_opener()
    with pytest.raises(NetworkBlockedError):
        opener.open(RESERVED_EXTERNAL_URL, timeout=0.05)


def test_external_http_connection_blocked() -> None:
    connection = http.client.HTTPConnection(RESERVED_EXTERNAL_HOST, 80, timeout=0.05)
    try:
        with pytest.raises(NetworkBlockedError):
            connection.connect()
    finally:
        connection.close()


@pytest.mark.parametrize("helper", BLOCKED_HELPERS)
def test_blocked_helper_subprocess(helper: str) -> None:
    with pytest.raises(NetworkBlockedError):
        subprocess.run([helper, "--version"], capture_output=True, text=True, timeout=2)


def test_fake_helper_script_in_temporary_path_allowed(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "rsync"
    script.write_text("#!/bin/sh\nprintf 'fake-rsync\\n'\n", encoding="utf-8")
    script.chmod(0o755)
    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', os.defpath)}"
    result = subprocess.run(
        ["rsync", "source/", "host:/remote/"],
        capture_output=True,
        text=True,
        timeout=5,
        env=env,
    )
    assert result.returncode == 0
    assert result.stdout == "fake-rsync\n"


def test_subprocess_with_non_loopback_url_argument_blocked() -> None:
    with pytest.raises(NetworkBlockedError):
        subprocess.run(
            [sys.executable, "-c", "print('must not run')", RESERVED_EXTERNAL_URL],
            capture_output=True,
            text=True,
            timeout=5,
        )


def test_shell_subprocess_with_non_loopback_url_argument_blocked() -> None:
    with pytest.raises(NetworkBlockedError):
        subprocess.run(
            f"echo {RESERVED_EXTERNAL_URL}",
            shell=True,
            capture_output=True,
            text=True,
            timeout=2,
        )


def test_python_subprocess_allowed(subprocess_env: dict[str, str]) -> None:
    result = subprocess.run(
        [sys.executable, "-c", "print('subprocess-ok')"],
        capture_output=True,
        text=True,
        timeout=10,
        env=subprocess_env,
    )
    assert result.returncode == 0
    assert result.stdout == "subprocess-ok\n"


def test_python_subprocess_with_loopback_url_argument_allowed(subprocess_env: dict[str, str]) -> None:
    result = subprocess.run(
        [sys.executable, "-c", "import sys; print(sys.argv[1])", "http://127.0.0.1:9/"],
        capture_output=True,
        text=True,
        timeout=10,
        env=subprocess_env,
    )
    assert result.returncode == 0
    assert result.stdout == "http://127.0.0.1:9/\n"


def test_loopback_getaddrinfo_allowed() -> None:
    numeric = socket.getaddrinfo("127.0.0.1", 80, type=socket.SOCK_STREAM)
    assert numeric
    named = socket.getaddrinfo("localhost", 80, type=socket.SOCK_STREAM)
    assert named


def test_loopback_http_urlopen_and_http_connection_allowed(local_http_server: int) -> None:
    port = local_http_server
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as response:
        assert response.status == 200
        assert response.read() == b"local-ok"

    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        connection.request("GET", "/health")
        response = connection.getresponse()
        assert response.status == 200
        assert response.read() == b"local-ok"
    finally:
        connection.close()


def test_loopback_socket_connection_allowed(local_http_server: int) -> None:
    port = local_http_server
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(2)
        sock.connect(("127.0.0.1", port))
        sock.sendall(b"GET /health HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n")
        assert sock.recv(64).startswith(b"HTTP/1.0 200")

    with socket.create_connection(("127.0.0.1", port), timeout=2) as sock:
        sock.sendall(b"GET /health HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n")
        assert sock.recv(64).startswith(b"HTTP/1.0 200")


def test_unix_socket_connection_allowed(tmp_path: Path) -> None:
    socket_path = tmp_path / "guard.sock"
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        server.bind(str(socket_path))
        server.listen(1)
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            client.connect(str(socket_path))
            accepted, _ = server.accept()
            accepted.close()
        finally:
            client.close()
    finally:
        server.close()
