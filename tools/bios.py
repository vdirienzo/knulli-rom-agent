"""Read-only BIOS checks driven by the curated KNULLI manifest."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import zipfile
from pathlib import Path
from typing import Any, Mapping

from core.models import BiosStatus
from core.systems import SystemInfo

_UNSAFE_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_MD5_RE = re.compile(r"^[0-9a-fA-F]{32}$")


def _project_root() -> Path:
    try:
        from core import PROJECT_ROOT

        return Path(PROJECT_ROOT)
    except Exception:
        return Path(__file__).resolve().parent.parent


def load_bios_requirements(path: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    """Load and validate the curated BIOS requirements manifest."""
    manifest_path = Path(path) if path is not None else _project_root() / "data" / "bios_requirements.json"
    with open(manifest_path, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        raise ValueError("invalid BIOS requirements manifest")
    systems = data.get("systems")
    if not isinstance(systems, dict):
        raise ValueError("invalid BIOS requirements systems map")
    for name, entries in systems.items():
        if not isinstance(name, str) or not isinstance(entries, list):
            raise ValueError("invalid BIOS requirements entry")
        for entry in entries:
            if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
                raise ValueError("invalid BIOS requirement item")
    return data


def _safe_relative_path(value: str) -> Path | None:
    if not isinstance(value, str) or not value or "\x00" in value or _UNSAFE_RE.search(value):
        return None
    if value.startswith("/") or value.startswith("\\") or re.match(r"^[A-Za-z]:", value):
        return None
    normalized = value.replace("\\", "/")
    if "\\" in value:
        return None
    parts = normalized.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    if any(":" in part for part in parts):
        return None
    return Path(*parts)


def _safe_member_name(value: object) -> str | None:
    if not isinstance(value, str) or not value or "\x00" in value or _UNSAFE_RE.search(value):
        return None
    if value.startswith("/") or value.startswith("\\") or re.match(r"^[A-Za-z]:", value):
        return None
    if "\\" in value:
        return None
    parts = value.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    return value


def _is_regular_nonempty(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and st.st_size > 0


def _md5_file(path: Path) -> str | None:
    try:
        try:
            digest = hashlib.md5(usedforsecurity=False)  # type: ignore[call-arg]
        except TypeError:
            digest = hashlib.md5()
        with open(path, "rb") as handle:
            while True:
                chunk = handle.read(65536)
                if not chunk:
                    break
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def _zip_member_info(path: Path, member: str) -> tuple[bool, bytes | None]:
    try:
        with zipfile.ZipFile(path, "r") as archive:
            for info in archive.infolist():
                if info.filename == member:
                    if info.is_dir() or info.file_size <= 0:
                        return False, None
                    data = archive.read(info)
                    return len(data) > 0, data
    except Exception:
        return False, None
    return False, None


def check_bios(
    system: str,
    systems: Mapping[str, SystemInfo],
    bios_root: str | os.PathLike[str] = "/userdata/bios",
    requirements: Mapping[str, Any] | None = None,
) -> BiosStatus:
    """Check BIOS requirements for a system without ever raising or writing."""
    required_flag = False
    try:
        info = systems.get(system)
        if info is None or not info.bios_required:
            return BiosStatus(system=system, bios_required=False, ok=True)
        required_flag = True
        bios_system = info.bios_system or system
        if requirements is None:
            manifest = load_bios_requirements()
        elif isinstance(requirements, Mapping) and "systems" in requirements:
            manifest = requirements
        else:
            manifest = {"systems": requirements}
        systems_map = manifest.get("systems", {}) if isinstance(manifest, Mapping) else {}
        if not isinstance(systems_map, Mapping):
            systems_map = {}
        entries = systems_map.get(bios_system, [])
        if not isinstance(entries, (list, tuple)):
            entries = []
        if not entries:
            return BiosStatus(system=system, bios_required=True, ok=True, warnings=["no_requirements"])
        root = Path(bios_root)
        try:
            root_real = os.path.realpath(root)
        except OSError:
            root_real = os.fspath(root)
        required: list[str] = []
        present: list[str] = []
        missing: list[str] = []
        warnings: list[str] = []
        for entry in entries:
            if not isinstance(entry, Mapping):
                warnings.append("invalid_requirement_entry")
                continue
            rel_value = entry.get("path", "")
            rel = _safe_relative_path(rel_value)
            if rel is None:
                label_raw = str(rel_value)
                warnings.append(f"unsafe_requirement:{label_raw}")
                if label_raw not in required:
                    required.append(label_raw)
                if label_raw not in missing:
                    missing.append(label_raw)
                continue
            label = rel.as_posix()
            if label not in required:
                required.append(label)
            candidate = root.joinpath(*rel.parts)
            try:
                candidate_real = os.path.realpath(candidate)
                if os.path.commonpath([root_real, candidate_real]) != root_real:
                    warnings.append(f"path_escape:{label}")
                    if label not in missing:
                        missing.append(label)
                    continue
            except (OSError, ValueError):
                if label not in missing:
                    missing.append(label)
                continue
            member_raw = entry.get("member")
            member: str | None = None
            if member_raw is not None:
                member = _safe_member_name(member_raw)
                if member is None:
                    warnings.append(f"unsafe_member:{label}")
                    if label not in missing:
                        missing.append(label)
                    continue
            exists = _is_regular_nonempty(candidate)
            data_for_hash: bytes | None = None
            if exists and member is not None:
                exists, data_for_hash = _zip_member_info(candidate, member)
            if not exists:
                if label not in missing:
                    missing.append(label)
                continue
            if label not in present:
                present.append(label)
            expected_md5 = entry.get("md5")
            if isinstance(expected_md5, str) and _MD5_RE.match(expected_md5.strip()):
                if data_for_hash is not None:
                    try:
                        actual_md5 = hashlib.md5(data_for_hash, usedforsecurity=False).hexdigest()
                    except TypeError:
                        actual_md5 = hashlib.md5(data_for_hash).hexdigest()
                else:
                    actual_md5 = _md5_file(candidate)
                if actual_md5 is not None and actual_md5.lower() != expected_md5.strip().lower():
                    warnings.append(f"md5_mismatch:{label}")
        return BiosStatus(
            system=system,
            bios_required=True,
            ok=not missing,
            required=required,
            present=present,
            missing=missing,
            warnings=warnings,
        )
    except Exception:
        return BiosStatus(
            system=system,
            bios_required=required_flag,
            ok=True,
            warnings=["bios_check_error"],
        )
