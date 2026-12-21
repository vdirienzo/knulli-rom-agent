"""Loading, validation and lookup of KNULLI system metadata.

The canonical system list lives in ``data/systems.json`` and mirrors the
official KNULLI ``es_systems.cfg`` names and extensions. This module validates
the JSON document strictly and exposes immutable-by-convention ``SystemInfo``
records plus a tolerant name/alias resolver.
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any


SYSTEMS_SCHEMA_VERSION = 1

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_+-]*$")
_EXT_RE = re.compile(r"^[a-z0-9][a-z0-9_+-]*$")

_CONTAINER_EXTENSIONS = frozenset({"zip", "7z"})
_PLAYLIST_EXTENSIONS = frozenset({"m3u"})
_DISC_DESCRIPTOR_EXTENSIONS = frozenset({"cue", "ccd", "chd", "pbp", "gdi"})
_COMPANION_EXTENSIONS = frozenset({"bin", "img", "sub", "raw"})
_DISC_IMAGE_EXTENSIONS = frozenset({"iso", "chd", "cdi"})
_STANDARD_COMPANIONS = ("bin", "img", "sub", "raw")

_ENTRY_FIELDS = (
    "name",
    "aliases",
    "extensions",
    "container_extensions",
    "playlist_extensions",
    "disc_descriptor_extensions",
    "companion_extensions",
    "keep_packed",
    "downloadable",
    "disc_support",
    "bios_required",
    "bios_system",
)

_EXTENSION_LIST_FIELDS = (
    "extensions",
    "container_extensions",
    "playlist_extensions",
    "disc_descriptor_extensions",
    "companion_extensions",
)

_BOOL_FIELDS = (
    "keep_packed",
    "downloadable",
    "disc_support",
    "bios_required",
)


class SystemsDataError(ValueError):
    """Raised when ``data/systems.json`` is missing or structurally invalid."""


@dataclass(frozen=True)
class SystemInfo:
    """Validated metadata for a single KNULLI system."""

    name: str
    aliases: list[str]
    extensions: list[str]
    container_extensions: list[str]
    playlist_extensions: list[str]
    disc_descriptor_extensions: list[str]
    companion_extensions: list[str]
    keep_packed: bool
    downloadable: bool
    disc_support: bool
    bios_required: bool
    bios_system: str | None


def _project_root() -> Path:
    """Resolve the project root, preferring ``core.PROJECT_ROOT`` when present."""
    try:
        import core as core_package
    except Exception:
        core_package = None
    root = getattr(core_package, "PROJECT_ROOT", None) if core_package is not None else None
    if root is not None:
        try:
            return Path(root)
        except TypeError:
            pass
    return Path(__file__).resolve().parent.parent


def default_systems_path() -> Path:
    """Return the default path of ``data/systems.json`` under the project root."""
    return _project_root() / "data" / "systems.json"


def _is_bool(value: Any) -> bool:
    return isinstance(value, bool)


def _check_extension_list(entry: dict[str, Any], field: str, system_name: str) -> list[str]:
    value = entry.get(field)
    if not isinstance(value, list):
        raise SystemsDataError(
            f"system {system_name!r}: field {field!r} must be a list of normalized extensions"
        )
    result: list[str] = []
    seen: set[str] = set()
    for index, token in enumerate(value):
        if not isinstance(token, str) or not token:
            raise SystemsDataError(
                f"system {system_name!r}: {field}[{index}] must be a non-empty string"
            )
        if token != token.strip().lower() or token.startswith("."):
            raise SystemsDataError(
                f"system {system_name!r}: {field}[{index}] {token!r} must be lowercase without dots"
            )
        if not _EXT_RE.fullmatch(token):
            raise SystemsDataError(
                f"system {system_name!r}: {field}[{index}] {token!r} contains invalid characters"
            )
        if token in seen:
            raise SystemsDataError(
                f"system {system_name!r}: duplicate extension {token!r} in {field!r}"
            )
        seen.add(token)
        result.append(token)
    return result


def _check_alias(value: Any, system_name: str, index: int) -> str:
    if not isinstance(value, str):
        raise SystemsDataError(
            f"system {system_name!r}: aliases[{index}] must be a string"
        )
    if not value or value != value.strip():
        raise SystemsDataError(
            f"system {system_name!r}: aliases[{index}] must be non-empty without surrounding whitespace"
        )
    if len(value) > 120:
        raise SystemsDataError(
            f"system {system_name!r}: aliases[{index}] is longer than 120 characters"
        )
    for ch in value:
        category = unicodedata.category(ch)
        if category in {"Cc", "Cf", "Cs"} or ch == "\x00":
            raise SystemsDataError(
                f"system {system_name!r}: aliases[{index}] contains control characters"
            )
    if "  " in value or "\t" in value or "\n" in value:
        raise SystemsDataError(
            f"system {system_name!r}: aliases[{index}] must collapse whitespace"
        )
    return value


def _validate_entry(raw: Any, index: int) -> SystemInfo:
    if not isinstance(raw, dict):
        raise SystemsDataError(f"systems[{index}] must be an object")
    missing = [field for field in _ENTRY_FIELDS if field not in raw]
    if missing:
        raise SystemsDataError(
            f"systems[{index}] is missing required fields: {', '.join(missing)}"
        )
    unknown = sorted(set(raw) - set(_ENTRY_FIELDS))
    if unknown:
        raise SystemsDataError(
            f"systems[{index}] has unknown fields: {', '.join(unknown)}"
        )

    name = raw["name"]
    if not isinstance(name, str) or not name:
        raise SystemsDataError(f"systems[{index}]: name must be a non-empty string")
    if not _NAME_RE.fullmatch(name):
        raise SystemsDataError(
            f"systems[{index}]: name {name!r} must match {_NAME_RE.pattern}"
        )

    raw_aliases = raw["aliases"]
    if not isinstance(raw_aliases, list) or not raw_aliases:
        raise SystemsDataError(f"system {name!r}: aliases must be a non-empty list")
    aliases: list[str] = []
    seen_aliases: set[str] = set()
    for alias_index, alias in enumerate(raw_aliases):
        cleaned = _check_alias(alias, name, alias_index)
        key = cleaned.casefold()
        if key in seen_aliases:
            raise SystemsDataError(
                f"system {name!r}: duplicate alias (case-insensitive) {cleaned!r}"
            )
        seen_aliases.add(key)
        aliases.append(cleaned)

    extension_fields: dict[str, list[str]] = {}
    for field in _EXTENSION_LIST_FIELDS:
        extension_fields[field] = _check_extension_list(raw, field, name)

    extensions = extension_fields["extensions"]
    container_extensions = extension_fields["container_extensions"]
    playlist_extensions = extension_fields["playlist_extensions"]
    disc_descriptor_extensions = extension_fields["disc_descriptor_extensions"]
    companion_extensions = extension_fields["companion_extensions"]

    expected_containers = [ext for ext in extensions if ext in _CONTAINER_EXTENSIONS]
    if container_extensions != expected_containers:
        raise SystemsDataError(
            f"system {name!r}: container_extensions must equal extensions filtered to zip/7z"
        )
    expected_playlists = [ext for ext in extensions if ext in _PLAYLIST_EXTENSIONS]
    if playlist_extensions != expected_playlists:
        raise SystemsDataError(
            f"system {name!r}: playlist_extensions must equal extensions filtered to m3u"
        )
    expected_descriptors = [
        ext for ext in extensions if ext in _DISC_DESCRIPTOR_EXTENSIONS
    ]
    if disc_descriptor_extensions != expected_descriptors:
        raise SystemsDataError(
            f"system {name!r}: disc_descriptor_extensions must match extensions"
        )
    allowed_companions = _COMPANION_EXTENSIONS
    if any(ext not in allowed_companions for ext in companion_extensions):
        raise SystemsDataError(
            f"system {name!r}: companion_extensions may only contain bin, img, sub and raw"
        )
    expected_companions = [
        ext for ext in extensions if ext in _COMPANION_EXTENSIONS
    ]
    if disc_descriptor_extensions:
        for companion in _STANDARD_COMPANIONS:
            if companion not in expected_companions:
                expected_companions.append(companion)
    if companion_extensions != expected_companions:
        raise SystemsDataError(
            f"system {name!r}: companion_extensions must equal extensions companions plus "
            "standard bin/img/sub/raw for disc descriptor systems"
        )

    for field in _BOOL_FIELDS:
        if not _is_bool(raw[field]):
            raise SystemsDataError(
                f"system {name!r}: field {field!r} must be a boolean"
            )

    keep_packed = raw["keep_packed"]
    downloadable = raw["downloadable"]
    disc_support = raw["disc_support"]
    bios_required = raw["bios_required"]

    if keep_packed and (not container_extensions or not set(extensions).issubset(_CONTAINER_EXTENSIONS)):
        raise SystemsDataError(
            f"system {name!r}: keep_packed requires only zip/7z extensions"
        )
    if not extensions and (container_extensions or playlist_extensions or disc_descriptor_extensions):
        raise SystemsDataError(
            f"system {name!r}: derived extension lists must be empty when extensions is empty"
        )

    expected_disc_support = bool(disc_descriptor_extensions) or any(
        ext in _DISC_IMAGE_EXTENSIONS for ext in extensions
    )
    if disc_support != expected_disc_support:
        raise SystemsDataError(
            f"system {name!r}: disc_support must be true exactly for disc descriptors or disc image extensions"
        )

    bios_system = raw["bios_system"]
    if bios_required:
        if not isinstance(bios_system, str) or not bios_system:
            raise SystemsDataError(
                f"system {name!r}: bios_required is true but bios_system is not set"
            )
        if not _NAME_RE.fullmatch(bios_system):
            raise SystemsDataError(
                f"system {name!r}: bios_system {bios_system!r} is not a valid system name"
            )
    elif bios_system is not None:
        raise SystemsDataError(
            f"system {name!r}: bios_system must be null when bios_required is false"
        )

    if not isinstance(downloadable, bool):
        raise SystemsDataError(f"system {name!r}: downloadable must be a boolean")

    return SystemInfo(
        name=name,
        aliases=aliases,
        extensions=extensions,
        container_extensions=container_extensions,
        playlist_extensions=playlist_extensions,
        disc_descriptor_extensions=disc_descriptor_extensions,
        companion_extensions=companion_extensions,
        keep_packed=keep_packed,
        downloadable=downloadable,
        disc_support=disc_support,
        bios_required=bios_required,
        bios_system=bios_system,
    )


def load_systems(path: Path | None = None) -> dict[str, SystemInfo]:
    """Load and validate the KNULLI systems catalog.

    ``path`` defaults to ``<PROJECT_ROOT>/data/systems.json``. A fresh file is
    read on every call, so callers observe updates without stale caches.
    """
    source = Path(path) if path is not None else default_systems_path()
    try:
        raw_text = source.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise SystemsDataError(f"cannot read systems data from {source}: {exc}") from exc
    try:
        document = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise SystemsDataError(f"invalid JSON in {source}: {exc}") from exc
    if not isinstance(document, dict):
        raise SystemsDataError(f"systems data in {source} must be a JSON object")
    unknown_top = sorted(set(document) - {"schema_version", "systems"})
    if unknown_top:
        raise SystemsDataError(
            f"systems data in {source} has unknown top-level fields: {', '.join(unknown_top)}"
        )
    schema_version = document.get("schema_version")
    if isinstance(schema_version, bool) or schema_version != SYSTEMS_SCHEMA_VERSION:
        raise SystemsDataError(
            f"unsupported systems data schema_version: {schema_version!r}"
        )
    raw_systems = document.get("systems")
    if not isinstance(raw_systems, list) or not raw_systems:
        raise SystemsDataError("systems data must contain a non-empty 'systems' list")

    systems: dict[str, SystemInfo] = {}
    for index, raw_entry in enumerate(raw_systems):
        info = _validate_entry(raw_entry, index)
        if info.name in systems:
            raise SystemsDataError(f"duplicate system name: {info.name!r}")
        systems[info.name] = info

    for info in systems.values():
        if info.bios_system is not None and info.bios_system not in systems:
            raise SystemsDataError(
                f"system {info.name!r}: bios_system {info.bios_system!r} is not a known system"
            )
    return systems


def allowed_system_extensions(info: SystemInfo) -> set[str]:
    """Return every extension a system accepts for downloads or extraction."""
    allowed: set[str] = set()
    for group in (
        info.extensions,
        info.container_extensions,
        info.playlist_extensions,
        info.disc_descriptor_extensions,
        info.companion_extensions,
    ):
        for extension in group:
            if isinstance(extension, str) and extension:
                allowed.add(extension.lower().lstrip("."))
    return allowed


def _lookup_key(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", value)
    stripped = "".join(
        ch for ch in decomposed if unicodedata.category(ch) != "Mn"
    )
    return " ".join(stripped.casefold().split())


def normalize_system_name(
    name: str, systems: dict[str, SystemInfo] | None = None
) -> str | None:
    """Resolve a user-provided system name or alias to the official KNULLI name.

    Comparison ignores case, accents and repeated whitespace. Returns ``None``
    for empty input or unknown names.
    """
    if not isinstance(name, str) or not name.strip():
        return None
    catalog = systems if systems is not None else load_systems()
    key = _lookup_key(name)
    if not key:
        return None
    # Canonical names take precedence over aliases.
    for canonical in catalog:
        if _lookup_key(canonical) == key:
            return canonical
    matches = {
        canonical
        for canonical, info in catalog.items()
        if any(_lookup_key(alias) == key for alias in info.aliases)
    }
    if len(matches) == 1:
        return next(iter(matches))
    return None


__all__ = [
    "SystemInfo",
    "SystemsDataError",
    "allowed_system_extensions",
    "default_systems_path",
    "load_systems",
    "normalize_system_name",
]
