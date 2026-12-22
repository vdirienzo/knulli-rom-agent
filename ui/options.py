"""Lightweight candidate and confirmation data shared by every UI renderer.

This module is standard-library only so the SDL2 canvas interface can start
without importing the Rich-based terminal UI.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any


@dataclass
class Option:
    """One selectable candidate row."""

    index: int
    title: str
    region: str = ""
    size_bytes: int | None = None
    source: str = ""
    filename: str = ""
    system: str = ""
    dat_verified: bool = False
    dat_name: str = ""
    group: str = ""

    def __post_init__(self) -> None:
        try:
            self.index = int(self.index)
        except (TypeError, ValueError):
            self.index = 1
        if self.index < 1:
            self.index = 1
        self.title = str(self.title or "")
        self.region = str(self.region or "")
        self.source = str(self.source or "")
        self.filename = str(self.filename or "")
        self.system = str(self.system or "")
        if self.size_bytes is not None:
            try:
                self.size_bytes = int(self.size_bytes)
            except (TypeError, ValueError):
                self.size_bytes = None
        if isinstance(self.dat_verified, str):
            self.dat_verified = self.dat_verified.strip().casefold() in (
                "1",
                "true",
                "yes",
                "on",
            )
        else:
            self.dat_verified = bool(self.dat_verified)
        self.dat_name = str(self.dat_name or "")
        self.group = str(self.group or "")


def _get_field(obj: Any, *names: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        for name in names:
            if name in obj and obj[name] is not None:
                return obj[name]
        return default
    for name in names:
        value = getattr(obj, name, None)
        if value is not None:
            return value
    return default


def make_option(item: Any, index: int | None = None) -> Option:
    """Normalize an ``Option``, ``RomCandidate``, mapping or object."""
    if isinstance(item, Option):
        if index is not None and item.index != index:
            return Option(
                index=index,
                title=item.title,
                region=item.region,
                size_bytes=item.size_bytes,
                source=item.source,
                filename=item.filename,
                system=item.system,
                dat_verified=item.dat_verified,
                dat_name=item.dat_name,
                group=item.group,
            )
        return item
    raw_index = _get_field(item, "index", default=index if index is not None else 1)
    title = _get_field(item, "title", "name", "display_name", default="")
    filename = _get_field(item, "filename", "file", default="")
    if not title:
        title = filename
    region = _get_field(item, "region", default="")
    if not region:
        regions = _get_field(item, "regions", default=None)
        if isinstance(regions, (list, tuple)) and regions:
            region = regions[0]
    size_bytes = _get_field(item, "size_bytes", "size", default=None)
    system = _get_field(item, "system", "platform", default="")
    source = _get_field(
        item,
        "source",
        "ia_source",
        "provider",
        "url",
        default="",
    )
    if not source:
        source = filename
    dat_verified = _get_field(item, "dat_verified", default=False)
    dat_name = _get_field(item, "dat_name", default="")
    group = _get_field(item, "group", default="")
    try:
        parsed_index = int(raw_index)
    except (TypeError, ValueError):
        parsed_index = index if index is not None else 1
    if parsed_index < 1:
        parsed_index = 1
    return Option(
        index=parsed_index,
        title=str(title or ""),
        region=str(region or ""),
        size_bytes=size_bytes,
        source=str(source or ""),
        filename=str(filename or ""),
        system=str(system or ""),
        dat_verified=dat_verified,
        dat_name=str(dat_name or ""),
        group=str(group or ""),
    )


def option_from(item: Any, index: int | None = None) -> Option:
    """Alias for ``make_option``."""
    return make_option(item, index)


@dataclass
class ConfirmationDetails:
    """Normalized data shown by the confirmation modal."""

    title: str = ""
    filename: str = ""
    system: str = ""
    size_bytes: int | None = None
    source: str = ""
    dest_dir: str = ""
    region: str = ""
    warnings: list[str] = field(default_factory=list)
    space: Any = None
    bios: Any = None
    bundle: bool = False
    needs_confirmation: bool = False
    unknown_extension: Any = None
    collision: Any = None
    m3u: Any = None
    disk_usage: Any = None
    kind: str = "download"


def _as_warning_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, (list, tuple, set)):
        return [str(item) for item in value if str(item).strip()]
    return [str(value)]


def _normalize_from_mapping(data: Mapping[str, Any]) -> ConfirmationDetails:
    title = data.get("title") or data.get("name") or ""
    filename = data.get("filename") or data.get("file") or ""
    system = data.get("system") or ""
    size_bytes = data.get("size_bytes", data.get("size"))
    source = (
        data.get("url")
        or data.get("source")
        or data.get("provider")
        or ""
    )
    dest_dir = data.get("dest_dir") or data.get("destination") or ""
    region = data.get("region") or ""
    warnings = _as_warning_list(data.get("warnings"))
    space = data.get("space")
    if space is None and any(
        key in data
        for key in (
            "free_bytes",
            "required_bytes",
            "missing_bytes",
            "reserve_bytes",
            "download_bytes",
        )
    ):
        space = {
            key: data.get(key)
            for key in (
                "ok",
                "free_bytes",
                "required_bytes",
                "missing_bytes",
                "reserve_bytes",
                "download_bytes",
                "extract_bytes",
                "usage_percent",
                "total_bytes",
            )
            if key in data
        }
    bios = data.get("bios")
    if bios is None and "bios_missing" in data:
        bios = {
            "system": system,
            "bios_required": True,
            "ok": bool(data.get("bios_ok", False)),
            "missing": data.get("bios_missing") or [],
        }
    bundle = bool(data.get("bundle") or data.get("is_bundle") or False)
    needs_confirmation = bool(data.get("needs_confirmation", False))
    unknown_extension = data.get("unknown_extension")
    if unknown_extension is None and needs_confirmation:
        unknown_extension = data.get("extension")
    collision = (
        data.get("collision")
        or data.get("replace_existing")
        or data.get("target_exists")
        or data.get("exists")
    )
    m3u = data.get("m3u") or data.get("m3u_path") or data.get("m3u_collision")
    disk_usage = (
        data.get("disk_usage")
        or data.get("usage_percent")
        or data.get("disk_usage_percent")
    )
    kind = str(data.get("kind") or "download")
    return ConfirmationDetails(
        title=str(title or ""),
        filename=str(filename or ""),
        system=str(system or ""),
        size_bytes=size_bytes,
        source=str(source or ""),
        dest_dir=str(dest_dir or ""),
        region=str(region or ""),
        warnings=warnings,
        space=space,
        bios=bios,
        bundle=bundle,
        needs_confirmation=needs_confirmation,
        unknown_extension=unknown_extension,
        collision=collision,
        m3u=m3u,
        disk_usage=disk_usage,
        kind=kind,
    )


def normalize_confirmation(details: Any) -> ConfirmationDetails:
    """Normalize confirmation inputs into ``ConfirmationDetails``."""
    if isinstance(details, ConfirmationDetails):
        return details
    if details is None:
        return ConfirmationDetails()
    request_method = getattr(details, "confirmation_request", None)
    if callable(request_method):
        try:
            return normalize_confirmation(request_method())
        except Exception:
            pass
    if isinstance(details, Mapping):
        return _normalize_from_mapping(details)
    if hasattr(details, "kind") and hasattr(details, "fingerprint") and hasattr(
        details, "title"
    ):
        extra = getattr(details, "details", None)
        data = dict(extra) if isinstance(extra, Mapping) else {}
        data.setdefault("kind", getattr(details, "kind", "download"))
        data.setdefault("title", getattr(details, "title", ""))
        data.setdefault("filename", getattr(details, "filename", ""))
        data.setdefault("system", getattr(details, "system", ""))
        data.setdefault("size_bytes", getattr(details, "size_bytes", None))
        source = data.get("url") or getattr(details, "source", "") or ""
        data["source"] = source
        data.setdefault("dest_dir", getattr(details, "dest_dir", ""))
        return _normalize_from_mapping(data)
    attributes: dict[str, Any] = {}
    for name in (
        "title",
        "filename",
        "system",
        "size_bytes",
        "source",
        "url",
        "dest_dir",
        "destination",
        "region",
        "warnings",
        "space",
        "bios",
        "bundle",
        "is_bundle",
        "needs_confirmation",
        "unknown_extension",
        "collision",
        "m3u",
        "m3u_path",
        "disk_usage",
        "usage_percent",
        "kind",
    ):
        if hasattr(details, name):
            value = getattr(details, name)
            if value is not None:
                attributes[name] = value
    extra = getattr(details, "details", None)
    if isinstance(extra, Mapping):
        for key, value in extra.items():
            attributes.setdefault(key, value)
    return _normalize_from_mapping(attributes)


__all__ = [
    "ConfirmationDetails",
    "Option",
    "make_option",
    "normalize_confirmation",
    "option_from",
]
