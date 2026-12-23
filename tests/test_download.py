"""Tests for disk space checks, safe downloads and the download pipeline."""

from __future__ import annotations

import hashlib
import json
import math
import os
import stat
import threading
import time
import types
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Iterator

import pytest

from core.config import AppConfig, DownloadConfig, ExtractConfig, PathsConfig, UIConfig
from core.models import (
    ApprovalToken,
    CanonicalTarget,
    ConfirmationRequest,
    DownloadPlan,
    DownloadRecord,
    DownloadResult,
    ExtractResult,
    PathSpace,
    ProvenanceRegistry,
    SpaceCheck,
)
from core.state import StateStore
from core.systems import load_systems
from core.worker import OperationRunner
from tools import download as dl
from tools.archive import cleanup_staging_dirs
from tools.download import (
    DESCRIPTIVE_USER_AGENT,
    _installed_title_match,
    check_space,
    cleanup_stale_partials,
    discard_partial_downloads,
    download,
    download_rom_pipeline,
    ensure_approval,
    execute_download,
    finalize_download,
    nearest_existing_ancestor,
    partial_base_path,
    prepare_download,
)


# ---------------------------------------------------------------------------
# Local loopback HTTP server helpers
# ---------------------------------------------------------------------------


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def do_GET(self) -> None:  # noqa: N802
        self.server.hits.append((self.path, dict(self.headers)))  # type: ignore[attr-defined]
        route = self.server.routes.get(self.path)  # type: ignore[attr-defined]
        if route is None:
            try:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
            except (BrokenPipeError, ConnectionResetError):
                pass
            return
        try:
            route(self)
        except (BrokenPipeError, ConnectionResetError):
            pass


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    block_on_close = False

    def __init__(self, address: tuple[str, int]) -> None:
        super().__init__(address, _Handler)
        self.routes: dict[str, Callable[[BaseHTTPRequestHandler], None]] = {}
        self.hits: list[tuple[str, dict[str, str]]] = []

    @property
    def base_url(self) -> str:
        host, port = self.server_address[:2]
        return f"http://{host}:{port}"


@contextmanager
def serve(routes: dict[str, Callable[[BaseHTTPRequestHandler], None]] | None = None) -> Iterator[_Server]:
    server = _Server(("127.0.0.1", 0))
    server.routes = dict(routes or {})
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.01},
        daemon=True,
    )
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def send_body(
    handler: BaseHTTPRequestHandler,
    body: bytes,
    *,
    status: int = 200,
    content_type: str | None = "application/octet-stream",
    headers: dict[str, str] | None = None,
    content_length: int | None = None,
) -> None:
    handler.send_response(status)
    if content_type is not None:
        handler.send_header("Content-Type", content_type)
    if content_length is None:
        content_length = len(body)
    if content_length is not None:
        handler.send_header("Content-Length", str(content_length))
    for key, value in (headers or {}).items():
        handler.send_header(key, value)
    handler.end_headers()
    if body:
        handler.wfile.write(body)
        handler.wfile.flush()


def static_route(body: bytes, **kwargs: Any) -> Callable[[BaseHTTPRequestHandler], None]:
    def route(handler: BaseHTTPRequestHandler) -> None:
        send_body(handler, body, **kwargs)

    return route


def make_download_cfg(**overrides: Any) -> DownloadConfig:
    values: dict[str, Any] = {
        "allowed_hosts": ("archive.org", "*.archive.org"),
        "connect_timeout_s": 2,
        "read_timeout_s": 2,
        "stall_timeout_s": 2,
        "max_attempts": 3,
        "retry_backoff_base_s": 1,
        "retry_backoff_max_s": 4,
        "max_redirects": 5,
        "chunk_size_bytes": 4096,
        "max_download_mb": 10,
        "free_space_factor": 1.1,
        "min_free_reserve_mb": 1024,
        "cleanup_max_age_h": 24,
        "extract": ExtractConfig(
            max_zip_entries=200,
            max_extract_file_mb=1024,
            max_extract_total_mb=2048,
            max_extract_ratio=100,
            max_7z_mb=128,
        ),
    }
    values.update(overrides)
    return DownloadConfig(**values)


class FakeSleeper:
    def __init__(self) -> None:
        self.delays: list[float] = []

    def __call__(self, delay: float) -> None:
        self.delays.append(float(delay))


class EventCancel:
    def __init__(self) -> None:
        self.event = threading.Event()
        self.waits: list[float] = []

    def is_set(self) -> bool:
        return self.event.is_set()

    def wait(self, delay: float) -> bool:
        self.waits.append(float(delay))
        return self.event.wait(delay)

    def set(self) -> None:
        self.event.set()


class FakeOpener:
    def __init__(self, responses: list[Any]) -> None:
        self.responses = list(responses)
        self.requests: list[Any] = []

    def open(self, request: Any, timeout: float | None = None) -> Any:
        self.requests.append(request)
        if not self.responses:
            raise OSError("no more fake responses")
        item = self.responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


