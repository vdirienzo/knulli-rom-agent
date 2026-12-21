"""Filesystem helpers for safe ROM paths, validation and atomic moves."""

from __future__ import annotations

import hashlib
import os
import re
import stat
import unicodedata
from pathlib import Path
from typing import Iterable, Mapping, Sequence

from core.models import ValidationResult
from core.systems import SystemInfo
from utils.text import sanitize_filename


class UnsafePathError(ValueError):
    """Raised when a path is outside the allowed roots or unsafe."""


class DestinationExistsError(FileExistsError):
    """Raised when a destination already exists and overwriting is disabled."""


_SYSTEM_RE = re.compile(r"^[a-z0-9_]+$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u061c\u00ad\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]")
_INVALID_NAME_CHARS = frozenset('<>:"|?*')
_WINDOWS_RESERVED = {
    "con",
    "prn",
    "aux",
    "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}


def _has_controls(value: str) -> bool:
    if _CONTROL_RE.search(value):
        return True
    return any(unicodedata.category(ch) in ("Cc", "Cf", "Cs", "Zl", "Zp") for ch in value)


def _validate_component(value: str, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise UnsafePathError(f"{label} must be a non-empty string")
    if "\x00" in value or _has_controls(value):
        raise UnsafePathError(f"{label} contains control characters")
    normalized = unicodedata.normalize("NFKC", value)
    if normalized != value:
        raise UnsafePathError(f"{label} must be NFKC-normalized")
    if ".." in value:
        raise UnsafePathError(f"{label} contains path traversal")
    if "/" in value or "\\" in value:
        raise UnsafePathError(f"{label} contains path separators")
    if re.match(r"^[A-Za-z]:", value):
        raise UnsafePathError(f"{label} contains a drive prefix")
    if value.startswith("/") or value.startswith("\\"):
        raise UnsafePathError(f"{label} must be relative")
    if any(ch in _INVALID_NAME_CHARS for ch in value):
        raise UnsafePathError(f"{label} contains forbidden characters")
    stem = value.split(".", 1)[0].strip(" ").rstrip(":").casefold()
    if stem in _WINDOWS_RESERVED:
        raise UnsafePathError(f"{label} is a reserved Windows name")
    if value.endswith(".") or value.endswith(" ") or value.startswith(" ") or value.startswith("."):
        raise UnsafePathError(f"{label} has leading or trailing spaces or dots")
    if len(value.encode("utf-8")) > 255:
        raise UnsafePathError(f"{label} is longer than 255 UTF-8 bytes")
    return value


def _real(path: Path) -> str:
    return os.path.realpath(os.fspath(path))


def _is_within(base: str, target: str) -> bool:
    try:
        return os.path.commonpath([base, target]) == base
    except ValueError:
        return False


def _check_no_symlink_components(root: Path, parts: Sequence[str]) -> None:
    """Reject symlinks (and non-directory parents) below root for the given parts."""
    current = Path(os.path.abspath(os.fspath(root)))
    for index, part in enumerate(parts):
        current = current / part
        try:
            st = os.lstat(current)
        except FileNotFoundError:
            continue
        except OSError:
            continue
        if stat.S_ISLNK(st.st_mode):
            raise UnsafePathError(f"symlink component rejected: {current}")
        if index < len(parts) - 1 and not stat.S_ISDIR(st.st_mode):
            raise UnsafePathError(f"non-directory path component rejected: {current}")


def resolve_rom_path(roms_root: str | os.PathLike[str], system: str, filename: str) -> Path:
    """Return a validated target path inside roms_root/<system>/filename."""
    root = Path(roms_root)
    if not isinstance(system, str) or not _SYSTEM_RE.match(system):
        raise UnsafePathError("invalid system name")
    _validate_component(filename, "filename")
    if not root.is_absolute():
        raise UnsafePathError("roms_root must be an absolute path")
    base = _real(root)
    system_dir = os.path.realpath(os.path.join(base, system))
    if not _is_within(base, system_dir):
        raise UnsafePathError("system directory escapes roms_root")
    target = os.path.realpath(os.path.join(system_dir, filename))
    if not _is_within(base, target) or not _is_within(system_dir, target):
        raise UnsafePathError("target path escapes roms_root")
    if root.exists():
        _check_no_symlink_components(root, [system, filename])
    return Path(target)


def find_existing(dest_dir: str | os.PathLike[str], filename: str) -> str | None:
    """Find an existing entry matching filename case-insensitively."""
    directory = Path(dest_dir)
    try:
        entries = list(directory.iterdir())
    except FileNotFoundError:
        return None
    except OSError:
        return None
    folded = filename.casefold()
    for entry in entries:
        if entry.name.casefold() == folded:
            return entry.name
    return None


def _split_name(filename: str) -> tuple[str, str]:
    path = Path(filename)
    suffix = path.suffix
    if suffix and filename.endswith(suffix):
        return filename[: -len(suffix)], suffix
    return filename, ""


def _truncate_utf8(text: str, max_bytes: int) -> str:
    if max_bytes <= 0:
        return ""
    used = 0
    chars: list[str] = []
    for ch in text:
        size = len(ch.encode("utf-8"))
        if used + size > max_bytes:
            break
        chars.append(ch)
        used += size
    return "".join(chars)


def next_available_name(dest_dir: str | os.PathLike[str], filename: str) -> str:
    """Return filename or a deterministic numeric-suffix variant if it exists."""
    safe = sanitize_filename(filename)
    if find_existing(dest_dir, safe) is None:
        return safe
    stem, suffix = _split_name(safe)
    counter = 2
    while True:
        tail = f" ({counter}){suffix}"
        candidate = f"{stem}{tail}"
        if len(candidate.encode("utf-8")) > 255:
            budget = 255 - len(tail.encode("utf-8"))
            if budget > 0:
                truncated_stem = _truncate_utf8(stem, budget).rstrip(" .")
                candidate = f"{truncated_stem}{tail}" if truncated_stem else ""
            else:
                candidate = ""
            if not candidate or len(candidate.encode("utf-8")) > 255:
                fallback = _truncate_utf8(f"{safe}{tail}", 255).rstrip(" .")
                candidate = fallback or _truncate_utf8(f"file{tail}", 255)
        if find_existing(dest_dir, candidate) is None:
            return candidate
        counter += 1


def ensure_system_dir(
    roms_root: str | os.PathLike[str],
    system: str,
    known_systems: Mapping[str, SystemInfo] | Iterable[str],
) -> Path:
    """Create and validate roms_root/<system> for a known system."""
    if not isinstance(system, str) or not _SYSTEM_RE.match(system):
        raise UnsafePathError("invalid system name")
    names = set(known_systems.keys()) if isinstance(known_systems, Mapping) else set(known_systems)
    if system not in names:
        raise UnsafePathError(f"unknown system: {system}")
    root = Path(roms_root)
    if not root.is_absolute():
        raise UnsafePathError("roms_root must be an absolute path")
    base = Path(_real(root))
    target = base / system
    if not _is_within(str(base), _real(target)):
        raise UnsafePathError("system directory escapes roms_root")
    base.mkdir(parents=True, exist_ok=True)
    _check_no_symlink_components(root, [system])
    target.mkdir(exist_ok=True)
    _check_no_symlink_components(root, [system])
    real_target = Path(_real(target))
    if not _is_within(str(base), str(real_target)):
        raise UnsafePathError("system directory escapes roms_root after creation")
    return real_target


def validate_local_source(path: str | os.PathLike[str]) -> Path:
    """Validate that a local source is an existing regular file and not a symlink."""
    try:
        raw = os.fsdecode(os.fspath(path))
    except TypeError as exc:
        raise UnsafePathError("local source path is invalid") from exc
    if not raw or "\x00" in raw or _has_controls(raw):
        raise UnsafePathError("local source contains control characters")
    candidate = Path(raw)
    try:
        st = os.lstat(candidate)
    except (OSError, ValueError) as exc:
        raise UnsafePathError("local source is not accessible") from exc
    if stat.S_ISLNK(st.st_mode):
        raise UnsafePathError("local source must not be a symlink")
    if not stat.S_ISREG(st.st_mode):
        raise UnsafePathError("local source must be a regular file")
    return candidate


def _hash_file(path: Path, algorithm: str) -> str:
    if algorithm == "md5":
        try:
            digest = hashlib.md5(usedforsecurity=False)  # type: ignore[call-arg]
        except TypeError:
            digest = hashlib.md5()
    elif algorithm == "sha1":
        try:
            digest = hashlib.sha1(usedforsecurity=False)  # type: ignore[call-arg]
        except TypeError:
            digest = hashlib.sha1()
    else:
        digest = hashlib.new(algorithm)
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(65536)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _sniff_format(path: Path) -> str | None:
    try:
        with open(path, "rb") as handle:
            head = handle.read(8)
    except OSError:
        return None
    if head.startswith(b"PK\x03\x04") or head.startswith(b"PK\x05\x06"):
        return "zip"
    if head.startswith(b"7z\xbc\xaf\x27\x1c"):
        return "7z"
    return None


def _allowed_extensions(system: str, systems: Mapping[str, SystemInfo] | None) -> set[str] | None:
    if systems is None:
        try:
            from core.systems import load_systems

            systems = load_systems()
        except Exception:
            return None
    info = systems.get(system)
    if info is None:
        return None
    allowed = set(info.extensions)
    allowed.update(info.container_extensions)
    allowed.update(info.playlist_extensions)
    allowed.update(info.disc_descriptor_extensions)
    allowed.update(info.companion_extensions)
    return allowed


def validate_rom_file(
    path: str | os.PathLike[str],
    system: str,
    expected_size: int | None = None,
    systems: Mapping[str, SystemInfo] | None = None,
    expected_md5: str | None = None,
    expected_sha1: str | None = None,
) -> ValidationResult:
    """Validate a downloaded or local ROM file against canonical expectations."""
    errors: list[str] = []
    warnings: list[str] = []
    candidate = Path(path)
    try:
        st = os.lstat(candidate)
    except (OSError, ValueError):
        return ValidationResult(ok=False, size_bytes=0, errors=["file_not_found"])
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return ValidationResult(ok=False, size_bytes=0, errors=["not_regular_file"])
    size_bytes = int(st.st_size)
    if size_bytes <= 0:
        errors.append("empty_file")
    if expected_size is not None and size_bytes != int(expected_size):
        errors.append("size_mismatch")
    suffix = candidate.suffix.lower().lstrip(".")
    allowed = _allowed_extensions(system, systems)
    needs_confirmation = False
    if allowed is None:
        errors.append("unknown_system")
    elif suffix not in allowed:
        needs_confirmation = True
        warnings.append("unknown_extension")
    md5_ok: bool | None = None
    sha1_ok: bool | None = None
    if expected_md5:
        actual = _hash_file(candidate, "md5")
        md5_ok = actual.lower() == str(expected_md5).strip().lower()
        if not md5_ok:
            errors.append("md5_mismatch")
    if expected_sha1:
        actual = _hash_file(candidate, "sha1")
        sha1_ok = actual.lower() == str(expected_sha1).strip().lower()
        if not sha1_ok:
            errors.append("sha1_mismatch")
    detected = _sniff_format(candidate)
    fmt = detected or (suffix if suffix else None)
    return ValidationResult(
        ok=not errors,
        size_bytes=size_bytes,
        format=fmt,
        errors=errors,
        warnings=warnings,
        md5_ok=md5_ok,
        sha1_ok=sha1_ok,
        needs_confirmation=needs_confirmation,
    )


def _reserve_marker(path: Path) -> None:
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags, 0o600)
    try:
        os.close(fd)
    except OSError:
        pass


def _remove_quiet(path: Path) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    except OSError:
        pass


def _copy_with_fsync(src: Path, dst: Path) -> None:
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(dst, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as out, open(src, "rb") as inp:
            while True:
                chunk = inp.read(65536)
                if not chunk:
                    break
                out.write(chunk)
            out.flush()
            os.fsync(out.fileno())
    except BaseException:
        _remove_quiet(dst)
        raise


def _backup_existing(dest_dir: Path, existing_name: str, op_id: str) -> Path:
    suffix = f".{existing_name}.{op_id or 'op'}.bak"
    backup = dest_dir / suffix
    counter = 2
    while backup.exists() or backup.is_symlink():
        backup = dest_dir / f".{existing_name}.{op_id or 'op'}.{counter}.bak"
        counter += 1
    os.replace(dest_dir / existing_name, backup)
    return backup


def move_into_roms(
    src: str | os.PathLike[str],
    dest_dir: str | os.PathLike[str],
    filename: str,
    overwrite: bool = False,
    *,
    op_id: str = "",
) -> Path:
    """Move a validated file into dest_dir without silent overwrite."""
    source = validate_local_source(src)
    safe_name = sanitize_filename(filename)
    directory = Path(dest_dir)
    if not directory.is_absolute():
        raise UnsafePathError("dest_dir must be an absolute path")
    if directory.is_symlink():
        raise UnsafePathError("dest_dir must be a real directory")
    directory.mkdir(parents=True, exist_ok=True)
    if directory.is_symlink() or not directory.is_dir():
        raise UnsafePathError("dest_dir must be a real directory")
    directory = Path(_real(directory))

    backup: Path | None = None
    backup_original: Path | None = None
    marker: Path | None = None
    part: Path | None = None
    final_path: Path | None = None
    reserved_final = False
    try:
        existing_name = find_existing(directory, safe_name)
        if existing_name is not None and overwrite:
            backup_original = directory / existing_name
            backup = _backup_existing(directory, existing_name, op_id)
            candidate_name = safe_name
        elif existing_name is not None:
            candidate_name = next_available_name(directory, safe_name)
        else:
            candidate_name = safe_name
        # Reserve the final name atomically, retrying a suffix if another writer won.
        while True:
            final_path = directory / candidate_name
            if final_path.parent != directory or not _is_within(str(directory), _real(final_path)):
                raise UnsafePathError("destination escapes dest_dir")
            try:
                _reserve_marker(final_path)
                marker = final_path
                reserved_final = True
                break
            except FileExistsError:
                if overwrite:
                    if backup is None:
                        existing_now = find_existing(directory, candidate_name)
                        if existing_now is None:
                            continue
                        backup_original = directory / existing_now
                        backup = _backup_existing(directory, existing_now, op_id)
                        continue
                    raise DestinationExistsError("destination already exists")
                candidate_name = next_available_name(directory, safe_name)
        same_fs = False
        try:
            same_fs = os.stat(source).st_dev == os.stat(directory).st_dev
        except OSError:
            same_fs = False
        if same_fs:
            os.replace(source, final_path)
        else:
            part = directory / f".{candidate_name}.{op_id or 'op'}.part"
            counter = 2
            while part.exists() or part.is_symlink():
                part = directory / f".{candidate_name}.{op_id or 'op'}.{counter}.part"
                counter += 1
            _copy_with_fsync(source, part)
            os.replace(part, final_path)
            part = None
            _remove_quiet(source)
        marker = None
        if backup is not None:
            _remove_quiet(backup)
            backup = None
        return final_path
    except BaseException:
        if reserved_final and final_path is not None:
            _remove_quiet(final_path)
        if part is not None:
            _remove_quiet(part)
        if backup is not None and backup.exists():
            restore_target = backup_original if backup_original is not None else directory / safe_name
            try:
                os.replace(backup, restore_target)
            except OSError:
                pass
        raise
