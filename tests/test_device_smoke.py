"""Tests for scripts/device_smoke.sh run against the project without network."""

from __future__ import annotations

import os
import subprocess
import textwrap
from pathlib import Path
from typing import Mapping

import pytest


REPO_ROOT = Path(__file__).resolve().parent.parent
SMOKE_SCRIPT = REPO_ROOT / "scripts" / "device_smoke.sh"

SITECUSTOMIZE = textwrap.dedent(
    """
    import socket

    _real_connect = socket.socket.connect
    _real_connect_ex = socket.socket.connect_ex


    def _is_loopback(host):
        text = str(host).strip().lower()
        if text.startswith("[") and text.endswith("]"):
            text = text[1:-1]
        return text in ("localhost", "127.0.0.1", "::1")


    def _check(address, sock):
        if getattr(sock, "family", None) == getattr(socket, "AF_UNIX", None):
            return
        if isinstance(address, tuple) and address and _is_loopback(address[0]):
            return
        raise OSError("network disabled in tests")


    def _guarded_connect(self, address):
        _check(address, self)
        return _real_connect(self, address)


    def _guarded_connect_ex(self, address):
        _check(address, self)
        return _real_connect_ex(self, address)


    def _guarded_create_connection(address, *args, **kwargs):
        if not isinstance(address, tuple) or not address or not _is_loopback(address[0]):
            raise OSError("network disabled in tests")
        raise OSError("network disabled in tests")


    def _guarded_getaddrinfo(host, port, *args, **kwargs):
        if host not in (None, "", b"") and not _is_loopback(host):
            raise socket.gaierror("network disabled in tests")
        return _real_getaddrinfo(host, port, *args, **kwargs)


    _real_getaddrinfo = socket.getaddrinfo
    socket.socket.connect = _guarded_connect
    socket.socket.connect_ex = _guarded_connect_ex
    socket.create_connection = _guarded_create_connection
    socket.getaddrinfo = _guarded_getaddrinfo
    """
).lstrip()


def _write_sitecustomize(tmp_path: Path) -> Path:
    directory = tmp_path / "guard"
    directory.mkdir()
    (directory / "sitecustomize.py").write_text(SITECUSTOMIZE, encoding="utf-8")
    return directory


def _run_smoke(
    tmp_path: Path,
    subprocess_env: Mapping[str, str],
    *args: str,
) -> tuple[subprocess.CompletedProcess[str], Path]:
    guard_dir = _write_sitecustomize(tmp_path)
    tmpdir = tmp_path / "tmp"
    tmpdir.mkdir()
    env = dict(subprocess_env)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(guard_dir) + (os.pathsep + existing if existing else "")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["TMPDIR"] = str(tmpdir)
    env["LANG"] = "en_US.UTF-8"
    env["LC_ALL"] = "en_US.UTF-8"
    result = subprocess.run(
        ["/bin/sh", str(SMOKE_SCRIPT), *args],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    return result, tmpdir


def _repo_snapshot() -> set[str]:
    snapshot: set[str] = set()
    for path in REPO_ROOT.rglob("*"):
        if not path.is_file():
            continue
        relative = path.relative_to(REPO_ROOT).as_posix()
        if relative.startswith(".pytest_cache/"):
            continue
        snapshot.add(relative)
    return snapshot


def test_device_smoke_passes_offline_and_leaves_repository_clean(
    tmp_path: Path,
    subprocess_env: Mapping[str, str],
) -> None:
    before = _repo_snapshot()
    result, tmpdir = _run_smoke(tmp_path, subprocess_env)
    after = _repo_snapshot()
    assert result.returncode == 0, result.stdout + result.stderr
    assert "FAIL:" not in result.stdout, result.stdout
    assert "PASS: Python version" in result.stdout
    assert "PASS: main.py --version" in result.stdout
    assert "PASS: main.py --check" in result.stdout
    assert "PASS: offline dry-run" in result.stdout
    assert "SKIP: online search not requested" in result.stdout
    assert "device smoke test passed" in result.stdout
    assert after == before
    assert list(tmpdir.iterdir()) == []
    assert not (REPO_ROOT / "roms").exists()
    assert not (REPO_ROOT / "state").exists()


def test_device_smoke_online_skips_cleanly_without_network(
    tmp_path: Path,
    subprocess_env: Mapping[str, str],
) -> None:
    result, tmpdir = _run_smoke(tmp_path, subprocess_env, "--online")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "FAIL:" not in result.stdout, result.stdout
    assert "PASS: offline dry-run" in result.stdout
    assert "SKIP: online search skipped (no network access to archive.org)" in result.stdout
    assert list(tmpdir.iterdir()) == []


def test_device_smoke_help_exits_zero(tmp_path: Path, subprocess_env: Mapping[str, str]) -> None:
    result, _tmpdir = _run_smoke(tmp_path, subprocess_env, "--help")
    assert result.returncode == 0
    assert "device_smoke.sh" in result.stdout