class FakeResponse:
    def __init__(
        self,
        chunks: list[bytes | BaseException],
        *,
        status: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.chunks = list(chunks)
        self.status = status
        self.headers = dict(headers or {})
        self.closed = False

    def read(self, size: int = -1) -> bytes:
        if not self.chunks:
            return b""
        item = self.chunks.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    def close(self) -> None:
        self.closed = True


class FakeUI:
    def __init__(self, answer: bool = True) -> None:
        self.answer = answer
        self.calls: list[Any] = []

    def confirm(self, request: Any) -> bool:
        self.calls.append(request)
        return self.answer


def patch_high_disk(monkeypatch: pytest.MonkeyPatch, free: int = 8 * 1024 ** 3) -> None:
    def fake_disk_usage(path: Any) -> types.SimpleNamespace:
        total = 16 * 1024 ** 3
        return types.SimpleNamespace(total=total, used=total - free, free=free)

    monkeypatch.setattr(dl.shutil, "disk_usage", fake_disk_usage)


def make_app_cfg(
    tmp_path: Path,
    *,
    download_cfg: DownloadConfig | None = None,
    large_file_mb: int = 512,
) -> AppConfig:
    return AppConfig(
        ui=UIConfig(large_file_mb=large_file_mb),
        paths=PathsConfig(
            roms_root=tmp_path / "roms",
            state_dir=tmp_path / "state",
            temp_dir=None,
            bios_root=tmp_path / "bios",
        ),
        download=download_cfg or make_download_cfg(),
    )


def make_target(
    *,
    url: str = "https://archive.org/download/item/Game.sfc",
    system: str = "snes",
    filename: str = "Game.sfc",
    size_bytes: int | None = 16,
    title: str = "Game",
    source: str = "archive_org",
    md5: str | None = None,
    sha1: str | None = None,
) -> CanonicalTarget:
    return CanonicalTarget(
        url=url,
        system=system,
        filename=filename,
        size_bytes=size_bytes,
        title=title,
        source=source,
        md5=md5,
        sha1=sha1,
    )


# ---------------------------------------------------------------------------
# Space checks
# ---------------------------------------------------------------------------


def test_check_space_same_filesystem_combines_usage_and_creates_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = tmp_path / "existing"
    base.mkdir()
    temp_dir = base / "state" / "tmp"
    dest_dir = base / "roms" / "snes"
    real_stat = os.stat
    resolved_base = os.path.realpath(base)

    def fake_stat(path: Any, *args: Any, **kwargs: Any) -> Any:
        real = real_stat(path, *args, **kwargs)
        if os.path.realpath(os.fspath(path)) == resolved_base:
            return types.SimpleNamespace(
                st_dev=77, st_mode=real.st_mode, st_size=real.st_size, st_mtime=real.st_mtime
            )
        return real

    monkeypatch.setattr(dl.os, "stat", fake_stat)
    disk_calls: list[str] = []

    def fake_disk_usage(path: Any) -> types.SimpleNamespace:
        resolved = os.path.realpath(os.fspath(path))
        assert resolved == resolved_base
        assert stat.S_ISDIR(real_stat(path).st_mode)
        disk_calls.append(resolved)
        free = 2 * 1024 ** 3
        return types.SimpleNamespace(total=4 * 1024 ** 3, used=2 * 1024 ** 3, free=free)

    monkeypatch.setattr(dl.shutil, "disk_usage", fake_disk_usage)
    cfg = make_download_cfg()
    mib = 1024 * 1024
    result = check_space(temp_dir, dest_dir, 100 * mib, 50 * mib, cfg)
    expected_required = math.ceil(150 * mib * 1.1) + 1024 * mib
    assert result.same_filesystem is True
    assert result.ok is True
    assert result.download_bytes == 100 * mib
    assert result.extract_bytes == 50 * mib
    assert result.reserve_bytes == 1024 * mib
    assert [p.label for p in result.paths] == ["temp", "dest"]
    temp_space, dest_space = result.paths
    assert temp_space.path == str(temp_dir)
    assert temp_space.required_bytes == expected_required
    assert temp_space.free_bytes == 2 * 1024 ** 3
    assert temp_space.missing_bytes == 0
    assert temp_space.ok is True
    assert dest_space.path == str(dest_dir)
    assert dest_space.required_bytes == 0
    assert dest_space.missing_bytes == 0
    assert dest_space.ok is True
    assert result.required_bytes == expected_required
    assert result.free_bytes == 2 * 1024 ** 3
    assert result.missing_bytes == 0
    assert set(disk_calls) == {resolved_base}
    assert not temp_dir.exists()
    assert not dest_dir.exists()


def test_check_space_distinct_filesystems_and_shortage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    temp_base = tmp_path / "tmpbase"
    dest_base = tmp_path / "destbase"
    temp_base.mkdir()
    dest_base.mkdir()
    temp_dir = temp_base / "nested" / "tmp"
    dest_dir = dest_base / "roms" / "psx"
    real_stat = os.stat
    devices = {
        os.path.realpath(temp_base): 11,
        os.path.realpath(dest_base): 22,
    }
    frees = {
        os.path.realpath(temp_base): 900 * 1024 * 1024,
        os.path.realpath(dest_base): 2000 * 1024 * 1024,
    }

    def fake_stat(path: Any, *args: Any, **kwargs: Any) -> Any:
        real = real_stat(path, *args, **kwargs)
        resolved = os.path.realpath(os.fspath(path))
        if resolved in devices:
            return types.SimpleNamespace(
                st_dev=devices[resolved],
                st_mode=real.st_mode,
                st_size=real.st_size,
                st_mtime=real.st_mtime,
            )
        return real

    monkeypatch.setattr(dl.os, "stat", fake_stat)

    def fake_disk_usage(path: Any) -> types.SimpleNamespace:
        resolved = os.path.realpath(os.fspath(path))
        free = frees[resolved]
        return types.SimpleNamespace(total=4 * 1024 ** 3, used=4 * 1024 ** 3 - free, free=free)

    monkeypatch.setattr(dl.shutil, "disk_usage", fake_disk_usage)
    cfg = make_download_cfg()
    mib = 1024 * 1024
    result = check_space(temp_dir, dest_dir, 100 * mib, 500 * mib, cfg)
    import math as _math

    temp_required = _math.ceil(100 * mib * 1.1) + 1024 * mib
    dest_required = _math.ceil(500 * mib * 1.1) + 1024 * mib
    assert result.same_filesystem is False
    assert result.ok is False
    temp_space, dest_space = result.paths
    assert temp_space.required_bytes == temp_required
    assert temp_space.missing_bytes == temp_required - 900 * mib
    assert temp_space.ok is False
    assert dest_space.required_bytes == dest_required
    assert dest_space.missing_bytes == 0
    assert dest_space.ok is True
    assert result.missing_bytes == temp_required - 900 * mib
    assert result.required_bytes == temp_required + dest_required
    assert result.free_bytes == 900 * mib
    assert not temp_dir.exists()
    assert not dest_dir.exists()


def test_check_space_zero_bytes_still_requires_reserve_and_default_reserve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = tmp_path / "base"
    base.mkdir()
    temp_dir = base / "temp"
    dest_dir = base / "dest"
    real_stat = os.stat
    resolved = os.path.realpath(base)
    free_holder = {"free": 1024 * 1024 * 1024 - 1}

    def fake_stat(path: Any, *args: Any, **kwargs: Any) -> Any:
        real = real_stat(path, *args, **kwargs)
        if os.path.realpath(os.fspath(path)) == resolved:
            return types.SimpleNamespace(
                st_dev=5, st_mode=real.st_mode, st_size=real.st_size, st_mtime=real.st_mtime
            )
        return real

    def fake_disk_usage(path: Any) -> types.SimpleNamespace:
        free = free_holder["free"]
        return types.SimpleNamespace(total=4 * 1024 ** 3, used=4 * 1024 ** 3 - free, free=free)

    monkeypatch.setattr(dl.os, "stat", fake_stat)
    monkeypatch.setattr(dl.shutil, "disk_usage", fake_disk_usage)
    cfg = make_download_cfg()
    assert cfg.min_free_reserve_mb == 1024
    result = check_space(temp_dir, dest_dir, 0, 0, cfg)
    reserve = 1024 * 1024 * 1024
    assert result.reserve_bytes == reserve
    assert result.same_filesystem is True
    assert result.paths[0].required_bytes == reserve
    assert result.paths[0].missing_bytes == 1
    assert result.paths[0].ok is False
    assert result.paths[1].required_bytes == 0
    assert result.paths[1].missing_bytes == 0
    assert result.paths[1].ok is True
    assert result.ok is False
    assert result.missing_bytes == 1
    free_holder["free"] = reserve
    result2 = check_space(temp_dir, dest_dir, 0, 0, cfg)
    assert result2.ok is True
    assert result2.missing_bytes == 0
    assert result2.paths[0].ok is True


def test_check_space_distinct_zero_bytes_requires_reserve_on_each_filesystem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    left = tmp_path / "left"
    right = tmp_path / "right"
    left.mkdir()
    right.mkdir()
    real_stat = os.stat
    resolved_left = os.path.realpath(left)
    resolved_right = os.path.realpath(right)
    free = 1024 * 1024 * 1024

    def fake_stat(path: Any, *args: Any, **kwargs: Any) -> Any:
        real = real_stat(path, *args, **kwargs)
        resolved = os.path.realpath(os.fspath(path))
        if resolved == resolved_left:
            return types.SimpleNamespace(
                st_dev=1, st_mode=real.st_mode, st_size=real.st_size, st_mtime=real.st_mtime
            )
        if resolved == resolved_right:
            return types.SimpleNamespace(
                st_dev=2, st_mode=real.st_mode, st_size=real.st_size, st_mtime=real.st_mtime
            )
        return real

    def fake_disk_usage(path: Any) -> types.SimpleNamespace:
        return types.SimpleNamespace(total=4 * 1024 ** 3, used=4 * 1024 ** 3 - free, free=free)

    monkeypatch.setattr(dl.os, "stat", fake_stat)
    monkeypatch.setattr(dl.shutil, "disk_usage", fake_disk_usage)
    cfg = make_download_cfg()
    result = check_space(left / "tmp", right / "roms" / "snes", 0, 0, cfg)
    assert result.same_filesystem is False
    assert result.ok is True
    assert result.paths[0].required_bytes == free
    assert result.paths[1].required_bytes == free
    assert result.required_bytes == 2 * free
    assert result.free_bytes == free


def test_nearest_existing_ancestor_walks_up_without_creating(tmp_path: Path) -> None:
    base = tmp_path / "a"
    base.mkdir()
    nested = base / "b" / "c" / "d"
    assert nearest_existing_ancestor(nested) == Path(os.path.abspath(base))
    assert not nested.exists()
    assert nearest_existing_ancestor(base) == Path(os.path.abspath(base))


def test_cleanup_stale_partials_removes_only_old_regular_part_and_meta(tmp_path: Path) -> None:
    temp_dir = tmp_path / "tmp"
    temp_dir.mkdir()
    outside = tmp_path / "outside.part"
    outside.write_bytes(b"keep")
    old = time.time() - 1000
    for name in ("old.part", "old.part.meta", "old.meta", "other.txt"):
        path = temp_dir / name
        path.write_bytes(b"x")
        os.utime(path, (old, old))
    fresh = temp_dir / "fresh.part"
    fresh.write_bytes(b"x")
    old_dir = temp_dir / "dir.part"
    old_dir.mkdir()
    os.utime(old_dir, (old, old))
    symlink = temp_dir / "link.part"
    try:
        symlink.symlink_to(outside)
    except OSError:
        symlink = None
    removed = cleanup_stale_partials(temp_dir, 60)
    expected_removed = 3 if symlink is not None else 3
    assert removed == expected_removed
    assert not (temp_dir / "old.part").exists()
    assert not (temp_dir / "old.part.meta").exists()
    assert not (temp_dir / "old.meta").exists()
    assert (temp_dir / "other.txt").exists()
    assert fresh.exists()
    assert old_dir.is_dir()
    assert outside.read_bytes() == b"keep"
    if symlink is not None:
        assert symlink.is_symlink()
    assert cleanup_stale_partials(tmp_path / "missing", 0) == 0
    # Age zero removes entries whose mtime is in the past.
    (temp_dir / "fresh.part").write_bytes(b"y")
    os.utime(temp_dir / "fresh.part", (time.time() - 5, time.time() - 5))
    assert cleanup_stale_partials(temp_dir, 0) == 1
    assert cleanup_stale_partials(temp_dir, 3600) == 0


def test_cleanup_staging_dirs_is_imported_from_archive() -> None:
    from tools import archive

    assert cleanup_staging_dirs is archive.cleanup_staging_dirs


# ---------------------------------------------------------------------------
# Download behavior
# ---------------------------------------------------------------------------


def test_download_rejects_http_by_default_and_accepts_explicit_loopback_seam(
    tmp_path: Path,
) -> None:
    payload = b"ROMDATA"
    with serve({"/game.sfc": static_route(payload)}) as server:
        url = f"{server.base_url}/game.sfc"
        dest = tmp_path / "game.sfc"
        cfg = make_download_cfg()
        result = download(url, dest, cfg)
        assert result.status == "failed"
        assert result.error == "url_not_allowed"
        assert result.attempts == 0
        assert server.hits == []
        assert not dest.exists()
        assert not (tmp_path / "game.sfc.part").exists()
        assert not (tmp_path / "game.sfc.part.meta").exists()
        result2 = download(url, dest, cfg, allow_insecure_loopback=True)
        assert result2.status == "done"
        assert dest.read_bytes() == payload


def test_download_success_headers_progress_and_cleanup(tmp_path: Path) -> None:
    payload = b"ROMDATA" * 1000
    with serve({"/game.sfc": static_route(payload)}) as server:
        url = f"{server.base_url}/game.sfc"
        dest = tmp_path / "game.sfc"
        events: list[tuple[str, dict[str, Any]]] = []
        cfg = make_download_cfg()
        result = download(
            url,
            dest,
            cfg,
            expected_size=len(payload),
            expected_md5=hashlib.md5(payload).hexdigest().upper(),
            expected_sha1=hashlib.sha1(payload).hexdigest(),
            allow_insecure_loopback=True,
            emit=lambda stage, data: events.append((stage, dict(data))),
        )
        assert result.status == "done"
        assert result.path == str(dest)
        assert result.size_bytes == len(payload)
        assert result.attempts == 1
        assert result.backend == "urllib"
        assert result.checksum_verified is True
        assert dest.read_bytes() == payload
        assert not (tmp_path / "game.sfc.part").exists()
        assert not (tmp_path / "game.sfc.part.meta").exists()
        assert server.hits
        headers = {k.lower(): v for k, v in server.hits[0][1].items()}
        assert headers["user-agent"] == DESCRIPTIVE_USER_AGENT
        assert headers["accept-encoding"] == "identity"
        assert headers["connection"] == "close"
        assert "authorization" not in headers
        assert "cookie" not in headers
        assert events
        assert all(stage == "download" for stage, _ in events)
        last = events[-1][1]
        for key in ("downloaded_bytes", "total_bytes", "speed_bps", "eta_s"):
            assert key in last
        assert last["downloaded_bytes"] == len(payload)
        assert last["total_bytes"] == len(payload)


def test_download_meta_written_atomically_while_streaming(tmp_path: Path) -> None:
    payload = b"A" * 8192
    release = threading.Event()
    started = threading.Event()

    def slow_route(handler: BaseHTTPRequestHandler) -> None:
        handler.send_response(200)
        handler.send_header("Content-Type", "application/octet-stream")
        handler.send_header("Content-Length", str(len(payload)))
        handler.send_header("ETag", '"etag-1"')
        handler.send_header("Last-Modified", "Mon, 01 Jan 2024 00:00:00 GMT")
        handler.end_headers()
        handler.wfile.write(payload[:4096])
        handler.wfile.flush()
        started.set()
        release.wait(timeout=3.0)
        handler.wfile.write(payload[4096:])
        handler.wfile.flush()

    with serve({"/game.sfc": slow_route}) as server:
        url = f"{server.base_url}/game.sfc"
        dest = tmp_path / "game.sfc"
        cfg = make_download_cfg(chunk_size_bytes=4096)
        results: list[DownloadResult] = []
        thread = threading.Thread(
            target=lambda: results.append(
                download(
                    url,
                    dest,
                    cfg,
                    expected_size=len(payload),
                    expected_md5=hashlib.md5(payload).hexdigest(),
                    expected_sha1=hashlib.sha1(payload).hexdigest(),
                    allow_insecure_loopback=True,
                )
            ),
            daemon=True,
        )
        thread.start()
        assert started.wait(timeout=2.0)
        meta_path = tmp_path / "game.sfc.part.meta"
        part_path = tmp_path / "game.sfc.part"
        deadline = time.time() + 2.0
        while time.time() < deadline:
            if meta_path.exists():
                try:
                    current_meta = json.loads(meta_path.read_text(encoding="utf-8"))
                except ValueError:
                    current_meta = {}
                if current_meta.get("etag") == '"etag-1"':
                    break
            time.sleep(0.005)
        assert meta_path.exists()
        assert part_path.exists()
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        assert meta["url"] == url
        assert meta["expected_size"] == len(payload)
        assert meta["etag"] == '"etag-1"'
        assert meta["last_modified"] == "Mon, 01 Jan 2024 00:00:00 GMT"
        assert meta["md5"] == hashlib.md5(payload).hexdigest()
        assert meta["sha1"] == hashlib.sha1(payload).hexdigest()
        assert isinstance(meta["bytes_written"], int)
        assert not list(tmp_path.glob("*.tmp"))
        release.set()
        thread.join(timeout=3.0)
        assert not thread.is_alive()
        assert results and results[0].status == "done"
        assert not meta_path.exists()
        assert not part_path.exists()
        assert dest.read_bytes() == payload


def test_download_redirect_allowed_relative_and_rejected_without_contact(
    tmp_path: Path,
) -> None:
    with serve({"/final": static_route(b"FINAL")}) as target:
        with serve(
            {
                "/start": lambda handler: send_body(
                    handler,
                    b"",
                    status=302,
                    content_type=None,
                    headers={"Location": f"{target.base_url}/final"},
                    content_length=0,
                ),
                "/relative": lambda handler: send_body(
                    handler,
                    b"",
                    status=302,
                    content_type=None,
                    headers={"Location": "/final"},
                    content_length=0,
                ),
                "/final": static_route(b"FINAL"),
            }
        ) as source:
            cfg = make_download_cfg()
            dest1 = tmp_path / "one.sfc"
            result1 = download(
                f"{source.base_url}/start",
                dest1,
                cfg,
                allow_insecure_loopback=True,
            )
            assert result1.status == "done"
            assert dest1.read_bytes() == b"FINAL"
            dest2 = tmp_path / "two.sfc"
            result2 = download(
                f"{source.base_url}/relative",
                dest2,
                cfg,
                allow_insecure_loopback=True,
            )
            assert result2.status == "done"
            assert dest2.read_bytes() == b"FINAL"
            assert len(target.hits) == 1

    with serve({"/never": static_route(b"NO")}) as blocked:
        with serve(
            {
                "/evil": lambda handler: send_body(
                    handler,
                    b"",
                    status=302,
                    content_type=None,
                    headers={"Location": f"https://127.0.0.1:{blocked.server_address[1]}/never"},
                    content_length=0,
                ),
                "/downgrade": lambda handler: send_body(
                    handler,
                    b"",
                    status=302,
                    content_type=None,
                    headers={"Location": "http://example.invalid/x"},
                    content_length=0,
                ),
            }
        ) as source:
            cfg = make_download_cfg()
            for path in ("/evil", "/downgrade"):
                dest = tmp_path / f"{path.strip('/')}.sfc"
                result = download(
                    f"{source.base_url}{path}",
                    dest,
                    cfg,
                    allow_insecure_loopback=True,
                )
                assert result.status == "failed"
                assert result.error == "url_not_allowed"
                assert result.attempts == 1
                assert not dest.exists()
                assert not (tmp_path / f"{dest.name}.part").exists()
            assert blocked.hits == []


def test_download_redirect_limit(tmp_path: Path) -> None:
    routes: dict[str, Callable[[BaseHTTPRequestHandler], None]] = {}
    for index in range(1, 5):
        next_path = f"/r{index + 1}"
        routes[f"/r{index}"] = (
            lambda handler, location=next_path: send_body(
                handler,
                b"",
                status=302,
                content_type=None,
                headers={"Location": location},
                content_length=0,
            )
        )
    routes["/r5"] = static_route(b"END")
    with serve(routes) as server:
        cfg = make_download_cfg(max_redirects=2)
        dest = tmp_path / "redirect.sfc"
        result = download(
            f"{server.base_url}/r1",
            dest,
            cfg,
            allow_insecure_loopback=True,
        )
        assert result.status == "failed"
        assert result.error == "url_not_allowed"
        assert not dest.exists()
        assert len(server.hits) == 3


def test_download_retries_transient_status_with_retry_after_cap(tmp_path: Path) -> None:
    payload = b"OKDATA"
    calls = {"count": 0}

    def flaky(handler: BaseHTTPRequestHandler) -> None:
        calls["count"] += 1
        if calls["count"] == 1:
            send_body(handler, b"busy", status=503, headers={"Retry-After": "120"})
        else:
            send_body(handler, payload)

    with serve({"/game.sfc": flaky}) as server:
        cfg = make_download_cfg(max_attempts=3, retry_backoff_max_s=5)
        sleeper = FakeSleeper()
        dest = tmp_path / "game.sfc"
        result = download(
            f"{server.base_url}/game.sfc",
            dest,
            cfg,
            allow_insecure_loopback=True,
            sleeper=sleeper,
        )
        assert result.status == "done"
        assert result.attempts == 2
        assert dest.read_bytes() == payload
        assert sleeper.delays == [5.0]


def test_download_transient_retry_exhaustion_and_non_retryable_statuses(
    tmp_path: Path,
) -> None:
    with serve({"/fail": static_route(b"x", status=500)}) as server:
        cfg = make_download_cfg(max_attempts=2, retry_backoff_max_s=4)
        sleeper = FakeSleeper()
        dest = tmp_path / "fail.sfc"
        result = download(
            f"{server.base_url}/fail",
            dest,
            cfg,
            allow_insecure_loopback=True,
            sleeper=sleeper,
        )
        assert result.status == "failed"
        assert result.error == "download_failed"
        assert result.keep_partial is True
        assert result.attempts == 2
        assert len(sleeper.delays) == 1
        assert 0 < sleeper.delays[0] <= 4
        assert not dest.exists()
        part = tmp_path / "fail.sfc.part"
        meta = tmp_path / "fail.sfc.part.meta"
        assert part.exists()
        assert meta.exists()
        assert json.loads(meta.read_text(encoding="utf-8"))["bytes_written"] == part.stat().st_size

    statuses = (400, 401, 403, 404, 410)
    routes = {f"/s{code}": static_route(b"err", status=code) for code in statuses}
    with serve(routes) as server:
        cfg = make_download_cfg(max_attempts=3)
        for code in statuses:
            sleeper = FakeSleeper()
            dest = tmp_path / f"s{code}.sfc"
            result = download(
                f"{server.base_url}/s{code}",
                dest,
                cfg,
                allow_insecure_loopback=True,
                sleeper=sleeper,
            )
            assert result.status == "failed"
            assert result.error == "download_failed"
            assert result.keep_partial is False
            assert result.attempts == 1
            assert sleeper.delays == []
            assert not dest.exists()
            assert not (tmp_path / f"s{code}.sfc.part").exists()
            assert not (tmp_path / f"s{code}.sfc.part.meta").exists()


def test_download_incomplete_retry_resumes_with_range_and_if_range(
    tmp_path: Path,
) -> None:
    payload = b"0123456789ABCDEF" * 16
    total = len(payload)
    half = total // 2
    requests_seen: list[dict[str, str]] = []

    def route(handler: BaseHTTPRequestHandler) -> None:
        headers = {k.lower(): v for k, v in handler.headers.items()}
        requests_seen.append(headers)
        if "range" not in headers:
            handler.send_response(200)
            handler.send_header("Content-Type", "application/octet-stream")
            handler.send_header("Content-Length", str(total))
            handler.send_header("ETag", '"v1"')
            handler.end_headers()
            handler.wfile.write(payload[:half])
            handler.wfile.flush()
            handler.close_connection = True
            return
        assert headers["range"] == f"bytes={half}-"
        assert headers.get("if-range") == '"v1"'
        rest = payload[half:]
        handler.send_response(206)
        handler.send_header("Content-Type", "application/octet-stream")
        handler.send_header("Content-Length", str(len(rest)))
        handler.send_header(
            "Content-Range", f"bytes {half}-{total - 1}/{total}"
        )
        handler.send_header("ETag", '"v1"')
        handler.end_headers()
        handler.wfile.write(rest)
        handler.wfile.flush()

    with serve({"/game.sfc": route}) as server:
        cfg = make_download_cfg(max_attempts=3)
        sleeper = FakeSleeper()
        dest = tmp_path / "game.sfc"
        result = download(
            f"{server.base_url}/game.sfc",
            dest,
            cfg,
            allow_insecure_loopback=True,
            sleeper=sleeper,
        )
        assert result.status == "done"
        assert result.attempts == 2
        assert dest.read_bytes() == payload
        assert len(requests_seen) == 2
        assert len(sleeper.delays) == 1


def test_download_resume_200_restarts_from_zero_and_preexisting_meta_resume(
    tmp_path: Path,
) -> None:
    payload = b"RESUMEDATA" * 200
    total = len(payload)
    half = total // 2
    requests_seen: list[dict[str, str]] = []
    calls = {"count": 0}

    def route(handler: BaseHTTPRequestHandler) -> None:
        headers = {k.lower(): v for k, v in handler.headers.items()}
        requests_seen.append(headers)
        calls["count"] += 1
        if calls["count"] == 1:
            handler.send_response(200)
            handler.send_header("Content-Type", "application/octet-stream")
            handler.send_header("Content-Length", str(total))
            handler.send_header("ETag", '"first"')
            handler.end_headers()
            handler.wfile.write(payload[:half])
            handler.wfile.flush()
            handler.close_connection = True
            return
        # Ignore Range and restart with 200.
        send_body(handler, payload, headers={"ETag": '"second"'})

    with serve({"/game.sfc": route}) as server:
        cfg = make_download_cfg(max_attempts=2)
        sleeper = FakeSleeper()
        dest = tmp_path / "game.sfc"
        result = download(
            f"{server.base_url}/game.sfc",
            dest,
            cfg,
            allow_insecure_loopback=True,
            sleeper=sleeper,
        )
        assert result.status == "done"
        assert result.attempts == 2
        assert dest.read_bytes() == payload
        assert requests_seen[1]["range"] == f"bytes={half}-"
        assert requests_seen[1]["if-range"] == '"first"'

    # Preexisting part and meta from an earlier call.
    with serve({"/game.sfc": static_route(payload, headers={"ETag": '"pre"', "Accept-Ranges": "bytes"})}) as server:
        dest2 = tmp_path / "pre.sfc"
        part = tmp_path / "pre.sfc.part"
        meta = tmp_path / "pre.sfc.part.meta"
        part.write_bytes(payload[:half])
        meta.write_text(
            json.dumps(
                {
                    "url": f"{server.base_url}/game.sfc",
                    "expected_size": total,
                    "etag": '"pre"',
                    "last_modified": None,
                    "md5": None,
                    "sha1": None,
                    "bytes_written": half,
                }
            ),
            encoding="utf-8",
        )
        # Route with range support for the preexisting part.
        def range_route(handler: BaseHTTPRequestHandler) -> None:
            headers = {k.lower(): v for k, v in handler.headers.items()}
            assert headers.get("range") == f"bytes={half}-"
            assert headers.get("if-range") == '"pre"'
            rest = payload[half:]
            send_body(
                handler,
                rest,
                status=206,
                headers={
                    "Content-Range": f"bytes {half}-{total - 1}/{total}",
                    "ETag": '"pre"',
                },
            )

        server.routes["/game.sfc"] = range_route
        cfg = make_download_cfg(max_attempts=1)
        result2 = download(
            f"{server.base_url}/game.sfc",
            dest2,
            cfg,
            allow_insecure_loopback=True,
        )
        assert result2.status == "done"
        assert result2.attempts == 1
        assert dest2.read_bytes() == payload
        assert not part.exists()
        assert not meta.exists()


def test_download_206_invalid_range_fails_and_cleans_up(tmp_path: Path) -> None:
    payload = b"0123456789"
    dest = tmp_path / "game.sfc"
    part = tmp_path / "game.sfc.part"
    meta = tmp_path / "game.sfc.part.meta"
    part.write_bytes(payload[:5])
    with serve({"/game.sfc": static_route(b"rest")}) as server:
        meta.write_text(
            json.dumps(
                {
                    "url": f"{server.base_url}/game.sfc",
                    "expected_size": len(payload),
                    "etag": None,
                    "last_modified": None,
                    "md5": None,
                    "sha1": None,
                    "bytes_written": 5,
                }
            ),
            encoding="utf-8",
        )

        def bad_range(handler: BaseHTTPRequestHandler) -> None:
            send_body(
                handler,
                b"rest",
                status=206,
                headers={"Content-Range": f"bytes 0-3/{len(payload)}"},
            )

        server.routes["/game.sfc"] = bad_range
        result = download(
            f"{server.base_url}/game.sfc",
            dest,
            make_download_cfg(max_attempts=1),
            allow_insecure_loopback=True,
        )
        assert result.status == "failed"
        assert result.error == "download_failed"
        assert result.keep_partial is False
        assert not dest.exists()
        assert not part.exists()
        assert not meta.exists()

    # Incoherent total size in Content-Range.
    part.write_bytes(payload[:5])
    with serve({"/game.sfc": static_route(b"rest")}) as server:
        meta.write_text(
            json.dumps(
                {
                    "url": f"{server.base_url}/game.sfc",
                    "expected_size": len(payload),
                    "etag": None,
                    "last_modified": None,
                    "md5": None,
                    "sha1": None,
                    "bytes_written": 5,
                }
            ),
            encoding="utf-8",
        )

        def bad_total(handler: BaseHTTPRequestHandler) -> None:
            send_body(
                handler,
                b"rest",
                status=206,
                headers={"Content-Range": "bytes 5-8/99"},
            )

        server.routes["/game.sfc"] = bad_total
        result = download(
            f"{server.base_url}/game.sfc",
            dest,
            make_download_cfg(max_attempts=1),
            expected_size=len(payload),
            allow_insecure_loopback=True,
        )
        assert result.status == "failed"
        assert not dest.exists()
        assert not part.exists()
        assert not meta.exists()


def test_download_416_complete_accepted_and_invalid_cleaned(tmp_path: Path) -> None:
    payload = b"COMPLETE" * 10
    digest = hashlib.md5(payload).hexdigest()
    with serve({"/game.sfc": static_route(b"", status=416, headers={"Content-Range": f"bytes */{len(payload)}"}, content_length=0)}) as server:
        dest = tmp_path / "game.sfc"
        part = tmp_path / "game.sfc.part"
        meta = tmp_path / "game.sfc.part.meta"
        part.write_bytes(payload)
        meta.write_text(
            json.dumps(
                {
                    "url": f"{server.base_url}/game.sfc",
                    "expected_size": len(payload),
                    "etag": None,
                    "last_modified": None,
                    "md5": digest,
                    "sha1": None,
                    "bytes_written": len(payload),
                }
            ),
            encoding="utf-8",
        )
        result = download(
            f"{server.base_url}/game.sfc",
            dest,
            make_download_cfg(max_attempts=1),
            expected_size=len(payload),
            expected_md5=digest,
            allow_insecure_loopback=True,
        )
        assert result.status == "done"
        assert result.path == str(dest)
        assert result.checksum_verified is True
        assert dest.read_bytes() == payload
        assert not part.exists()
        assert not meta.exists()
        headers = {k.lower(): v for k, v in server.hits[0][1].items()}
        assert headers["range"] == f"bytes={len(payload)}-"

    with serve({"/game.sfc": static_route(b"", status=416, headers={"Content-Range": f"bytes */{len(payload)}"}, content_length=0)}) as server:
        dest2 = tmp_path / "bad.sfc"
        part2 = tmp_path / "bad.sfc.part"
        meta2 = tmp_path / "bad.sfc.part.meta"
        part2.write_bytes(payload[:3])
        meta2.write_text(
            json.dumps(
                {
                    "url": f"{server.base_url}/game.sfc",
                    "expected_size": len(payload),
                    "etag": None,
                    "last_modified": None,
                    "md5": digest,
                    "sha1": None,
                    "bytes_written": 3,
                }
            ),
            encoding="utf-8",
        )
        result2 = download(
            f"{server.base_url}/game.sfc",
            dest2,
            make_download_cfg(max_attempts=1),
            expected_size=len(payload),
            allow_insecure_loopback=True,
        )
        assert result2.status == "failed"
        assert result2.keep_partial is False
        assert result2.error == "download_failed"
        assert not dest2.exists()
        assert not part2.exists()
        assert not meta2.exists()


def test_download_checksum_mismatch_retries_once_from_scratch(tmp_path: Path) -> None:
    good = b"GOODDATA"
    bad = b"BADDATA!"
    expected_md5 = hashlib.md5(good).hexdigest()
    calls = {"count": 0}

    def route(handler: BaseHTTPRequestHandler) -> None:
        calls["count"] += 1
        send_body(handler, bad if calls["count"] == 1 else good)

    with serve({"/game.sfc": route}) as server:
        dest = tmp_path / "game.sfc"
        result = download(
            f"{server.base_url}/game.sfc",
            dest,
            make_download_cfg(max_attempts=3),
            expected_size=len(good),
            expected_md5=expected_md5,
            allow_insecure_loopback=True,
        )
        assert result.status == "done"
        assert result.attempts == 2
        assert result.checksum_verified is True
        assert dest.read_bytes() == good

    calls2 = {"count": 0}

    def always_bad(handler: BaseHTTPRequestHandler) -> None:
        calls2["count"] += 1
        send_body(handler, bad)

    with serve({"/game.sfc": always_bad}) as server:
        dest2 = tmp_path / "bad.sfc"
        result2 = download(
            f"{server.base_url}/game.sfc",
            dest2,
            make_download_cfg(max_attempts=1),
            expected_md5=hashlib.md5(good).hexdigest(),
            allow_insecure_loopback=True,
        )
        assert result2.status == "failed"
        assert result2.error == "download_failed"
        assert result2.keep_partial is False
        assert result2.attempts == 2
        assert calls2["count"] == 2
        assert not dest2.exists()
        assert not (tmp_path / "bad.sfc.part").exists()
        assert not (tmp_path / "bad.sfc.part.meta").exists()


def test_download_bad_sha1_and_missing_hash_flag(tmp_path: Path) -> None:
    payload = b"SHA1DATA"
    with serve({"/game.sfc": static_route(payload)}) as server:
        dest = tmp_path / "sha.sfc"
        result = download(
            f"{server.base_url}/game.sfc",
            dest,
            make_download_cfg(max_attempts=1),
            expected_sha1="0" * 40,
            allow_insecure_loopback=True,
        )
        assert result.status == "failed"
        assert not dest.exists()
        dest2 = tmp_path / "nohash.sfc"
        result2 = download(
            f"{server.base_url}/game.sfc",
            dest2,
            make_download_cfg(),
            allow_insecure_loopback=True,
        )
        assert result2.status == "done"
        assert result2.checksum_verified is False


@pytest.mark.parametrize(
    "content_type",
    [
        "text/html",
        "text/html; charset=utf-8",
        "application/xhtml+xml",
        "application/json",
        "text/xml",
        "application/xml",
    ],
)
def test_download_rejects_error_content_types(
    tmp_path: Path, content_type: str
) -> None:
    with serve({"/game.sfc": static_route(b"<html>error</html>", content_type=content_type)}) as server:
        dest = tmp_path / "game.sfc"
        sleeper = FakeSleeper()
        result = download(
            f"{server.base_url}/game.sfc",
            dest,
            make_download_cfg(max_attempts=3),
            allow_insecure_loopback=True,
            sleeper=sleeper,
        )
        assert result.status == "failed"
        assert result.error == "download_failed"
        assert result.attempts == 1
        assert sleeper.delays == []
        assert not dest.exists()


@pytest.mark.parametrize(
    "body",
    [
        b"<html>not a rom</html>",
        b"<!DOCTYPE html><html></html>",
        b'{"error": "not found"}',
        b"[1, 2, 3]",
        b"<?xml version='1.0'?><error/>",
    ],
)
def test_download_rejects_error_bodies_even_with_octet_stream(
    tmp_path: Path, body: bytes
) -> None:
    with serve({"/game.sfc": static_route(body)}) as server:
        dest = tmp_path / "game.sfc"
        result = download(
            f"{server.base_url}/game.sfc",
            dest,
            make_download_cfg(),
            allow_insecure_loopback=True,
        )
        assert result.status == "failed"
        assert result.error == "download_failed"
        assert not dest.exists()


def test_download_validates_zip_and_7z_magic_and_rejects_rar(tmp_path: Path) -> None:
    with serve({"/game.zip": static_route(b"not a zip")}) as server:
        dest = tmp_path / "game.zip"
        result = download(
            f"{server.base_url}/game.zip",
            dest,
            make_download_cfg(),
            allow_insecure_loopback=True,
        )
        assert result.status == "failed"
        assert result.keep_partial is False
        assert not dest.exists()
        assert not (tmp_path / "game.zip.part").exists()
        assert not (tmp_path / "game.zip.part.meta").exists()
        result_empty_zip = download(
            f"{server.base_url}/game.zip",
            dest,
            make_download_cfg(),
            allow_insecure_loopback=True,
        )
        # Same server body still invalid; test empty ZIP magic separately.
        assert result_empty_zip.status == "failed"
        assert result_empty_zip.keep_partial is False

    with serve({"/game.zip": static_route(b"PK\x05\x06" + b"\x00" * 18)}) as server:
        dest = tmp_path / "empty.zip"
        result = download(
            f"{server.base_url}/game.zip",
            dest,
            make_download_cfg(),
            allow_insecure_loopback=True,
        )
        assert result.status == "failed"
        assert result.keep_partial is False
        assert not dest.exists()
        assert not (tmp_path / "empty.zip.part").exists()
        assert not (tmp_path / "empty.zip.part.meta").exists()

    with serve({"/game.zip": static_route(b"PK\x03\x04rest")}) as server:
        dest = tmp_path / "ok.zip"
        result = download(
            f"{server.base_url}/game.zip",
            dest,
            make_download_cfg(),
            allow_insecure_loopback=True,
        )
        assert result.status == "done"
        assert dest.read_bytes().startswith(b"PK\x03\x04")

    with serve({"/game.7z": static_route(b"nope")}) as server:
        dest = tmp_path / "bad.7z"
        result = download(
            f"{server.base_url}/game.7z",
            dest,
            make_download_cfg(),
            allow_insecure_loopback=True,
        )
        assert result.status == "failed"
        assert result.keep_partial is False
        assert not dest.exists()
        assert not (tmp_path / "bad.7z.part").exists()
        assert not (tmp_path / "bad.7z.part.meta").exists()

    with serve({"/game.7z": static_route(b"7z\xbc\xaf\x27\x1cpayload")}) as server:
        dest = tmp_path / "ok.7z"
        result = download(
            f"{server.base_url}/game.7z",
            dest,
            make_download_cfg(),
            allow_insecure_loopback=True,
        )
        assert result.status == "done"

    with serve({"/game.rar": static_route(b"Rar!")}) as server:
        dest = tmp_path / "game.rar"
        result = download(
            f"{server.base_url}/game.rar",
            dest,
            make_download_cfg(),
            allow_insecure_loopback=True,
        )
        assert result.status == "failed"
        assert result.attempts == 0
        assert server.hits == []
        assert not dest.exists()


def test_download_small_cue_and_ccd_valid_and_empty_rejected(tmp_path: Path) -> None:
    cue = b'FILE "Game (Track 1).bin" BINARY\n  TRACK 01 MODE2/2352\n    INDEX 01 00:00:00\n'
    ccd = b"[CloneCD]\nVersion=3\n[Disc]\nSessions=1\n"
    with serve({"/game.cue": static_route(cue), "/game.ccd": static_route(ccd), "/empty.sfc": static_route(b"")}) as server:
        cue_dest = tmp_path / "game.cue"
        result = download(
            f"{server.base_url}/game.cue",
            cue_dest,
            make_download_cfg(),
            expected_size=len(cue),
            allow_insecure_loopback=True,
        )
        assert result.status == "done"
        assert cue_dest.read_bytes() == cue
        ccd_dest = tmp_path / "game.ccd"
        result2 = download(
            f"{server.base_url}/game.ccd",
            ccd_dest,
            make_download_cfg(),
            allow_insecure_loopback=True,
        )
        assert result2.status == "done"
        empty_dest = tmp_path / "empty.sfc"
        result3 = download(
            f"{server.base_url}/empty.sfc",
            empty_dest,
            make_download_cfg(),
            allow_insecure_loopback=True,
        )
        assert result3.status == "failed"
        assert not empty_dest.exists()


def test_download_exact_size_mismatch_fails(tmp_path: Path) -> None:
    payload = b"EXACT"
    with serve({"/game.sfc": static_route(payload)}) as server:
        dest = tmp_path / "game.sfc"
        result = download(
            f"{server.base_url}/game.sfc",
            dest,
            make_download_cfg(max_attempts=1),
            expected_size=len(payload),
            allow_insecure_loopback=True,
        )
        assert result.status == "done"
        dest2 = tmp_path / "small.sfc"
        result2 = download(
            f"{server.base_url}/game.sfc",
            dest2,
            make_download_cfg(max_attempts=1),
            expected_size=len(payload) - 1,
            allow_insecure_loopback=True,
        )
        assert result2.status == "failed"
        assert result2.keep_partial is False
        assert not dest2.exists()
        assert not (tmp_path / "small.sfc.part").exists()
        assert not (tmp_path / "small.sfc.part.meta").exists()
        dest3 = tmp_path / "large.sfc"
        result3 = download(
            f"{server.base_url}/game.sfc",
            dest3,
            make_download_cfg(max_attempts=1),
            expected_size=len(payload) + 10,
            allow_insecure_loopback=True,
        )
        assert result3.status == "failed"
        assert result3.keep_partial is False
        assert not dest3.exists()
        assert not (tmp_path / "large.sfc.part").exists()
        assert not (tmp_path / "large.sfc.part.meta").exists()


def test_download_content_length_short_and_overlong_abort(tmp_path: Path) -> None:
    payload = b"SHORTBODY"
    def short_route(handler: BaseHTTPRequestHandler) -> None:
        send_body(handler, payload, content_length=len(payload) + 20)

    with serve({"/game.sfc": short_route}) as server:
        dest = tmp_path / "short.sfc"
        sleeper = FakeSleeper()
        result = download(
            f"{server.base_url}/game.sfc",
            dest,
            make_download_cfg(max_attempts=2),
            allow_insecure_loopback=True,
            sleeper=sleeper,
        )
        assert result.status == "failed"
        assert result.error == "download_failed"
        assert result.keep_partial is True
        assert result.attempts == 2
        assert not dest.exists()
        part = tmp_path / "short.sfc.part"
        meta = tmp_path / "short.sfc.part.meta"
        assert part.exists()
        assert meta.exists()
        assert part.stat().st_size == len(payload)
        assert json.loads(meta.read_text(encoding="utf-8"))["bytes_written"] == len(payload)

    response = FakeResponse(
        [b"TOO MUCH DATA"],
        headers={"Content-Type": "application/octet-stream", "Content-Length": "5"},
    )
    opener = FakeOpener([response])
    dest2 = tmp_path / "long.sfc"
    result2 = download(
        "https://archive.org/download/item/long.sfc",
        dest2,
        make_download_cfg(max_attempts=2),
        opener=opener,
    )
    assert result2.status == "failed"
    assert result2.error == "download_failed"
    assert result2.keep_partial is False
    assert result2.attempts == 1
    assert not dest2.exists()
    assert not (tmp_path / "long.sfc.part").exists()
    assert not (tmp_path / "long.sfc.part.meta").exists()
    assert response.closed is True


def test_download_stall_timeout_and_fake_timeout_retry(tmp_path: Path) -> None:
    def stall_route(handler: BaseHTTPRequestHandler) -> None:
        handler.send_response(200)
        handler.send_header("Content-Type", "application/octet-stream")
        handler.send_header("Content-Length", "100000")
        handler.end_headers()
        handler.wfile.write(b"start")
        handler.wfile.flush()
        time.sleep(0.4)

    with serve({"/stall.sfc": stall_route}) as server:
        dest = tmp_path / "stall.sfc"
        cfg = make_download_cfg(
            max_attempts=1,
            stall_timeout_s=0.05,
            read_timeout_s=1,
            connect_timeout_s=1,
            chunk_size_bytes=1,
        )
        started = time.monotonic()
        result = download(
            f"{server.base_url}/stall.sfc",
            dest,
            cfg,
            allow_insecure_loopback=True,
            sleeper=FakeSleeper(),
        )
        elapsed = time.monotonic() - started
        assert result.status == "failed"
        assert result.error == "download_failed"
        assert result.keep_partial is True
        assert elapsed < 0.35
        assert not dest.exists()
        part = tmp_path / "stall.sfc.part"
        meta = tmp_path / "stall.sfc.part.meta"
        assert part.exists()
        assert part.read_bytes() == b"start"
        assert meta.exists()
        assert json.loads(meta.read_text(encoding="utf-8"))["bytes_written"] == 5

    timeout_response = FakeResponse([TimeoutError("timed out")], headers={"Content-Length": "5"})
    good_response = FakeResponse([b"HELLO"], headers={"Content-Length": "5"})
    opener = FakeOpener([timeout_response, good_response])
    dest2 = tmp_path / "timeout.sfc"
    sleeper = FakeSleeper()
    result2 = download(
        "https://archive.org/download/item/timeout.sfc",
        dest2,
        make_download_cfg(max_attempts=2),
        opener=opener,
        sleeper=sleeper,
    )
    assert result2.status == "done"
    assert result2.attempts == 2
    assert dest2.read_bytes() == b"HELLO"
    assert len(sleeper.delays) == 1
    assert timeout_response.closed is True


def test_download_max_download_mb_caps_content_length_and_written_bytes(
    tmp_path: Path,
) -> None:
    cfg = make_download_cfg(max_download_mb=1, max_attempts=1, chunk_size_bytes=65536)
    with serve({"/big.sfc": static_route(b"x" * 2048, content_length=2 * 1024 * 1024)}) as server:
        dest = tmp_path / "big.sfc"
        result = download(
            f"{server.base_url}/big.sfc",
            dest,
            cfg,
            allow_insecure_loopback=True,
        )
        assert result.status == "failed"
        assert result.error == "download_failed"
        assert result.attempts == 1
        assert not dest.exists()

    with serve({"/expected.sfc": static_route(b"x")}) as server:
        dest2 = tmp_path / "expected.sfc"
        result2 = download(
            f"{server.base_url}/expected.sfc",
            dest2,
            cfg,
            expected_size=2 * 1024 * 1024,
            allow_insecure_loopback=True,
        )
        assert result2.status == "failed"
        assert server.hits == []
        assert not dest2.exists()

    big_body = b"y" * (1024 * 1024 + 100)
    def no_length(handler: BaseHTTPRequestHandler) -> None:
        handler.send_response(200)
        handler.send_header("Content-Type", "application/octet-stream")
        handler.end_headers()
        try:
            handler.wfile.write(big_body)
            handler.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass

    with serve({"/stream.sfc": no_length}) as server:
        dest3 = tmp_path / "stream.sfc"
        result3 = download(
            f"{server.base_url}/stream.sfc",
            dest3,
            cfg,
            allow_insecure_loopback=True,
        )
        assert result3.status == "failed"
        assert result3.error == "download_failed"
        assert not dest3.exists()
        assert not (tmp_path / "stream.sfc.part").exists()
        assert not (tmp_path / "stream.sfc.part.meta").exists()


def test_download_cancel_mid_transfer_keeps_partial_and_meta(tmp_path: Path) -> None:
    payload = b"C" * 16384
    cancel = EventCancel()

    def cancel_after_first_chunk(stage: str, data: dict[str, Any]) -> None:
        if stage == "download" and int(data.get("downloaded_bytes", 0)) > 0:
            cancel.set()

    with serve({"/game.sfc": static_route(payload)}) as server:
        dest = tmp_path / "game.sfc"
        cfg = make_download_cfg(max_attempts=1, chunk_size_bytes=4096)
        result = download(
            f"{server.base_url}/game.sfc",
            dest,
            cfg,
            allow_insecure_loopback=True,
            cancel=cancel,
            emit=cancel_after_first_chunk,
        )
        assert result.status == "cancelled"
        assert result.error == "cancelled"
        assert result.keep_partial is True
        assert not dest.exists()
        part = tmp_path / "game.sfc.part"
        meta = tmp_path / "game.sfc.part.meta"
        assert part.exists()
        assert meta.exists()
        assert part.stat().st_size == 4096
        meta_data = json.loads(meta.read_text(encoding="utf-8"))
        assert meta_data["url"] == f"{server.base_url}/game.sfc"
        assert meta_data["expected_size"] == len(payload)
        assert meta_data["bytes_written"] == 4096

    cancel2 = EventCancel()
    cancel2.set()
    with serve({"/game.sfc": static_route(b"DATA")}) as server:
        dest2 = tmp_path / "pre.sfc"
        result2 = download(
            f"{server.base_url}/game.sfc",
            dest2,
            make_download_cfg(),
            allow_insecure_loopback=True,
            cancel=cancel2,
        )
        assert result2.status == "cancelled"
        assert result2.keep_partial is True
        assert result2.attempts == 0
        assert server.hits == []
        assert not dest2.exists()
        assert not (tmp_path / "pre.sfc.part").exists()
        assert not (tmp_path / "pre.sfc.part.meta").exists()


def test_download_uses_cancel_wait_for_retry_delay(tmp_path: Path) -> None:
    calls = {"count": 0}

    def route(handler: BaseHTTPRequestHandler) -> None:
        calls["count"] += 1
        if calls["count"] == 1:
            send_body(handler, b"busy", status=429, headers={"Retry-After": "2"})
        else:
            send_body(handler, b"OK")

    cancel = EventCancel()
    sleeper = FakeSleeper()
    with serve({"/game.sfc": route}) as server:
        dest = tmp_path / "game.sfc"
        result = download(
            f"{server.base_url}/game.sfc",
            dest,
            make_download_cfg(max_attempts=2),
            allow_insecure_loopback=True,
            cancel=cancel,
            sleeper=sleeper,
        )
        assert result.status == "done"
        assert cancel.waits == [2.0]
        assert sleeper.delays == []


def test_download_emitter_exceptions_do_not_fail_download(tmp_path: Path) -> None:
    def bad_emitter(stage: str, payload: dict[str, Any]) -> None:
        raise RuntimeError("emitter failure")

    with serve({"/game.sfc": static_route(b"DATA" * 100)}) as server:
        dest = tmp_path / "game.sfc"
        result = download(
            f"{server.base_url}/game.sfc",
            dest,
            make_download_cfg(),
            allow_insecure_loopback=True,
            emit=bad_emitter,
        )
        assert result.status == "done"
        assert dest.read_bytes() == b"DATA" * 100


def test_download_invalid_urls_rejected_before_any_request(tmp_path: Path) -> None:
    urls = [
        "http://127.0.0.1:1/game.sfc",
        "https://evilarchive.org/game.sfc",
        "https://archive.org.evil.com/game.sfc",
        "https://user:pass@archive.org/game.sfc",
        "ftp://archive.org/game.sfc",
        "https://127.0.0.1/game.sfc",
        "https://archive.org:8443/game.sfc",
        "https://archive.org/game.sfc?token=1",
    ]
    cfg = make_download_cfg()
    for index, url in enumerate(urls):
        dest = tmp_path / f"bad{index}.sfc"
        result = download(url, dest, cfg)
        assert result.status == "failed", url
        assert result.error == "url_not_allowed", url
        assert result.attempts == 0
        assert not dest.exists()
    cfg_wildcard_only = make_download_cfg(allowed_hosts=("*.archive.org",))
    result = download("https://archive.org/game.sfc", tmp_path / "apex.sfc", cfg_wildcard_only)
    assert result.status == "failed"
    assert result.error == "url_not_allowed"
    assert result.attempts == 0


# ---------------------------------------------------------------------------
# Resume engine
# ---------------------------------------------------------------------------


def test_partial_base_path_is_deterministic_from_url_and_destination(
    tmp_path: Path,
) -> None:
    temp_dir = tmp_path / "tmp"
    url = "https://archive.org/download/item/Game.sfc"
    destination = tmp_path / "roms" / "snes" / "Game.sfc"
    expected_name = (
        hashlib.sha256((url + "\0" + str(destination)).encode("utf-8")).hexdigest()[:16]
        + "-Game.sfc"
    )
    base = partial_base_path(temp_dir, url, destination, "Game.sfc")
    assert isinstance(base, Path)
    assert base == temp_dir / expected_name
    assert base == partial_base_path(temp_dir, url, destination, "Game.sfc")
    assert base != partial_base_path(temp_dir, url + "/other", destination, "Game.sfc")
    assert base != partial_base_path(
        temp_dir, url, tmp_path / "roms" / "genesis" / "Game.sfc", "Game.sfc"
    )
    assert base != partial_base_path(temp_dir, url, destination, "Other.sfc")
    assert not temp_dir.exists()


def test_download_keeps_partial_on_transient_failures(tmp_path: Path) -> None:
    routes = {
        f"/s{code}": static_route(b"busy", status=code)
        for code in (408, 429, 502)
    }
    with serve(routes) as server:
        cfg = make_download_cfg(max_attempts=2, retry_backoff_max_s=0.01)
        for code in (408, 429, 502):
            dest = tmp_path / f"s{code}.sfc"
            result = download(
                f"{server.base_url}/s{code}",
                dest,
                cfg,
                allow_insecure_loopback=True,
                sleeper=FakeSleeper(),
            )
            part = tmp_path / f"s{code}.sfc.part"
            meta = tmp_path / f"s{code}.sfc.part.meta"
            assert result.status == "failed"
            assert result.keep_partial is True
            assert result.attempts == 2
            assert not dest.exists()
            assert part.exists()
            assert meta.exists()
            meta_data = json.loads(meta.read_text(encoding="utf-8"))
            assert meta_data["bytes_written"] == part.stat().st_size

    payload = b"NETDATA"
    dest_net = tmp_path / "net.sfc"
    part_net = tmp_path / "net.sfc.part"
    meta_net = tmp_path / "net.sfc.part.meta"
    url_net = "https://archive.org/download/item/net.sfc"
    part_net.write_bytes(payload[:3])
    meta_net.write_text(
        json.dumps(
            {
                "url": url_net,
                "expected_size": len(payload),
                "etag": '"net"',
                "last_modified": None,
                "md5": None,
                "sha1": None,
                "bytes_written": 0,
            }
        ),
        encoding="utf-8",
    )
    opener = FakeOpener([OSError("network down"), OSError("network down")])
    result_net = download(
        url_net,
        dest_net,
        make_download_cfg(max_attempts=2),
        opener=opener,
        sleeper=FakeSleeper(),
    )
    assert result_net.status == "failed"
    assert result_net.error == "download_failed"
    assert result_net.keep_partial is True
    assert not dest_net.exists()
    assert part_net.read_bytes() == payload[:3]
    meta_data = json.loads(meta_net.read_text(encoding="utf-8"))
    assert meta_data["bytes_written"] == 3
    assert meta_data["etag"] == '"net"'


def test_download_deletes_partial_on_404_416_checksum_and_magic_failures(
    tmp_path: Path,
) -> None:
    payload = b"GOODDATA"
    good_md5 = hashlib.md5(payload).hexdigest()

    # 404 after a valid partial exists is a terminal error.
    dest_404 = tmp_path / "missing.sfc"
    part_404 = tmp_path / "missing.sfc.part"
    meta_404 = tmp_path / "missing.sfc.part.meta"
    part_404.write_bytes(payload[:4])
    with serve({"/missing.sfc": static_route(b"missing", status=404)}) as server:
        meta_404.write_text(
            json.dumps(
                {
                    "url": f"{server.base_url}/missing.sfc",
                    "expected_size": len(payload),
                    "etag": None,
                    "last_modified": None,
                    "md5": None,
                    "sha1": None,
                    "bytes_written": 4,
                }
            ),
            encoding="utf-8",
        )
        result_404 = download(
            f"{server.base_url}/missing.sfc",
            dest_404,
            make_download_cfg(max_attempts=2),
            allow_insecure_loopback=True,
            sleeper=FakeSleeper(),
        )
        assert result_404.status == "failed"
        assert result_404.keep_partial is False
        assert not dest_404.exists()
        assert not part_404.exists()
        assert not meta_404.exists()

    # Incoherent 416 is a terminal error.
    dest_416 = tmp_path / "range.sfc"
    part_416 = tmp_path / "range.sfc.part"
    meta_416 = tmp_path / "range.sfc.part.meta"
    part_416.write_bytes(payload[:3])
    with serve(
        {
            "/range.sfc": static_route(
                b"",
                status=416,
                headers={"Content-Range": f"bytes */{len(payload)}"},
                content_length=0,
            )
        }
    ) as server:
        meta_416.write_text(
            json.dumps(
                {
                    "url": f"{server.base_url}/range.sfc",
                    "expected_size": len(payload),
                    "etag": None,
                    "last_modified": None,
                    "md5": None,
                    "sha1": None,
                    "bytes_written": 3,
                }
            ),
            encoding="utf-8",
        )
        result_416 = download(
            f"{server.base_url}/range.sfc",
            dest_416,
            make_download_cfg(max_attempts=1),
            expected_size=len(payload),
            allow_insecure_loopback=True,
        )
        assert result_416.status == "failed"
        assert result_416.keep_partial is False
        assert not dest_416.exists()
        assert not part_416.exists()
        assert not meta_416.exists()

    # Checksum mismatch after the one restart deletes both files.
    with serve({"/bad.sfc": static_route(b"BADDATA!")}) as server:
        dest_bad = tmp_path / "bad.sfc"
        result_bad = download(
            f"{server.base_url}/bad.sfc",
            dest_bad,
            make_download_cfg(max_attempts=1),
            expected_md5=good_md5,
            allow_insecure_loopback=True,
        )
        assert result_bad.status == "failed"
        assert result_bad.keep_partial is False
        assert result_bad.attempts == 2
        assert not dest_bad.exists()
        assert not (tmp_path / "bad.sfc.part").exists()
        assert not (tmp_path / "bad.sfc.part.meta").exists()

    # Failed archive magic check deletes both files.
    with serve({"/magic.zip": static_route(b"not a zip")}) as server:
        dest_magic = tmp_path / "magic.zip"
        result_magic = download(
            f"{server.base_url}/magic.zip",
            dest_magic,
            make_download_cfg(max_attempts=1),
            allow_insecure_loopback=True,
        )
        assert result_magic.status == "failed"
        assert result_magic.keep_partial is False
        assert not dest_magic.exists()
        assert not (tmp_path / "magic.zip.part").exists()
        assert not (tmp_path / "magic.zip.part.meta").exists()


def test_execute_download_uses_stable_partial_path_and_resumes_across_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_high_disk(monkeypatch)
    payload = b"R" * 16384
    total = len(payload)
    cancel = EventCancel()
    requests_seen: list[dict[str, str]] = []

    def first_route(handler: BaseHTTPRequestHandler) -> None:
        headers = {k.lower(): v for k, v in handler.headers.items()}
        requests_seen.append(headers)
        send_body(handler, payload, headers={"ETag": '"v1"'})

    def cancel_after_first_chunk(stage: str, data: dict[str, Any]) -> None:
        if stage == "download" and int(data.get("downloaded_bytes", 0)) > 0:
            cancel.set()

    with serve({"/Game.sfc": first_route}) as server:
        cfg = make_app_cfg(
            tmp_path,
            download_cfg=make_download_cfg(max_attempts=1, chunk_size_bytes=4096),
        )
        systems = load_systems()
        target = make_target(
            url=f"{server.base_url}/Game.sfc",
            system="snes",
            filename="Game.sfc",
            size_bytes=total,
            title="Game",
        )
        destination = cfg.paths.roms_root / "snes" / "Game.sfc"
        base = partial_base_path(
            cfg.paths.effective_temp_dir,
            target.url,
            destination,
            target.filename,
        )
        plan = prepare_download(target, cfg=cfg, systems=systems, state_store=None)
        provenance = ProvenanceRegistry("session")
        approval = provenance.issue_approval(target)
        result = execute_download(
            plan,
            approval,
            cfg=cfg,
            run_blocking=lambda work: work(None, None),
            emit=cancel_after_first_chunk,
            cancel=cancel,
            systems=systems,
            allow_insecure_loopback=True,
        )
        part = Path(str(base) + ".part")
        meta = Path(str(part) + ".meta")
        assert result.status == "cancelled"
        assert result.keep_partial is True
        assert not destination.exists()
        assert part.exists()
        assert meta.exists()
        assert part.stat().st_size == 4096
        assert sorted(p.name for p in cfg.paths.effective_temp_dir.iterdir()) == sorted(
            [part.name, meta.name]
        )
        meta_data = json.loads(meta.read_text(encoding="utf-8"))
        assert meta_data["url"] == target.url
        assert meta_data["expected_size"] == total
        assert meta_data["etag"] == '"v1"'
        assert meta_data["bytes_written"] == 4096
        resumed_from = 4096

        def range_route(handler: BaseHTTPRequestHandler) -> None:
            headers = {k.lower(): v for k, v in handler.headers.items()}
            requests_seen.append(headers)
            assert headers.get("range") == f"bytes={resumed_from}-"
            assert headers.get("if-range") == '"v1"'
            rest = payload[resumed_from:]
            send_body(
                handler,
                rest,
                status=206,
                headers={
                    "Content-Range": f"bytes {resumed_from}-{total - 1}/{total}",
                    "ETag": '"v1"',
                },
            )

        server.routes["/Game.sfc"] = range_route
        plan2 = prepare_download(target, cfg=cfg, systems=systems, state_store=None)
        assert "resume:25" in plan2.warnings
        approval2 = provenance.issue_approval(target)
        result2 = execute_download(
            plan2,
            approval2,
            cfg=cfg,
            run_blocking=lambda work: work(None, None),
            systems=systems,
            allow_insecure_loopback=True,
        )
        assert result2.status == "done"
        assert result2.path == str(base)
        assert base.read_bytes() == payload
        assert not part.exists()
        assert not meta.exists()
        assert len(requests_seen) == 2
        assert "range" not in requests_seen[0]
        assert requests_seen[1]["range"] == f"bytes={resumed_from}-"


def test_execute_download_keeps_on_transient_and_deletes_on_terminal_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_high_disk(monkeypatch)
    payload = b"TRANSIENT" * 100
    with serve({"/Game.sfc": static_route(b"busy", status=503)}) as server:
        cfg = make_app_cfg(
            tmp_path,
            download_cfg=make_download_cfg(max_attempts=1),
        )
        systems = load_systems()
        target = make_target(
            url=f"{server.base_url}/Game.sfc",
            system="snes",
            filename="Game.sfc",
            size_bytes=len(payload),
            title="Game",
        )
        destination = cfg.paths.roms_root / "snes" / "Game.sfc"
        base = partial_base_path(
            cfg.paths.effective_temp_dir,
            target.url,
            destination,
            target.filename,
        )
        plan = prepare_download(target, cfg=cfg, systems=systems, state_store=None)
        provenance = ProvenanceRegistry("session")
        approval = provenance.issue_approval(target)
        result = execute_download(
            plan,
            approval,
            cfg=cfg,
            run_blocking=lambda work: work(None, None),
            systems=systems,
            allow_insecure_loopback=True,
        )
        part = Path(str(base) + ".part")
        meta = Path(str(part) + ".meta")
        assert result.status == "failed"
        assert result.keep_partial is True
        assert not destination.exists()
        assert part.exists()
        assert meta.exists()

        server.routes["/Game.sfc"] = static_route(b"missing", status=404)
        plan2 = prepare_download(target, cfg=cfg, systems=systems, state_store=None)
        approval2 = provenance.issue_approval(target)
        result2 = execute_download(
            plan2,
            approval2,
            cfg=cfg,
            run_blocking=lambda work: work(None, None),
            systems=systems,
            allow_insecure_loopback=True,
        )
        assert result2.status == "failed"
        assert result2.keep_partial is False
        assert not destination.exists()
        assert not part.exists()
        assert not meta.exists()


def test_execute_download_cancel_with_operation_runner_keeps_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_high_disk(monkeypatch)
    payload = b"RUNNER" * 4000

    def slow_route(handler: BaseHTTPRequestHandler) -> None:
        handler.send_response(200)
        handler.send_header("Content-Type", "application/octet-stream")
        handler.send_header("Content-Length", str(len(payload)))
        handler.send_header("ETag", '"runner"')
        handler.end_headers()
        handler.wfile.write(payload[:4096])
        handler.wfile.flush()
        time.sleep(0.2)
        try:
            handler.wfile.write(payload[4096:])
            handler.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass

    with serve({"/Game.sfc": slow_route}) as server:
        cfg = make_app_cfg(
            tmp_path,
            download_cfg=make_download_cfg(max_attempts=1, chunk_size_bytes=4096),
        )
        systems = load_systems()
        target = make_target(
            url=f"{server.base_url}/Game.sfc",
            system="snes",
            filename="Game.sfc",
            size_bytes=len(payload),
            title="Game",
        )
        destination = cfg.paths.roms_root / "snes" / "Game.sfc"
        base = partial_base_path(
            cfg.paths.effective_temp_dir,
            target.url,
            destination,
            target.filename,
        )
        part = Path(str(base) + ".part")
        meta = Path(str(part) + ".meta")
        plan = prepare_download(target, cfg=cfg, systems=systems, state_store=None)
        provenance = ProvenanceRegistry("session")
        approval = provenance.issue_approval(target)
        runner = OperationRunner(tick_s=0.01, render_interval_s=0.02)
        cancel = EventCancel()

        def cancel_after_progress(stage: str, data: dict[str, Any]) -> None:
            if stage == "download" and int(data.get("downloaded_bytes", 0)) > 0:
                cancel.set()
                runner.cancel()

        try:
            result = execute_download(
                plan,
                approval,
                cfg=cfg,
                run_blocking=runner,
                emit=cancel_after_progress,
                systems=systems,
                allow_insecure_loopback=True,
            )
        finally:
            runner.close()
        assert result.status == "cancelled"
        assert result.keep_partial is True
        assert not destination.exists()
        assert part.exists()
        assert meta.exists()
        assert 0 < part.stat().st_size < len(payload)
        assert (
            json.loads(meta.read_text(encoding="utf-8"))["bytes_written"]
            == part.stat().st_size
        )


# ---------------------------------------------------------------------------
# Preparation and approval gate
# ---------------------------------------------------------------------------


def test_prepare_download_is_read_only_and_builds_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_high_disk(monkeypatch)
    cfg = make_app_cfg(tmp_path)
    systems = load_systems()
    state_store = StateStore(tmp_path / "state")
    target = make_target(
        system="snes",
        filename="Game (USA).sfc",
        size_bytes=1024,
        title="Game",
        md5="a" * 32,
        sha1="b" * 40,
    )
    plan = prepare_download(target, cfg=cfg, systems=systems, state_store=state_store)
    assert isinstance(plan, DownloadPlan)
    assert plan.target is target
    assert plan.system == "snes"
    assert plan.filename == "Game (USA).sfc"
    assert plan.dest_dir == cfg.paths.roms_root / "snes"
    assert plan.url == target.url
    assert plan.size_bytes == 1024
    assert plan.expected_md5 == "a" * 32
    assert plan.expected_sha1 == "b" * 40
    assert plan.space.ok is True
    assert plan.bios.bios_required is False
    assert plan.bios.ok is True
    assert plan.warnings == []
    assert plan.needs_confirmation is False
    assert plan.m3u_path is None
    assert not cfg.paths.roms_root.exists()
    assert not cfg.paths.state_dir.exists()
    assert not cfg.paths.bios_root.exists()
    assert not cfg.paths.effective_temp_dir.exists()


def test_prepare_download_validates_system_and_filename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_high_disk(monkeypatch)
    cfg = make_app_cfg(tmp_path)
    systems = load_systems()
    with pytest.raises(ValueError, match="unknown_system"):
        prepare_download(
            make_target(system="unknown"),
            cfg=cfg,
            systems=systems,
            state_store=None,
        )
    with pytest.raises(ValueError, match="system_not_downloadable"):
        prepare_download(
            make_target(system="ports", filename="game.sh"),
            cfg=cfg,
            systems=systems,
            state_store=None,
        )
    with pytest.raises(ValueError, match="invalid_filename"):
        prepare_download(
            make_target(system="snes", filename="CON.sfc"),
            cfg=cfg,
            systems=systems,
            state_store=None,
        )
    with pytest.raises(ValueError, match="unsupported_extension"):
        prepare_download(
            make_target(system="snes", filename="game.rar"),
            cfg=cfg,
            systems=systems,
            state_store=None,
        )


def test_prepare_download_warnings_for_collision_extension_bundle_size_bios_m3u(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_high_disk(monkeypatch)
    cfg = make_app_cfg(tmp_path, large_file_mb=1)
    systems = load_systems()
    dest_dir = cfg.paths.roms_root / "snes"
    dest_dir.mkdir(parents=True)
    (dest_dir / "Game (USA).sfc").write_bytes(b"old")
    target = make_target(
        system="snes",
        filename="game (usa).SFC",
        size_bytes=2 * 1024 * 1024,
        title="Mario Collection",
    )
    plan = prepare_download(target, cfg=cfg, systems=systems, state_store=None)
    assert plan.needs_confirmation is False
    assert any(w.startswith("collision:") for w in plan.warnings)
    assert any(w.startswith("large_file:") for w in plan.warnings)
    assert "bundle" in plan.warnings
    # Collision was detected case-insensitively and did not overwrite.
    assert (dest_dir / "Game (USA).sfc").read_bytes() == b"old"

    unknown = prepare_download(
        make_target(system="snes", filename="Game.xyz", size_bytes=4),
        cfg=cfg,
        systems=systems,
        state_store=None,
    )
    assert unknown.needs_confirmation is True
    assert "unknown_extension:xyz" in unknown.warnings

    psx_dir = cfg.paths.roms_root / "psx"
    psx_dir.mkdir(parents=True)
    (psx_dir / "Game.m3u").write_text("old\n", encoding="utf-8")
    psx_plan = prepare_download(
        make_target(
            system="psx",
            filename="Game (Disc 1).cue",
            size_bytes=10,
            title="Game",
        ),
        cfg=cfg,
        systems=systems,
        state_store=None,
    )
    assert any(w.startswith("m3u_collision:") for w in psx_plan.warnings)
    assert any(w.startswith("bios_missing:") for w in psx_plan.warnings)
    assert psx_plan.bios.bios_required is True
    assert psx_plan.bios.ok is False


def test_installed_title_match_helper_edge_cases(tmp_path: Path) -> None:
    assert _installed_title_match(tmp_path / "missing", "Game (USA).sfc") is None

    dest = tmp_path / "snes"
    dest.mkdir()
    (dest / "Game (USA).sfc").write_bytes(b"old")
    assert _installed_title_match(dest, "game (usa).SFC") is None
    assert _installed_title_match(dest, "Game (Europe).sfc") == "Game (USA).sfc"

    only_hidden = tmp_path / "only_hidden"
    only_hidden.mkdir()
    (only_hidden / ".Game (Europe).sfc").write_bytes(b"hidden")
    (only_hidden / ".Game (Europe).sfc.part").write_bytes(b"part")
    (only_hidden / "Game (Europe).sfc.part").write_bytes(b"part")
    (only_hidden / "Game (Europe).sfc.meta").write_text("{}", encoding="utf-8")
    assert _installed_title_match(only_hidden, "Game (USA).sfc") is None

    only_dir = tmp_path / "only_dir"
    only_dir.mkdir()
    (only_dir / "Other Game").mkdir()
    assert _installed_title_match(only_dir, "Other Game (USA).sfc") == "Other Game"

    long_dir = tmp_path / "long"
    long_dir.mkdir()
    long_name = ("Long Title " * 20).strip() + " (USA).sfc"
    (long_dir / long_name).write_bytes(b"long")
    matched = _installed_title_match(long_dir, long_name.replace("(USA)", "(Europe)"))
    assert matched is not None
    assert len(matched) <= 120
    assert "\x1b" not in matched


def test_installed_title_match_ignores_sidecars_and_normalizes_disc_aliases(
    tmp_path: Path,
) -> None:
    dest = tmp_path / "psx"
    dest.mkdir()
    (dest / "Game (Disc 1) (USA).bin").write_bytes(b"disc")
    (dest / "Game (USA).srm").write_bytes(b"save")
    (dest / "Game (USA).sav").write_bytes(b"save")
    (dest / "Game (USA).state").write_bytes(b"state")
    (dest / "Game (USA).png").write_bytes(b"image")
    assert _installed_title_match(dest, "Game (CD 1) (Europe).bin") == "Game (Disc 1) (USA).bin"
    assert _installed_title_match(dest, "Game (Disc 2) (Europe).bin") is None
    assert _installed_title_match(dest, "Game (USA).bin") is None

    sidecar_only = tmp_path / "sidecar_only"
    sidecar_only.mkdir()
    (sidecar_only / "Game (USA).srm").write_bytes(b"save")
    (sidecar_only / "Game (USA).state").write_bytes(b"state")
    (sidecar_only / "Game (USA).png").write_bytes(b"image")
    assert _installed_title_match(sidecar_only, "Game (Europe).sfc") is None

    tracks = tmp_path / "tracks"
    tracks.mkdir()
    (tracks / "Album (Track 1).bin").write_bytes(b"track1")
    assert _installed_title_match(tracks, "Album (Track 2).bin") is None
    assert _installed_title_match(tracks, "Album (Track 1).flac") == "Album (Track 1).bin"


def test_prepare_download_warns_for_installed_title_other_region_or_revision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_high_disk(monkeypatch)
    cfg = make_app_cfg(tmp_path)
    systems = load_systems()
    dest_dir = cfg.paths.roms_root / "snes"
    dest_dir.mkdir(parents=True)
    (dest_dir / "Game (USA).sfc").write_bytes(b"old")
    for candidate_name in ("Game (Europe).sfc", "Game (Rev 1).sfc"):
        plan = prepare_download(
            make_target(system="snes", filename=candidate_name, size_bytes=16, title="Game"),
            cfg=cfg,
            systems=systems,
            state_store=None,
        )
        assert "installed:Game (USA).sfc" in plan.warnings
        assert not any(w.startswith("collision:") for w in plan.warnings)
        assert plan.needs_confirmation is False
    assert [entry.name for entry in dest_dir.iterdir()] == ["Game (USA).sfc"]
    assert (dest_dir / "Game (USA).sfc").read_bytes() == b"old"
    assert not cfg.paths.state_dir.exists()
    assert not cfg.paths.effective_temp_dir.exists()
    assert not cfg.paths.bios_root.exists()


def test_prepare_download_does_not_warn_for_another_disc_number(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_high_disk(monkeypatch)
    cfg = make_app_cfg(tmp_path)
    systems = load_systems()
    dest_dir = cfg.paths.roms_root / "psx"
    dest_dir.mkdir(parents=True)
    (dest_dir / "Game (Disc 1) (USA).bin").write_bytes(b"disc1")
    other_disc = prepare_download(
        make_target(system="psx", filename="Game (Disc 2) (USA).bin", size_bytes=16, title="Game"),
        cfg=cfg,
        systems=systems,
        state_store=None,
    )
    assert not any(w.startswith("installed:") for w in other_disc.warnings)
    same_disc = prepare_download(
        make_target(system="psx", filename="Game (Disc 1) (Europe).bin", size_bytes=16, title="Game"),
        cfg=cfg,
        systems=systems,
        state_store=None,
    )
    assert "installed:Game (Disc 1) (USA).bin" in same_disc.warnings


def test_prepare_download_does_not_warn_for_unrelated_installed_title(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_high_disk(monkeypatch)
    cfg = make_app_cfg(tmp_path)
    systems = load_systems()
    dest_dir = cfg.paths.roms_root / "snes"
    dest_dir.mkdir(parents=True)
    (dest_dir / "Other Game (USA).sfc").write_bytes(b"other")
    plan = prepare_download(
        make_target(system="snes", filename="Game (USA).sfc", size_bytes=16, title="Game"),
        cfg=cfg,
        systems=systems,
        state_store=None,
    )
    assert not any(w.startswith("installed:") for w in plan.warnings)


def test_prepare_download_exact_collision_emits_only_collision_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_high_disk(monkeypatch)
    cfg = make_app_cfg(tmp_path)
    systems = load_systems()
    dest_dir = cfg.paths.roms_root / "snes"
    dest_dir.mkdir(parents=True)
    (dest_dir / "Game (Europe).sfc").write_bytes(b"other-region")
    (dest_dir / "game (usa).SFC").write_bytes(b"old")
    plan = prepare_download(
        make_target(system="snes", filename="Game (USA).sfc", size_bytes=16, title="Game"),
        cfg=cfg,
        systems=systems,
        state_store=None,
    )
    assert any(w.startswith("collision:") for w in plan.warnings)
    assert not any(w.startswith("installed:") for w in plan.warnings)


def test_prepare_download_missing_system_dir_is_safe_and_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_high_disk(monkeypatch)
    cfg = make_app_cfg(tmp_path)
    systems = load_systems()
    plan = prepare_download(
        make_target(system="snes", filename="Game (USA).sfc", size_bytes=16, title="Game"),
        cfg=cfg,
        systems=systems,
        state_store=None,
    )
    assert not any(w.startswith("installed:") for w in plan.warnings)
    assert not cfg.paths.roms_root.exists()
    assert not cfg.paths.state_dir.exists()


def test_prepare_download_disk_usage_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_disk_usage(path: Any) -> types.SimpleNamespace:
        return types.SimpleNamespace(total=1000, used=950, free=50)

    monkeypatch.setattr(dl.shutil, "disk_usage", fake_disk_usage)
    cfg = make_app_cfg(tmp_path)
    systems = load_systems()
    plan = prepare_download(
        make_target(size_bytes=10),
        cfg=cfg,
        systems=systems,
        state_store=None,
    )
    assert "disk_usage:95" in plan.warnings
    assert plan.space.ok is False


def test_prepare_download_resume_warning_and_reduced_space(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_high_disk(monkeypatch)
    cfg = make_app_cfg(tmp_path)
    systems = load_systems()
    target = make_target(
        system="snes",
        filename="Game (USA).sfc",
        size_bytes=1000,
        title="Game",
    )
    destination = cfg.paths.roms_root / "snes" / "Game (USA).sfc"
    temp_dir = cfg.paths.effective_temp_dir
    temp_dir.mkdir(parents=True)
    base = partial_base_path(temp_dir, target.url, destination, target.filename)
    part = Path(str(base) + ".part")
    meta = Path(str(part) + ".meta")
    part.write_bytes(b"P" * 250)
    meta.write_text(
        json.dumps(
            {
                "url": target.url,
                "expected_size": 1000,
                "etag": '"v1"',
                "last_modified": None,
                "md5": None,
                "sha1": None,
                "bytes_written": 250,
            }
        ),
        encoding="utf-8",
    )
    before_part = part.read_bytes()
    before_meta = meta.read_text(encoding="utf-8")
    plan = prepare_download(target, cfg=cfg, systems=systems, state_store=None)
    assert "resume:25" in plan.warnings
    assert plan.space.download_bytes == 750
    assert part.read_bytes() == before_part
    assert meta.read_text(encoding="utf-8") == before_meta
    assert sorted(p.name for p in temp_dir.iterdir()) == sorted(
        [part.name, meta.name]
    )
    assert not cfg.paths.roms_root.exists()

    # Exactly complete part reports 100%.
    part.write_bytes(b"P" * 1000)
    plan_full = prepare_download(target, cfg=cfg, systems=systems, state_store=None)
    assert "resume:100" in plan_full.warnings
    assert plan_full.space.download_bytes == 0

    # A part larger than the known plan size is not resumed.
    part.write_bytes(b"P" * 1500)
    plan_oversized = prepare_download(target, cfg=cfg, systems=systems, state_store=None)
    assert not any(w.startswith("resume:") for w in plan_oversized.warnings)
    assert plan_oversized.space.download_bytes == 1000

    # An unknown plan size uses the meta expected size for the percentage.
    part.write_bytes(b"P" * 250)
    unknown = prepare_download(
        make_target(
            system="snes",
            filename="Game (USA).sfc",
            size_bytes=None,
            title="Game",
        ),
        cfg=cfg,
        systems=systems,
        state_store=None,
    )
    assert "resume:25" in unknown.warnings
    assert unknown.space.download_bytes == 0

    # The meta URL is compared after URL normalization.
    raw_url = "https://ARCHIVE.ORG:443/download/item/Game.sfc"
    normalized_url = "https://archive.org/download/item/Game.sfc"
    raw_target = make_target(
        url=raw_url,
        system="snes",
        filename="Game.sfc",
        size_bytes=1000,
        title="Game",
    )
    raw_destination = cfg.paths.roms_root / "snes" / "Game.sfc"
    raw_base = partial_base_path(temp_dir, raw_url, raw_destination, "Game.sfc")
    raw_part = Path(str(raw_base) + ".part")
    raw_meta = Path(str(raw_part) + ".meta")
    raw_part.write_bytes(b"R" * 100)
    raw_meta.write_text(
        json.dumps(
            {
                "url": normalized_url,
                "expected_size": 1000,
                "etag": None,
                "last_modified": None,
                "md5": None,
                "sha1": None,
                "bytes_written": 100,
            }
        ),
        encoding="utf-8",
    )
    raw_plan = prepare_download(
        raw_target, cfg=cfg, systems=systems, state_store=None
    )
    assert "resume:10" in raw_plan.warnings
    assert raw_plan.space.download_bytes == 900
    assert raw_part.read_bytes() == b"R" * 100
    assert raw_meta.exists()


def test_prepare_download_ignores_invalid_or_mismatched_partial_meta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_high_disk(monkeypatch)
    cfg = make_app_cfg(tmp_path)
    systems = load_systems()
    target = make_target(
        system="snes",
        filename="Game.sfc",
        size_bytes=1000,
        title="Game",
    )
    destination = cfg.paths.roms_root / "snes" / "Game.sfc"
    temp_dir = cfg.paths.effective_temp_dir
    temp_dir.mkdir(parents=True)
    base = partial_base_path(temp_dir, target.url, destination, target.filename)
    part = Path(str(base) + ".part")
    meta = Path(str(part) + ".meta")
    part.write_bytes(b"P" * 250)

    def write_meta(**overrides: Any) -> None:
        payload: dict[str, Any] = {
            "url": target.url,
            "expected_size": 1000,
            "etag": '"v1"',
            "last_modified": None,
            "md5": None,
            "sha1": None,
            "bytes_written": 250,
        }
        payload.update(overrides)
        meta.write_text(json.dumps(payload), encoding="utf-8")

    for overrides in (
        {"url": "https://archive.org/download/item/Other.sfc"},
        {"expected_size": 999},
        {"expected_size": "1000"},
        {"expected_size": True},
    ):
        write_meta(**overrides)
        plan = prepare_download(target, cfg=cfg, systems=systems, state_store=None)
        assert not any(w.startswith("resume:") for w in plan.warnings), overrides
        assert plan.space.download_bytes == 1000
        assert part.read_bytes() == b"P" * 250
        assert meta.exists()

    meta.unlink()
    plan = prepare_download(target, cfg=cfg, systems=systems, state_store=None)
    assert not any(w.startswith("resume:") for w in plan.warnings)
    assert plan.space.download_bytes == 1000
    assert part.exists()

    meta.write_text("not json", encoding="utf-8")
    plan = prepare_download(target, cfg=cfg, systems=systems, state_store=None)
    assert not any(w.startswith("resume:") for w in plan.warnings)
    assert plan.space.download_bytes == 1000
    assert part.exists()

    write_meta()
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"OUTSIDE")
    part.unlink()
    try:
        part.symlink_to(outside)
    except OSError:
        pytest.skip("symlinks are not supported")
    plan = prepare_download(target, cfg=cfg, systems=systems, state_store=None)
    assert not any(w.startswith("resume:") for w in plan.warnings)
    assert plan.space.download_bytes == 1000
    assert outside.read_bytes() == b"OUTSIDE"
    assert part.is_symlink()
    assert meta.exists()

    part.unlink()
    part.write_bytes(b"P" * 250)
    meta.unlink()
    try:
        meta.symlink_to(outside)
    except OSError:
        pytest.skip("symlinks are not supported")
    plan = prepare_download(target, cfg=cfg, systems=systems, state_store=None)
    assert not any(w.startswith("resume:") for w in plan.warnings)
    assert plan.space.download_bytes == 1000
    assert outside.read_bytes() == b"OUTSIDE"
    assert meta.is_symlink()
    assert part.read_bytes() == b"P" * 250


def test_ensure_approval_plan_once_reuse_and_reject_per_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_high_disk(monkeypatch)
    cfg = make_app_cfg(tmp_path)
    systems = load_systems()
    target = make_target(filename="Game.sfc", size_bytes=10)
    plan = prepare_download(target, cfg=cfg, systems=systems, state_store=None)
    provenance = ProvenanceRegistry("session-1", clock=lambda: 100.0)
    ui = FakeUI(answer=True)
    token = ensure_approval(plan, ui=ui, provenance=provenance, turn_id="turn-1")
    assert token is not None
    assert token.fingerprint == plan.fingerprint == target.fingerprint
    assert len(ui.calls) == 1
    request = ui.calls[0]
    assert isinstance(request, ConfirmationRequest)
    assert request.kind == "download"
    assert request.fingerprint == plan.fingerprint
    assert request.filename == "Game.sfc"
    assert request.dest_dir == str(plan.dest_dir)
    reused = ensure_approval(plan, ui=ui, provenance=provenance, turn_id="turn-1")
    assert reused is token
    assert len(ui.calls) == 1

    # Rejection is remembered for that turn and does not ask again.
    other = prepare_download(
        make_target(filename="Other.sfc", size_bytes=10),
        cfg=cfg,
        systems=systems,
        state_store=None,
    )
    ui.answer = False
    rejected = ensure_approval(other, ui=ui, provenance=provenance, turn_id="turn-2")
    assert rejected is None
    assert len(ui.calls) == 2
    assert provenance.is_rejected(other.fingerprint, "turn-2") is True
    again = ensure_approval(other, ui=ui, provenance=provenance, turn_id="turn-2")
    assert again is None
    assert len(ui.calls) == 2
    ui.answer = True
    new_turn = ensure_approval(other, ui=ui, provenance=provenance, turn_id="turn-3")
    assert new_turn is not None
    assert len(ui.calls) == 3
    assert new_turn.fingerprint == other.fingerprint


def test_ensure_approval_accepts_confirmation_request_local_file() -> None:
    provenance = ProvenanceRegistry("session-2", clock=lambda: 5.0)
    request = ConfirmationRequest.for_local_file(
        system="snes",
        filename="Local.sfc",
        title="Local file",
        source="/tmp/local.sfc",
        size_bytes=12,
        dest_dir="/userdata/roms/snes",
    )
    ui = FakeUI(answer=True)
    token = ensure_approval(request, ui=ui, provenance=provenance, turn_id="turn-a")
    assert token is not None
    assert token.fingerprint == request.fingerprint
    assert token.url == ""
    assert token.candidate_index is None
    assert len(ui.calls) == 1
    assert ui.calls[0] is request
    assert ui.calls[0].kind == "local_file"
    assert provenance.get_approval(request.fingerprint) is token

    ui2 = FakeUI(answer=False)
    request2 = ConfirmationRequest.for_local_file(
        system="snes",
        filename="Other.sfc",
        title="Other",
        source="/tmp/other.sfc",
        size_bytes=8,
    )
    assert ensure_approval(request2, ui=ui2, provenance=provenance, turn_id="turn-b") is None
    assert len(ui2.calls) == 1
    assert provenance.is_rejected(request2.fingerprint, "turn-b") is True
    assert ensure_approval(request2, ui=ui2, provenance=provenance, turn_id="turn-b") is None
    assert len(ui2.calls) == 1


# ---------------------------------------------------------------------------
# Execute and pipeline
# ---------------------------------------------------------------------------


def test_execute_download_requires_valid_unconsumed_matching_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_high_disk(monkeypatch)
    cfg = make_app_cfg(tmp_path)
    systems = load_systems()
    target = make_target(system="snes", filename="Game.sfc", size_bytes=10)
    plan = prepare_download(target, cfg=cfg, systems=systems, state_store=None)
    called = {"run": False}

    def runner(work: Any) -> DownloadResult:
        called["run"] = True
        return DownloadResult(status="failed", error="download_failed", hint="should not run")

    result_none = execute_download(plan, None, cfg=cfg, run_blocking=runner, systems=systems)
    assert result_none.status == "failed"
    assert result_none.error == "confirmation_required"
    assert called["run"] is False

    wrong = ApprovalToken(
        token_id="ap_wrong",
        fingerprint="different",
        candidate_index=None,
        url=target.url,
        system=target.system,
        filename=target.filename,
        size_bytes=target.size_bytes,
        title=target.title,
        approved_at=1.0,
    )
    result_wrong = execute_download(plan, wrong, cfg=cfg, run_blocking=runner, systems=systems)
    assert result_wrong.status == "failed"
    assert result_wrong.error == "confirmation_required"
    assert wrong.consumed is False
    assert called["run"] is False

    consumed = ApprovalToken(
        token_id="ap_used",
        fingerprint=plan.fingerprint,
        candidate_index=None,
        url=target.url,
        system=target.system,
        filename=target.filename,
        size_bytes=target.size_bytes,
        title=target.title,
        approved_at=1.0,
        consumed=True,
    )
    result_consumed = execute_download(plan, consumed, cfg=cfg, run_blocking=runner, systems=systems)
    assert result_consumed.status == "failed"
    assert result_consumed.error == "confirmation_required"
    assert called["run"] is False

    valid = ApprovalToken(
        token_id="ap_valid",
        fingerprint=plan.fingerprint,
        candidate_index=None,
        url=target.url,
        system=target.system,
        filename=target.filename,
        size_bytes=target.size_bytes,
        title=target.title,
        approved_at=1.0,
    )
    result_valid = execute_download(plan, valid, cfg=cfg, run_blocking=runner, systems=systems)
    assert valid.consumed is True
    assert called["run"] is True
    assert result_valid.status == "failed"


def test_execute_download_second_space_check_blocks_extraction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_high_disk(monkeypatch)
    cfg = make_app_cfg(tmp_path)
    systems = load_systems()
    payload = b"PK\x03\x04not a real zip"
    with serve({"/game.zip": static_route(payload)}) as server:
        target = make_target(
            url=f"{server.base_url}/game.zip",
            system="snes",
            filename="Game.zip",
            size_bytes=len(payload),
            title="Game",
        )
        plan = prepare_download(target, cfg=cfg, systems=systems, state_store=None)
        assert plan.space.ok is True
        approval = ProvenanceRegistry("s").issue_approval(target)
        monkeypatch.setattr(
            dl,
            "estimate_extract_bytes",
            lambda *args, **kwargs: 10 ** 12,
        )
        extract_called = {"called": False}

        def fake_extract(*args: Any, **kwargs: Any) -> ExtractResult:
            extract_called["called"] = True
            raise AssertionError("extract_archive must not be called")

        monkeypatch.setattr(dl, "extract_archive", fake_extract)
        calls = {"count": 0}

        def fake_check_space(
            temp_dir: Any,
            dest_dir: Any,
            download_bytes: int,
            extract_bytes: int,
            download_cfg: Any,
        ) -> SpaceCheck:
            calls["count"] += 1
            assert download_bytes == 0
            assert extract_bytes == 10 ** 12
            return SpaceCheck(
                ok=False,
                same_filesystem=True,
                download_bytes=download_bytes,
                extract_bytes=extract_bytes,
                reserve_bytes=1024 * 1024 * 1024,
                required_bytes=10 ** 12,
                free_bytes=1,
                missing_bytes=123,
                paths=[
                    PathSpace(
                        label="temp",
                        path=str(temp_dir),
                        free_bytes=1,
                        required_bytes=10 ** 12,
                        missing_bytes=123,
                        ok=False,
                    )
                ],
            )

        monkeypatch.setattr(dl, "check_space", fake_check_space)
        result = execute_download(
            plan,
            approval,
            cfg=cfg,
            run_blocking=lambda work: work(None, None),
            systems=systems,
            allow_insecure_loopback=True,
        )
        assert result.status == "failed"
        assert result.error == "insufficient_space"
        assert "123" in (result.hint or "")
        assert calls["count"] == 1
        assert extract_called["called"] is False
        assert approval.consumed is True
        assert not list(cfg.paths.effective_temp_dir.glob("*"))


def test_download_rom_pipeline_dry_run_and_confirmation_required_no_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_high_disk(monkeypatch)
    cfg = make_app_cfg(tmp_path)
    systems = load_systems()
    state_store = StateStore(tmp_path / "state")
    provenance = ProvenanceRegistry("session")
    ui = FakeUI(answer=True)
    target = make_target(system="snes", filename="Game.sfc", size_bytes=10)
    run_called = {"called": False}

    def runner(work: Any) -> Any:
        run_called["called"] = True
        return work(None, None)

    dry = download_rom_pipeline(
        target,
        approval=None,
        cfg=cfg,
        systems=systems,
        state_store=state_store,
        provenance=provenance,
        ui=ui,
        turn_id="t1",
        run_blocking=runner,
        dry_run=True,
    )
    assert dry.status == "dry_run"
    assert dry.plan is not None
    assert dry.system == "snes"
    assert dry.path == str(cfg.paths.roms_root / "snes" / "Game.sfc")
    assert dry.files == []
    assert dry.size_bytes == 10
    assert ui.calls == []
    assert run_called["called"] is False
    assert not cfg.paths.roms_root.exists()
    assert not cfg.paths.state_dir.exists()
    assert not cfg.paths.effective_temp_dir.exists()
    assert not (tmp_path / "state" / "history.json").exists()

    failed = download_rom_pipeline(
        target,
        approval=None,
        cfg=cfg,
        systems=systems,
        state_store=state_store,
        provenance=provenance,
        ui=ui,
        turn_id="t1",
        run_blocking=runner,
        dry_run=False,
    )
    assert failed.status == "failed"
    assert failed.error == "confirmation_required"
    assert ui.calls == []
    assert run_called["called"] is False
    assert not cfg.paths.roms_root.exists()
    assert not cfg.paths.state_dir.exists()


def test_download_rom_pipeline_single_file_done_history_and_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_high_disk(monkeypatch)
    payload = b"SNESROMDATA" * 100
    digest_md5 = hashlib.md5(payload).hexdigest()
    digest_sha1 = hashlib.sha1(payload).hexdigest()
    with serve({"/Game.sfc": static_route(payload)}) as server:
        cfg = make_app_cfg(tmp_path)
        systems = load_systems()
        state_store = StateStore(tmp_path / "state")
        provenance = ProvenanceRegistry("session")
        target = make_target(
            url=f"{server.base_url}/Game.sfc",
            system="snes",
            filename="Game.sfc",
            size_bytes=len(payload),
            title="Game",
            md5=digest_md5,
            sha1=digest_sha1,
        )
        plan = prepare_download(target, cfg=cfg, systems=systems, state_store=state_store)
        assert plan.space.ok is True
        ui = FakeUI(answer=True)
        approval = ensure_approval(plan, ui=ui, provenance=provenance, turn_id="turn-1")
        assert approval is not None
        events: list[tuple[str, dict[str, Any]]] = []
        result = download_rom_pipeline(
            target,
            approval=approval,
            cfg=cfg,
            systems=systems,
            state_store=state_store,
            provenance=provenance,
            ui=ui,
            turn_id="turn-1",
            run_blocking=lambda work: work(None, None),
            emit=lambda stage, data: events.append((stage, dict(data))),
            allow_insecure_loopback=True,
        )
        assert result.status == "done"
        final_path = cfg.paths.roms_root / "snes" / "Game.sfc"
        assert result.path == str(final_path)
        assert result.files == [str(final_path)]
        assert result.m3u_path is None
        assert result.size_bytes == len(payload)
        assert result.checksum_verified is True
        assert result.system == "snes"
        assert result.error is None
        assert final_path.read_bytes() == payload
        assert approval.consumed is True
        assert len(ui.calls) == 1
        assert events and all(stage == "download" for stage, _ in events)
        history = state_store.load_history()
        assert len(history) == 1
        record = history[0]
        assert record.system == "snes"
        assert record.title == "Game"
        assert record.filename == "Game.sfc"
        assert record.path == str(final_path)
        assert record.size_bytes == len(payload)
        assert record.provider == "archive_org"
        assert record.source_url == target.url
        assert record.md5 == digest_md5
        assert record.files == [str(final_path)]
        assert record.m3u_path is None
        assert record.checksum_verified is True
        assert record.timestamp
        assert not list(cfg.paths.effective_temp_dir.glob("*"))
        assert not list(final_path.parent.glob("*.bak"))
        assert not list(final_path.parent.glob(".*.bak"))


def test_download_rom_pipeline_mismatched_or_consumed_approval_no_download(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_high_disk(monkeypatch)
    cfg = make_app_cfg(tmp_path)
    systems = load_systems()
    state_store = StateStore(tmp_path / "state")
    provenance = ProvenanceRegistry("session")
    ui = FakeUI(answer=True)
    target = make_target(system="snes", filename="Game.sfc", size_bytes=10)
    wrong = ApprovalToken(
        token_id="ap_wrong",
        fingerprint="nope",
        candidate_index=None,
        url=target.url,
        system=target.system,
        filename=target.filename,
        size_bytes=target.size_bytes,
        title=target.title,
        approved_at=1.0,
    )
    result = download_rom_pipeline(
        target,
        approval=wrong,
        cfg=cfg,
        systems=systems,
        state_store=state_store,
        provenance=provenance,
        ui=ui,
        turn_id="t",
        run_blocking=lambda work: work(None, None),
    )
    assert result.status == "failed"
    assert result.error == "confirmation_required"
    assert wrong.consumed is False
    assert ui.calls == []
    assert not cfg.paths.roms_root.exists()

    # Pre-check space failure happens without calling the worker.
    target2 = make_target(system="snes", filename="Big.sfc", size_bytes=10)
    plan2 = prepare_download(target2, cfg=cfg, systems=systems, state_store=state_store)
    approval2 = provenance.issue_approval(target2)
    run_called = {"called": False}

    def runner(work: Any) -> Any:
        run_called["called"] = True
        return work(None, None)

    # Force plan space check to fail via monkeypatched prepare result.
    plan2.space.ok = False
    plan2.space.missing_bytes = 55
    original_prepare = dl.prepare_download
    monkeypatch.setattr(dl, "prepare_download", lambda *args, **kwargs: plan2)
    result2 = download_rom_pipeline(
        target2,
        approval=approval2,
        cfg=cfg,
        systems=systems,
        state_store=state_store,
        provenance=provenance,
        ui=ui,
        turn_id="t",
        run_blocking=runner,
    )
    monkeypatch.setattr(dl, "prepare_download", original_prepare)
    assert result2.status == "failed"
    assert result2.error == "insufficient_space"
    assert run_called["called"] is False
    assert approval2.consumed is False


def test_finalize_download_collision_casefold_overwrite_and_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_high_disk(monkeypatch)
    cfg = make_app_cfg(tmp_path)
    systems = load_systems()
    state_store = StateStore(tmp_path / "state")
    provenance = ProvenanceRegistry("session")
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    dest_dir = cfg.paths.roms_root / "snes"

    # Collision casefold: existing game.SFC causes deterministic suffix.
    dest_dir.mkdir(parents=True)
    existing = dest_dir / "game.SFC"
    existing.write_bytes(b"OLD")
    source = work_dir / "Game.sfc"
    source.write_bytes(b"NEWDATA")
    plan = prepare_download(
        make_target(system="snes", filename="Game.sfc", size_bytes=7),
        cfg=cfg,
        systems=systems,
        state_store=state_store,
    )
    result = DownloadResult(
        status="done",
        path=str(source),
        size_bytes=7,
        files=["Game.sfc"],
        kind="single",
        checksum_verified=False,
    )
    finalized = finalize_download(
        plan,
        result,
        state_store=state_store,
        provenance=provenance,
        turn_id="t",
        systems=systems,
    )
    assert finalized.status == "done"
    assert finalized.path == str(dest_dir / "Game (2).sfc")
    assert existing.read_bytes() == b"OLD"
    assert (dest_dir / "Game (2).sfc").read_bytes() == b"NEWDATA"
    assert state_store.load_history()[-1].filename == "Game (2).sfc"

    # Explicit overwrite replaces and leaves no backup after success.
    source2 = work_dir / "Game2.sfc"
    source2.write_bytes(b"REPLACE")
    result2 = DownloadResult(
        status="done",
        path=str(source2),
        size_bytes=7,
        files=["Game.sfc"],
        kind="single",
    )
    finalized2 = finalize_download(
        plan,
        result2,
        state_store=state_store,
        provenance=provenance,
        turn_id="t",
        systems=systems,
        overwrite=True,
    )
    assert finalized2.status == "done"
    assert finalized2.path == str(dest_dir / "Game.sfc")
    assert (dest_dir / "Game.sfc").read_bytes() == b"REPLACE"
    assert not list(dest_dir.glob("*.bak"))
    assert not list(dest_dir.glob(".*.bak"))

    # Explicit overwrite rollback when history recording fails.
    source3 = work_dir / "Game3.sfc"
    source3.write_bytes(b"ROLLBAK")
    before = (dest_dir / "Game.sfc").read_bytes()
    result3 = DownloadResult(
        status="done",
        path=str(source3),
        size_bytes=7,
        files=["Game.sfc"],
        kind="single",
    )

    class FailingStateStore:
        def append_download(self, record: DownloadRecord) -> None:
            raise OSError("disk full")

    finalized3 = finalize_download(
        plan,
        result3,
        state_store=FailingStateStore(),
        provenance=provenance,
        turn_id="t",
        systems=systems,
        overwrite=True,
    )
    assert finalized3.status == "failed"
    assert finalized3.error == "download_failed"
    assert (dest_dir / "Game.sfc").read_bytes() == before
    assert not list(dest_dir.glob("*.bak"))
    assert not list(dest_dir.glob(".*.bak"))
    assert not source3.exists()


def test_finalize_disc_set_m3u_suffix_without_overwriting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_high_disk(monkeypatch)
    cfg = make_app_cfg(tmp_path)
    systems = load_systems()
    state_store = StateStore(tmp_path / "state")
    provenance = ProvenanceRegistry("session")
    dest_dir = cfg.paths.roms_root / "psx"
    game_dir = dest_dir / "Game"
    game_dir.mkdir(parents=True)
    existing_m3u = game_dir / "game.M3U"
    existing_m3u.write_text("old\n", encoding="utf-8")

    staging = tmp_path / "staging-disc"
    staging.mkdir()
    files = {
        "Game (Disc 1).cue": b'FILE "Game (Disc 1).bin" BINARY\n  TRACK 01 MODE2/2352\n    INDEX 01 00:00:00\n',
        "Game (Disc 1).bin": b"BIN1" * 20,
        "Game (Disc 2).cue": b'FILE "Game (Disc 2).bin" BINARY\n  TRACK 01 MODE2/2352\n    INDEX 01 00:00:00\n',
        "Game (Disc 2).bin": b"BIN2" * 20,
    }
    for name, content in files.items():
        (staging / name).write_bytes(content)
    plan = prepare_download(
        make_target(
            system="psx",
            filename="Game (Disc 1).cue",
            size_bytes=len(files["Game (Disc 1).cue"]),
            title="Game",
        ),
        cfg=cfg,
        systems=systems,
        state_store=state_store,
    )
    result = DownloadResult(
        status="done",
        path=None,
        size_bytes=123,
        files=list(files.keys()),
        kind="disc_set",
        staging_dir=str(staging),
        checksum_verified=False,
    )
    finalized = finalize_download(
        plan,
        result,
        state_store=state_store,
        provenance=provenance,
        turn_id="t",
        systems=systems,
        overwrite=True,
    )
    assert finalized.status == "done"
    assert finalized.m3u_path is not None
    assert Path(finalized.m3u_path).name == "Game (2).m3u"
    assert existing_m3u.read_text(encoding="utf-8") == "old\n"
    m3u_text = Path(finalized.m3u_path).read_text(encoding="utf-8")
    assert "\r" not in m3u_text
    assert m3u_text.splitlines() == [
        "Game (Disc 1).cue",
        "Game (Disc 2).cue",
    ]
    assert Path(finalized.path).name == "Game (Disc 1).cue"
    for name in files:
        assert (game_dir / name).read_bytes() == files[name]
    assert not staging.exists()
    assert not list(game_dir.glob("*.bak"))
    assert not list(game_dir.glob(".*.bak"))
    record = state_store.load_history()[-1]
    assert record.m3u_path == finalized.m3u_path
    assert record.system == "psx"
    assert len(record.files) == 4
    assert record.files == finalized.files


def test_finalize_disc_set_rollback_restores_backup_and_removes_moves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_high_disk(monkeypatch)
    cfg = make_app_cfg(tmp_path)
    systems = load_systems()
    state_store = StateStore(tmp_path / "state")
    dest_dir = cfg.paths.roms_root / "psx"
    game_dir = dest_dir / "Game"
    game_dir.mkdir(parents=True)
    old_cue = game_dir / "Game (Disc 1).cue"
    old_cue.write_bytes(b"OLD CUE")
    staging = tmp_path / "staging-rollback"
    staging.mkdir()
    files = {
        "Game (Disc 1).cue": b"NEW CUE 1",
        "Game (Disc 1).bin": b"NEW BIN 1",
        "Game (Disc 2).cue": b"NEW CUE 2",
        "Game (Disc 2).bin": b"NEW BIN 2",
    }
    for name, content in files.items():
        (staging / name).write_bytes(content)
    plan = prepare_download(
        make_target(
            system="psx",
            filename="Game (Disc 1).cue",
            size_bytes=10,
            title="Game",
        ),
        cfg=cfg,
        systems=systems,
        state_store=state_store,
    )
    result = DownloadResult(
        status="done",
        path=None,
        size_bytes=10,
        files=list(files.keys()),
        kind="disc_set",
        staging_dir=str(staging),
    )

    def failing_write_m3u(*args: Any, **kwargs: Any) -> Path:
        raise OSError("playlist write failed")

    monkeypatch.setattr(dl, "write_m3u", failing_write_m3u)
    finalized = finalize_download(
        plan,
        result,
        state_store=state_store,
        provenance=ProvenanceRegistry("s"),
        turn_id="t",
        systems=systems,
        overwrite=True,
    )
    assert finalized.status == "failed"
    assert finalized.error == "download_failed"
    assert old_cue.read_bytes() == b"OLD CUE"
    assert not (game_dir / "Game (Disc 1).bin").exists()
    assert not (game_dir / "Game (Disc 2).cue").exists()
    assert not (game_dir / "Game (Disc 2).bin").exists()
    assert not list(game_dir.glob(".*.bak"))
    assert not staging.exists()
    assert state_store.load_history() == []


def test_finalize_keep_packed_and_archive_single_and_cancel_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_high_disk(monkeypatch)
    cfg = make_app_cfg(tmp_path)
    systems = load_systems()
    state_store = StateStore(tmp_path / "state")
    provenance = ProvenanceRegistry("session")
    work = tmp_path / "work"
    work.mkdir()

    # keep_packed arcade container is moved unchanged.
    zip_payload = b"PK\x03\x04payload"
    zip_source = work / "Arcade.zip"
    zip_source.write_bytes(zip_payload)
    plan_arcade = prepare_download(
        make_target(
            system="fbneo",
            filename="Arcade.zip",
            size_bytes=len(zip_payload),
            title="Arcade",
        ),
        cfg=cfg,
        systems=systems,
        state_store=state_store,
    )
    result_arcade = DownloadResult(
        status="done",
        path=str(zip_source),
        size_bytes=len(zip_payload),
        files=["Arcade.zip"],
        kind="single",
    )
    finalized_arcade = finalize_download(
        plan_arcade,
        result_arcade,
        state_store=state_store,
        provenance=provenance,
        turn_id="t",
        systems=systems,
    )
    assert finalized_arcade.status == "done"
    final_zip = cfg.paths.roms_root / "fbneo" / "Arcade.zip"
    assert final_zip.read_bytes() == zip_payload
    assert finalized_arcade.m3u_path is None

    # Archive single extraction result is moved from staging.
    staging = tmp_path / "staging-single"
    staging.mkdir()
    (staging / "Extracted.sfc").write_bytes(b"EXTRACTED")
    plan_snes = prepare_download(
        make_target(
            system="snes",
            filename="Extracted.zip",
            size_bytes=20,
            title="Extracted",
        ),
        cfg=cfg,
        systems=systems,
        state_store=state_store,
    )
    result_single = DownloadResult(
        status="done",
        path=None,
        size_bytes=20,
        files=["Extracted.sfc"],
        kind="single",
        staging_dir=str(staging),
    )
    finalized_single = finalize_download(
        plan_snes,
        result_single,
        state_store=state_store,
        provenance=provenance,
        turn_id="t",
        systems=systems,
    )
    assert finalized_single.status == "done"
    assert finalized_single.path == str(cfg.paths.roms_root / "snes" / "Extracted.sfc")
    assert (cfg.paths.roms_root / "snes" / "Extracted.sfc").read_bytes() == b"EXTRACTED"
    assert not staging.exists()

    # Cancelled and failed results clean staging and temporary files.
    staging_cancel = tmp_path / "staging-cancel"
    staging_cancel.mkdir()
    (staging_cancel / "file.bin").write_bytes(b"x")
    temp_cancel = work / "temp.sfc"
    temp_cancel.write_bytes(b"x")
    cancelled = finalize_download(
        plan_snes,
        DownloadResult(
            status="cancelled",
            path=str(temp_cancel),
            staging_dir=str(staging_cancel),
            files=["file.bin"],
        ),
        state_store=state_store,
        provenance=provenance,
        turn_id="t",
        systems=systems,
    )
    assert cancelled.status == "cancelled"
    assert not staging_cancel.exists()
    assert not temp_cancel.exists()

    staging_fail = tmp_path / "staging-fail"
    staging_fail.mkdir()
    (staging_fail / "file.bin").write_bytes(b"x")
    failed = finalize_download(
        plan_snes,
        DownloadResult(
            status="failed",
            error="download_failed",
            hint="boom",
            staging_dir=str(staging_fail),
        ),
        state_store=state_store,
        provenance=provenance,
        turn_id="t",
        systems=systems,
    )
    assert failed.status == "failed"
    assert not staging_fail.exists()


def test_finalize_validation_failure_cleans_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_high_disk(monkeypatch)
    cfg = make_app_cfg(tmp_path)
    systems = load_systems()
    state_store = StateStore(tmp_path / "state")
    staging = tmp_path / "staging-bad"
    staging.mkdir()
    (staging / "Empty.sfc").write_bytes(b"")
    plan = prepare_download(
        make_target(system="snes", filename="Empty.zip", size_bytes=10, title="Empty"),
        cfg=cfg,
        systems=systems,
        state_store=state_store,
    )
    result = DownloadResult(
        status="done",
        path=None,
        size_bytes=10,
        files=["Empty.sfc"],
        kind="single",
        staging_dir=str(staging),
    )
    finalized = finalize_download(
        plan,
        result,
        state_store=state_store,
        provenance=ProvenanceRegistry("s"),
        turn_id="t",
        systems=systems,
    )
    assert finalized.status == "failed"
    assert finalized.error == "download_failed"
    assert not staging.exists()
    assert state_store.load_history() == []
    assert not (cfg.paths.roms_root / "snes" / "Empty.sfc").exists()


def test_execute_download_with_operation_runner_emits_progress_on_main_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_high_disk(monkeypatch)
    payload = b"WORKERDATA" * 500
    with serve({"/Game.sfc": static_route(payload)}) as server:
        cfg = make_app_cfg(tmp_path)
        systems = load_systems()
        target = make_target(
            url=f"{server.base_url}/Game.sfc",
            system="snes",
            filename="Game.sfc",
            size_bytes=len(payload),
            title="Game",
        )
        plan = prepare_download(target, cfg=cfg, systems=systems, state_store=None)
        provenance = ProvenanceRegistry("session")
        approval = provenance.issue_approval(target)
        runner = OperationRunner(tick_s=0.01, render_interval_s=0.02)
        main_thread = threading.get_ident()
        emit_calls: list[tuple[int, str, dict[str, Any]]] = []
        result = execute_download(
            plan,
            approval,
            cfg=cfg,
            run_blocking=runner,
            emit=lambda stage, data: emit_calls.append((threading.get_ident(), stage, dict(data))),
            systems=systems,
            allow_insecure_loopback=True,
        )
        assert result.status == "done"
        assert result.path is not None
        assert Path(result.path).read_bytes() == payload
        assert emit_calls
        assert all(tid == main_thread for tid, _, _ in emit_calls)
        assert all(stage == "download" for _, stage, _ in emit_calls)
        assert any(data.get("downloaded_bytes") == len(payload) for _, _, data in emit_calls)
        assert not runner.busy
        runner.close()


# ---------------------------------------------------------------------------
# Discard partial downloads
# ---------------------------------------------------------------------------


def test_discard_partial_downloads_removes_part_and_meta_and_counts(
    tmp_path: Path,
) -> None:
    temp_dir = tmp_path / "tmp"
    temp_dir.mkdir()
    for name in ("game.sfc.part", "game.sfc.part.meta", "other.meta", "orphan.part"):
        (temp_dir / name).write_bytes(b"x")
    (temp_dir / "kept.txt").write_bytes(b"keep")
    removed = discard_partial_downloads(temp_dir)
    assert removed == 4
    assert sorted(p.name for p in temp_dir.iterdir()) == ["kept.txt"]
    assert discard_partial_downloads(temp_dir) == 0


def test_discard_partial_downloads_missing_directory_returns_zero(tmp_path: Path) -> None:
    assert discard_partial_downloads(tmp_path / "missing") == 0


def test_discard_partial_downloads_ignores_symlinks_and_directories(
    tmp_path: Path,
) -> None:
    temp_dir = tmp_path / "tmp"
    temp_dir.mkdir()
    outside = tmp_path / "outside.part"
    outside.write_bytes(b"keep")
    subdir = temp_dir / "folder.part"
    subdir.mkdir()
    (subdir / "nested.part").write_bytes(b"nested")
    link = temp_dir / "link.part"
    try:
        link.symlink_to(outside)
    except OSError:
        link = None
    link_meta = temp_dir / "meta.part.meta"
    try:
        link_meta.symlink_to(outside)
    except OSError:
        link_meta = None
    assert discard_partial_downloads(temp_dir) == 0
    assert subdir.is_dir()
    assert (subdir / "nested.part").exists()
    assert outside.read_bytes() == b"keep"
    if link is not None:
        assert link.is_symlink()
    if link_meta is not None:
        assert link_meta.is_symlink()
    # A regular file alongside them is still removed.
    (temp_dir / "real.part").write_bytes(b"x")
    assert discard_partial_downloads(temp_dir) == 1
    assert not (temp_dir / "real.part").exists()


# ---------------------------------------------------------------------------
# Partial metadata and validator handling
# ---------------------------------------------------------------------------


def test_partial_meta_matches_matrix_agrees_with_prepare_download(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_high_disk(monkeypatch)
    cfg = make_app_cfg(tmp_path)
    systems = load_systems()
    normalized_url = "https://archive.org/download/item/Game.sfc"
    target = make_target(
        url=normalized_url,
        system="snes",
        filename="Game.sfc",
        size_bytes=1000,
        title="Game",
    )
    destination = cfg.paths.roms_root / "snes" / "Game.sfc"
    temp_dir = cfg.paths.effective_temp_dir
    temp_dir.mkdir(parents=True)
    base = partial_base_path(temp_dir, normalized_url, destination, target.filename)
    part = Path(str(base) + ".part")
    meta = Path(str(part) + ".meta")
    part.write_bytes(b"P" * 250)
    missing = object()
    cases: list[tuple[str, dict[str, Any], int | None, bool]] = [
        ("valid", {}, 1000, True),
        ("null stored size", {"expected_size": None}, 1000, True),
        ("missing stored size", {"expected_size": missing}, 1000, True),
        ("stored size without plan size", {}, None, True),
        ("missing url", {"url": missing}, 1000, False),
        ("null url", {"url": None}, 1000, False),
        ("non-string url", {"url": 123}, 1000, False),
        ("mismatched url", {"url": "https://archive.org/download/item/Other.sfc"}, 1000, False),
        ("mismatched size", {"expected_size": 999}, 1000, False),
        ("string size", {"expected_size": "1000"}, 1000, False),
        ("bool size", {"expected_size": True}, 1000, False),
        ("negative size", {"expected_size": -1}, 1000, False),
        ("float size", {"expected_size": 1000.0}, 1000, False),
        ("invalid size without plan size", {"expected_size": "bad"}, None, False),
    ]
    for label, overrides, plan_size, accepted in cases:
        payload: dict[str, Any] = {
            "url": normalized_url,
            "expected_size": 1000,
            "etag": '"v1"',
            "last_modified": None,
            "md5": None,
            "sha1": None,
            "bytes_written": 250,
        }
        payload.update(overrides)
        for key, value in list(payload.items()):
            if value is missing:
                del payload[key]
        meta.write_text(json.dumps(payload), encoding="utf-8")
        assert dl.partial_meta_matches(payload, normalized_url, plan_size) is accepted, label
        plan_target = make_target(
            url=normalized_url,
            system="snes",
            filename="Game.sfc",
            size_bytes=plan_size,
            title="Game",
        )
        plan = prepare_download(plan_target, cfg=cfg, systems=systems, state_store=None)
        has_resume = any(w.startswith("resume:") for w in plan.warnings)
        assert has_resume is accepted, label
        if not accepted:
            assert part.read_bytes() == b"P" * 250, label
            assert meta.exists(), label

    assert dl.partial_meta_matches(None, normalized_url, 1000) is False


@pytest.mark.parametrize("meta_case", ["missing_url", "mismatched_size"])
def test_download_rejects_invalid_partial_meta_and_recreates_fresh(
    tmp_path: Path, meta_case: str
) -> None:
    payload = b"FRESH-DATA-1234" * 200
    total = len(payload)
    requests_seen: list[dict[str, str]] = []
    snapshots: list[dict[str, Any]] = []
    with serve(
        {
            "/game.sfc": lambda handler: (
                requests_seen.append(
                    {k.lower(): v for k, v in handler.headers.items()}
                ),
                send_body(handler, payload, headers={"ETag": '"fresh"'}),
            )
        }
    ) as server:
        url = f"{server.base_url}/game.sfc"
        dest = tmp_path / f"{meta_case}.sfc"
        part = tmp_path / f"{dest.name}.part"
        meta = tmp_path / f"{dest.name}.part.meta"
        part.write_bytes(b"OLD!" * 10)
        meta_payload: dict[str, Any] = {
            "url": url,
            "expected_size": total,
            "etag": '"old"',
            "last_modified": None,
            "md5": None,
            "sha1": None,
            "bytes_written": 40,
        }
        if meta_case == "missing_url":
            meta_payload.pop("url")
        else:
            meta_payload["expected_size"] = total - 123
        meta.write_text(json.dumps(meta_payload), encoding="utf-8")

        def emit(stage: str, data: dict[str, Any]) -> None:
            if meta.exists():
                try:
                    snapshots.append(json.loads(meta.read_text(encoding="utf-8")))
                except ValueError:
                    pass

        result = download(
            url,
            dest,
            make_download_cfg(max_attempts=1),
            expected_size=total,
            allow_insecure_loopback=True,
            emit=emit,
        )
        assert result.status == "done"
        assert dest.read_bytes() == payload
        assert "range" not in requests_seen[0]
        assert snapshots
        assert snapshots[0]["url"] == url
        assert snapshots[0]["expected_size"] == total
        assert snapshots[0]["etag"] == '"fresh"'
        assert not part.exists()
        assert not meta.exists()


def test_download_206_changed_etag_discards_partial_and_restarts_fresh(
    tmp_path: Path,
) -> None:
    payload = b"0123456789ABCDEF" * 8
    total = len(payload)
    half = total // 2
    rest = payload[half:]
    dest = tmp_path / "game.sfc"
    part = tmp_path / "game.sfc.part"
    meta = tmp_path / "game.sfc.part.meta"
    part.write_bytes(payload[:half])
    requests_seen: list[dict[str, str]] = []

    def route(handler: BaseHTTPRequestHandler) -> None:
        headers = {k.lower(): v for k, v in handler.headers.items()}
        requests_seen.append(headers)
        if "range" in headers:
            send_body(
                handler,
                rest,
                status=206,
                headers={
                    "Content-Range": f"bytes {half}-{total - 1}/{total}",
                    "ETag": '"v2"',
                },
            )
        else:
            send_body(handler, payload, headers={"ETag": '"v2"'})

    with serve({"/game.sfc": route}) as server:
        url = f"{server.base_url}/game.sfc"
        meta.write_text(
            json.dumps(
                {
                    "url": url,
                    "expected_size": total,
                    "etag": '"v1"',
                    "last_modified": None,
                    "md5": None,
                    "sha1": None,
                    "bytes_written": half,
                }
            ),
            encoding="utf-8",
        )
        result = download(
            url,
            dest,
            make_download_cfg(max_attempts=1),
            allow_insecure_loopback=True,
        )
        assert result.status == "done"
        assert result.attempts == 2
        assert dest.read_bytes() == payload
        assert len(requests_seen) == 2
        assert requests_seen[0]["range"] == f"bytes={half}-"
        assert requests_seen[0]["if-range"] == '"v1"'
        assert "range" not in requests_seen[1]
        assert not part.exists()
        assert not meta.exists()


def test_download_206_missing_etag_discards_partial_and_restarts_fresh(
    tmp_path: Path,
) -> None:
    payload = b"ABCDEF0123456789" * 8
    total = len(payload)
    half = total // 2
    rest = payload[half:]
    dest = tmp_path / "game.sfc"
    part = tmp_path / "game.sfc.part"
    meta = tmp_path / "game.sfc.part.meta"
    part.write_bytes(payload[:half])
    requests_seen: list[dict[str, str]] = []

    def route(handler: BaseHTTPRequestHandler) -> None:
        headers = {k.lower(): v for k, v in handler.headers.items()}
        requests_seen.append(headers)
        if "range" in headers:
            send_body(
                handler,
                rest,
                status=206,
                headers={"Content-Range": f"bytes {half}-{total - 1}/{total}"},
            )
        else:
            send_body(handler, payload)

    with serve({"/game.sfc": route}) as server:
        url = f"{server.base_url}/game.sfc"
        meta.write_text(
            json.dumps(
                {
                    "url": url,
                    "expected_size": total,
                    "etag": '"v1"',
                    "last_modified": None,
                    "md5": None,
                    "sha1": None,
                    "bytes_written": half,
                }
            ),
            encoding="utf-8",
        )
        result = download(
            url,
            dest,
            make_download_cfg(max_attempts=1),
            allow_insecure_loopback=True,
        )
        assert result.status == "done"
        assert result.attempts == 2
        assert dest.read_bytes() == payload
        assert len(requests_seen) == 2
        assert requests_seen[0]["range"] == f"bytes={half}-"
        assert requests_seen[0]["if-range"] == '"v1"'
        assert "range" not in requests_seen[1]
        assert not part.exists()
        assert not meta.exists()


def test_download_weak_stored_etag_omits_if_range_and_restarts_fresh(
    tmp_path: Path,
) -> None:
    payload = b"WEAK-ETAG-DATA!" * 8
    total = len(payload)
    half = total // 2
    rest = payload[half:]
    dest = tmp_path / "game.sfc"
    part = tmp_path / "game.sfc.part"
    meta = tmp_path / "game.sfc.part.meta"
    part.write_bytes(payload[:half])
    requests_seen: list[dict[str, str]] = []

    def route(handler: BaseHTTPRequestHandler) -> None:
        headers = {k.lower(): v for k, v in handler.headers.items()}
        requests_seen.append(headers)
        if "range" in headers:
            send_body(
                handler,
                rest,
                status=206,
                headers={
                    "Content-Range": f"bytes {half}-{total - 1}/{total}",
                    "ETag": 'W/"weak"',
                },
            )
        else:
            send_body(handler, payload, headers={"ETag": 'W/"weak"'})

    with serve({"/game.sfc": route}) as server:
        url = f"{server.base_url}/game.sfc"
        meta.write_text(
            json.dumps(
                {
                    "url": url,
                    "expected_size": total,
                    "etag": 'W/"weak"',
                    "last_modified": None,
                    "md5": None,
                    "sha1": None,
                    "bytes_written": half,
                }
            ),
            encoding="utf-8",
        )
        result = download(
            url,
            dest,
            make_download_cfg(max_attempts=1),
            allow_insecure_loopback=True,
        )
        assert result.status == "done"
        assert result.attempts == 2
        assert dest.read_bytes() == payload
        assert len(requests_seen) == 2
        assert requests_seen[0]["range"] == f"bytes={half}-"
        assert "if-range" not in requests_seen[0]
        assert "range" not in requests_seen[1]
        assert not part.exists()
        assert not meta.exists()


def test_download_200_restart_clears_stored_validators(tmp_path: Path) -> None:
    payload = b"RESTART-CLEAR!" * 16
    total = len(payload)
    half = total // 2
    dest = tmp_path / "game.sfc"
    part = tmp_path / "game.sfc.part"
    meta = tmp_path / "game.sfc.part.meta"
    part.write_bytes(payload[:half])
    requests_seen: list[dict[str, str]] = []
    snapshots: list[dict[str, Any]] = []

    def route(handler: BaseHTTPRequestHandler) -> None:
        headers = {k.lower(): v for k, v in handler.headers.items()}
        requests_seen.append(headers)
        send_body(handler, payload)

    with serve({"/game.sfc": route}) as server:
        url = f"{server.base_url}/game.sfc"
        meta.write_text(
            json.dumps(
                {
                    "url": url,
                    "expected_size": total,
                    "etag": '"old"',
                    "last_modified": "Mon, 01 Jan 2024 00:00:00 GMT",
                    "md5": None,
                    "sha1": None,
                    "bytes_written": half,
                }
            ),
            encoding="utf-8",
        )

        def emit(stage: str, data: dict[str, Any]) -> None:
            if meta.exists():
                try:
                    snapshots.append(json.loads(meta.read_text(encoding="utf-8")))
                except ValueError:
                    pass

        result = download(
            url,
            dest,
            make_download_cfg(max_attempts=1),
            allow_insecure_loopback=True,
            emit=emit,
        )
        assert result.status == "done"
        assert dest.read_bytes() == payload
        assert requests_seen[0]["range"] == f"bytes={half}-"
        assert requests_seen[0]["if-range"] == '"old"'
        assert snapshots
        assert snapshots[0]["etag"] is None
        assert snapshots[0]["last_modified"] is None
        assert not part.exists()
        assert not meta.exists()


def test_read_meta_rejects_oversized_sidecar_without_reading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    meta = tmp_path / "game.sfc.part.meta"
    payload = {
        "url": "https://archive.org/download/item/Game.sfc",
        "expected_size": 1000,
        "etag": '"v1"',
        "padding": "x" * (64 * 1024),
    }
    meta.write_text(json.dumps(payload), encoding="utf-8")
    assert meta.stat().st_size > 65536
    reads = {"count": 0}
    original_read_text = Path.read_text

    def guarded_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        if self == meta:
            reads["count"] += 1
        return original_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", guarded_read_text)
    assert dl._read_meta(meta) is None
    assert reads["count"] == 0

    monkeypatch.setattr(Path, "read_text", original_read_text)
    patch_high_disk(monkeypatch)
    cfg = make_app_cfg(tmp_path)
    systems = load_systems()
    target = make_target(
        url=payload["url"],
        system="snes",
        filename="Game.sfc",
        size_bytes=1000,
        title="Game",
    )
    destination = cfg.paths.roms_root / "snes" / "Game.sfc"
    temp_dir = cfg.paths.effective_temp_dir
    temp_dir.mkdir(parents=True)
    base = partial_base_path(temp_dir, target.url, destination, target.filename)
    part = Path(str(base) + ".part")
    sidecar = Path(str(part) + ".meta")
    part.write_bytes(b"P" * 250)
    sidecar.write_bytes(meta.read_bytes())
    plan = prepare_download(target, cfg=cfg, systems=systems, state_store=None)
    assert not any(w.startswith("resume:") for w in plan.warnings)
    assert part.read_bytes() == b"P" * 250
    assert sidecar.read_bytes() == meta.read_bytes()
