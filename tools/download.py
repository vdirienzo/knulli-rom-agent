"""Disk space checks, safe HTTPS download, extraction and finalization pipeline."""

from __future__ import annotations

import hashlib
import http.client
import json
import math
import os
import random
import re
import shutil
import socket
import ssl
import stat
import tempfile
import time
import urllib.error
import uuid
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from core.config import DownloadConfig
from core.models import (
    ApprovalToken,
    BiosStatus,
    CanonicalTarget,
    ConfirmationRequest,
    DownloadPlan,
    DownloadRecord,
    DownloadResult,
    ExtractLimits,
    PathSpace,
    ProvenanceRegistry,
    SpaceCheck,
)
from core.systems import SystemInfo, load_systems
from tools import archive as _archive
from tools.archive import (
    ArchiveError,
    ArchiveTooLarge,
    ArchiveUnsupported,
    UnsafeArchive,
    cleanup_staging_dirs,
    disc_base_name,
)
from tools.bios import check_bios
from tools.filesystem import (
    DestinationExistsError,
    UnsafePathError,
    find_existing,
    move_into_roms,
    resolve_rom_path,
    validate_rom_file,
)
from utils.http import HttpError, open_stream, validate_https_url
from utils.text import sanitize_filename, sanitize_untrusted


def estimate_extract_bytes(*args: Any, **kwargs: Any) -> int:
    """Delegate to tools.archive.estimate_extract_bytes at call time."""
    return _archive.estimate_extract_bytes(*args, **kwargs)


def extract_archive(*args: Any, **kwargs: Any) -> Any:
    """Delegate to tools.archive.extract_archive at call time."""
    return _archive.extract_archive(*args, **kwargs)


def write_m3u(*args: Any, **kwargs: Any) -> Path:
    """Delegate to tools.archive.write_m3u at call time."""
    return _archive.write_m3u(*args, **kwargs)


DESCRIPTIVE_USER_AGENT = "KnulliROM-Agent/1.0 (KNULLI; Anbernic RG40XX H)"

_TRANSIENT_STATUSES = frozenset({408, 429, 500, 502, 503, 504})
_RETRY_AFTER_STATUSES = frozenset({429, 503})
_REJECTED_CONTENT_TYPES = frozenset(
    {
        "text/html",
        "application/xhtml+xml",
        "application/json",
        "text/xml",
        "application/xml",
    }
)
_PRIMARY_DISC_SUFFIXES = frozenset({".cue", ".ccd", ".chd", ".pbp", ".gdi"})
_CONTAINER_SUFFIXES = frozenset({".zip", ".7z"})
_BUNDLE_RE = re.compile(
    r"(?i)(?:^|[^a-z0-9])(collection|pack|anthology|compilation|bundle|roms|set)(?:$|[^a-z0-9])"
)
_CONTENT_RANGE_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+|\*)$", re.IGNORECASE)
_UNSATISFIED_RANGE_RE = re.compile(r"^bytes\s+\*/(\d+)$", re.IGNORECASE)
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_MAX_META_BYTES = 64 * 1024


class _Cancelled(Exception):
    pass


class _StallError(Exception):
    pass


class _TooLarge(Exception):
    pass


class _SizeMismatch(Exception):
    pass


class _TooMuchData(Exception):
    pass


class _BadContent(Exception):
    pass


class _ProtocolError(Exception):
    pass


# ---------------------------------------------------------------------------
# Space helpers
# ---------------------------------------------------------------------------


def nearest_existing_ancestor(path: str | os.PathLike[str]) -> Path:
    """Walk up to the closest existing ancestor without creating anything."""
    candidate = Path(os.path.abspath(os.fspath(path)))
    while True:
        try:
            os.lstat(candidate)
            return candidate
        except OSError:
            parent = candidate.parent
            if parent == candidate:
                return candidate
            candidate = parent


def _device_of(path: Path) -> int:
    return int(os.stat(path).st_dev)


def _disk_free(path: Path) -> int:
    return int(shutil.disk_usage(path).free)


def check_space(
    temp_dir: str | os.PathLike[str],
    dest_dir: str | os.PathLike[str],
    download_bytes: int,
    extract_bytes: int,
    cfg: DownloadConfig,
) -> SpaceCheck:
    """Check free space on the existing ancestors of temp_dir and dest_dir.

    The configured paths are reported in PathSpace.path; nearest existing
    ancestors are resolved read-only and passed to disk_usage. When both
    ancestors share a filesystem, download_bytes and extract_bytes are combined
    in the temp entry and the dest entry requires 0 bytes. On distinct
    filesystems each entry requires its own bytes plus the configured reserve.
    Totals are the sum of required bytes and the minimum free bytes across the
    checked paths; missing_bytes is the maximum per-path shortfall.
    """
    temp_path = Path(os.fspath(temp_dir))
    dest_path = Path(os.fspath(dest_dir))
    download = max(0, int(download_bytes))
    extract = max(0, int(extract_bytes))
    temp_ancestor = nearest_existing_ancestor(temp_path)
    dest_ancestor = nearest_existing_ancestor(dest_path)
    try:
        same_filesystem = _device_of(temp_ancestor) == _device_of(dest_ancestor)
    except OSError:
        same_filesystem = False
    reserve = int(cfg.min_free_reserve_mb) * 1024 * 1024
    factor = float(cfg.free_space_factor)

    if same_filesystem:
        temp_bytes = download + extract
        dest_bytes = 0
    else:
        temp_bytes = download
        dest_bytes = extract

    def _entry(
        label: str,
        configured: Path,
        ancestor: Path,
        required_bytes: int,
    ) -> PathSpace:
        try:
            free_bytes = _disk_free(ancestor)
        except OSError:
            free_bytes = 0
        missing = max(0, required_bytes - free_bytes)
        return PathSpace(
            label=label,
            path=os.fspath(configured),
            free_bytes=free_bytes,
            required_bytes=required_bytes,
            missing_bytes=missing,
            ok=missing == 0,
        )

    temp_required = math.ceil(temp_bytes * factor) + reserve
    if same_filesystem:
        dest_required = 0
    else:
        dest_required = math.ceil(dest_bytes * factor) + reserve
    temp_space = _entry("temp", temp_path, temp_ancestor, temp_required)
    dest_space = _entry("dest", dest_path, dest_ancestor, dest_required)
    paths = [temp_space, dest_space]
    missing_bytes = max((entry.missing_bytes for entry in paths), default=0)
    return SpaceCheck(
        ok=all(entry.ok for entry in paths),
        same_filesystem=same_filesystem,
        download_bytes=download,
        extract_bytes=extract,
        reserve_bytes=reserve,
        required_bytes=sum(entry.required_bytes for entry in paths),
        free_bytes=min((entry.free_bytes for entry in paths), default=0),
        missing_bytes=missing_bytes,
        paths=paths,
    )


# ---------------------------------------------------------------------------
# Cleanup
# ---------------------------------------------------------------------------


def cleanup_stale_partials(
    temp_dir: str | os.PathLike[str], max_age_s: float
) -> int:
    """Remove old .part and .meta files in temp_dir without following symlinks."""
    directory = Path(temp_dir)
    try:
        directory_stat = os.lstat(directory)
    except OSError:
        return 0
    if stat.S_ISLNK(directory_stat.st_mode) or not stat.S_ISDIR(directory_stat.st_mode):
        return 0
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return 0
    now = time.time()
    removed = 0
    for entry in entries:
        try:
            entry_stat = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if stat.S_ISLNK(entry_stat.st_mode):
            continue
        if not stat.S_ISREG(entry_stat.st_mode):
            continue
        name = entry.name
        if not (name.endswith(".part") or name.endswith(".meta")):
            continue
        age = now - float(entry_stat.st_mtime)
        if age <= float(max_age_s):
            continue
        try:
            os.unlink(entry.path)
            removed += 1
        except OSError:
            continue
    return removed


def discard_partial_downloads(temp_dir: str | os.PathLike[str]) -> int:
    """Remove every regular .part and .meta file directly inside temp_dir."""
    directory = Path(temp_dir)
    try:
        directory_stat = os.lstat(directory)
    except OSError:
        return 0
    if stat.S_ISLNK(directory_stat.st_mode) or not stat.S_ISDIR(directory_stat.st_mode):
        return 0
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return 0
    removed = 0
    for entry in entries:
        try:
            entry_stat = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if stat.S_ISLNK(entry_stat.st_mode):
            continue
        if not stat.S_ISREG(entry_stat.st_mode):
            continue
        name = entry.name
        if not (name.endswith(".part") or name.endswith(".meta")):
            continue
        try:
            os.unlink(entry.path)
            removed += 1
        except OSError:
            continue
    return removed


def partial_base_path(
    temp_dir: str | os.PathLike[str],
    url: str,
    destination: str | os.PathLike[str],
    filename: str,
) -> Path:
    """Return the stable temp path prefix for a URL and final destination."""
    digest = hashlib.sha256(
        (url + "\0" + str(destination)).encode("utf-8")
    ).hexdigest()[:16]
    return Path(temp_dir) / f"{digest}-{filename}"


# ---------------------------------------------------------------------------
# Download helpers
# ---------------------------------------------------------------------------


def _new_md5() -> Any:
    try:
        return hashlib.md5(usedforsecurity=False)  # type: ignore[call-arg]
    except TypeError:
        return hashlib.md5()


def _new_sha1() -> Any:
    try:
        return hashlib.sha1(usedforsecurity=False)  # type: ignore[call-arg]
    except TypeError:
        return hashlib.sha1()


def _remove_quiet(path: str | os.PathLike[str]) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    except OSError:
        pass


