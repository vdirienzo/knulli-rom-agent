"""Tests for scripts/fetch_wheels.py and scripts/bootstrap.sh."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import ModuleType
from typing import Any, Iterator, Optional

import pytest


REPO_ROOT = Path(__file__).resolve().parent.parent
FETCH_SCRIPT = REPO_ROOT / "scripts" / "fetch_wheels.py"
BOOTSTRAP_SCRIPT = REPO_ROOT / "scripts" / "bootstrap.sh"

# (display name, normalized dist name, version, filename, import name)
WHEEL_SPECS = (
    ("rich", "rich", "15.0.0", "rich-15.0.0-py3-none-any.whl", "rich"),
    ("pygments", "pygments", "2.21.0", "pygments-2.21.0-py3-none-any.whl", "pygments"),
    (
        "markdown-it-py",
        "markdown_it_py",
        "4.4.0",
        "markdown_it_py-4.4.0-py3-none-any.whl",
        "markdown_it",
    ),
    ("mdurl", "mdurl", "0.1.2", "mdurl-0.1.2-py3-none-any.whl", "mdurl"),
)
WHEEL_FILENAMES = tuple(spec[3] for spec in WHEEL_SPECS)
DIST_INFO_DIRS = {
    display: f"{dist}-{version}.dist-info"
    for display, dist, version, _filename, _import in WHEEL_SPECS
}


def _load_fetch_wheels() -> ModuleType:
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec = importlib.util.spec_from_file_location(
            "fetch_wheels_under_test", FETCH_SCRIPT
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module
    finally:
        sys.dont_write_bytecode = previous


fetch_wheels = _load_fetch_wheels()


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    monkeypatch.setattr(fetch_wheels, "PROJECT_ROOT", root)
    return root


def _dead_pid(start: int = 999000) -> int:
    pid = start
    for _ in range(10000):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return pid
        except PermissionError:
            pass
        pid += 1
    raise AssertionError("could not find an unused PID")


def _write_wheel(
    path: Path,
    display_name: str,
    dist_name: str,
    version: str,
    import_name: str,
    *,
    init_content: Optional[str] = None,
    extra_members: Optional[list[tuple[str, bytes, Optional[int]]]] = None,
) -> None:
    dist_info = f"{dist_name}-{version}.dist-info"
    if init_content is None:
        init_content = f'__version__ = "{version}"\n'
    members = {
        f"{import_name}/__init__.py": init_content.encode("utf-8"),
        f"{dist_info}/METADATA": (
            f"Metadata-Version: 2.1\nName: {display_name}\nVersion: {version}\n"
        ).encode("utf-8"),
        f"{dist_info}/WHEEL": (
            "Wheel-Version: 1.0\n"
            "Generator: test\n"
            "Root-Is-Purelib: true\n"
            "Tag: py3-none-any\n"
        ).encode("utf-8"),
        f"{dist_info}/RECORD": b"",
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in members.items():
            archive.writestr(name, data)
        for name, data, mode in extra_members or []:
            if mode is not None:
                info = zipfile.ZipInfo(name)
                info.external_attr = mode << 16
                archive.writestr(info, data)
            else:
                archive.writestr(name, data)


def _build_wheels(
    wheel_dir: Path,
    *,
    init_contents: Optional[dict[str, str]] = None,
    extra_members: Optional[dict[str, list[tuple[str, bytes, Optional[int]]]]] = None,
) -> None:
    wheel_dir.mkdir(parents=True, exist_ok=True)
    init_contents = init_contents or {}
    extra_members = extra_members or {}
    for display, dist, version, filename, import_name in WHEEL_SPECS:
        _write_wheel(
            wheel_dir / filename,
            display,
            dist,
            version,
            import_name,
            init_content=init_contents.get(import_name),
            extra_members=extra_members.get(filename),
        )


def _make_lock(
    wheel_dir: Path,
    lock_path: Path,
    *,
    url_prefix: str = "https://example.invalid/wheels/",
    mutate: Optional[Any] = None,
) -> dict[str, Any]:
    packages: list[dict[str, Any]] = []
    for display, _dist, version, filename, _import in WHEEL_SPECS:
        wheel_path = wheel_dir / filename
        if wheel_path.is_file():
            digest = hashlib.sha256(wheel_path.read_bytes()).hexdigest()
        else:
            digest = hashlib.sha256(filename.encode("utf-8")).hexdigest()
        packages.append(
            {
                "name": display,
                "version": version,
                "filename": filename,
                "url": f"{url_prefix}{filename}",
                "sha256": digest,
                "requires_python": ">=3.10",
            }
        )
    data: dict[str, Any] = {
        "lock_version": 1,
        "python_min": "3.10",
        "packages": packages,
    }
    if mutate is not None:
        mutate(data)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return data


def _install_base(
    project: Path,
    tmp_path: Path,
) -> tuple[Path, Path, Path]:
    wheel_dir = tmp_path / "wheels"
    _build_wheels(wheel_dir)
    lock_path = project / "requirements.lock"
    _make_lock(wheel_dir, lock_path)
    vendor = project / "vendor"
    result = fetch_wheels.main(
        [
            "--lock",
            str(lock_path),
            "--vendor",
            str(vendor),
            "--wheel-dir",
            str(wheel_dir),
        ]
    )
    assert result == 0
    return wheel_dir, lock_path, vendor


def _assert_no_staging_or_backups(project: Path, vendor: Path) -> None:
    assert not list(project.glob(".vendor-tmp-*"))
    assert not list(vendor.parent.glob(f"{vendor.name}.old.*"))


def test_offline_install_writes_marker_only_in_staging_before_swap(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wheel_dir = tmp_path / "wheels"
    _build_wheels(wheel_dir)
    lock_path = project / "requirements.lock"
    _make_lock(wheel_dir, lock_path)
    vendor = project / "vendor"
    vendor.mkdir()
    (vendor / "sentinel.txt").write_text("old vendor\n", encoding="utf-8")

    real_replace = os.replace
    first_rename: list[tuple[Path, Path]] = []
    swaps: list[tuple[Path, Path]] = []

    def spy_replace(src: Any, dst: Any) -> Any:
        src_path = Path(src)
        dst_path = Path(dst)
        if src_path == vendor and dst_path.name.startswith("vendor.old."):
            first_rename.append((src_path, dst_path))
            assert not (src_path / ".wheel-lock.json").exists()
        if dst_path == vendor and ".vendor-tmp-" in src_path.parent.name:
            swaps.append((src_path, dst_path))
            assert (src_path / ".wheel-lock.json").is_file()
            assert (src_path / "rich" / "__init__.py").is_file()
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", spy_replace)
    result = fetch_wheels.main(
        [
            "--lock",
            str(lock_path),
            "--vendor",
            str(vendor),
            "--wheel-dir",
            str(wheel_dir),
        ]
    )
    assert result == 0
    assert len(first_rename) == 1
    assert len(swaps) == 1
    assert not (vendor / "sentinel.txt").exists()
    marker_path = vendor / ".wheel-lock.json"
    assert marker_path.is_file()
    marker = json.loads(marker_path.read_text(encoding="utf-8"))
    assert marker["lock_sha256"] == hashlib.sha256(lock_path.read_bytes()).hexdigest()
    assert marker["packages"] == {
        "rich": "15.0.0",
        "pygments": "2.21.0",
        "markdown-it-py": "4.4.0",
        "mdurl": "0.1.2",
    }
    for _display, _dist, _version, _filename, import_name in WHEEL_SPECS:
        assert (vendor / import_name / "__init__.py").is_file()
    for dist_info in DIST_INFO_DIRS.values():
        assert (vendor / dist_info).is_dir()
    _assert_no_staging_or_backups(project, vendor)


def test_second_run_without_force_is_idempotent_and_does_not_reinstall(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wheel_dir, lock_path, vendor = _install_base(project, tmp_path)
    marker_before = (vendor / ".wheel-lock.json").read_bytes()
    rich_before = (vendor / "rich" / "__init__.py").read_bytes()
    shutil.rmtree(wheel_dir)

    def fail_replace(_src: Any, _dst: Any) -> Any:
        raise AssertionError("idempotent run must not swap directories")

    monkeypatch.setattr(os, "replace", fail_replace)
    result = fetch_wheels.main(
        [
            "--lock",
            str(lock_path),
            "--vendor",
            str(vendor),
            "--wheel-dir",
            str(wheel_dir),
        ]
    )
    assert result == 0
    assert (vendor / ".wheel-lock.json").read_bytes() == marker_before
    assert (vendor / "rich" / "__init__.py").read_bytes() == rich_before
    _assert_no_staging_or_backups(project, vendor)


def test_force_reinstalls_even_when_up_to_date(
    project: Path, tmp_path: Path
) -> None:
    wheel_dir, lock_path, vendor = _install_base(project, tmp_path)
    sentinel = vendor / "sentinel.txt"
    sentinel.write_text("remove me\n", encoding="utf-8")
    result = fetch_wheels.main(
        [
            "--lock",
            str(lock_path),
            "--vendor",
            str(vendor),
            "--wheel-dir",
            str(wheel_dir),
            "--force",
        ]
    )
    assert result == 0
    assert not sentinel.exists()
    assert (vendor / ".wheel-lock.json").is_file()
    _assert_no_staging_or_backups(project, vendor)


def test_bad_sha256_leaves_previous_vendor_intact(
    project: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wheel_dir, lock_path, vendor = _install_base(project, tmp_path)
    sentinel = vendor / "sentinel.txt"
    sentinel.write_text("keep me\n", encoding="utf-8")
    marker_before = (vendor / ".wheel-lock.json").read_bytes()
    rich_before = (vendor / "rich" / "__init__.py").read_bytes()

    def break_hash(data: dict[str, Any]) -> None:
        data["packages"][0]["sha256"] = "0" * 64

    _make_lock(wheel_dir, lock_path, mutate=break_hash)
    result = fetch_wheels.main(
        [
            "--lock",
            str(lock_path),
            "--vendor",
            str(vendor),
            "--wheel-dir",
            str(wheel_dir),
        ]
    )
    assert result == 1
    assert sentinel.read_text(encoding="utf-8") == "keep me\n"
    assert (vendor / ".wheel-lock.json").read_bytes() == marker_before
    assert (vendor / "rich" / "__init__.py").read_bytes() == rich_before
    _assert_no_staging_or_backups(project, vendor)
    error = capsys.readouterr().err.lower()
    assert "sha256" in error


def test_bad_sha256_fresh_install_creates_no_vendor_or_staging(
    project: Path, tmp_path: Path
) -> None:
    wheel_dir = tmp_path / "wheels"
    _build_wheels(wheel_dir)
    lock_path = project / "requirements.lock"

    def break_hash(data: dict[str, Any]) -> None:
        data["packages"][1]["sha256"] = "f" * 64

    _make_lock(wheel_dir, lock_path, mutate=break_hash)
    vendor = project / "vendor"
    result = fetch_wheels.main(
        [
            "--lock",
            str(lock_path),
            "--vendor",
            str(vendor),
            "--wheel-dir",
            str(wheel_dir),
        ]
    )
    assert result == 1
    assert not vendor.exists()
    _assert_no_staging_or_backups(project, vendor)


def test_missing_offline_wheel_fails_clearly(
    project: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wheel_dir = tmp_path / "wheels"
    _build_wheels(wheel_dir)
    lock_path = project / "requirements.lock"
    _make_lock(wheel_dir, lock_path)
    (wheel_dir / "mdurl-0.1.2-py3-none-any.whl").unlink()
    vendor = project / "vendor"
    result = fetch_wheels.main(
        [
            "--lock",
            str(lock_path),
            "--vendor",
            str(vendor),
            "--wheel-dir",
            str(wheel_dir),
        ]
    )
    assert result == 1
    assert not vendor.exists()
    _assert_no_staging_or_backups(project, vendor)
    assert "mdurl-0.1.2-py3-none-any.whl" in capsys.readouterr().err


@pytest.mark.parametrize(
    "bad_filename",
    [
        "rich-15.0.0.tar.gz",
        "rich-15.0.0-py3-none-manylinux_2_17_x86_64.whl",
        "rich-15.0.0-py2.py3-none-any.whl",
        "../rich-15.0.0-py3-none-any.whl",
        "nested/rich-15.0.0-py3-none-any.whl",
    ],
)
def test_non_pure_or_sdist_filename_is_rejected(
    project: Path,
    tmp_path: Path,
    bad_filename: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    wheel_dir = tmp_path / "wheels"
    _build_wheels(wheel_dir)
    lock_path = project / "requirements.lock"

    def bad_name(data: dict[str, Any]) -> None:
        data["packages"][0]["filename"] = bad_filename

    _make_lock(wheel_dir, lock_path, mutate=bad_name)
    vendor = project / "vendor"
    result = fetch_wheels.main(
        [
            "--lock",
            str(lock_path),
            "--vendor",
            str(vendor),
            "--wheel-dir",
            str(wheel_dir),
        ]
    )
    assert result == 1
    assert not vendor.exists()
    _assert_no_staging_or_backups(project, vendor)
    error = capsys.readouterr().err.lower()
    assert "filename" in error or "unsafe" in error


@pytest.mark.parametrize(
    "member, mode",
    [
        ("../evil.txt", None),
        ("/absolute-evil.txt", None),
        ("pkg\\evil.txt", None),
        ("rich/evil-link", stat.S_IFLNK | 0o777),
    ],
)
def test_unsafe_zip_member_is_rejected(
    project: Path,
    tmp_path: Path,
    member: str,
    mode: Optional[int],
    capsys: pytest.CaptureFixture[str],
) -> None:
    wheel_dir = tmp_path / "wheels"
    rich_filename = WHEEL_SPECS[0][3]
    _build_wheels(
        wheel_dir,
        extra_members={rich_filename: [(member, b"evil\n", mode)]},
    )
    lock_path = project / "requirements.lock"
    _make_lock(wheel_dir, lock_path)
    vendor = project / "vendor"
    result = fetch_wheels.main(
        [
            "--lock",
            str(lock_path),
            "--vendor",
            str(vendor),
            "--wheel-dir",
            str(wheel_dir),
        ]
    )
    assert result == 1
    assert not vendor.exists()
    assert not (tmp_path / "evil.txt").exists()
    assert not (project / "evil.txt").exists()
    assert not (project / "absolute-evil.txt").exists()
    _assert_no_staging_or_backups(project, vendor)
    assert "unsafe wheel member" in capsys.readouterr().err.lower()


def test_import_failure_leaves_previous_vendor_intact(
    project: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wheel_dir, lock_path, vendor = _install_base(project, tmp_path)
    sentinel = vendor / "sentinel.txt"
    sentinel.write_text("keep me\n", encoding="utf-8")
    marker_before = (vendor / ".wheel-lock.json").read_bytes()
    rich_before = (vendor / "rich" / "__init__.py").read_bytes()

    _build_wheels(
        wheel_dir,
        init_contents={"rich": 'raise ImportError("broken rich wheel")\n'},
    )
    _make_lock(wheel_dir, lock_path)
    result = fetch_wheels.main(
        [
            "--lock",
            str(lock_path),
            "--vendor",
            str(vendor),
            "--wheel-dir",
            str(wheel_dir),
        ]
    )
    assert result == 1
    assert sentinel.read_text(encoding="utf-8") == "keep me\n"
    assert (vendor / ".wheel-lock.json").read_bytes() == marker_before
    assert (vendor / "rich" / "__init__.py").read_bytes() == rich_before
    _assert_no_staging_or_backups(project, vendor)
    error = capsys.readouterr().err.lower()
    assert "import validation failed" in error
    assert "broken rich wheel" in error


def test_second_rename_failure_restores_backup_and_previous_vendor(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wheel_dir, lock_path, vendor = _install_base(project, tmp_path)
    sentinel = vendor / "sentinel.txt"
    sentinel.write_text("keep me\n", encoding="utf-8")
    marker_before = (vendor / ".wheel-lock.json").read_bytes()
    rich_before = (vendor / "rich" / "__init__.py").read_bytes()

    real_replace = os.replace
    calls: list[tuple[Path, Path]] = []

    def flaky_replace(src: Any, dst: Any) -> Any:
        src_path = Path(src)
        dst_path = Path(dst)
        calls.append((src_path, dst_path))
        if len(calls) == 2:
            raise OSError("simulated second rename failure")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", flaky_replace)
    result = fetch_wheels.main(
        [
            "--lock",
            str(lock_path),
            "--vendor",
            str(vendor),
            "--wheel-dir",
            str(wheel_dir),
            "--force",
        ]
    )
    assert result == 1
    assert len(calls) == 3
    backup_path = vendor.parent / f"vendor.old.{os.getpid()}"
    assert calls[0] == (vendor, backup_path)
    assert calls[1][1] == vendor
    assert ".vendor-tmp-" in calls[1][0].parent.name
    assert calls[2] == (backup_path, vendor)
    assert vendor.is_dir()
    assert sentinel.read_text(encoding="utf-8") == "keep me\n"
    assert (vendor / ".wheel-lock.json").read_bytes() == marker_before
    assert (vendor / "rich" / "__init__.py").read_bytes() == rich_before
    _assert_no_staging_or_backups(project, vendor)


def test_startup_recovery_restores_newest_backup(
    project: Path, tmp_path: Path
) -> None:
    wheel_dir, lock_path, vendor = _install_base(project, tmp_path)
    marker_before = (vendor / ".wheel-lock.json").read_bytes()
    newest_pid = _dead_pid(999000)
    older_pid = _dead_pid(999500)
    newest = project / f"vendor.old.{newest_pid}"
    older = project / f"vendor.old.{older_pid}"
    vendor.replace(newest)
    older.mkdir()
    (older / "older-sentinel.txt").write_text("older\n", encoding="utf-8")
    now = time.time()
    os.utime(older, (now - 2000, now - 2000))
    os.utime(newest, (now - 10, now - 10))
    shutil.rmtree(wheel_dir)

    result = fetch_wheels.main(
        [
            "--lock",
            str(lock_path),
            "--vendor",
            str(vendor),
            "--wheel-dir",
            str(tmp_path / "missing-wheels"),
        ]
    )
    assert result == 0
    assert vendor.is_dir()
    assert (vendor / ".wheel-lock.json").read_bytes() == marker_before
    assert not (vendor / "older-sentinel.txt").exists()
    assert not newest.exists()
    assert not older.exists()
    _assert_no_staging_or_backups(project, vendor)


def test_cleanup_removes_stale_temps_and_backups_but_not_active(
    project: Path, tmp_path: Path
) -> None:
    _wheel_dir, lock_path, vendor = _install_base(project, tmp_path)
    dead_pid = _dead_pid(999000)
    active_pid = os.getpid()
    now = time.time()

    stale_tmp = project / f".vendor-tmp-{dead_pid}"
    stale_tmp.mkdir()
    (stale_tmp / "partial.whl").write_bytes(b"stale")

    old_unknown = project / ".vendor-tmp-oldunknown"
    old_unknown.mkdir()
    (old_unknown / "partial.whl").write_bytes(b"stale")
    os.utime(old_unknown, (now - 90000, now - 90000))

    fresh_unknown = project / ".vendor-tmp-freshunknown"
    fresh_unknown.mkdir()
    (fresh_unknown / "partial.whl").write_bytes(b"active")

    active_tmp = project / f".vendor-tmp-{active_pid}"
    active_tmp.mkdir()
    (active_tmp / "keep.txt").write_text("active staging\n", encoding="utf-8")
    os.utime(active_tmp, (now - 90000, now - 90000))

    stale_backup = project / f"vendor.old.{dead_pid}"
    stale_backup.mkdir()
    (stale_backup / "old.txt").write_text("stale backup\n", encoding="utf-8")

    active_backup = project / f"vendor.old.{active_pid}"
    active_backup.mkdir()
    (active_backup / "keep.txt").write_text("active backup\n", encoding="utf-8")

    result = fetch_wheels.main(
        [
            "--lock",
            str(lock_path),
            "--vendor",
            str(vendor),
        ]
    )
    assert result == 0
    assert not stale_tmp.exists()
    assert not old_unknown.exists()
    assert fresh_unknown.exists()
    assert active_tmp.exists()
    assert (active_tmp / "keep.txt").read_text(encoding="utf-8") == "active staging\n"
    assert not stale_backup.exists()
    assert active_backup.exists()
    assert (active_backup / "keep.txt").read_text(encoding="utf-8") == "active backup\n"


class _LocalWheelHandler(BaseHTTPRequestHandler):
    wheel_dir: Path = Path(".")
    requests: list[tuple[str, str]] = []

    def do_GET(self) -> None:
        filename = self.path.lstrip("/")
        user_agent = self.headers.get("User-Agent", "")
        type(self).requests.append((filename, user_agent))
        wheel_path = self.wheel_dir / filename
        if not wheel_path.is_file():
            self.send_response(404)
            self.end_headers()
            return
        data = wheel_path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format: str, *args: object) -> None:
        return


@pytest.fixture
def local_wheel_server(tmp_path: Path) -> Iterator[tuple[int, Path, list[tuple[str, str]]]]:
    wheel_dir = tmp_path / "served-wheels"
    _build_wheels(wheel_dir)
    requests: list[tuple[str, str]] = []

    class Handler(_LocalWheelHandler):
        pass

    Handler.wheel_dir = wheel_dir
    Handler.requests = requests
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.01},
        daemon=True,
    )
    thread.start()
    try:
        yield int(server.server_address[1]), wheel_dir, requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_online_loopback_seam_installs_and_sends_user_agent(
    project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    local_wheel_server: tuple[int, Path, list[tuple[str, str]]],
) -> None:
    port, wheel_dir, requests = local_wheel_server
    for key in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost,::1")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost,::1")
    lock_path = project / "requirements.lock"
    _make_lock(wheel_dir, lock_path, url_prefix=f"http://127.0.0.1:{port}/")
    vendor = project / "vendor"

    strict_result = fetch_wheels.main(
        [
            "--lock",
            str(lock_path),
            "--vendor",
            str(vendor),
        ]
    )
    assert strict_result == 1
    assert requests == []
    assert not vendor.exists()

    result = fetch_wheels.main(
        [
            "--lock",
            str(lock_path),
            "--vendor",
            str(vendor),
        ],
        allow_insecure_loopback=True,
    )
    assert result == 0
    assert len(requests) == 4
    assert {name for name, _ua in requests} == set(WHEEL_FILENAMES)
    assert all(user_agent == "KnulliROM-Agent/1.0" for _name, user_agent in requests)
    assert (vendor / ".wheel-lock.json").is_file()
    assert (vendor / "rich" / "__init__.py").is_file()
    _assert_no_staging_or_backups(project, vendor)


def test_normal_cli_main_rejects_insecure_loopback_url(
    project: Path, tmp_path: Path, subprocess_env: dict[str, str]
) -> None:
    wheel_dir = tmp_path / "wheels"
    _build_wheels(wheel_dir)
    lock_path = project / "requirements.lock"
    _make_lock(wheel_dir, lock_path, url_prefix="http://127.0.0.1:9/")
    vendor = project / "vendor"
    result = subprocess.run(
        [
            sys.executable,
            str(FETCH_SCRIPT),
            "--lock",
            str(lock_path),
            "--vendor",
            str(vendor),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        env=subprocess_env,
    )
    assert result.returncode == 1
    assert "https" in (result.stderr + result.stdout).lower()
    assert not vendor.exists()


class _FakeResponse:
    def __init__(self, data: bytes) -> None:
        self._stream = io.BytesIO(data)
        self.status = 200
        self.closed = False

    def read(self, size: int = -1) -> bytes:
        return self._stream.read(size)

    def close(self) -> None:
        self.closed = True


class _RetryingOpener:
    def __init__(self, wheel_dir: Path, failures_before_success: int) -> None:
        self.wheel_dir = wheel_dir
        self.failures_before_success = failures_before_success
        self.calls: list[tuple[str, Optional[str], Optional[int]]] = []

    def open(self, request: Any, timeout: Optional[int] = None) -> _FakeResponse:
        url = request.full_url
        user_agent = request.get_header("User-agent")
        self.calls.append((url, user_agent, timeout))
        filename = url.rsplit("/", 1)[-1]
        attempts_for_url = sum(1 for call_url, _ua, _t in self.calls if call_url == url)
        if attempts_for_url <= self.failures_before_success:
            raise urllib.error.URLError("transient network error")
        return _FakeResponse((self.wheel_dir / filename).read_bytes())


def test_online_injected_opener_retries_up_to_twice_with_user_agent(
    project: Path, tmp_path: Path
) -> None:
    wheel_dir = tmp_path / "wheels"
    _build_wheels(wheel_dir)
    lock_path = project / "requirements.lock"
    _make_lock(wheel_dir, lock_path, url_prefix="https://example.invalid/wheels/")
    vendor = project / "vendor"
    opener = _RetryingOpener(wheel_dir, failures_before_success=2)
    result = fetch_wheels.main(
        [
            "--lock",
            str(lock_path),
            "--vendor",
            str(vendor),
        ],
        opener=opener,
    )
    assert result == 0
    assert len(opener.calls) == 12
    assert all(user_agent == "KnulliROM-Agent/1.0" for _url, user_agent, _t in opener.calls)
    assert all(timeout == 20 for _url, _ua, timeout in opener.calls)
    assert (vendor / ".wheel-lock.json").is_file()
    assert (vendor / "mdurl" / "__init__.py").is_file()
    _assert_no_staging_or_backups(project, vendor)


def test_online_injected_opener_gives_up_after_two_retries(
    project: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wheel_dir = tmp_path / "wheels"
    _build_wheels(wheel_dir)
    lock_path = project / "requirements.lock"
    _make_lock(wheel_dir, lock_path, url_prefix="https://example.invalid/wheels/")
    vendor = project / "vendor"
    opener = _RetryingOpener(wheel_dir, failures_before_success=99)
    result = fetch_wheels.main(
        [
            "--lock",
            str(lock_path),
            "--vendor",
            str(vendor),
        ],
        opener=opener,
    )
    assert result == 1
    assert len(opener.calls) == 3
    assert not vendor.exists()
    _assert_no_staging_or_backups(project, vendor)
    assert "3 attempts" in capsys.readouterr().err


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8080/packages/rich-15.0.0-py3-none-any.whl",
        "http://localhost:8080/packages/rich-15.0.0-py3-none-any.whl",
        "http://[::1]:8080/packages/rich-15.0.0-py3-none-any.whl",
    ],
)
def test_loopback_seam_accepts_explicit_loopback_with_port(url: str) -> None:
    fetch_wheels._validate_url(url, "rich", True)


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/rich.whl",
        "http://127.0.0.2:8080/rich.whl",
        "http://localhost/rich.whl",
        "http://example.com:8080/rich.whl",
        "http://127.0.0.1.evil.example:8080/rich.whl",
        "ftp://127.0.0.1:8080/rich.whl",
    ],
)
def test_loopback_seam_rejects_other_insecure_urls(url: str) -> None:
    with pytest.raises(fetch_wheels.FetchWheelsError):
        fetch_wheels._validate_url(url, "rich", True)
    with pytest.raises(fetch_wheels.FetchWheelsError):
        fetch_wheels._validate_url(url, "rich", False)


def test_loopback_seam_accepts_https_without_seam() -> None:
    fetch_wheels._validate_url(
        "https://files.pythonhosted.org/packages/rich-15.0.0-py3-none-any.whl",
        "rich",
        False,
    )


def test_real_requirements_lock_is_valid() -> None:
    lock_path = REPO_ROOT / "requirements.lock"
    data = json.loads(lock_path.read_text(encoding="utf-8"))
    assert data["lock_version"] == 1
    assert data["python_min"] == "3.10"
    packages = data["packages"]
    assert isinstance(packages, list)
    assert len(packages) == 4
    assert {entry["name"] for entry in packages} == {
        "rich",
        "pygments",
        "markdown-it-py",
        "mdurl",
    }
    for entry in packages:
        for field in ("name", "version", "filename", "url", "sha256", "requires_python"):
            assert isinstance(entry[field], str) and entry[field]
        assert re.fullmatch(r"[0-9a-fA-F]{64}", entry["sha256"])
        assert entry["filename"].endswith("-py3-none-any.whl")
        assert "/" not in entry["filename"]
        assert "\\" not in entry["filename"]
        assert entry["url"].startswith("https://")
    parsed = fetch_wheels._load_lock(lock_path, False)
    assert parsed.lock_version == 1
    assert parsed.python_min == "3.10"
    assert len(parsed.packages) == 4


@pytest.mark.parametrize(
    "mutator",
    [
        lambda data: data.__setitem__("lock_version", 2),
        lambda data: data.__setitem__("python_min", "99.0"),
        lambda data: data["packages"][0].__setitem__("sha256", "not-a-hash"),
        lambda data: data["packages"][0].__setitem__(
            "url", "http://example.invalid/rich-15.0.0-py3-none-any.whl"
        ),
        lambda data: data["packages"][0].pop("requires_python"),
        lambda data: data["packages"][0].__setitem__("url", "file:///tmp/rich.whl"),
    ],
)
def test_invalid_lock_fields_are_rejected(
    project: Path, tmp_path: Path, mutator: Any
) -> None:
    wheel_dir = tmp_path / "wheels"
    _build_wheels(wheel_dir)
    lock_path = project / "requirements.lock"
    _make_lock(wheel_dir, lock_path, mutate=mutator)
    vendor = project / "vendor"
    result = fetch_wheels.main(
        [
            "--lock",
            str(lock_path),
            "--vendor",
            str(vendor),
            "--wheel-dir",
            str(wheel_dir),
        ]
    )
    assert result == 1
    assert not vendor.exists()
    _assert_no_staging_or_backups(project, vendor)


def _copy_scripts(project_root: Path) -> None:
    scripts_dir = project_root / "scripts"
    scripts_dir.mkdir(parents=True)
    shutil.copy2(BOOTSTRAP_SCRIPT, scripts_dir / "bootstrap.sh")
    shutil.copy2(FETCH_SCRIPT, scripts_dir / "fetch_wheels.py")


def _write_fake_python(bin_dir: Path, body: str) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / "python3"
    script.write_text(body, encoding="utf-8")
    script.chmod(0o755)


def test_bootstrap_fails_with_python_older_than_3_10(tmp_path: Path) -> None:
    project_root = tmp_path / "bootproj"
    _copy_scripts(project_root)
    bin_dir = tmp_path / "fakebin"
    _write_fake_python(
        bin_dir,
        "#!/bin/sh\n"
        'if [ "${1:-}" = "-c" ]; then\n'
        "    printf '3.9.18\\n'\n"
        "    exit 0\n"
        "fi\n"
        'echo "unexpected fetch execution" >&2\n'
        "exit 99\n",
    )
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}{os.pathsep}{os.defpath}"
    result = subprocess.run(
        ["sh", str(project_root / "scripts" / "bootstrap.sh"), "--lock", "x"],
        cwd=str(elsewhere),
        capture_output=True,
        text=True,
        timeout=10,
        env=env,
    )
    assert result.returncode != 0
    combined = result.stdout + result.stderr
    assert "Python 3.10 or newer is required" in combined
    assert "unexpected fetch execution" not in combined


def test_bootstrap_resolves_root_and_propagates_arguments(tmp_path: Path) -> None:
    project_root = tmp_path / "bootproj"
    _copy_scripts(project_root)
    bin_dir = tmp_path / "fakebin"
    log_path = tmp_path / "python-args.log"
    _write_fake_python(
        bin_dir,
        "#!/bin/sh\n"
        'if [ "${1:-}" = "-c" ]; then\n'
        "    printf '3.12.8\\n'\n"
        "    exit 0\n"
        "fi\n"
        'printf "%s\\n" "$@" > "$FAKE_PY_LOG"\n'
        "exit 0\n",
    )
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}{os.pathsep}{os.defpath}"
    env["FAKE_PY_LOG"] = str(log_path)
    args = [
        "--lock",
        str(tmp_path / "requirements.lock"),
        "--vendor",
        str(tmp_path / "vendor"),
        "--wheel-dir",
        str(tmp_path / "wheels"),
        "--force",
    ]
    result = subprocess.run(
        ["sh", str(project_root / "scripts" / "bootstrap.sh"), *args],
        cwd=str(elsewhere),
        capture_output=True,
        text=True,
        timeout=10,
        env=env,
    )
    assert result.returncode == 0, result.stderr
    logged = log_path.read_text(encoding="utf-8").splitlines()
    assert logged[0] == str(project_root / "scripts" / "fetch_wheels.py")
    assert logged[1:] == args


def test_bootstrap_installs_wheels_offline_with_real_python(
    tmp_path: Path, subprocess_env: dict[str, str]
) -> None:
    project_root = tmp_path / "bootproj"
    _copy_scripts(project_root)
    wheel_dir = tmp_path / "wheels"
    _build_wheels(wheel_dir)
    lock_path = project_root / "requirements.lock"
    _make_lock(wheel_dir, lock_path)
    vendor = project_root / "vendor"
    result = subprocess.run(
        [
            "sh",
            str(project_root / "scripts" / "bootstrap.sh"),
            "--lock",
            str(lock_path),
            "--vendor",
            str(vendor),
            "--wheel-dir",
            str(wheel_dir),
        ],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        timeout=60,
        env=subprocess_env,
    )
    assert result.returncode == 0, result.stderr
    assert (vendor / ".wheel-lock.json").is_file()
    assert (vendor / "rich" / "__init__.py").is_file()
    assert not list(project_root.glob(".vendor-tmp-*"))
