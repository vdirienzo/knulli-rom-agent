"""Safe archive inspection, extraction, disc grouping and M3U writing."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from core.models import DiscGroup, ExtractLimits, ExtractResult
from core.systems import SystemInfo, allowed_system_extensions
from tools.filesystem import DestinationExistsError, UnsafePathError
from utils.text import normalize, sanitize_filename, tokenize


class ArchiveError(Exception):
    """Base error for archive operations."""


class ArchiveUnsupported(ArchiveError):
    """Raised when an archive type or extractor is not supported."""


class ArchiveTooLarge(ArchiveError):
    """Raised when an archive or its contents exceed configured limits."""


class UnsafeArchive(ArchiveError):
    """Raised when an archive contains unsafe entries."""


_DISC_CORE = r"(?:disc|disk|cd)\s*(\d+)(?:\s+of\s+\d+)?"
_DISC_RE = re.compile(r"[\(\[]\s*" + _DISC_CORE + r"\s*[\)\]]", re.IGNORECASE)
_DISC_BARE_RE = re.compile(r"(?<![A-Za-z0-9])" + _DISC_CORE + r"(?![A-Za-z0-9])", re.IGNORECASE)
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_PRIMARY_DESCRIPTORS = (".cue", ".ccd", ".chd", ".pbp", ".gdi")


def find_seven_zip() -> str | None:
    """Return the resolved 7zr or 7z path, preferring 7zr."""
    for name in ("7zr", "7z"):
        found = shutil.which(name)
        if found:
            return str(Path(found).resolve())
    return None


def _binary_cwd(binary: str) -> str:
    return str(Path(binary).resolve().parent)


def _cancel_requested(cancel: Any) -> bool:
    if cancel is None:
        return False
    is_set = getattr(cancel, "is_set", None)
    if callable(is_set):
        return bool(is_set())
    return bool(cancel)


def _raise_cancelled() -> None:
    try:
        from core.worker import OperationCancelled

        raise OperationCancelled("operation cancelled")
    except ImportError:
        raise ArchiveError("operation cancelled")


def _project_root() -> Path:
    try:
        from core import PROJECT_ROOT

        return Path(PROJECT_ROOT)
    except Exception:
        return Path(__file__).resolve().parent.parent


def _load_systems_if_needed(systems: Mapping[str, SystemInfo] | None) -> Mapping[str, SystemInfo]:
    if systems is not None:
        return systems
    from core.systems import load_systems

    return load_systems()


def _system_info(system: str, systems: Mapping[str, SystemInfo] | None) -> SystemInfo:
    loaded = _load_systems_if_needed(systems)
    info = loaded.get(system)
    if info is None:
        raise ArchiveUnsupported(f"unknown system: {system}")
    return info


def _allowed_extensions(info: SystemInfo) -> set[str]:
    """Return extensions accepted for entries inside an extracted archive.

    Container extensions are valid outer files but never compatible inner
    content, so nested ZIP/7z files cannot be extracted as if they were ROMs.
    """
    allowed = allowed_system_extensions(info)
    for extension in getattr(info, "container_extensions", ()) or ():
        if isinstance(extension, str) and extension:
            allowed.discard(extension.lower().lstrip("."))
    return allowed


def _safe_member_path(name: str) -> str:
    if not isinstance(name, str) or not name:
        raise UnsafeArchive("empty archive entry name")
    if "\x00" in name or _CONTROL_RE.search(name):
        raise UnsafeArchive("archive entry contains control characters")
    if "\\" in name:
        raise UnsafeArchive("archive entry contains a backslash")
    if name.startswith("/") or re.match(r"^[A-Za-z]:", name):
        raise UnsafeArchive("archive entry is absolute")
    parts = name.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise UnsafeArchive("archive entry contains unsafe path segments")
    return "/".join(parts)


def _root_prefix_for(names: Sequence[str]) -> str:
    """Return a single common top-level directory prefix for file names, if any."""
    names = [name for name in names if name]
    if not names:
        return ""
    dirs = {name.split("/", 1)[0] for name in names if "/" in name}
    if len(dirs) != 1:
        return ""
    prefix = next(iter(dirs)) + "/"
    if all(name.startswith(prefix) for name in names):
        return prefix
    return ""


def _validate_limits(count: int, total_size: int, sizes: Sequence[tuple[int, int]], limits: ExtractLimits) -> None:
    if count > limits.max_entries:
        raise ArchiveTooLarge("archive has too many entries")
    total = 0
    for size, packed in sizes:
        if size < 0 or packed < 0:
            raise UnsafeArchive("archive entry has negative size")
        if size > limits.max_file_bytes:
            raise ArchiveTooLarge("archive entry exceeds maximum file size")
        if size > 0:
            if packed <= 0:
                raise ArchiveTooLarge("archive entry has an unsafe compression ratio")
            if size / packed > limits.max_ratio:
                raise ArchiveTooLarge("archive entry exceeds maximum compression ratio")
        total += size
        if total > limits.max_total_bytes:
            raise ArchiveTooLarge("archive exceeds maximum total size")
    if total_size > limits.max_total_bytes:
        raise ArchiveTooLarge("archive exceeds maximum total size")


def _zip_entries(archive: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
    result: list[zipfile.ZipInfo] = []
    seen: set[str] = set()
    for info in archive.infolist():
        if info.flag_bits & 0x5:
            raise UnsafeArchive("encrypted archive entries are not supported")
        mode = (info.external_attr >> 16) & 0o170000
        if mode == stat.S_IFLNK:
            raise UnsafeArchive("symlink archive entries are not supported")
        if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            raise ArchiveUnsupported("unsupported ZIP compression method")
        raw_name = info.filename
        is_dir = info.is_dir() or raw_name.endswith("/")
        candidate_name = raw_name[:-1] if is_dir and raw_name.endswith("/") else raw_name
        safe = _safe_member_path(candidate_name)
        if is_dir:
            continue
        if safe.casefold() in seen:
            raise UnsafeArchive("duplicate archive entry names are not supported")
        seen.add(safe.casefold())
        result.append(info)
    return result


def _check_zip_limits(entries: Sequence[zipfile.ZipInfo], limits: ExtractLimits) -> None:
    sizes = [(int(info.file_size), int(info.compress_size)) for info in entries]
    _validate_limits(len(entries), sum(s[0] for s in sizes), sizes, limits)


def _descriptor_references(content: bytes) -> list[str]:
    try:
        text = content.decode("utf-8", "replace")
    except Exception:
        return []
    refs: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(";"):
            continue
        upper = line.upper()
        if upper.startswith("REM ") or upper == "REM":
            continue
        if upper.startswith(("FILE ", "AUDIOFILE ", "FILE\t", "AUDIOFILE\t")):
            match = re.match(r'^(?:FILE|AUDIOFILE)\s+(?:"([^"]+)"|\'([^\']+)\'|(\S+))', line, re.IGNORECASE)
            if match:
                ref = next((group for group in match.groups() if group), None)
                if ref:
                    refs.append(ref)
            continue
        if upper.startswith("TRACK "):
            continue
        gdi = re.match(r'^\d+\s+\d+\s+\d+\s+\d+\s+(?:"([^"]+)"|(\S+))', line)
        if gdi:
            ref = gdi.group(1) or gdi.group(2)
            if ref:
                refs.append(ref)
            continue
        quoted = list(re.finditer(r'"([^"]+)"|\'([^\']+)\'', line))
        if quoted:
            for match in quoted:
                ref = match.group(1) or match.group(2)
                if ref:
                    refs.append(ref)
            continue
        for token in line.split():
            cleaned = token.strip("\"'")
            if "." not in cleaned or cleaned.startswith(("[", ";")):
                continue
            suffix = cleaned.rsplit(".", 1)[-1]
            if 1 <= len(suffix) <= 5 and suffix.isalnum():
                refs.append(cleaned)
    return refs


def _strip_disc_tags(stem: str) -> str:
    cleaned = _DISC_RE.sub(" ", stem)
    cleaned = _DISC_BARE_RE.sub(" ", cleaned)
    cleaned = re.sub(r"\(\s*\)|\[\s*\]", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ._-")
    return cleaned


def _base_stem(name: str) -> str:
    filename = name.replace("\\", "/").rsplit("/", 1)[-1]
    stem = filename.rsplit(".", 1)[0] if "." in filename else filename
    cleaned = _strip_disc_tags(stem)
    return cleaned.casefold() or stem.casefold()


def _is_compatible(name: str, allowed: set[str]) -> bool:
    filename = name.rsplit("/", 1)[-1]
    if filename.startswith("._") or filename.startswith("__MACOSX"):
        return False
    parts = name.split("/")
    if any(part == "__MACOSX" for part in parts):
        return False
    if filename.lower() in {"thumbs.db", "desktop.ini", ".ds_store"}:
        return False
    suffix = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    return bool(suffix) and suffix in allowed


def _prefer_score(names: Iterable[str], prefer: Any) -> float:
    if not prefer:
        return 0.0
    if isinstance(prefer, str):
        tokens = tokenize(prefer)
    else:
        tokens = []
        for item in prefer:
            tokens.extend(tokenize(str(item)))
    if not tokens:
        return 0.0
    text = normalize(" ".join(names))
    haystack = set(tokenize(text))
    matched = sum(1 for token in tokens if token in haystack)
    return matched / len(tokens)


def _select_entries(
    entries: Sequence[tuple[str, int]],
    allowed: set[str],
    *,
    descriptor_contents: Mapping[str, bytes] | None = None,
    prefer: Any = None,
) -> tuple[list[str], list[str]]:
    """Select compatible archive entries and return (flattened selected names, warnings)."""
    all_names = [name for name, _ in entries]
    lower_map = {name.casefold(): name for name in all_names}
    root_prefix = _root_prefix_for(all_names)

    def rel(name: str) -> str:
        return name[len(root_prefix):] if root_prefix and name.startswith(root_prefix) else name

    def resolve_reference(descriptor: str, ref: str) -> str | None:
        ref_clean = ref.replace("\\", "/").strip().strip("\"'")
        while ref_clean.startswith("./"):
            ref_clean = ref_clean[2:]
        if not ref_clean or ref_clean.startswith("/") or ".." in ref_clean.split("/"):
            return None
        directory = descriptor.rsplit("/", 1)[0] if "/" in descriptor else ""
        target = f"{directory}/{ref_clean}" if directory else ref_clean
        return lower_map.get(target.casefold())

    compatible = [name for name in all_names if _is_compatible(name, allowed)]
    if not compatible:
        raise ArchiveUnsupported("archive contains no compatible files")

    descriptor_paths = [
        name
        for name in compatible
        if name.rsplit(".", 1)[-1].lower() in {"cue", "ccd", "gdi"}
    ]
    attached: set[str] = set(compatible)
    for descriptor in descriptor_paths:
        content = (descriptor_contents or {}).get(descriptor)
        if content is None:
            continue
        for ref in _descriptor_references(content):
            actual = resolve_reference(descriptor, ref)
            if actual is not None:
                attached.add(actual)

    parent: dict[str, str] = {name: name for name in attached}

    def find(item: str) -> str:
        while parent[item] != item:
            parent[item] = parent[parent[item]]
            item = parent[item]
        return item

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for descriptor in descriptor_paths:
        if descriptor not in parent:
            continue
        content = (descriptor_contents or {}).get(descriptor)
        if content is None:
            continue
        for ref in _descriptor_references(content):
            actual = resolve_reference(descriptor, ref)
            if actual in parent:
                union(descriptor, actual)

    by_key: dict[tuple[str, str], str] = {}
    for name in sorted(attached):
        rel_name = rel(name)
        if "/" in rel_name:
            directory = rel_name.rsplit("/", 1)[0]
            directory_clean = _strip_disc_tags(directory)
            dkey = directory_clean.casefold() if directory_clean else ""
        else:
            dkey = ""
        key = (dkey, _base_stem(rel_name))
        if key in by_key:
            union(by_key[key], name)
        else:
            by_key[key] = name

    groups: dict[str, list[str]] = {}
    for name in attached:
        groups.setdefault(find(name), []).append(name)
    warnings: list[str] = []
    if len(groups) > 1:
        ranked = sorted(
            groups.values(),
            key=lambda g: (-_prefer_score([rel(n) for n in g], prefer), sorted(rel(n) for n in g)[0].casefold()),
        )
        chosen = ranked[0]
        warnings.append("multiple_games_selected")
    else:
        chosen = list(attached)
    selected = sorted({rel(name) for name in chosen}, key=str.casefold)
    return selected, warnings


def _content_getter_zip(archive: zipfile.ZipFile, by_rel: Mapping[str, str]) -> Callable[[str], bytes | None]:
    def get(rel_name: str) -> bytes | None:
        original = by_rel.get(rel_name)
        if original is None:
            return None
        try:
            with archive.open(original, "r") as handle:
                data = handle.read(65536)
            return data
        except Exception:
            return None

    return get


def _list_7z(binary: str, src: Path, runner: Any) -> list[tuple[str, int, int, dict[str, str]]]:
    args = [binary, "l", "-slt", str(src)]
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    try:
        if hasattr(runner, "run"):
            proc = runner.run(
                args,
                cwd=_binary_cwd(binary),
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
                shell=False,
            )
        else:
            proc = subprocess.run(
                args,
                cwd=_binary_cwd(binary),
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
                shell=False,
            )
        if proc.returncode != 0:
            raise ArchiveError("7z listing failed")
        output = proc.stdout or ""
    except ArchiveError:
        raise
    except Exception as exc:
        raise ArchiveError("7z listing failed") from exc
    entries: list[tuple[str, int, int, dict[str, str]]] = []
    blocks = re.split(r"\r?\n\r?\n+", output.strip())
    for block in blocks:
        fields: dict[str, str] = {}
        for line in block.splitlines():
            if " = " in line:
                key, value = line.split(" = ", 1)
                fields[key.strip()] = value.strip()
        if not fields:
            continue
        path_value = fields.get("Path", "").strip()
        if not path_value:
            continue
        type_value = fields.get("Type", "").strip().lower()
        if type_value in {
            "7z",
            "zip",
            "rar",
            "tar",
            "gzip",
            "bzip2",
            "xz",
            "cab",
            "iso",
            "udf",
            "wim",
            "ar",
            "cpio",
            "lzh",
            "z",
            "lzma",
        }:
            continue
        if type_value and type_value != "file":
            continue
        if "Physical Size" in fields and "Size" not in fields:
            continue
        try:
            size = int(fields.get("Size", "0") or 0)
        except ValueError as exc:
            raise UnsafeArchive("invalid 7z listing") from exc
        packed_raw = fields.get("Packed Size")
        if packed_raw is None or packed_raw == "":
            packed = size if size > 0 else 0
        else:
            try:
                packed = int(packed_raw)
            except ValueError as exc:
                raise UnsafeArchive("invalid 7z listing") from exc
            if packed <= 0 and size > 0:
                packed = size
        entries.append((path_value, size, packed, fields))
    return entries


def _validate_7z_entries(
    entries: Sequence[tuple[str, int, int, dict[str, str]]],
    limits: ExtractLimits,
) -> list[tuple[str, int]]:
    safe_names: list[str] = []
    sizes: list[tuple[int, int]] = []
    seen: set[str] = set()
    for raw_name, size, packed, fields in entries:
        safe = _safe_member_path(raw_name)
        attributes = fields.get("Attributes", "").strip()
        symlink_field = fields.get("Symbolic Link")
        if attributes.lower().startswith("l") or (symlink_field is not None and str(symlink_field).strip()):
            raise UnsafeArchive("symlink archive entries are not supported")
        encrypted = fields.get("Encrypted", "").strip().lower()
        if encrypted in ("+", "1", "true", "yes", "*"):
            raise UnsafeArchive("encrypted archive entries are not supported")
        if attributes.lower().startswith("d"):
            continue
        if safe.casefold() in seen:
            raise UnsafeArchive("duplicate archive entries are not supported")
        seen.add(safe.casefold())
        safe_names.append(safe)
        sizes.append((size, packed))
    _validate_limits(len(safe_names), sum(s[0] for s in sizes), sizes, limits)
    return list(zip(safe_names, [s[0] for s in sizes]))


def estimate_extract_bytes(
    src: str | os.PathLike[str],
    system: str,
    systems: Mapping[str, SystemInfo] | None,
    *,
    prefer: Any = None,
    limits: ExtractLimits,
    runner: Any = subprocess,
) -> int:
    """Estimate bytes that extracting compatible entries would produce."""
    info = _system_info(system, systems)
    path = Path(src)
    suffix = path.suffix.lower()
    if suffix == ".rar":
        raise ArchiveUnsupported("RAR archives are not supported")
    if info.keep_packed:
        return 0
    if suffix == ".zip":
        try:
            with zipfile.ZipFile(path, "r") as archive:
                infos = _zip_entries(archive)
                _check_zip_limits(infos, limits)
                names = [item.filename for item in infos]
                by_name = {item.filename: item for item in infos}
                allowed = _allowed_extensions(info)
                descriptor_contents: dict[str, bytes] = {}
                for name in names:
                    if _is_compatible(name, allowed) and name.rsplit(".", 1)[-1].lower() in {"cue", "ccd", "gdi"}:
                        try:
                            with archive.open(by_name[name], "r") as handle:
                                descriptor_contents[name] = handle.read(65536)
                        except Exception:
                            descriptor_contents[name] = b""
                selected, _ = _select_entries(
                    [(item.filename, int(item.file_size)) for item in infos],
                    allowed,
                    descriptor_contents=descriptor_contents,
                    prefer=prefer,
                )
                root_prefix = _root_prefix_for(names)
                total = 0
                for rel_name in selected:
                    original = rel_name if rel_name in by_name else None
                    if original is None and root_prefix:
                        candidate = root_prefix + rel_name
                        if candidate in by_name:
                            original = candidate
                    if original is not None:
                        total += int(by_name[original].file_size)
                return total
        except (zipfile.BadZipFile, OSError) as exc:
            raise ArchiveError("invalid ZIP archive") from exc
    if suffix == ".7z":
        try:
            archive_size = path.stat().st_size
        except OSError as exc:
            raise ArchiveError("7z archive not found") from exc
        if archive_size > limits.max_7z_mb * 1024 * 1024:
            raise ArchiveTooLarge("7z archive exceeds maximum compressed size")
        binary = find_seven_zip()
        if not binary:
            raise ArchiveUnsupported("no 7z or 7zr extractor available")
        raw_entries = _list_7z(binary, path, runner)
        entries = _validate_7z_entries(raw_entries, limits)
        allowed = _allowed_extensions(info)
        compatible = [(name, size) for name, size in entries if _is_compatible(name, allowed)]
        if not compatible:
            raise ArchiveUnsupported("archive contains no compatible files")
        return sum(size for _, size in compatible)
    return 0


def _descriptor_reference_map(names: Sequence[str], contents: Mapping[str, bytes]) -> dict[str, str]:
    lower_map = {name.casefold(): name for name in names}
    refs: dict[str, str] = {}
    for descriptor, content in contents.items():
        directory = descriptor.rsplit("/", 1)[0] if "/" in descriptor else ""
        for ref in _descriptor_references(content):
            clean = ref.replace("\\", "/").strip().strip("\"'")
            target = f"{directory}/{clean}" if directory else clean
            actual = lower_map.get(target.casefold())
            if actual:
                refs[descriptor] = actual
    return refs


def _safe_rmtree(root: Path) -> None:
    try:
        st = os.lstat(root)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return
    for dirpath, dirnames, filenames in os.walk(root, topdown=False, followlinks=False):
        base = Path(dirpath)
        for name in filenames:
            child = base / name
            try:
                os.lstat(child)
            except OSError:
                continue
            try:
                os.unlink(child)
            except OSError:
                pass
        for name in dirnames:
            child = base / name
            try:
                child_st = os.lstat(child)
            except OSError:
                continue
            try:
                if stat.S_ISLNK(child_st.st_mode):
                    os.unlink(child)
                else:
                    os.rmdir(child)
            except OSError:
                pass
    try:
        os.rmdir(root)
    except OSError:
        pass


def _write_extracted(dest: Path, data: bytes) -> None:
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(dest, flags, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)


def _extract_zip(
    path: Path,
    staging: Path,
    info: SystemInfo,
    limits: ExtractLimits,
    cancel: Any,
    prefer: Any,
) -> tuple[list[str], list[str], str | None]:
    try:
        archive = zipfile.ZipFile(path, "r")
    except (zipfile.BadZipFile, OSError) as exc:
        raise ArchiveError("invalid ZIP archive") from exc
    with archive:
        infos = _zip_entries(archive)
        _check_zip_limits(infos, limits)
        if _cancel_requested(cancel):
            _raise_cancelled()
        by_name = {item.filename: item for item in infos}
        allowed = _allowed_extensions(info)
        descriptor_contents: dict[str, bytes] = {}
        for item in infos:
            if _is_compatible(item.filename, allowed) and item.filename.rsplit(".", 1)[-1].lower() in {"cue", "ccd", "gdi"}:
                if _cancel_requested(cancel):
                    _raise_cancelled()
                try:
                    with archive.open(item, "r") as handle:
                        descriptor_contents[item.filename] = handle.read(65536)
                except (zipfile.BadZipFile, RuntimeError, NotImplementedError, EOFError, ValueError, zlib.error) as exc:
                    raise ArchiveError("invalid ZIP archive") from exc
        selected, warnings = _select_entries(
            [(item.filename, int(item.file_size)) for item in infos],
            allowed,
            descriptor_contents=descriptor_contents,
            prefer=prefer,
        )
        root_prefix = _root_prefix_for([item.filename for item in infos])
        rel_to_original: dict[str, str] = {}
        for item in infos:
            rel = item.filename[len(root_prefix):] if root_prefix and item.filename.startswith(root_prefix) else item.filename
            rel_to_original[rel] = item.filename
        written_total = 0
        for rel in selected:
            if _cancel_requested(cancel):
                _raise_cancelled()
            original = rel_to_original.get(rel)
            if original is None:
                raise UnsafeArchive("selected archive entry is missing")
            item = by_name[original]
            declared = int(item.file_size)
            if declared < 0:
                raise UnsafeArchive("archive entry has negative size")
            dest = staging.joinpath(*rel.split("/"))
            dest.parent.mkdir(parents=True, exist_ok=True)
            try:
                dest_real = os.path.realpath(dest)
                staging_real = os.path.realpath(staging)
                if os.path.commonpath([staging_real, dest_real]) != staging_real:
                    raise UnsafeArchive("archive entry escapes staging directory")
            except ValueError as exc:
                raise UnsafeArchive("archive entry escapes staging directory") from exc
            flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            try:
                fd = os.open(dest, flags, 0o600)
            except FileExistsError as exc:
                raise UnsafeArchive("duplicate archive entry destination") from exc
            written = 0
            try:
                with os.fdopen(fd, "wb") as out, archive.open(item, "r") as inp:
                    while True:
                        if _cancel_requested(cancel):
                            _raise_cancelled()
                        chunk = inp.read(65536)
                        if not chunk:
                            break
                        written += len(chunk)
                        if written > declared:
                            raise ArchiveTooLarge("extracted file exceeds listed size")
                        if written > limits.max_file_bytes:
                            raise ArchiveTooLarge("extracted archive entry exceeds maximum file size")
                        if written_total + written > limits.max_total_bytes:
                            raise ArchiveTooLarge("extracted archive exceeds maximum total size")
                        out.write(chunk)
                    out.flush()
                    try:
                        os.fsync(out.fileno())
                    except OSError:
                        pass
            except ArchiveError:
                raise
            except (zipfile.BadZipFile, RuntimeError, NotImplementedError, EOFError, ValueError, zlib.error) as exc:
                raise ArchiveError("invalid ZIP archive") from exc
            if written != declared:
                raise ArchiveError("short read from ZIP archive")
            written_total += written
        files = selected
        return files, warnings, (files[0] if len(files) == 1 else None)


def _run_7z_extract(
    binary: str,
    src: Path,
    staging: Path,
    cancel: Any,
    runner: Any,
) -> None:
    args = [binary, "x", "-y", "-bd", f"-o{staging}", "--", str(src)]
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    cwd = _binary_cwd(binary)
    try:
        popen_cls = getattr(runner, "Popen", subprocess.Popen)
        proc = popen_cls(
            args,
            cwd=cwd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            shell=False,
        )
    except Exception as exc:
        raise ArchiveError("failed to start 7z extractor") from exc
    try:
        while proc.poll() is None:
            if _cancel_requested(cancel):
                proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except Exception:
                    proc.kill()
                    try:
                        proc.wait(timeout=2.0)
                    except Exception:
                        pass
                _raise_cancelled()
            time.sleep(0.02)
        try:
            proc.communicate(timeout=2.0)
        except Exception:
            pass
        if proc.returncode != 0:
            raise ArchiveError("7z extraction failed")
    except BaseException:
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=2.0)
                except Exception:
                    pass
        raise


def _extract_7z(
    path: Path,
    staging: Path,
    info: SystemInfo,
    limits: ExtractLimits,
    cancel: Any,
    runner: Any,
    prefer: Any,
) -> tuple[list[str], list[str], str | None]:
    try:
        archive_size = path.stat().st_size
    except OSError as exc:
        raise ArchiveError("7z archive not found") from exc
    if archive_size > limits.max_7z_mb * 1024 * 1024:
        raise ArchiveTooLarge("7z archive exceeds maximum compressed size")
    binary = find_seven_zip()
    if not binary:
        raise ArchiveUnsupported("no 7z or 7zr extractor available")
    raw_entries = _list_7z(binary, path, runner)
    entries = _validate_7z_entries(raw_entries, limits)
    listed = dict(entries)
    _run_7z_extract(binary, path, staging, cancel, runner)
    extracted: list[tuple[str, int]] = []
    total = 0
    for dirpath, dirnames, filenames in os.walk(staging, topdown=True, followlinks=False):
        if _cancel_requested(cancel):
            _raise_cancelled()
        for name in list(dirnames):
            child = Path(dirpath) / name
            try:
                child_st = os.lstat(child)
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(child_st.st_mode):
                raise UnsafeArchive("symlink extracted from archive")
            if not stat.S_ISDIR(child_st.st_mode):
                raise UnsafeArchive("non-directory entry extracted from archive")
        for name in filenames:
            child = Path(dirpath) / name
            try:
                st = os.lstat(child)
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                raise UnsafeArchive("non-regular file extracted from archive")
            rel = child.relative_to(staging).as_posix()
            _safe_member_path(rel)
            if rel not in listed:
                raise UnsafeArchive("extractor produced an unlisted file")
            if st.st_size > listed[rel]:
                raise ArchiveTooLarge("extracted file exceeds listed size")
            total += int(st.st_size)
            if total > limits.max_total_bytes:
                raise ArchiveTooLarge("extracted archive exceeds maximum total size")
            extracted.append((rel, int(st.st_size)))
    if total > sum(listed.values()):
        raise ArchiveTooLarge("extracted archive exceeds listed total size")
    allowed = _allowed_extensions(info)
    descriptor_contents: dict[str, bytes] = {}
    for rel, _ in extracted:
        if _is_compatible(rel, allowed) and rel.rsplit(".", 1)[-1].lower() in {"cue", "ccd", "gdi"}:
            try:
                with open(staging.joinpath(*rel.split("/")), "rb") as handle:
                    descriptor_contents[rel] = handle.read(65536)
            except OSError:
                descriptor_contents[rel] = b""
    selected, warnings = _select_entries(extracted, allowed, descriptor_contents=descriptor_contents, prefer=prefer)
    root_prefix = _root_prefix_for([rel for rel, _ in extracted])
    rel_to_original: dict[str, str] = {}
    for rel, _ in extracted:
        flat = rel[len(root_prefix):] if root_prefix and rel.startswith(root_prefix) else rel
        rel_to_original[flat] = rel
    selected_originals: set[str] = set()
    for flat in selected:
        original = rel_to_original.get(flat)
        if original is None:
            raise ArchiveError("selected extracted entry is missing")
        selected_originals.add(original)
    for rel, _ in extracted:
        if rel not in selected_originals:
            try:
                os.unlink(staging.joinpath(*rel.split("/")))
            except OSError:
                pass
    for flat in selected:
        original = rel_to_original[flat]
        if original != flat:
            src_path = staging.joinpath(*original.split("/"))
            dst_path = staging.joinpath(*flat.split("/"))
            dst_path.parent.mkdir(parents=True, exist_ok=True)
            os.replace(src_path, dst_path)
    for dirpath, _dirnames, _filenames in os.walk(staging, topdown=False):
        if Path(dirpath) == staging:
            continue
        try:
            os.rmdir(dirpath)
        except OSError:
            pass
    primary = selected[0] if len(selected) == 1 else None
    return selected, warnings, primary


def _disc_groups_from_files(files: Sequence[str]) -> list[DiscGroup]:
    paths = [Path(name) for name in files]
    groups = group_disc_sets(paths)
    return groups


def _classify_result(files: Sequence[str], info: SystemInfo, warnings: list[str]) -> tuple[str, str | None, str | None]:
    if not files:
        raise ArchiveUnsupported("no compatible files extracted")
    primary_extensions = {"cue", "ccd", "chd", "pbp", "gdi"}

    def ext(name: str) -> str:
        return name.rsplit(".", 1)[-1].lower() if "." in name else ""

    if len(files) == 1:
        return "single", files[0], None
    primary_candidates = [name for name in files if ext(name) in primary_extensions]
    primary_sorted = sorted(
        primary_candidates,
        key=lambda name: (_disc_number(name) if _disc_number(name) is not None else 10**9, name.casefold()),
    )
    groups = group_disc_sets(primary_sorted)
    disc_candidates = []
    for group in groups:
        numbers = {_disc_number(str(disc)) for disc in group.discs}
        numbers.discard(None)
        if len(numbers) >= 2:
            disc_candidates.append((group, numbers))
    if disc_candidates:
        chosen_group, _numbers = sorted(
            disc_candidates,
            key=lambda item: (-len(item[1]), item[0].base_name.casefold()),
        )[0]
        for group, _nums in disc_candidates:
            if group.gaps:
                warnings.append(f"disc_gap:{group.base_name}")
        primary = str(chosen_group.discs[0]) if chosen_group.discs else primary_sorted[0]
        return "disc_set", primary, chosen_group.base_name
    if primary_candidates:
        primary = primary_sorted[0]
        return "game_dir", primary, _base_stem(primary)
    return "game_dir", files[0], _base_stem(files[0])


def extract_archive(
    src: str | os.PathLike[str],
    dest_dir: str | os.PathLike[str],
    system: str,
    systems: Mapping[str, SystemInfo] | None,
    *,
    prefer: Any = None,
    limits: ExtractLimits,
    cancel: Any = None,
    runner: Any = subprocess,
) -> ExtractResult:
    """Extract a supported archive safely into a private staging directory."""
    info = _system_info(system, systems)
    path = Path(src)
    if not path.is_file():
        raise ArchiveError("archive not found")
    suffix = path.suffix.lower()
    if suffix == ".rar":
        raise ArchiveUnsupported("RAR archives are not supported")
    if info.keep_packed:
        return ExtractResult(
            staging_dir=path.parent,
            files=[path.name],
            primary=path.name,
            kind="single",
            total_bytes=int(path.stat().st_size),
        )
    if suffix not in {".zip", ".7z"}:
        if suffix.lstrip(".") in allowed_system_extensions(info):
            return ExtractResult(
                staging_dir=path.parent,
                files=[path.name],
                primary=path.name,
                kind="single",
                total_bytes=int(path.stat().st_size),
            )
        raise ArchiveUnsupported("unsupported archive type")
    if suffix == ".zip":
        with open(path, "rb") as handle:
            if not handle.read(4).startswith(b"PK\x03\x04"):
                raise ArchiveError("invalid ZIP magic")
    else:
        with open(path, "rb") as handle:
            if not handle.read(6).startswith(b"7z\xbc\xaf\x27\x1c"):
                raise ArchiveError("invalid 7z magic")
    if _cancel_requested(cancel):
        _raise_cancelled()
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    if dest.is_symlink():
        raise UnsafePathError("destination directory must not be a symlink")
    staging = Path(tempfile.mkdtemp(prefix=".knulli-staging-", dir=dest))
    try:
        if suffix == ".zip":
            files, warnings, primary = _extract_zip(path, staging, info, limits, cancel, prefer)
        else:
            files, warnings, primary = _extract_7z(path, staging, info, limits, cancel, runner, prefer)
        kind, primary_out, _group_base = _classify_result(files, info, warnings)
        if primary_out is not None:
            primary = primary_out
        total_bytes = 0
        for name in files:
            candidate = staging.joinpath(*name.split("/"))
            try:
                st = os.lstat(candidate)
            except OSError as exc:
                raise ArchiveError("extracted file is missing") from exc
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                raise UnsafeArchive("extracted file is not regular")
            total_bytes += int(st.st_size)
        return ExtractResult(
            staging_dir=staging,
            files=files,
            primary=primary,
            kind=kind,
            total_bytes=total_bytes,
            warnings=warnings,
        )
    except BaseException:
        _safe_rmtree(staging)
        raise


def disc_base_name(filename: str) -> str | None:
    """Return a game base name without disc tag or extension, or None if untagged."""
    raw = str(filename).replace("\\", "/").rsplit("/", 1)[-1]
    stem = raw.rsplit(".", 1)[0] if "." in raw else raw
    if not (_DISC_RE.search(stem) or _DISC_BARE_RE.search(stem)):
        return None
    cleaned = _strip_disc_tags(stem)
    return cleaned or None


def _disc_number(filename: str) -> int | None:
    raw = str(filename).replace("\\", "/").rsplit("/", 1)[-1]
    stem = raw.rsplit(".", 1)[0] if "." in raw else raw
    match = _DISC_RE.search(stem) or _DISC_BARE_RE.search(stem)
    if not match:
        return None
    try:
        return int(match.group(1))
    except (TypeError, ValueError):
        return None


def group_disc_sets(paths: Iterable[str | os.PathLike[str]]) -> list[DiscGroup]:
    """Group tagged disc files by base name and sort them numerically."""
    buckets: dict[str, list[Path]] = {}
    display: dict[str, str] = {}
    for item in paths:
        path = Path(item)
        base = disc_base_name(path.name)
        if base is None:
            continue
        key = base.casefold()
        buckets.setdefault(key, []).append(path)
        display.setdefault(key, base)
    groups: list[DiscGroup] = []
    for key in sorted(buckets):
        items = buckets[key]
        items_sorted = sorted(
            items,
            key=lambda p: (_disc_number(p.name) if _disc_number(p.name) is not None else 10**9, p.name.casefold()),
        )
        numbers = sorted({n for n in (_disc_number(p.name) for p in items_sorted) if n is not None})
        gaps: list[int] = []
        if numbers:
            for number in range(1, max(numbers) + 1):
                if number not in numbers:
                    gaps.append(number)
        groups.append(DiscGroup(base_name=display[key], discs=items_sorted, gaps=gaps))
    return groups


def _primary_descriptor(path: Path) -> bool:
    return path.suffix.lower() in _PRIMARY_DESCRIPTORS


def write_m3u(
    m3u_dir: str | os.PathLike[str],
    base_name: str,
    disc_paths: Sequence[str | os.PathLike[str]],
    *,
    overwrite: bool = False,
) -> Path:
    """Write a relative POSIX M3U playlist without silently overwriting."""
    if not isinstance(base_name, str) or not base_name.strip():
        raise UnsafePathError("playlist base name is empty")
    directory = Path(m3u_dir)
    directory.mkdir(parents=True, exist_ok=True)
    directory_real = Path(os.path.realpath(directory))
    if not directory_real.is_dir():
        raise UnsafePathError("playlist directory is invalid")
    base_text = base_name.strip()
    if base_text.lower().endswith(".m3u"):
        base_text = base_text[:-4]
    if not base_text.strip():
        raise UnsafePathError("playlist base name is empty")
    try:
        safe_base = sanitize_filename(f"{base_text}.m3u")
    except Exception as exc:
        raise UnsafePathError("playlist name is unsafe") from exc
    if not safe_base.lower().endswith(".m3u"):
        safe_base = sanitize_filename(f"{safe_base}.m3u")
    if "/" in safe_base or "\\" in safe_base or safe_base in ("", ".", ".."):
        raise UnsafePathError("playlist name is unsafe")
    target = directory_real / safe_base
    if Path(os.path.abspath(target)).parent != directory_real:
        raise UnsafePathError("playlist path escapes directory")
    existing: Path | None = None
    try:
        for entry in directory_real.iterdir():
            if entry.name.casefold() == safe_base.casefold():
                existing = entry
                break
    except FileNotFoundError:
        existing = None
    if existing is not None and not overwrite:
        raise DestinationExistsError("playlist already exists")
    paths: list[Path] = []
    for raw in disc_paths:
        raw_path = Path(raw)
        if not _primary_descriptor(raw_path):
            continue
        candidate = raw_path if raw_path.is_absolute() else directory_real / raw_path
        resolved = Path(os.path.realpath(candidate))
        try:
            contained = os.path.commonpath([str(directory_real), str(resolved)]) == str(directory_real)
        except ValueError as exc:
            raise UnsafePathError("disc path is outside playlist directory") from exc
        if not contained:
            raise UnsafePathError("disc path is outside playlist directory")
        rel = os.path.relpath(str(resolved), str(directory_real))
        if rel == ".." or rel.startswith(".." + os.sep) or os.path.isabs(rel):
            raise UnsafePathError("disc path is outside playlist directory")
        rel_path = Path(rel.replace(os.sep, "/"))
        if rel_path.parts and rel_path.parts[0] == "..":
            raise UnsafePathError("disc path is outside playlist directory")
        paths.append(rel_path)
    if not paths:
        raise ArchiveUnsupported("no primary disc descriptors for playlist")
    paths.sort(
        key=lambda p: (
            _disc_number(p.name) if _disc_number(p.name) is not None else 10**9,
            p.as_posix().casefold(),
        )
    )
    content = "".join(f"{p.as_posix()}\n" for p in paths).encode("utf-8")
    if overwrite:
        tmp = directory_real / f".{safe_base}.{os.getpid()}.tmp"
        counter = 2
        while tmp.exists() or tmp.is_symlink():
            tmp = directory_real / f".{safe_base}.{os.getpid()}.{counter}.tmp"
            counter += 1
        try:
            fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, target)
            if existing is not None and existing.name != safe_base:
                try:
                    if existing.is_dir() and not existing.is_symlink():
                        pass
                    else:
                        os.unlink(existing)
                except OSError:
                    pass
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    else:
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        try:
            fd = os.open(target, flags, 0o600)
        except FileExistsError as exc:
            raise DestinationExistsError("playlist already exists") from exc
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
    return target


def cleanup_staging_dirs(dirs: Iterable[str | os.PathLike[str]], max_age_s: float, prefix: str = ".knulli-staging-") -> int:
    """Remove stale staging directories and orphan .bak files without following symlinks."""
    now = time.time()
    removed = 0
    seen: set[str] = set()
    for raw_dir in dirs:
        directory = Path(raw_dir)
        key = os.path.abspath(os.fspath(directory))
        if key in seen:
            continue
        seen.add(key)
        try:
            dir_st = os.lstat(directory)
        except OSError:
            continue
        if stat.S_ISLNK(dir_st.st_mode) or not stat.S_ISDIR(dir_st.st_mode):
            continue
        try:
            entries = list(os.scandir(directory))
        except OSError:
            continue
        for entry in entries:
            name = entry.name
            is_staging = name.startswith(prefix)
            is_bak = name.startswith(".") and name.endswith(".bak")
            if not is_staging and not is_bak:
                continue
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISLNK(st.st_mode):
                continue
            age = now - st.st_mtime
            if age <= max_age_s:
                continue
            mode = st.st_mode
            if is_staging and stat.S_ISDIR(mode):
                _safe_rmtree(Path(entry.path))
                removed += 1
            elif is_bak and stat.S_ISREG(mode):
                try:
                    os.unlink(entry.path)
                    removed += 1
                except OSError:
                    pass
    return removed