def _close_quietly(target: object) -> None:
    close = getattr(target, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


def _is_cancelled(cancel: object | None) -> bool:
    if cancel is None:
        return False
    is_set = getattr(cancel, "is_set", None)
    if callable(is_set):
        try:
            return bool(is_set())
        except Exception:
            return False
    if isinstance(cancel, bool):
        return cancel
    return False


def _sleep_with_cancel(
    delay: float, sleeper: Callable[[float], Any], cancel: object | None
) -> bool:
    if delay > 0:
        wait = getattr(cancel, "wait", None) if cancel is not None else None
        if callable(wait):
            try:
                wait(delay)
            except Exception:
                pass
        else:
            try:
                sleeper(delay)
            except Exception:
                pass
    return not _is_cancelled(cancel)


def _get_header(headers: object, name: str) -> str | None:
    if headers is None:
        return None
    getter = getattr(headers, "get", None)
    if callable(getter):
        value = None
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
        try:
            for key, value in items():
                if str(key).lower() == target:
                    return str(value)
        except Exception:
            return None
    return None


def _response_status(response: object) -> int:
    status = getattr(response, "status", None)
    if status is None:
        getcode = getattr(response, "getcode", None)
        if callable(getcode):
            try:
                status = getcode()
            except Exception:
                status = None
    try:
        return int(status) if status is not None else 200
    except (TypeError, ValueError):
        return 200


def _parse_int_header(value: str | None) -> int | None:
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        return None


def _parse_content_range(value: str | None) -> tuple[int, int, int | None] | None:
    if not value:
        return None
    match = _CONTENT_RANGE_RE.match(value.strip())
    if not match:
        return None
    start = int(match.group(1))
    end = int(match.group(2))
    total = None if match.group(3) == "*" else int(match.group(3))
    return start, end, total


def _parse_unsatisfied_range(value: str | None) -> int | None:
    if not value:
        return None
    match = _UNSATISFIED_RANGE_RE.match(value.strip())
    if not match:
        return None
    return int(match.group(1))


def _parse_retry_after(value: str | None) -> float | None:
    if value is None:
        return None
    raw = value.strip()
    if not raw:
        return None
    try:
        seconds = float(raw)
    except ValueError:
        seconds = None
    if seconds is not None:
        if not math.isfinite(seconds) or seconds < 0:
            return None
        return seconds
    try:
        parsed = parsedate_to_datetime(raw)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    delta = (parsed - datetime.now(timezone.utc)).total_seconds()
    return max(0.0, delta)


def _backoff_delay(cfg: DownloadConfig, retry_index: int) -> float:
    base = max(0.0, float(cfg.retry_backoff_base_s))
    maximum = max(0.0, float(cfg.retry_backoff_max_s))
    raw = base * (2 ** max(0, retry_index))
    if raw <= 0:
        return 0.0
    jittered = raw * random.uniform(1.0, 1.25)
    return min(maximum, jittered) if maximum > 0 else jittered


def _retry_delay(
    cfg: DownloadConfig,
    retry_index: int,
    status: int | None,
    headers: object,
) -> float:
    maximum = max(0.0, float(cfg.retry_backoff_max_s))
    if status in _RETRY_AFTER_STATUSES:
        parsed = _parse_retry_after(_get_header(headers, "retry-after"))
        if parsed is not None:
            return min(parsed, maximum) if maximum > 0 else parsed
    return _backoff_delay(cfg, retry_index)


def _socket_timeout(cfg: DownloadConfig) -> float:
    values: list[float] = []
    for raw in (cfg.connect_timeout_s, cfg.read_timeout_s, cfg.stall_timeout_s):
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if value > 0:
            values.append(value)
    if not values:
        return 1.0
    return max(0.001, min(values))


def _meta_payload(
    url: str,
    expected_size: int | None,
    etag: str | None,
    last_modified: str | None,
    md5: str | None,
    sha1: str | None,
    bytes_written: int,
) -> dict[str, Any]:
    return {
        "url": url,
        "expected_size": expected_size,
        "etag": etag,
        "last_modified": last_modified,
        "md5": md5,
        "sha1": sha1,
        "bytes_written": int(bytes_written),
    }


def _write_json_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    data = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    fd, temp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
    )
    temp_path: Path | None = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        os.replace(temp_path, path)
        temp_path = None
    finally:
        if temp_path is not None:
            _remove_quiet(temp_path)


def _is_valid_meta_size(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def partial_meta_matches(
    meta: Any, normalized_url: str, expected_size: int | None
) -> bool:
    """Return whether partial metadata can resume the given normalized URL."""
    if not isinstance(meta, Mapping):
        return False
    stored_url = meta.get("url")
    if not isinstance(stored_url, str) or stored_url != normalized_url:
        return False
    stored_size = meta.get("expected_size")
    if stored_size is not None:
        if not _is_valid_meta_size(stored_size):
            return False
        if expected_size is not None and stored_size != expected_size:
            return False
    return True


def _strong_etag(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or text[:2].upper() == "W/":
        return None
    return text


def _if_range_validator(
    etag: str | None, last_modified: str | None
) -> str | None:
    strong = _strong_etag(etag)
    if strong is not None:
        return strong
    etag_text = etag.strip() if isinstance(etag, str) else ""
    if not etag_text and isinstance(last_modified, str):
        text = last_modified.strip()
        if text:
            return text
    return None


def _validator_matches(
    stored_etag: str | None,
    stored_last_modified: str | None,
    response_etag: str | None,
    response_last_modified: str | None,
) -> bool:
    stored_strong = _strong_etag(stored_etag)
    if stored_strong is not None:
        return _strong_etag(response_etag) == stored_strong
    stored_modified = (
        stored_last_modified.strip()
        if isinstance(stored_last_modified, str)
        else ""
    )
    if stored_modified:
        response_modified = (
            response_last_modified.strip()
            if isinstance(response_last_modified, str)
            else None
        )
        return response_modified == stored_modified
    return False


def _read_meta(meta_path: Path) -> dict[str, Any] | None:
    try:
        info = os.lstat(meta_path)
    except OSError:
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        return None
    if info.st_size > _MAX_META_BYTES:
        return None
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    return data


def _sync_meta_bytes(
    meta_path: Path, part: Path, meta: dict[str, Any] | None
) -> None:
    if meta is None:
        return
    try:
        size = int(os.lstat(part).st_size)
    except OSError:
        return
    meta["bytes_written"] = size
    try:
        _write_json_atomic(meta_path, meta)
    except OSError:
        pass


def _bad_content_type(value: str | None) -> bool:
    if not value:
        return False
    media = value.split(";", 1)[0].strip().lower()
    return media in _REJECTED_CONTENT_TYPES


_JSON_ARRAY_START_RE = re.compile(
    r"^\[\s*(?:\{|\[|\"|\]|true|false|null|-?[0-9])"
)


def _looks_like_error_body(chunk: bytes) -> bool:
    data = chunk
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    stripped = data.lstrip()
    if not stripped:
        return False
    if stripped[:1] in (b"<", b"{"):
        return True
    if stripped[:1] == b"[":
        return bool(_JSON_ARRAY_START_RE.match(stripped.decode("latin-1", "ignore")))
    return False


def _validate_magic(part: Path, suffix: str) -> str | None:
    if suffix == ".zip":
        try:
            with open(part, "rb") as handle:
                head = handle.read(4)
        except OSError:
            return "Could not read the downloaded file."
        if head.startswith(b"PK\x03\x04"):
            return None
        if head.startswith(b"PK\x05\x06"):
            return "Empty ZIP archives are not supported."
        return "File does not look like a valid ZIP archive."
    if suffix == ".7z":
        try:
            with open(part, "rb") as handle:
                head = handle.read(6)
        except OSError:
            return "Could not read the downloaded file."
        if head == b"7z\xbc\xaf\x27\x1c":
            return None
        return "File does not look like a valid 7z archive."
    return None


def _emit_progress(
    emit: Callable[[str, dict[str, Any]], Any] | None,
    downloaded: int,
    total: int | None,
    start_time: float,
) -> None:
    if emit is None:
        return
    now = time.monotonic()
    elapsed = now - start_time
    speed = (downloaded / elapsed) if elapsed > 0 else 0.0
    eta: float | None = None
    if total is not None and speed > 0 and total >= downloaded:
        eta = (total - downloaded) / speed
    payload = {
        "downloaded_bytes": int(downloaded),
        "bytes_written": int(downloaded),
        "total_bytes": total,
        "speed_bps": float(speed),
        "eta_s": eta,
    }
    try:
        emit("download", payload)
    except Exception:
        pass


def _hash_file_into(path: Path, md5: Any, sha1: Any) -> None:
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(65536)
            if not chunk:
                break
            md5.update(chunk)
            sha1.update(chunk)


def _create_fresh_part(
    part: Path, meta_path: Path, meta: dict[str, Any]
) -> None:
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(part, flags, 0o600)
    try:
        os.close(fd)
    except OSError:
        pass
    _write_json_atomic(meta_path, meta)


def _cleanup_download_files(part: Path, meta_path: Path) -> None:
    _remove_quiet(part)
    _remove_quiet(meta_path)


def _url_error_message(message: str) -> bool:
    lowered = message.lower()
    markers = (
        "not allowed",
        "only https",
        "userinfo",
        "literal ip",
        "loopback",
        "forbidden",
        "query string",
        "fragment",
        "invalid",
        "malformed",
        "must not",
    )
    return any(marker in lowered for marker in markers)


def _hash_expected(value: str | None) -> str | None:
    if value is None:
        return None
    text = str(value).strip().lower()
    return text or None


def _validate_completed_part(
    part: Path,
    dest: Path,
    meta_path: Path,
    expected_md5: str | None,
    expected_sha1: str | None,
    offset: int,
    attempts: int,
) -> DownloadResult | None:
    """Validate an already complete part after a 416 response."""
    if offset <= 0:
        return None
    md5 = _new_md5()
    sha1 = _new_sha1()
    try:
        _hash_file_into(part, md5, sha1)
    except OSError:
        return None
    if expected_md5 and md5.hexdigest() != expected_md5:
        return None
    if expected_sha1 and sha1.hexdigest() != expected_sha1:
        return None
    magic_error = _validate_magic(part, dest.suffix.lower())
    if magic_error is not None:
        return None
    try:
        fd = os.open(part, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        if part != dest:
            os.replace(part, dest)
        _remove_quiet(meta_path)
    except OSError:
        return None
    return DownloadResult(
        status="done",
        path=str(dest),
        size_bytes=int(offset),
        attempts=attempts,
        backend="urllib",
        checksum_verified=bool(expected_md5 or expected_sha1),
    )


def download(
    url: str,
    dest_path: str | os.PathLike[str],
    cfg: DownloadConfig,
    *,
    expected_size: int | None = None,
    expected_md5: str | None = None,
    expected_sha1: str | None = None,
    opener: Any = None,
    allow_insecure_loopback: bool = False,
    emit: Callable[[str, dict[str, Any]], Any] | None = None,
    sleeper: Callable[[float], Any] = time.sleep,
    cancel: object | None = None,
) -> DownloadResult:
    """Download a validated HTTPS resource to dest_path with resume and checks."""
    warnings: list[str] = []
    exp_md5 = _hash_expected(expected_md5)
    exp_sha1 = _hash_expected(expected_sha1)
    exp_size: int | None
    if expected_size is None:
        exp_size = None
    elif isinstance(expected_size, bool) or not isinstance(expected_size, int):
        return DownloadResult(
            status="failed",
            error="download_failed",
            hint="Expected size must be an integer.",
            backend="urllib",
            warnings=warnings,
        )
    else:
        exp_size = expected_size

    def _fail(
        error: str,
        hint: str,
        attempts: int = 0,
        size: int | None = None,
        keep_partial: bool = False,
    ) -> DownloadResult:
        return DownloadResult(
            status="failed",
            error=error,
            hint=hint,
            attempts=attempts,
            backend="urllib",
            size_bytes=size,
            checksum_verified=False,
            warnings=list(warnings),
            keep_partial=keep_partial,
        )

    def _cancelled(
        attempts: int = 0, keep_partial: bool = False
    ) -> DownloadResult:
        return DownloadResult(
            status="cancelled",
            error="cancelled",
            hint="The download was cancelled.",
            attempts=attempts,
            backend="urllib",
            checksum_verified=False,
            warnings=list(warnings),
            keep_partial=keep_partial,
        )

    try:
        normalized_url = validate_https_url(
            url,
            cfg.allowed_hosts,
            allow_insecure_loopback=allow_insecure_loopback,
        )
    except Exception as exc:
        detail = sanitize_untrusted(str(exc), max_len=200) or "URL is not allowed"
        return _fail("url_not_allowed", f"The URL is not allowed: {detail}")

    dest = Path(os.fspath(dest_path))
    if dest.suffix.lower() == ".rar":
        return _fail("download_failed", "RAR archives are not supported.")
    max_bytes = max(1, int(cfg.max_download_mb)) * 1024 * 1024
    if exp_size is not None and exp_size > max_bytes:
        return _fail(
            "download_failed",
            f"The file exceeds the maximum download size of {cfg.max_download_mb} MB.",
        )
    if _is_cancelled(cancel):
        return _cancelled(0, keep_partial=True)
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return _fail(
            "download_failed", "Could not create the temporary download directory."
        )

    if str(dest).endswith(".part"):
        part = dest
    else:
        part = Path(str(dest) + ".part")
    meta_path = Path(str(part) + ".meta")

    part_exists = False
    try:
        part_stat = os.lstat(part)
        part_exists = True
        if stat.S_ISLNK(part_stat.st_mode) or not stat.S_ISREG(part_stat.st_mode):
            return _fail(
                "download_failed", "The partial download path is not a regular file."
            )
    except FileNotFoundError:
        part_exists = False
    except OSError:
        return _fail("download_failed", "Could not inspect the partial download path.")

    meta: dict[str, Any] | None = None
    if part_exists:
        meta = _read_meta(meta_path)
        if meta is None or not partial_meta_matches(meta, normalized_url, exp_size):
            _cleanup_download_files(part, meta_path)
            part_exists = False
            meta = None
    if exp_size is None and meta is not None:
        stored_size = meta.get("expected_size")
        if _is_valid_meta_size(stored_size):
            exp_size = stored_size
    if exp_md5 is None and meta is not None:
        exp_md5 = _hash_expected(meta.get("md5"))
    if exp_sha1 is None and meta is not None:
        exp_sha1 = _hash_expected(meta.get("sha1"))
    if exp_size is not None and exp_size > max_bytes:
        _cleanup_download_files(part, meta_path)
        return _fail(
            "download_failed",
            f"The file exceeds the maximum download size of {cfg.max_download_mb} MB.",
        )

    if not part_exists:
        meta = _meta_payload(
            normalized_url, exp_size, None, None, exp_md5, exp_sha1, 0
        )
        try:
            _create_fresh_part(part, meta_path, meta)
        except (OSError, FileExistsError):
            _cleanup_download_files(part, meta_path)
            return _fail(
                "download_failed", "Could not create the partial download file."
            )
    else:
        if meta is None:
            meta = {}
        meta["url"] = normalized_url
        meta["expected_size"] = exp_size
        meta["md5"] = exp_md5
        meta["sha1"] = exp_sha1
        etag_initial = meta.get("etag")
        last_modified_initial = meta.get("last_modified")
        if not isinstance(etag_initial, str):
            meta["etag"] = None
        if not isinstance(last_modified_initial, str):
            meta["last_modified"] = None

    etag = meta.get("etag") if isinstance(meta.get("etag"), str) else None
    last_modified = (
        meta.get("last_modified") if isinstance(meta.get("last_modified"), str) else None
    )
    if etag == "":
        etag = None
    if last_modified == "":
        last_modified = None

    attempts = 0
    max_attempts = max(1, int(cfg.max_attempts))
    checksum_restart_used = False
    resume_restart_used = False
    stall_limit = float(cfg.stall_timeout_s)
    chunk_size = max(1, int(cfg.chunk_size_bytes))

    def _kept_fail(
        error: str, hint: str, attempts: int = 0, size: int | None = None
    ) -> DownloadResult:
        _sync_meta_bytes(meta_path, part, meta)
        return _fail(error, hint, attempts, size, keep_partial=True)

    def _kept_cancelled(attempts: int = 0) -> DownloadResult:
        _sync_meta_bytes(meta_path, part, meta)
        return _cancelled(attempts, keep_partial=True)

    while True:
        if _is_cancelled(cancel):
            return _kept_cancelled(attempts)

        try:
            current_stat = os.lstat(part)
        except OSError:
            _cleanup_download_files(part, meta_path)
            return _fail("download_failed", "The partial download file disappeared.", attempts)
        if stat.S_ISLNK(current_stat.st_mode) or not stat.S_ISREG(current_stat.st_mode):
            _cleanup_download_files(part, meta_path)
            return _fail("download_failed", "The partial download path is not a regular file.", attempts)
        offset = int(current_stat.st_size)
        if offset > max_bytes:
            _cleanup_download_files(part, meta_path)
            return _fail(
                "download_failed",
                f"The file exceeds the maximum download size of {cfg.max_download_mb} MB.",
                attempts,
            )
        if exp_size is not None and offset > exp_size:
            _cleanup_download_files(part, meta_path)
            fresh_meta = _meta_payload(
                normalized_url, exp_size, None, None, exp_md5, exp_sha1, 0
            )
            try:
                _create_fresh_part(part, meta_path, fresh_meta)
            except (OSError, FileExistsError):
                return _fail("download_failed", "Could not reset the partial download file.", attempts)
            meta = fresh_meta
            etag = None
            last_modified = None
            offset = 0

        stored_etag = etag
        stored_last_modified = last_modified
        headers: dict[str, str] = {"User-Agent": DESCRIPTIVE_USER_AGENT}
        if offset > 0:
            headers["Range"] = f"bytes={offset}-"
            validator = _if_range_validator(etag, last_modified)
            if validator:
                headers["If-Range"] = validator

        attempts += 1
        response: object | None = None
        retry_delay: float | None = None
        retry_needed = False
        try:
            try:
                response = open_stream(
                    normalized_url,
                    allowed_hosts=cfg.allowed_hosts,
                    headers=headers,
                    timeout_s=_socket_timeout(cfg),
                    max_redirects=int(cfg.max_redirects),
                    opener=opener,
                    allow_insecure_loopback=allow_insecure_loopback,
                )
            except urllib.error.HTTPError as exc:
                code = int(exc.code)
                error_headers = getattr(exc, "headers", None) or getattr(exc, "hdrs", None)
                reason = getattr(exc, "reason", None) or getattr(exc, "msg", "")
                reason_text = sanitize_untrusted(str(reason), max_len=200)
                if code == 416 and offset > 0:
                    content_range_416 = _get_header(error_headers, "content-range")
                    _close_quietly(exc)
                    parsed_total = _parse_unsatisfied_range(content_range_416)
                    total_expected = exp_size if exp_size is not None else parsed_total
                    coherent = (
                        total_expected is not None
                        and offset == total_expected
                        and (parsed_total is None or exp_size is None or parsed_total == exp_size)
                    )
                    if coherent:
                        completed = _validate_completed_part(
                            part,
                            dest,
                            meta_path,
                            exp_md5,
                            exp_sha1,
                            offset,
                            attempts,
                        )
                        if completed is not None:
                            completed.warnings = list(warnings)
                            return completed
                    _cleanup_download_files(part, meta_path)
                    return _fail(
                        "download_failed",
                        "The partial download could not be completed from the server.",
                        attempts,
                    )
                _close_quietly(exc)
                if 300 <= code < 400:
                    _cleanup_download_files(part, meta_path)
                    return _fail(
                        "url_not_allowed",
                        "The URL redirected to a disallowed location.",
                        attempts,
                    )
                if code in _TRANSIENT_STATUSES:
                    if attempts < max_attempts:
                        retry_delay = _retry_delay(
                            cfg, attempts - 1, code, error_headers
                        )
                        retry_needed = True
                    else:
                        return _kept_fail(
                            "download_failed",
                            f"Server returned HTTP {code}.",
                            attempts,
                        )
                else:
                    detail = f": {reason_text}" if reason_text else ""
                    _cleanup_download_files(part, meta_path)
                    return _fail(
                        "download_failed",
                        f"Server returned HTTP {code}{detail}",
                        attempts,
                    )
            except HttpError as exc:
                message = sanitize_untrusted(str(exc), max_len=300)
                if _url_error_message(message):
                    _cleanup_download_files(part, meta_path)
                    return _fail(
                        "url_not_allowed",
                        f"The URL is not allowed: {message}",
                        attempts,
                    )
                if attempts < max_attempts:
                    retry_delay = _backoff_delay(cfg, attempts - 1)
                    retry_needed = True
                else:
                    return _kept_fail(
                        "download_failed",
                        "Network error while downloading the file.",
                        attempts,
                    )
            except (
                urllib.error.URLError,
                TimeoutError,
                socket.timeout,
                OSError,
                http.client.HTTPException,
                ssl.SSLError,
            ):
                if attempts < max_attempts:
                    retry_delay = _backoff_delay(cfg, attempts - 1)
                    retry_needed = True
                else:
                    return _kept_fail(
                        "download_failed",
                        "Network error while downloading the file.",
                        attempts,
                    )

            if retry_needed:
                _sync_meta_bytes(meta_path, part, meta)
                if not _sleep_with_cancel(retry_delay or 0.0, sleeper, cancel):
                    return _kept_cancelled(attempts)
                continue

            if response is None:
                _cleanup_download_files(part, meta_path)
                return _fail("download_failed", "No response was received.", attempts)

            status = _response_status(response)
            response_headers = getattr(response, "headers", None) or getattr(
                response, "hdrs", None
            )
            if status == 416:
                content_range_416 = _get_header(response_headers, "content-range")
                parsed_total = _parse_unsatisfied_range(content_range_416)
                total_expected = exp_size if exp_size is not None else parsed_total
                coherent = (
                    offset > 0
                    and total_expected is not None
                    and offset == total_expected
                    and (parsed_total is None or exp_size is None or parsed_total == exp_size)
                )
                if coherent:
                    completed = _validate_completed_part(
                        part,
                        dest,
                        meta_path,
                        exp_md5,
                        exp_sha1,
                        offset,
                        attempts,
                    )
                    if completed is not None:
                        completed.warnings = list(warnings)
                        return completed
                _cleanup_download_files(part, meta_path)
                return _fail(
                    "download_failed",
                    "The partial download could not be completed from the server.",
                    attempts,
                )
            if status not in (200, 206):
                if 300 <= status < 400:
                    _cleanup_download_files(part, meta_path)
                    return _fail(
                        "url_not_allowed",
                        "The URL redirected to a disallowed location.",
                        attempts,
                    )
                if status in _TRANSIENT_STATUSES:
                    _sync_meta_bytes(meta_path, part, meta)
                    if attempts < max_attempts:
                        if not _sleep_with_cancel(
                            _retry_delay(cfg, attempts - 1, status, response_headers),
                            sleeper,
                            cancel,
                        ):
                            return _kept_cancelled(attempts)
                        continue
                    return _kept_fail(
                        "download_failed", f"Server returned HTTP {status}.", attempts
                    )
                _cleanup_download_files(part, meta_path)
                return _fail(
                    "download_failed", f"Server returned HTTP {status}.", attempts
                )

            content_type = _get_header(response_headers, "content-type")
            if _bad_content_type(content_type):
                _cleanup_download_files(part, meta_path)
                return _fail(
                    "download_failed",
                    "Server returned an HTML, JSON or XML response instead of a ROM file.",
                    attempts,
                )

            content_length = _parse_int_header(
                _get_header(response_headers, "content-length")
            )
            if content_length is not None and content_length < 0:
                content_length = None
            etag_resp = _get_header(response_headers, "etag")
            last_modified_resp = _get_header(response_headers, "last-modified")
            response_etag = (
                etag_resp.strip()
                if isinstance(etag_resp, str) and etag_resp.strip()
                else None
            )
            response_last_modified = (
                last_modified_resp.strip()
                if isinstance(last_modified_resp, str)
                and last_modified_resp.strip()
                else None
            )
            if status == 200:
                etag = response_etag
                last_modified = response_last_modified
            elif status == 206:
                if offset > 0 and not _validator_matches(
                    stored_etag,
                    stored_last_modified,
                    response_etag,
                    response_last_modified,
                ):
                    if not resume_restart_used:
                        resume_restart_used = True
                        _cleanup_download_files(part, meta_path)
                        fresh_meta = _meta_payload(
                            normalized_url,
                            exp_size,
                            None,
                            None,
                            exp_md5,
                            exp_sha1,
                            0,
                        )
                        try:
                            _create_fresh_part(part, meta_path, fresh_meta)
                        except (OSError, FileExistsError):
                            return _fail(
                                "download_failed",
                                "Could not restart the download after a changed partial response.",
                                attempts,
                            )
                        meta = fresh_meta
                        etag = None
                        last_modified = None
                        continue
                    _cleanup_download_files(part, meta_path)
                    return _fail(
                        "download_failed",
                        "The server returned a partial response with a changed validator.",
                        attempts,
                    )
                etag = response_etag
                last_modified = response_last_modified

            total: int | None = None
            start_offset = 0
            if status == 206:
                if offset <= 0:
                    _cleanup_download_files(part, meta_path)
                    return _fail(
                        "download_failed",
                        "Server returned an invalid partial response.",
                        attempts,
                    )
                parsed_range = _parse_content_range(
                    _get_header(response_headers, "content-range")
                )
                if parsed_range is None:
                    _cleanup_download_files(part, meta_path)
                    return _fail(
                        "download_failed",
                        "Server returned an invalid partial response.",
                        attempts,
                    )
                range_start, range_end, range_total = parsed_range
                if range_start != offset or range_end < range_start:
                    _cleanup_download_files(part, meta_path)
                    return _fail(
                        "download_failed",
                        "Server returned an invalid partial response.",
                        attempts,
                    )
                if exp_size is not None and range_total is not None and range_total != exp_size:
                    _cleanup_download_files(part, meta_path)
                    return _fail(
                        "download_failed",
                        "Server returned a partial response with an inconsistent total size.",
                        attempts,
                    )
                if range_total is not None and range_total > max_bytes:
                    _cleanup_download_files(part, meta_path)
                    return _fail(
                        "download_failed",
                        f"The file exceeds the maximum download size of {cfg.max_download_mb} MB.",
                        attempts,
                    )
                if range_end + 1 > max_bytes:
                    _cleanup_download_files(part, meta_path)
                    return _fail(
                        "download_failed",
                        f"The file exceeds the maximum download size of {cfg.max_download_mb} MB.",
                        attempts,
                    )
                if content_length is not None and content_length != (range_end - range_start + 1):
                    _cleanup_download_files(part, meta_path)
                    return _fail(
                        "download_failed",
                        "Server returned a partial response with an inconsistent length.",
                        attempts,
                    )
                start_offset = offset
                total = range_total if range_total is not None else exp_size
            else:
                start_offset = 0
                total = content_length if content_length is not None else exp_size
                if content_length is not None and content_length > max_bytes:
                    _cleanup_download_files(part, meta_path)
                    return _fail(
                        "download_failed",
                        f"The file exceeds the maximum download size of {cfg.max_download_mb} MB.",
                        attempts,
                    )

            if total is not None and total > max_bytes:
                _cleanup_download_files(part, meta_path)
                return _fail(
                    "download_failed",
                    f"The file exceeds the maximum download size of {cfg.max_download_mb} MB.",
                    attempts,
                )

            open_flags = os.O_WRONLY | os.O_APPEND
            if hasattr(os, "O_NOFOLLOW"):
                open_flags |= os.O_NOFOLLOW
            try:
                fd = os.open(part, open_flags)
            except OSError:
                _cleanup_download_files(part, meta_path)
                return _fail(
                    "download_failed", "Could not open the partial download file.", attempts
                )
            total_written = start_offset
            md5 = _new_md5()
            sha1 = _new_sha1()
            start_time = time.monotonic()
            try:
                if start_offset == 0:
                    os.ftruncate(fd, 0)
                else:
                    _hash_file_into(part, md5, sha1)
                meta = _meta_payload(
                    normalized_url,
                    exp_size if exp_size is not None else total,
                    etag,
                    last_modified,
                    exp_md5,
                    exp_sha1,
                    start_offset,
                )
                try:
                    _write_json_atomic(meta_path, meta)
                except OSError:
                    pass
                _emit_progress(emit, total_written, total, start_time)
                bytes_this_response = 0
                last_byte_time = time.monotonic()
                prefix_data = b""
                prefix_checked = start_offset > 0
                while True:
                    if _is_cancelled(cancel):
                        raise _Cancelled()
                    now = time.monotonic()
                    if stall_limit > 0 and (now - last_byte_time) > stall_limit:
                        raise _StallError()
                    try:
                        chunk = response.read(chunk_size)  # type: ignore[attr-defined]
                    except (TimeoutError, socket.timeout) as exc:
                        raise _StallError() from exc
                    if not chunk:
                        break
                    if not isinstance(chunk, (bytes, bytearray, memoryview)):
                        raise _ProtocolError("Response body is not bytes.")
                    chunk = bytes(chunk)
                    if content_length is not None:
                        if bytes_this_response + len(chunk) > content_length:
                            raise _TooMuchData()
                    if not prefix_checked:
                        remaining_prefix = 256 - len(prefix_data)
                        if remaining_prefix > 0:
                            prefix_data += chunk[:remaining_prefix]
                        candidate = prefix_data
                        if candidate.startswith(b"\xef\xbb\xbf"):
                            candidate = candidate[3:]
                        if candidate.lstrip():
                            if _looks_like_error_body(candidate):
                                raise _BadContent(
                                    "Server returned an error page instead of a ROM file."
                                )
                            prefix_checked = True
                    if total_written + len(chunk) > max_bytes:
                        raise _TooLarge()
                    if exp_size is not None and total_written + len(chunk) > exp_size:
                        raise _SizeMismatch()
                    if _is_cancelled(cancel):
                        raise _Cancelled()
                    view = memoryview(chunk)
                    written = 0
                    while written < len(chunk):
                        count = os.write(fd, view[written:])
                        if count <= 0:
                            raise OSError("short write")
                        written += count
                    md5.update(chunk)
                    sha1.update(chunk)
                    bytes_this_response += len(chunk)
                    total_written += len(chunk)
                    last_byte_time = time.monotonic()
                    _emit_progress(emit, total_written, total, start_time)
                try:
                    os.fsync(fd)
                except OSError:
                    pass
            finally:
                try:
                    os.close(fd)
                except OSError:
                    pass

            if content_length is not None and bytes_this_response < content_length:
                _sync_meta_bytes(meta_path, part, meta)
                if attempts < max_attempts:
                    if not _sleep_with_cancel(
                        _backoff_delay(cfg, attempts - 1), sleeper, cancel
                    ):
                        return _kept_cancelled(attempts)
                    continue
                return _kept_fail(
                    "download_failed",
                    "Download was incomplete: fewer bytes were received than declared.",
                    attempts,
                )

            final_size = total_written
            if final_size == 0:
                _cleanup_download_files(part, meta_path)
                return _fail(
                    "download_failed", "Server returned an empty file.", attempts
                )
            if total is not None and final_size > total:
                _cleanup_download_files(part, meta_path)
                return _fail(
                    "download_failed",
                    "Downloaded size does not match the expected size.",
                    attempts,
                )
            if exp_size is not None and final_size > exp_size:
                _cleanup_download_files(part, meta_path)
                return _fail(
                    "download_failed",
                    "Downloaded size does not match the expected size.",
                    attempts,
                )
            if total is not None and final_size < total:
                _sync_meta_bytes(meta_path, part, meta)
                if attempts < max_attempts:
                    if not _sleep_with_cancel(
                        _backoff_delay(cfg, attempts - 1), sleeper, cancel
                    ):
                        return _kept_cancelled(attempts)
                    continue
                return _kept_fail(
                    "download_failed",
                    "Download was incomplete: fewer bytes were received than expected.",
                    attempts,
                )
            if exp_size is not None and final_size < exp_size:
                if content_length is None:
                    _sync_meta_bytes(meta_path, part, meta)
                    if attempts < max_attempts:
                        if not _sleep_with_cancel(
                            _backoff_delay(cfg, attempts - 1), sleeper, cancel
                        ):
                            return _kept_cancelled(attempts)
                        continue
                    return _kept_fail(
                        "download_failed",
                        "Download was incomplete: fewer bytes were received than expected.",
                        attempts,
                    )
                _cleanup_download_files(part, meta_path)
                return _fail(
                    "download_failed",
                    "Downloaded size does not match the expected size.",
                    attempts,
                )
            if exp_size is not None and final_size != exp_size:
                _cleanup_download_files(part, meta_path)
                return _fail(
                    "download_failed",
                    "Downloaded size does not match the expected size.",
                    attempts,
                )

            magic_error = _validate_magic(part, dest.suffix.lower())
            if magic_error is not None:
                _cleanup_download_files(part, meta_path)
                return _fail("download_failed", magic_error, attempts)

            actual_md5 = md5.hexdigest()
            actual_sha1 = sha1.hexdigest()
            mismatch = None
            if exp_md5 and actual_md5 != exp_md5:
                mismatch = "MD5 checksum mismatch."
            if exp_sha1 and actual_sha1 != exp_sha1:
                mismatch = mismatch or "SHA1 checksum mismatch."
            if mismatch is not None:
                _cleanup_download_files(part, meta_path)
                if not checksum_restart_used and not _is_cancelled(cancel):
                    checksum_restart_used = True
                    fresh_meta = _meta_payload(
                        normalized_url, exp_size, None, None, exp_md5, exp_sha1, 0
                    )
                    try:
                        _create_fresh_part(part, meta_path, fresh_meta)
                    except (OSError, FileExistsError):
                        return _fail(
                            "download_failed",
                            "Could not restart the download after a checksum mismatch.",
                            attempts,
                        )
                    meta = fresh_meta
                    etag = None
                    last_modified = None
                    continue
                if _is_cancelled(cancel):
                    _cleanup_download_files(part, meta_path)
                    return _cancelled(attempts)
                _cleanup_download_files(part, meta_path)
                return _fail(
                    "download_failed",
                    "Checksum mismatch; the downloaded file was discarded.",
                    attempts,
                )

            checksum_verified = bool(exp_md5 or exp_sha1)
            try:
                if part != dest:
                    os.replace(part, dest)
                _remove_quiet(meta_path)
            except OSError:
                _cleanup_download_files(part, meta_path)
                return _fail(
                    "download_failed",
                    "Could not move the completed download into place.",
                    attempts,
                )
            _emit_progress(emit, final_size, total or final_size, start_time)
            return DownloadResult(
                status="done",
                path=str(dest),
                size_bytes=final_size,
                attempts=attempts,
                backend="urllib",
                checksum_verified=checksum_verified,
                warnings=list(warnings),
            )
        except _Cancelled:
            return _kept_cancelled(attempts)
        except _TooLarge:
            _cleanup_download_files(part, meta_path)
            return _fail(
                "download_failed",
                f"The file exceeds the maximum download size of {cfg.max_download_mb} MB.",
                attempts,
            )
        except _SizeMismatch:
            _cleanup_download_files(part, meta_path)
            return _fail(
                "download_failed",
                "Downloaded size does not match the expected size.",
                attempts,
            )
        except _TooMuchData:
            _cleanup_download_files(part, meta_path)
            return _fail(
                "download_failed",
                "Server sent more data than declared.",
                attempts,
            )
        except _BadContent as exc:
            _cleanup_download_files(part, meta_path)
            return _fail("download_failed", str(exc), attempts)
        except _ProtocolError as exc:
            _cleanup_download_files(part, meta_path)
            return _fail("download_failed", str(exc), attempts)
        except _StallError:
            _sync_meta_bytes(meta_path, part, meta)
            if attempts < max_attempts:
                if not _sleep_with_cancel(
                    _backoff_delay(cfg, attempts - 1), sleeper, cancel
                ):
                    return _kept_cancelled(attempts)
                continue
            return _kept_fail(
                "download_failed",
                "Download stalled or timed out.",
                attempts,
            )
        except (
            urllib.error.URLError,
            TimeoutError,
            socket.timeout,
            OSError,
            http.client.HTTPException,
            ssl.SSLError,
        ):
            _sync_meta_bytes(meta_path, part, meta)
            if attempts < max_attempts:
                if not _sleep_with_cancel(
                    _backoff_delay(cfg, attempts - 1), sleeper, cancel
                ):
                    return _kept_cancelled(attempts)
                continue
            return _kept_fail(
                "download_failed",
                "Network error while downloading the file.",
                attempts,
            )
        except Exception:
            _cleanup_download_files(part, meta_path)
            return _fail(
                "download_failed",
                "Download failed because of an unexpected response.",
                attempts,
            )
        finally:
            if response is not None:
                _close_quietly(response)


# ---------------------------------------------------------------------------
# Preparation and approval
# ---------------------------------------------------------------------------


def _allowed_system_extensions(info: SystemInfo) -> set[str]:
    from core.systems import allowed_system_extensions

    return allowed_system_extensions(info)


def _installed_title_match(
    dest_dir: str | os.PathLike[str], filename: str
) -> str | None:
    """Return an installed entry with the same normalized title key, if any."""
    if not isinstance(filename, str) or not filename:
        return None
    from tools.dats import library_title_key

    candidate_key = library_title_key(filename)
    if not candidate_key:
        return None
    candidate_folded = filename.casefold()
    try:
        with os.scandir(dest_dir) as iterator:
            names = [entry.name for entry in iterator]
    except OSError:
        return None
    for name in names:
        if not isinstance(name, str) or not name:
            continue
        if name.startswith("."):
            continue
        folded = name.casefold()
        if folded == candidate_folded:
            continue
        if folded.endswith(".part") or folded.endswith(".meta"):
            continue
        if folded.endswith(
            (
                ".srm",
                ".sav",
                ".state",
                ".auto",
                ".png",
                ".jpg",
                ".jpeg",
                ".xml",
                ".txt",
                ".log",
                ".cfg",
                ".ini",
            )
        ):
            continue
        if library_title_key(name) != candidate_key:
            continue
        cleaned = sanitize_untrusted(name, max_len=120)
        if cleaned:
            return cleaned
    return None


def _partial_plan_url(url: str, cfg: Any) -> str | None:
    """Return the URL form stored in partial metadata for this plan."""
    try:
        return validate_https_url(
            url,
            cfg.download.allowed_hosts,
            allow_insecure_loopback=True,
        )
    except Exception:
        return None


def prepare_download(
    target: CanonicalTarget,
    *,
    cfg: Any,
    systems: Mapping[str, SystemInfo],
    state_store: Any = None,
    dry_run: bool = False,
) -> DownloadPlan:
    """Build a read-only download plan with space, BIOS and warning diagnostics."""
    system = target.system
    info = systems.get(system) if systems is not None else None
    if info is None:
        raise ValueError("unknown_system")
    if not info.downloadable:
        raise ValueError("system_not_downloadable")

    try:
        safe_filename = sanitize_filename(target.filename)
    except Exception as exc:
        raise ValueError("invalid_filename") from exc
    try:
        resolved = resolve_rom_path(cfg.paths.roms_root, system, safe_filename)
    except (UnsafePathError, OSError, ValueError) as exc:
        raise ValueError("invalid_filename") from exc

    dest_dir = Path(cfg.paths.roms_root) / system
    # Use the resolved parent when the system directory already exists.
    if resolved.parent.is_dir():
        dest_dir = resolved.parent

    suffix = ""
    if "." in safe_filename:
        suffix = safe_filename.rsplit(".", 1)[-1].lower()
    if suffix == "rar":
        raise ValueError("unsupported_extension")

    warnings: list[str] = []
    needs_confirmation = False

    allowed = _allowed_system_extensions(info)
    if not suffix or suffix not in allowed:
        needs_confirmation = True
        warnings.append(f"unknown_extension:{suffix or 'none'}")

    size_bytes = target.size_bytes
    if size_bytes is not None:
        try:
            size_value = int(size_bytes)
        except (TypeError, ValueError):
            size_value = None
        if size_value is not None and size_value > int(cfg.ui.large_file_mb) * 1024 * 1024:
            size_mb = size_value // (1024 * 1024)
            warnings.append(f"large_file:{size_mb}:{int(cfg.ui.large_file_mb)}")
    else:
        size_value = None

    if _BUNDLE_RE.search(target.title or "") or _BUNDLE_RE.search(safe_filename):
        warnings.append("bundle")

    existing = find_existing(dest_dir, safe_filename)
    if existing is not None:
        warnings.append(f"collision:{safe_filename}:{dest_dir}")
    else:
        installed = _installed_title_match(dest_dir, safe_filename)
        if installed:
            warnings.append(f"installed:{installed}")

    m3u_path: Path | None = None
    if info.disc_support or suffix == "m3u":
        if suffix == "m3u":
            playlist_name = safe_filename
            base_for_m3u = safe_filename[:-4] if safe_filename.lower().endswith(".m3u") else safe_filename
        else:
            base = disc_base_name(safe_filename)
            if base is None and suffix in {"cue", "ccd", "chd", "pbp", "gdi"}:
                base = Path(safe_filename).stem
            base_for_m3u = base or ""
            playlist_name = f"{base_for_m3u}.m3u" if base_for_m3u else ""
        if playlist_name and find_existing(dest_dir, playlist_name) is not None:
            m3u_path = dest_dir / playlist_name
            warnings.append(f"m3u_collision:{m3u_path}")

    bios: BiosStatus = check_bios(system, systems, cfg.paths.bios_root)
    if bios.bios_required and (not bios.ok or bios.missing):
        missing_text = ",".join(bios.missing) if bios.missing else "unknown"
        warnings.append(f"bios_missing:{missing_text}")

    temp_dir = cfg.paths.effective_temp_dir
    destination = dest_dir / safe_filename
    partial_base = partial_base_path(
        temp_dir, target.url, destination, safe_filename
    )
    partial_path = Path(str(partial_base) + ".part")
    partial_meta_path = Path(str(partial_path) + ".meta")
    resume_bytes = 0
    has_resume = False
    partial_expected = size_value
    try:
        partial_stat = os.lstat(partial_path)
    except OSError:
        partial_stat = None
    if partial_stat is not None and stat.S_ISREG(partial_stat.st_mode):
        plan_url = _partial_plan_url(target.url, cfg)
        partial_meta = _read_meta(partial_meta_path) if plan_url is not None else None
        if partial_meta_matches(partial_meta, plan_url or "", size_value):
            stored_size = (
                partial_meta.get("expected_size")
                if isinstance(partial_meta, Mapping)
                else None
            )
            candidate_expected = size_value
            if candidate_expected is None and _is_valid_meta_size(stored_size):
                candidate_expected = stored_size
            bytes_on_disk = int(partial_stat.st_size)
            if (
                candidate_expected is None
                or bytes_on_disk <= candidate_expected
            ):
                has_resume = True
                resume_bytes = bytes_on_disk
                partial_expected = candidate_expected
    if has_resume:
        if partial_expected is not None and partial_expected > 0:
            percent = int(100 * resume_bytes / partial_expected)
            percent = max(0, min(100, percent))
        else:
            percent = 0
        warnings.append(f"resume:{percent}")
    space = check_space(
        temp_dir,
        dest_dir,
        max(0, (size_value or 0) - resume_bytes),
        0,
        cfg.download,
    )
    try:
        ancestor = nearest_existing_ancestor(temp_dir)
        usage = shutil.disk_usage(ancestor)
        total = int(getattr(usage, "total", 0))
        free = int(getattr(usage, "free", 0))
        if total > 0:
            used = total - free
            if used / total > 0.9:
                percent = int(round((used / total) * 100))
                warnings.append(f"disk_usage:{percent}")
    except Exception:
        pass

    return DownloadPlan(
        target=target,
        system=system,
        filename=safe_filename,
        dest_dir=dest_dir,
        url=target.url,
        size_bytes=size_value,
        space=space,
        bios=bios,
        expected_md5=target.md5,
        expected_sha1=target.sha1,
        warnings=warnings,
        needs_confirmation=needs_confirmation,
        m3u_path=m3u_path,
    )


def ensure_approval(
    request: DownloadPlan | ConfirmationRequest,
    *,
    ui: Any,
    provenance: ProvenanceRegistry,
    turn_id: str,
    keywords: Any = None,
) -> ApprovalToken | None:
    """Single confirmation gate shared by downloads and local file saves."""
    if isinstance(request, DownloadPlan):
        confirmation = request.confirmation_request()
        fingerprint = request.fingerprint
    elif isinstance(request, ConfirmationRequest):
        confirmation = request
        fingerprint = request.fingerprint
    else:
        raise TypeError("request must be a DownloadPlan or ConfirmationRequest")
    if provenance.is_rejected(fingerprint, turn_id):
        return None
    existing = provenance.get_approval(fingerprint)
    if existing is not None:
        return existing
    confirmed = ui.confirm(confirmation)
    if confirmed:
        return provenance.issue_approval(confirmation)
    provenance.reject(fingerprint, turn_id)
    return None


# ---------------------------------------------------------------------------
# Execution in the worker
# ---------------------------------------------------------------------------


def _extract_limits(cfg: Any) -> ExtractLimits:
    extract = cfg.download.extract
    return ExtractLimits(
        max_entries=int(extract.max_zip_entries),
        max_file_bytes=int(extract.max_extract_file_mb) * 1024 * 1024,
        max_total_bytes=int(extract.max_extract_total_mb) * 1024 * 1024,
        max_ratio=int(extract.max_extract_ratio),
        max_7z_mb=int(extract.max_7z_mb),
    )


def _cleanup_companions(path: Path) -> None:
    if str(path).endswith(".part"):
        _remove_quiet(path)
        _remove_quiet(Path(str(path) + ".meta"))
        return
    part = Path(str(path) + ".part")
    _remove_quiet(part)
    _remove_quiet(Path(str(part) + ".meta"))


def _remove_tree_safe(path: str | os.PathLike[str]) -> None:
    root = Path(path)
    try:
        root_stat = os.lstat(root)
    except OSError:
        return
    if stat.S_ISLNK(root_stat.st_mode) or not stat.S_ISDIR(root_stat.st_mode):
        return
    for dirpath, dirnames, filenames in os.walk(root, topdown=False, followlinks=False):
        base = Path(dirpath)
        for name in filenames:
            child = base / name
            try:
                child_stat = os.lstat(child)
            except OSError:
                continue
            if stat.S_ISDIR(child_stat.st_mode) and not stat.S_ISLNK(child_stat.st_mode):
                continue
            try:
                os.unlink(child)
            except OSError:
                pass
        for name in dirnames:
            child = base / name
            try:
                child_stat = os.lstat(child)
            except OSError:
                continue
            try:
                if stat.S_ISLNK(child_stat.st_mode):
                    os.unlink(child)
                else:
                    os.rmdir(child)
            except OSError:
                pass
    try:
        os.rmdir(root)
    except OSError:
        pass


def _unwrap_operation_outcome(outcome: Any, plan: DownloadPlan) -> DownloadResult | None:
    """Convert OperationResult-like objects into a DownloadResult."""
    if outcome is None:
        return None
    if isinstance(outcome, DownloadResult):
        return outcome
    status = getattr(outcome, "status", None)
    if status is None:
        return None
    if status == "ok":
        value = getattr(outcome, "value", None)
        if isinstance(value, DownloadResult):
            return value
        return DownloadResult(
            status="failed",
            error="download_failed",
            hint="The download operation returned no result.",
            system=plan.system,
            plan=plan,
            warnings=list(plan.warnings),
        )
    cancelled = bool(getattr(outcome, "cancelled", False)) or status == "cancelled"
    if cancelled:
        return DownloadResult(
            status="cancelled",
            error="cancelled",
            hint="The download was cancelled.",
            system=plan.system,
            plan=plan,
            warnings=list(plan.warnings),
        )
    error = getattr(outcome, "error", None)
    if error is not None and error.__class__.__name__ == "OperationCancelled":
        return DownloadResult(
            status="cancelled",
            error="cancelled",
            hint="The download was cancelled.",
            system=plan.system,
            plan=plan,
            warnings=list(plan.warnings),
        )
    detail = sanitize_untrusted(str(error) if error is not None else "", max_len=300)
    hint = "The download failed."
    if detail:
        hint = f"The download failed: {detail}"
    return DownloadResult(
        status="failed",
        error="download_failed",
        hint=hint,
        system=plan.system,
        plan=plan,
        warnings=list(plan.warnings),
    )


def _invoke_blocking(
    run_blocking: Any,
    work: Callable[[Any, Any], DownloadResult],
    *,
    emit: Any,
    cancel: Any,
    kind: str,
    plan: DownloadPlan,
) -> DownloadResult:
    try:
        if run_blocking is None:
            result = work(emit, cancel)
        else:
            run_method = getattr(run_blocking, "run", None)
            if callable(run_method):
                on_event = None
                if emit is not None:
                    def on_event(event: Any) -> None:  # type: ignore[no-redef]
                        try:
                            emit(
                                getattr(event, "stage", "download"),
                                dict(getattr(event, "payload", {}) or {}),
                            )
                        except Exception:
                            pass
                outcome = run_method(kind, work, on_event=on_event)
                result = _unwrap_operation_outcome(outcome, plan)
                if result is None:
                    result = DownloadResult(
                        status="failed",
                        error="download_failed",
                        hint="The download operation returned no result.",
                        system=plan.system,
                        plan=plan,
                        warnings=list(plan.warnings),
                    )
            elif callable(run_blocking):
                outcome = run_blocking(work)
                result = _unwrap_operation_outcome(outcome, plan)
                if result is None:
                    result = DownloadResult(
                        status="failed",
                        error="download_failed",
                        hint="The download operation returned no result.",
                        system=plan.system,
                        plan=plan,
                        warnings=list(plan.warnings),
                    )
            else:
                result = DownloadResult(
                    status="failed",
                    error="download_failed",
                    hint="Invalid blocking runner.",
                    system=plan.system,
                    plan=plan,
                    warnings=list(plan.warnings),
                )
    except Exception as exc:
        if exc.__class__.__name__ == "OperationCancelled":
            result = DownloadResult(
                status="cancelled",
                error="cancelled",
                hint="The download was cancelled.",
                system=plan.system,
                plan=plan,
                warnings=list(plan.warnings),
            )
        else:
            detail = sanitize_untrusted(str(exc), max_len=300)
            hint = "The download failed."
            if detail:
                hint = f"The download failed: {detail}"
            result = DownloadResult(
                status="failed",
                error="download_failed",
                hint=hint,
                system=plan.system,
                plan=plan,
                warnings=list(plan.warnings),
            )
    return result


def execute_download(
    plan: DownloadPlan,
    approval: ApprovalToken | None,
    *,
    cfg: Any,
    run_blocking: Any,
    emit: Any = None,
    cancel: Any = None,
    systems: Mapping[str, SystemInfo] | None = None,
    allow_insecure_loopback: bool = False,
) -> DownloadResult:
    """Download and extract a planned target in the blocking runner."""
    if (
        approval is None
        or getattr(approval, "consumed", False)
        or approval.fingerprint != plan.fingerprint
    ):
        return DownloadResult(
            status="failed",
            error="confirmation_required",
            hint="Explicit user confirmation is required before downloading.",
            system=plan.system,
            plan=plan,
            warnings=list(plan.warnings),
        )
    if not approval.mark_consumed():
        return DownloadResult(
            status="failed",
            error="confirmation_required",
            hint="Explicit user confirmation is required before downloading.",
            system=plan.system,
            plan=plan,
            warnings=list(plan.warnings),
        )
    if not plan.space.ok:
        return DownloadResult(
            status="failed",
            error="insufficient_space",
            hint=f"Not enough free space: missing {plan.space.missing_bytes} bytes.",
            system=plan.system,
            plan=plan,
            warnings=list(plan.warnings),
        )
    if systems is None:
        try:
            systems = load_systems()
        except Exception:
            systems = {}
    system_map = systems
    info = system_map.get(plan.system)
    limits = _extract_limits(cfg)
    temp_dir = Path(cfg.paths.effective_temp_dir)
    try:
        temp_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        return DownloadResult(
            status="failed",
            error="download_failed",
            hint="Could not create the temporary download directory.",
            system=plan.system,
            plan=plan,
            warnings=list(plan.warnings),
        )
    tmp_path = partial_base_path(
        temp_dir,
        plan.url,
        Path(plan.dest_dir) / plan.filename,
        plan.filename,
    )
    keep_partial = {"value": False}

    def work(worker_emit: Any, worker_cancel: Any) -> DownloadResult:
        effective_emit = worker_emit if worker_emit is not None else emit
        effective_cancel = worker_cancel if worker_cancel is not None else cancel
        dl = download(
            plan.url,
            tmp_path,
            cfg.download,
            expected_size=plan.size_bytes,
            expected_md5=plan.expected_md5,
            expected_sha1=plan.expected_sha1,
            emit=effective_emit,
            cancel=effective_cancel,
            allow_insecure_loopback=allow_insecure_loopback,
        )
        if dl.status != "done":
            keep_partial["value"] = bool(dl.keep_partial)
            if not dl.keep_partial:
                _cleanup_companions(tmp_path)
                _remove_quiet(tmp_path)
            dl.system = plan.system
            dl.plan = plan
            if not dl.warnings:
                dl.warnings = list(plan.warnings)
            return dl
        if _is_cancelled(effective_cancel):
            _cleanup_companions(tmp_path)
            _remove_quiet(tmp_path)
            return DownloadResult(
                status="cancelled",
                error="cancelled",
                hint="The download was cancelled.",
                system=plan.system,
                plan=plan,
                warnings=list(plan.warnings),
            )
        suffix = Path(plan.filename).suffix.lower()
        keep_packed = bool(info.keep_packed) if info is not None else False
        is_container = suffix in _CONTAINER_SUFFIXES and not keep_packed
        warnings = list(plan.warnings)
        for warning in dl.warnings:
            if warning not in warnings:
                warnings.append(warning)
        if not is_container:
            return DownloadResult(
                status="done",
                path=str(tmp_path),
                size_bytes=dl.size_bytes,
                attempts=dl.attempts,
                backend="urllib",
                files=[plan.filename],
                checksum_verified=dl.checksum_verified,
                warnings=warnings,
                system=plan.system,
                plan=plan,
                staging_dir=None,
                kind="single",
            )
        try:
            extract_bytes = estimate_extract_bytes(
                tmp_path,
                plan.system,
                system_map,
                limits=limits,
            )
        except Exception as exc:
            _cleanup_companions(tmp_path)
            _remove_quiet(tmp_path)
            detail = sanitize_untrusted(str(exc), max_len=200)
            hint = "Could not inspect the downloaded archive."
            if detail:
                hint = f"Could not inspect the downloaded archive: {detail}"
            return DownloadResult(
                status="failed",
                error="download_failed",
                hint=hint,
                attempts=dl.attempts,
                backend="urllib",
                size_bytes=dl.size_bytes,
                checksum_verified=dl.checksum_verified,
                warnings=warnings,
                system=plan.system,
                plan=plan,
            )
        second_space = check_space(
            cfg.paths.effective_temp_dir,
            plan.dest_dir,
            0,
            extract_bytes,
            cfg.download,
        )
        if not second_space.ok:
            _cleanup_companions(tmp_path)
            _remove_quiet(tmp_path)
            return DownloadResult(
                status="failed",
                error="insufficient_space",
                hint=(
                    "Not enough free space to extract the archive: "
                    f"missing {second_space.missing_bytes} bytes."
                ),
                attempts=dl.attempts,
                backend="urllib",
                size_bytes=dl.size_bytes,
                checksum_verified=dl.checksum_verified,
                warnings=warnings,
                system=plan.system,
                plan=plan,
            )
        if _is_cancelled(effective_cancel):
            _cleanup_companions(tmp_path)
            _remove_quiet(tmp_path)
            return DownloadResult(
                status="cancelled",
                error="cancelled",
                hint="The download was cancelled.",
                attempts=dl.attempts,
                backend="urllib",
                size_bytes=dl.size_bytes,
                checksum_verified=dl.checksum_verified,
                warnings=warnings,
                system=plan.system,
                plan=plan,
            )
        try:
            extracted = extract_archive(
                tmp_path,
                plan.dest_dir,
                plan.system,
                system_map,
                limits=limits,
                cancel=effective_cancel,
            )
        except Exception as exc:
            _cleanup_companions(tmp_path)
            _remove_quiet(tmp_path)
            if _is_cancelled(effective_cancel) or exc.__class__.__name__ == "OperationCancelled":
                return DownloadResult(
                    status="cancelled",
                    error="cancelled",
                    hint="The download was cancelled.",
                    attempts=dl.attempts,
                    backend="urllib",
                    size_bytes=dl.size_bytes,
                    checksum_verified=dl.checksum_verified,
                    warnings=warnings,
                    system=plan.system,
                    plan=plan,
                )
            if isinstance(exc, ArchiveUnsupported):
                error = "unsupported_archive"
                hint = "The downloaded archive is not supported."
            elif isinstance(exc, (ArchiveTooLarge, UnsafeArchive, ArchiveError, UnsafePathError)):
                error = "download_failed"
                hint = sanitize_untrusted(str(exc), max_len=300) or "Archive extraction failed."
            else:
                error = "download_failed"
                detail = sanitize_untrusted(str(exc), max_len=200)
                hint = "Archive extraction failed."
                if detail:
                    hint = f"Archive extraction failed: {detail}"
            return DownloadResult(
                status="failed",
                error=error,
                hint=hint,
                attempts=dl.attempts,
                backend="urllib",
                size_bytes=dl.size_bytes,
                checksum_verified=dl.checksum_verified,
                warnings=warnings,
                system=plan.system,
                plan=plan,
            )
        finally:
            _cleanup_companions(tmp_path)
            _remove_quiet(tmp_path)
        if _is_cancelled(effective_cancel):
            _remove_tree_safe(extracted.staging_dir)
            return DownloadResult(
                status="cancelled",
                error="cancelled",
                hint="The download was cancelled.",
                attempts=dl.attempts,
                backend="urllib",
                size_bytes=dl.size_bytes,
                checksum_verified=dl.checksum_verified,
                warnings=warnings,
                system=plan.system,
                plan=plan,
            )
        staging = str(Path(extracted.staging_dir))
        for warning in extracted.warnings:
            if warning not in warnings:
                warnings.append(warning)
        return DownloadResult(
            status="done",
            path=None,
            size_bytes=dl.size_bytes,
            attempts=dl.attempts,
            backend="urllib",
            files=list(extracted.files),
            checksum_verified=dl.checksum_verified,
            warnings=warnings,
            system=plan.system,
            plan=plan,
            staging_dir=staging,
            kind=extracted.kind,
        )

    result = _invoke_blocking(
        run_blocking,
        work,
        emit=emit,
        cancel=cancel,
        kind="download",
        plan=plan,
    )
    if result.status != "done":
        kept = bool(result.keep_partial or keep_partial["value"])
        if kept:
            result.keep_partial = True
        else:
            _cleanup_companions(tmp_path)
            _remove_quiet(tmp_path)
        if not result.warnings:
            result.warnings = list(plan.warnings)
        if result.system is None:
            result.system = plan.system
        if result.plan is None:
            result.plan = plan
    return result


# ---------------------------------------------------------------------------
# Finalization in the main thread
# ---------------------------------------------------------------------------


def _safe_relative_parts(relative_name: str) -> list[str]:
    if not isinstance(relative_name, str) or not relative_name:
        raise ValueError("archive entry name is empty")
    if "\x00" in relative_name or _CONTROL_RE.search(relative_name):
        raise ValueError("archive entry name contains control characters")
    if "\\" in relative_name or relative_name.startswith("/"):
        raise ValueError("archive entry name is unsafe")
    if re.match(r"^[A-Za-z]:", relative_name):
        raise ValueError("archive entry name is absolute")
    parts = relative_name.split("/")
    cleaned: list[str] = []
    for part in parts:
        if part in ("", ".", ".."):
            raise ValueError("archive entry name contains unsafe segments")
        safe = sanitize_filename(part)
        if safe != part:
            raise ValueError("archive entry name is unsafe")
        cleaned.append(safe)
    return cleaned


def _game_base_name(plan: DownloadPlan, result: DownloadResult) -> str:
    files = list(result.files or [])
    primary_candidates: list[str] = []
    for name in files:
        base_name = name.replace("\\", "/").rsplit("/", 1)[-1]
        if "." in base_name and ("." + base_name.rsplit(".", 1)[-1].lower()) in _PRIMARY_DISC_SUFFIXES:
            primary_candidates.append(base_name)
    if result.kind == "disc_set":
        for name in primary_candidates + [name.replace("\\", "/").rsplit("/", 1)[-1] for name in files]:
            base = disc_base_name(name)
            if base:
                return sanitize_filename(base)
        base = disc_base_name(plan.filename)
        if base:
            return sanitize_filename(base)
    candidates = primary_candidates or [name.replace("\\", "/").rsplit("/", 1)[-1] for name in files]
    if candidates:
        stem = candidates[0].rsplit(".", 1)[0] if "." in candidates[0] else candidates[0]
        try:
            return sanitize_filename(stem)
        except Exception:
            pass
    stem = plan.filename.rsplit(".", 1)[0] if "." in plan.filename else plan.filename
    return sanitize_filename(stem)


def _choose_game_folder(
    dest_dir: Path, base_name: str, overwrite: bool
) -> tuple[Path, bool]:
    existing = find_existing(dest_dir, base_name)
    if existing is not None:
        existing_path = dest_dir / existing
        if overwrite:
            try:
                existing_stat = os.lstat(existing_path)
            except OSError:
                existing_stat = None
            if existing_stat is not None:
                if stat.S_ISLNK(existing_stat.st_mode) or not stat.S_ISDIR(existing_stat.st_mode):
                    raise UnsafePathError("destination collision is not a directory")
            folder = existing_path
            folder.mkdir(exist_ok=True)
            return folder, False
        counter = 2
        while True:
            candidate_name = f"{base_name} ({counter})"
            if find_existing(dest_dir, candidate_name) is None:
                folder = dest_dir / candidate_name
                folder.mkdir()
                return folder, True
            counter += 1
    folder = dest_dir / base_name
    folder.mkdir()
    return folder, True


def _backup_path_for(target_dir: Path, existing_name: str, op_id: str) -> Path:
    candidate = target_dir / f".{existing_name}.{op_id}.bak"
    counter = 2
    while os.path.lexists(candidate):
        candidate = target_dir / f".{existing_name}.{op_id}.{counter}.bak"
        counter += 1
    return candidate


def _move_tracked(
    src: Path,
    target_dir: Path,
    filename: str,
    overwrite: bool,
    op_id: str,
    placed: list[Path],
    backups: list[tuple[Path, Path]],
) -> Path:
    existing = find_existing(target_dir, filename)
    if existing is not None and overwrite:
        original = target_dir / existing
        original_stat = os.lstat(original)
        if stat.S_ISLNK(original_stat.st_mode) or not stat.S_ISREG(original_stat.st_mode):
            raise UnsafePathError("existing destination is not a regular file")
        backup = _backup_path_for(target_dir, existing, op_id)
        os.replace(original, backup)
        backups.append((backup, original))
    final_path = move_into_roms(
        src,
        target_dir,
        filename,
        overwrite=False,
        op_id=op_id,
    )
    placed.append(final_path)
    return final_path


def _rollback_finalize(
    placed: list[Path],
    backups: list[tuple[Path, Path]],
    m3u_path: Path | None,
    created_dirs: list[Path],
) -> None:
    if m3u_path is not None:
        _remove_quiet(m3u_path)
    for path in reversed(placed):
        _remove_quiet(path)
    for backup, original in reversed(backups):
        try:
            if backup.exists() or backup.is_symlink():
                os.replace(backup, original)
        except OSError:
            pass
    for directory in reversed(created_dirs):
        try:
            os.rmdir(directory)
        except OSError:
            pass


def _write_available_m3u(
    disc_dir: Path, base_name: str, disc_paths: Iterable[Path]
) -> Path:
    paths = list(disc_paths)
    counter = 1
    while True:
        candidate = base_name if counter == 1 else f"{base_name} ({counter})"
        try:
            return write_m3u(disc_dir, candidate, paths, overwrite=False)
        except DestinationExistsError:
            counter += 1
            if counter > 10000:
                raise


def _cleanup_result_artifacts(plan: DownloadPlan, result: DownloadResult) -> None:
    if result.staging_dir:
        _remove_tree_safe(result.staging_dir)
    if result.path:
        path = Path(result.path)
        if str(path).startswith(str(Path(plan.dest_dir)) + os.sep):
            # Never remove a file that is already inside the final destination.
            pass
        else:
            try:
                info = os.lstat(path)
            except OSError:
                info = None
            if info is not None and not stat.S_ISLNK(info.st_mode) and stat.S_ISREG(info.st_mode):
                _remove_quiet(path)
            _cleanup_companions(path)


def finalize_download(
    plan: DownloadPlan,
    result: DownloadResult,
    *,
    state_store: Any,
    provenance: ProvenanceRegistry | None = None,
    turn_id: str | None = None,
    systems: Mapping[str, SystemInfo] | None = None,
    overwrite: bool = False,
) -> DownloadResult:
    """Validate, move, write playlists, record history and clean up."""
    if result.status == "dry_run":
        return result
    if result.status != "done":
        _cleanup_result_artifacts(plan, result)
        if result.system is None:
            result.system = plan.system
        if result.plan is None:
            result.plan = plan
        if result.status == "cancelled" and not result.error:
            result.error = "cancelled"
            result.hint = result.hint or "The download was cancelled."
        elif result.status == "failed" and not result.error:
            result.error = "download_failed"
            result.hint = result.hint or "The download failed."
        return result

    if systems is None:
        try:
            systems = load_systems()
        except Exception:
            systems = {}
    system_map = systems
    dest_dir = Path(plan.dest_dir)
    warnings = list(result.warnings or plan.warnings)
    for warning in plan.warnings:
        if warning not in warnings:
            warnings.append(warning)

    placed: list[Path] = []
    backups: list[tuple[Path, Path]] = []
    created_dirs: list[Path] = []
    m3u_path: Path | None = None
    op_id = f"dl-{uuid.uuid4().hex[:12]}"
    success = False

    def _failed(error: str, hint: str) -> DownloadResult:
        _rollback_finalize(placed, backups, m3u_path, created_dirs)
        _cleanup_result_artifacts(plan, result)
        return DownloadResult(
            status="failed",
            path=None,
            size_bytes=result.size_bytes,
            attempts=result.attempts,
            backend=result.backend,
            files=[],
            m3u_path=None,
            checksum_verified=result.checksum_verified,
            warnings=warnings,
            error=error,
            hint=hint,
            system=plan.system,
            plan=plan,
        )

    try:
        try:
            dest_stat = os.lstat(dest_dir)
            if stat.S_ISLNK(dest_stat.st_mode) or not stat.S_ISDIR(dest_stat.st_mode):
                return _failed(
                    "download_failed", "The destination directory is not a valid directory."
                )
        except FileNotFoundError:
            try:
                dest_dir.mkdir(parents=True, exist_ok=True)
            except OSError:
                return _failed(
                    "download_failed", "Could not create the destination directory."
                )
            try:
                dest_stat = os.lstat(dest_dir)
                if stat.S_ISLNK(dest_stat.st_mode) or not stat.S_ISDIR(dest_stat.st_mode):
                    return _failed(
                        "download_failed", "The destination directory is not a valid directory."
                    )
            except OSError:
                return _failed(
                    "download_failed", "Could not access the destination directory."
                )
        except OSError:
            return _failed(
                "download_failed", "Could not access the destination directory."
            )

        files = list(result.files or [])
        staging_dir = Path(result.staging_dir) if result.staging_dir else None
        kind = result.kind or "single"
        primary_final: Path | None = None
        final_files: list[Path] = []

        if staging_dir is not None and kind in ("game_dir", "disc_set"):
            if not files:
                return _failed(
                    "download_failed", "The extracted archive contained no files."
                )
            base_name = _game_base_name(plan, result)
            try:
                game_folder, folder_created = _choose_game_folder(
                    dest_dir, base_name, overwrite
                )
            except (OSError, UnsafePathError, ValueError):
                return _failed(
                    "download_failed", "Could not prepare the game destination folder."
                )
            if folder_created:
                created_dirs.append(game_folder)
            disc_paths: list[Path] = []
            for relative_name in files:
                try:
                    parts = _safe_relative_parts(relative_name)
                except ValueError:
                    return _failed(
                        "download_failed", "The archive contains an unsafe file name."
                    )
                source = staging_dir.joinpath(*parts)
                validation = validate_rom_file(
                    source,
                    plan.system,
                    expected_size=None,
                    systems=system_map,
                )
                if not validation.ok:
                    detail = ", ".join(validation.errors) or "validation failed"
                    return _failed(
                        "download_failed",
                        f"Extracted file failed validation: {detail}",
                    )
                for warning in validation.warnings:
                    if warning not in warnings:
                        warnings.append(warning)
                target_parent = game_folder
                if len(parts) > 1:
                    for component in parts[:-1]:
                        target_parent = target_parent / component
                        if not target_parent.exists():
                            target_parent.mkdir()
                            created_dirs.append(target_parent)
                try:
                    final_path = _move_tracked(
                        source,
                        target_parent,
                        parts[-1],
                        overwrite,
                        op_id,
                        placed,
                        backups,
                    )
                except (OSError, UnsafePathError, ValueError):
                    return _failed(
                        "download_failed", "Could not move an extracted file into place."
                    )
                final_files.append(final_path)
                if final_path.suffix.lower() in _PRIMARY_DISC_SUFFIXES:
                    disc_paths.append(final_path)
            if kind == "disc_set" and len(disc_paths) >= 2:
                try:
                    m3u_path = _write_available_m3u(
                        game_folder, base_name, disc_paths
                    )
                except Exception:
                    return _failed(
                        "download_failed", "Could not write the disc playlist."
                    )
            if final_files:
                primary_final = disc_paths[0] if disc_paths else final_files[0]
            final_files.sort(key=lambda p: p.as_posix().casefold())
        elif staging_dir is not None:
            if not files:
                return _failed(
                    "download_failed", "The extracted archive contained no files."
                )
            try:
                parts = _safe_relative_parts(files[0])
            except ValueError:
                return _failed(
                    "download_failed", "The archive contains an unsafe file name."
                )
            source = staging_dir.joinpath(*parts)
            validation = validate_rom_file(
                source,
                plan.system,
                expected_size=None,
                systems=system_map,
            )
            if not validation.ok:
                detail = ", ".join(validation.errors) or "validation failed"
                return _failed(
                    "download_failed", f"Extracted file failed validation: {detail}"
                )
            for warning in validation.warnings:
                if warning not in warnings:
                    warnings.append(warning)
            try:
                final_path = _move_tracked(
                    source,
                    dest_dir,
                    parts[-1],
                    overwrite,
                    op_id,
                    placed,
                    backups,
                )
            except (OSError, UnsafePathError, ValueError):
                return _failed(
                    "download_failed", "Could not move the downloaded file into place."
                )
            final_files.append(final_path)
            primary_final = final_path
        else:
            if not result.path:
                return _failed(
                    "download_failed", "The download produced no file to move."
                )
            source = Path(result.path)
            validation = validate_rom_file(
                source,
                plan.system,
                expected_size=plan.size_bytes,
                systems=system_map,
                expected_md5=plan.expected_md5,
                expected_sha1=plan.expected_sha1,
            )
            if not validation.ok:
                detail = ", ".join(validation.errors) or "validation failed"
                return _failed(
                    "download_failed", f"Downloaded file failed validation: {detail}"
                )
            for warning in validation.warnings:
                if warning not in warnings:
                    warnings.append(warning)
            try:
                final_path = _move_tracked(
                    source,
                    dest_dir,
                    plan.filename,
                    overwrite,
                    op_id,
                    placed,
                    backups,
                )
            except (OSError, UnsafePathError, ValueError):
                return _failed(
                    "download_failed", "Could not move the downloaded file into place."
                )
            final_files.append(final_path)
            primary_final = final_path

        if primary_final is None or not final_files:
            return _failed("download_failed", "The download produced no final file.")

        total_size = 0
        for path in final_files:
            try:
                total_size += int(os.lstat(path).st_size)
            except OSError:
                return _failed(
                    "download_failed", "Could not inspect the final downloaded file."
                )
        record = DownloadRecord(
            timestamp=datetime.now(timezone.utc).isoformat(),
            system=plan.system,
            title=plan.target.title,
            filename=primary_final.name,
            path=str(primary_final),
            size_bytes=total_size,
            provider="archive_org",
            source_url=plan.url,
            md5=plan.expected_md5,
            files=[str(path) for path in final_files],
            m3u_path=str(m3u_path) if m3u_path is not None else None,
            checksum_verified=bool(result.checksum_verified),
        )
        try:
            state_store.append_download(record)
        except Exception:
            return _failed(
                "download_failed", "Could not record the download in history."
            )

        for backup, _original in backups:
            _remove_quiet(backup)
        backups = []
        success = True
        staging_cleanup = staging_dir
        if staging_cleanup is not None:
            _remove_tree_safe(staging_cleanup)
        _cleanup_companions(Path(result.path)) if result.path else None
        _remove_quiet(Path(result.path)) if result.path else None
        return DownloadResult(
            status="done",
            path=str(primary_final),
            size_bytes=total_size,
            attempts=result.attempts,
            backend=result.backend,
            files=[str(path) for path in final_files],
            m3u_path=str(m3u_path) if m3u_path is not None else None,
            checksum_verified=bool(result.checksum_verified),
            warnings=warnings,
            error=None,
            hint=None,
            system=plan.system,
            plan=plan,
            staging_dir=None,
            kind=result.kind,
        )
    except Exception as exc:
        detail = sanitize_untrusted(str(exc), max_len=200)
        hint = "Could not finalize the download."
        if detail:
            hint = f"Could not finalize the download: {detail}"
        return _failed("download_failed", hint)
    finally:
        if not success:
            _cleanup_result_artifacts(plan, result)


# ---------------------------------------------------------------------------
# Orchestrating pipeline
# ---------------------------------------------------------------------------


def download_rom_pipeline(
    target: CanonicalTarget,
    *,
    approval: ApprovalToken | None,
    cfg: Any,
    systems: Mapping[str, SystemInfo],
    state_store: Any,
    provenance: ProvenanceRegistry,
    ui: Any,
    turn_id: str,
    run_blocking: Any,
    dry_run: bool = False,
    emit: Any = None,
    cancel: Any = None,
    keywords: Any = None,
    allow_insecure_loopback: bool = False,
) -> DownloadResult:
    """Prepare, execute and finalize a download without ever opening the UI."""
    try:
        plan = prepare_download(
            target,
            cfg=cfg,
            systems=systems,
            state_store=state_store,
            dry_run=dry_run,
        )
    except ValueError as exc:
        code = str(exc) or "download_failed"
        hints = {
            "unknown_system": "The requested system is not known.",
            "system_not_downloadable": "This system cannot be downloaded to.",
            "invalid_filename": "The filename is not safe for this system.",
            "unsupported_extension": "RAR archives are not supported.",
        }
        hint = hints.get(code, "Could not prepare the download.")
        return DownloadResult(
            status="failed",
            error=code,
            hint=hint,
            system=target.system,
        )
    if dry_run:
        return DownloadResult(
            status="dry_run",
            plan=plan,
            system=target.system,
            path=str(Path(plan.dest_dir) / plan.filename),
            files=[],
            warnings=list(plan.warnings),
            size_bytes=plan.size_bytes,
        )
    if approval is None:
        return DownloadResult(
            status="failed",
            error="confirmation_required",
            hint="Explicit user confirmation is required before downloading.",
            system=plan.system,
            plan=plan,
            warnings=list(plan.warnings),
        )
    if getattr(approval, "consumed", False) or approval.fingerprint != plan.fingerprint:
        return DownloadResult(
            status="failed",
            error="confirmation_required",
            hint="Explicit user confirmation is required before downloading.",
            system=plan.system,
            plan=plan,
            warnings=list(plan.warnings),
        )
    if not plan.space.ok:
        return DownloadResult(
            status="failed",
            error="insufficient_space",
            hint=f"Not enough free space: missing {plan.space.missing_bytes} bytes.",
            system=plan.system,
            plan=plan,
            warnings=list(plan.warnings),
        )
    result = execute_download(
        plan,
        approval,
        cfg=cfg,
        run_blocking=run_blocking,
        emit=emit,
        cancel=cancel,
        systems=systems,
        allow_insecure_loopback=allow_insecure_loopback,
    )
    if result.status == "done":
        return finalize_download(
            plan,
            result,
            state_store=state_store,
            provenance=provenance,
            turn_id=turn_id,
            systems=systems,
        )
    _cleanup_result_artifacts(plan, result)
    if result.system is None:
        result.system = plan.system
    if result.plan is None:
        result.plan = plan
    return result


__all__ = [
    "DESCRIPTIVE_USER_AGENT",
    "check_space",
    "cleanup_staging_dirs",
    "cleanup_stale_partials",
    "discard_partial_downloads",
    "download",
    "download_rom_pipeline",
    "ensure_approval",
    "execute_download",
    "finalize_download",
    "nearest_existing_ancestor",
    "partial_base_path",
    "prepare_download",
]
