"""Localized diagnostics rows and the redacted atomic report writer.

This module uses only the standard library and local modules.  It never
imports the SDL backend or the terminal UI dependency, so the diagnostics
job can run on a worker thread on the console.
"""

from __future__ import annotations

import errno
import json
import os
import platform
import shutil
import stat
import sys
import tempfile
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import ui.theme as theme_module
from core import PROJECT_ROOT, __version__
from core.config import AppConfig, resolve_api_key
from core.preflight import (
    dict_presence,
    nearest_existing,
    probe_target,
    tool_presence,
)
from i18n import resolve_initial_language
from i18n.format import format_percent
from utils.http import probe_https
from utils.text import format_size_for

MAX_REPORT_BYTES = 256 * 1024
MAX_LOG_LINES = 200
REDACTED = "***REDACTED***"

_TRUNCATION_MARKER = "\n[truncated]\n"
_TOLERATED_FSYNC_ERRNOS = frozenset(
    {
        errno.EINVAL,
        errno.ENOTSUP,
        getattr(errno, "EOPNOTSUPP", errno.ENOTSUP),
        errno.EPERM,
    }
)
_ACCENT_ROLES = ("cyan", "magenta", "violet", "lime", "amber", "green", "red")
_CONFIG_ALLOWLIST: dict[str, tuple[str, ...]] = {
    "llm": (
        "base_url",
        "api_key",
        "api_key_env",
        "model",
        "max_tokens",
        "thinking",
        "effort",
        "timeout_s",
        "read_timeout_s",
        "retries",
        "anthropic_version",
    ),
    "ui": ("language", "max_results", "preferred_regions", "large_file_mb", "color"),
    "paths": ("roms_root", "state_dir", "temp_dir", "bios_root"),
    "search": (
        "max_items",
        "max_files_per_item",
        "max_candidates",
        "page_size",
        "max_pages",
        "query_max_chars",
        "metadata_delay_ms",
        "cache_max_entries",
        "cache_ttl_s",
        "timeout_s",
        "retries",
        "metadata_workers",
        "dats_enabled",
        "dats_refresh_days",
    ),
    "download": (
        "allowed_hosts",
        "connect_timeout_s",
        "read_timeout_s",
        "stall_timeout_s",
        "max_attempts",
        "retry_backoff_base_s",
        "retry_backoff_max_s",
        "max_redirects",
        "chunk_size_bytes",
        "max_download_mb",
        "free_space_factor",
        "min_free_reserve_mb",
        "cleanup_max_age_h",
        "extract",
    ),
    "input": ("predictor", "max_suggestions"),
    "state": (
        "history_limit",
        "user_lexicon_limit",
        "max_state_file_bytes",
        "log_max_bytes",
        "log_backups",
    ),
}
_EXTRACT_ALLOWLIST = (
    "max_zip_entries",
    "max_extract_file_mb",
    "max_extract_total_mb",
    "max_extract_ratio",
    "max_7z_mb",
)


def _t(translator: Any, key: str, **params: Any) -> str:
    return translator.t(key, **params)


def _language(translator: Any) -> str:
    language = getattr(translator, "language", "en")
    return language if isinstance(language, str) else "en"


def _is_cancelled(cancel: Any) -> bool:
    if cancel is None:
        return False
    try:
        if callable(cancel):
            return bool(cancel())
        is_set = getattr(cancel, "is_set", None)
        if callable(is_set):
            return bool(is_set())
        return bool(cancel)
    except Exception:
        return False


def relative_luminance(color: Sequence[int]) -> float:
    """Return the WCAG 2.x relative luminance of an sRGB color."""
    linear: list[float] = []
    for value in color:
        srgb = value / 255.0
        if srgb <= 0.04045:
            linear.append(srgb / 12.92)
        else:
            linear.append(((srgb + 0.055) / 1.055) ** 2.4)
    red, green, blue = linear
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def contrast_ratio(first: Sequence[int], second: Sequence[int]) -> float:
    """Return the WCAG contrast ratio between two sRGB colors."""
    one = relative_luminance(first)
    other = relative_luminance(second)
    lighter, darker = max(one, other), min(one, other)
    return (lighter + 0.05) / (darker + 0.05)


def _battery_fields(battery: Any) -> tuple[int, bool, str] | None:
    if battery is None:
        return None
    if isinstance(battery, Mapping):
        capacity = battery.get("capacity")
        charging = battery.get("charging", False)
        status = battery.get("status", "")
    else:
        capacity = getattr(battery, "capacity", None)
        charging = getattr(battery, "charging", False)
        status = getattr(battery, "status", "")
    if isinstance(capacity, bool):
        return None
    if not isinstance(capacity, int):
        try:
            capacity = int(capacity)
        except (TypeError, ValueError):
            return None
    if capacity < 0 or capacity > 100:
        return None
    charging_bool = bool(charging)
    status_text = status.strip() if isinstance(status, str) else ""
    if not status_text:
        status_text = "charging" if charging_bool else "discharging"
    return capacity, charging_bool, status_text


def _read_battery(reader: Callable[[], Any] | None) -> Any:
    if reader is not None:
        try:
            return reader()
        except Exception:
            return None
    try:
        from core import power

        read = getattr(power, "read_battery", None)
        if not callable(read):
            return None
        return read()
    except Exception:
        return None


def _check_python(translator: Any) -> tuple[str, str]:
    version_text = (
        f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    )
    ok = sys.version_info >= (3, 10)
    return ("ok" if ok else "fail"), f"{version_text} (>= 3.10)"


def _check_path(target: Path, translator: Any) -> tuple[str, str]:
    try:
        if os.path.lexists(target):
            if not target.is_dir():
                return "fail", _t(translator, "diagnostics.detail.not_writable")
            if not os.access(target, os.W_OK | os.X_OK):
                return "fail", _t(translator, "diagnostics.detail.not_writable")
            return "ok", _t(translator, "diagnostics.detail.ok")
        ancestor = nearest_existing(target)
        if not ancestor.is_dir() or not os.access(ancestor, os.W_OK | os.X_OK):
            return "fail", _t(translator, "diagnostics.detail.not_writable")
        return "ok", _t(translator, "diagnostics.detail.will_create")
    except (OSError, ValueError):
        return "fail", _t(translator, "diagnostics.detail.not_writable")


def _check_space(cfg: AppConfig, translator: Any) -> tuple[str, str]:
    lang = _language(translator)
    reserve_bytes = cfg.download.min_free_reserve_mb * 1024 * 1024
    status = "ok"
    details: list[str] = []
    seen: set[str] = set()
    for target in (Path(cfg.paths.roms_root), Path(cfg.paths.state_dir)):
        ancestor = nearest_existing(target)
        try:
            key = os.path.realpath(ancestor)
        except (OSError, ValueError):
            key = str(ancestor)
        if key in seen:
            continue
        seen.add(key)
        try:
            usage = shutil.disk_usage(ancestor)
        except OSError:
            status = "warn"
            details.append(_t(translator, "diagnostics.detail.missing"))
            continue
        free_bytes = int(usage.free)
        total_bytes = int(usage.total)
        percent = (usage.used / usage.total * 100.0) if usage.total else 0.0
        free_text = format_size_for(translator, free_bytes)
        if free_bytes < reserve_bytes:
            status = "warn"
            reserve_text = format_size_for(translator, reserve_bytes)
            details.append(
                _t(
                    translator,
                    "diagnostics.detail.below_reserve",
                    free=free_text,
                    reserve=reserve_text,
                )
            )
            continue
        if percent > 90.0:
            status = "warn"
        details.append(
            _t(
                translator,
                "diagnostics.detail.free",
                free=free_text,
                total=format_size_for(translator, total_bytes),
                percent=format_percent(percent, lang),
            )
        )
    if not details:
        details.append(_t(translator, "diagnostics.detail.ok"))
    return status, "; ".join(details)


def _check_probe(probe: Callable[..., Any], url: str, translator: Any) -> tuple[str, str]:
    ok, _status, _detail = probe_target(probe, url)
    if ok:
        return "ok", _t(translator, "diagnostics.detail.reachable")
    return "warn", _t(translator, "diagnostics.detail.unreachable")


def _check_api_key(
    cfg: AppConfig,
    env_map: Mapping[str, str],
    translator: Any,
    config_path: str | os.PathLike[str] | None = None,
) -> tuple[str, str]:
    try:
        resolution = resolve_api_key(
            cfg,
            env=env_map,
            project_root=PROJECT_ROOT,
            config_path=config_path,
        )
    except Exception:
        return "fail", _t(translator, "diagnostics.detail.missing_key")
    if resolution.key is None:
        return "warn", _t(translator, "diagnostics.detail.missing_key")
    source = resolution.source
    detail_key = (
        "diagnostics.detail.from_env"
        if source.startswith("env:")
        else "diagnostics.detail.from_file"
    )
    detail = _t(translator, detail_key, source=source)
    if resolution.warnings:
        messages: list[str] = []
        for warning in resolution.warnings:
            try:
                messages.append(translator.t(warning.i18n_key, **warning.params))
            except Exception:
                continue
        if messages:
            detail += "; " + "; ".join(messages)
        return "warn", detail
    return "ok", detail


def _check_tools(translator: Any) -> tuple[str, str]:
    presence = tool_presence()
    parts: list[str] = []
    all_present = True
    for tool in ("vaixterm", "unzip", "7z/7zr"):
        present = bool(presence.get(tool, False))
        if not present:
            all_present = False
        state_text = _t(
            translator,
            "diagnostics.detail.present" if present else "diagnostics.detail.absent",
        )
        parts.append(f"{tool}={state_text}")
    return ("ok" if all_present else "warn"), "; ".join(parts)


def _check_dicts(translator: Any) -> tuple[str, str]:
    presence = dict_presence()
    parts: list[str] = []
    all_present = True
    for lang in ("en", "es"):
        present = bool(presence.get(lang, False))
        if not present:
            all_present = False
        state_text = _t(
            translator,
            "diagnostics.detail.present" if present else "diagnostics.detail.absent",
        )
        parts.append(f"{lang}={state_text}")
    return ("ok" if all_present else "warn"), "; ".join(parts)


def _check_locale(
    cfg: AppConfig,
    env_map: Mapping[str, str],
    translator: Any,
) -> tuple[str, str]:
    try:
        language, fixed = resolve_initial_language(cfg.ui.language, env_map)
    except Exception:
        return "warn", _t(translator, "diagnostics.detail.missing")
    source = "config" if fixed else "auto"
    return "ok", _t(
        translator,
        "diagnostics.detail.language",
        language=language,
        source=source,
    )


def _check_battery(
    reader: Callable[[], Any] | None,
    translator: Any,
) -> tuple[str, str]:
    fields = _battery_fields(_read_battery(reader))
    if fields is None:
        return "warn", _t(translator, "diagnostics.detail.battery_unknown")
    capacity, _charging, status_text = fields
    return "ok", _t(
        translator,
        "diagnostics.detail.battery",
        percent=capacity,
        status=status_text,
    )


def _partials_summary(temp_dir: Path) -> tuple[int, int]:
    try:
        directory_stat = os.lstat(temp_dir)
    except (OSError, ValueError, TypeError):
        return 0, 0
    if stat.S_ISLNK(directory_stat.st_mode) or not stat.S_ISDIR(directory_stat.st_mode):
        return 0, 0
    count = 0
    total = 0
    try:
        with os.scandir(temp_dir) as entries:
            for entry in entries:
                try:
                    entry_stat = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISLNK(entry_stat.st_mode):
                    continue
                if not stat.S_ISREG(entry_stat.st_mode):
                    continue
                if not (entry.name.endswith(".part") or entry.name.endswith(".meta")):
                    continue
                count += 1
                total += int(entry_stat.st_size)
    except OSError:
        return 0, 0
    return count, total


def _check_partials(temp_dir: Path, translator: Any) -> tuple[str, str]:
    count, total = _partials_summary(temp_dir)
    if count == 0:
        return "ok", _t(translator, "diagnostics.detail.none")
    return "warn", _t(
        translator,
        "diagnostics.detail.partials",
        count=count,
        size=format_size_for(translator, total),
    )


def _check_settings(
    settings_path: str | os.PathLike[str] | None,
    settings_source: str,
    state_dir: Path,
    translator: Any,
) -> tuple[str, str]:
    source = (
        settings_source.strip().lower()
        if isinstance(settings_source, str)
        else "defaults"
    )
    target = Path(settings_path) if settings_path is not None else state_dir / "settings.json"
    if source in ("file", "settings_file"):
        try:
            if os.path.lexists(target):
                if not target.is_file():
                    return "fail", _t(translator, "diagnostics.detail.not_writable")
                if not os.access(target, os.R_OK):
                    return "warn", _t(translator, "diagnostics.detail.not_writable")
                return "ok", _t(translator, "diagnostics.detail.settings_file")
            return "warn", _t(translator, "diagnostics.detail.missing")
        except (OSError, ValueError):
            return "warn", _t(translator, "diagnostics.detail.not_writable")
    return "ok", _t(translator, "diagnostics.detail.settings_default")


def _theme_contrast_counts() -> tuple[int, int]:
    passed = 0
    total = 0
    themes = getattr(theme_module, "THEMES", {})
    for palette in themes.values():
        pairs: list[tuple[Sequence[int], Sequence[int], float]] = [
            (palette.text, palette.bg, 7.0),
            (palette.muted, palette.bg, 4.5),
            (palette.faint, palette.bg, 3.0),
        ]
        for role in _ACCENT_ROLES:
            accent = getattr(palette, role)
            pairs.append((accent, palette.bg, 3.0))
            pairs.append((accent, palette.panel_deep, 3.0))
        for foreground, background, threshold in pairs:
            total += 1
            if contrast_ratio(foreground, background) >= threshold:
                passed += 1
    return passed, total


def _check_theme(translator: Any) -> tuple[str, str]:
    try:
        passed, total = _theme_contrast_counts()
    except Exception:
        passed, total = 0, 0
    detail = _t(
        translator,
        "diagnostics.detail.contrast",
        passed=passed,
        total=total,
    )
    return ("ok" if total > 0 and passed == total else "fail"), detail


def run_diagnostics(
    cfg: AppConfig,
    translator: Any,
    *,
    env: Mapping[str, str] | None = None,
    net_probe: Callable[..., Any] | None = None,
    battery_reader: Callable[[], Any] | None = None,
    settings_path: str | os.PathLike[str] | None = None,
    settings_source: str = "defaults",
    state_dir: str | os.PathLike[str] | None = None,
    temp_dir: str | os.PathLike[str] | None = None,
    cancel: Any = None,
    now: Any = None,
    config_path: str | os.PathLike[str] | None = None,
) -> list[tuple[str, str, str]]:
    """Run every diagnostic check and return localized (status, title, detail).

    ``cancel`` may be a threading.Event or a callable.  The check list is
    evaluated in order and stops before the next check once cancellation is
    requested, returning the rows gathered so far (an empty list when cancel
    is already set before the first check).
    """
    del now  # accepted for a fixed interface; no check depends on wall time
    env_map: Mapping[str, str] = os.environ if env is None else env
    probe = probe_https if net_probe is None else net_probe
    state_path = (
        Path(state_dir) if state_dir is not None else Path(cfg.paths.state_dir)
    )
    temp_path = (
        Path(temp_dir) if temp_dir is not None else Path(cfg.paths.effective_temp_dir)
    )
    roms_path = Path(cfg.paths.roms_root)
    checks: list[tuple[str, Callable[[], tuple[str, str]]]] = [
        ("python", lambda: _check_python(translator)),
        ("state_dir", lambda: _check_path(state_path, translator)),
        ("roms_root", lambda: _check_path(roms_path, translator)),
        ("temp_dir", lambda: _check_path(temp_path, translator)),
        ("space", lambda: _check_space(cfg, translator)),
        (
            "network",
            lambda: _check_probe(probe, "https://archive.org/", translator),
        ),
        (
            "llm_host",
            lambda: _check_probe(probe, cfg.llm.base_url, translator),
        ),
        (
            "api_key",
            lambda: _check_api_key(cfg, env_map, translator, config_path),
        ),
        ("tools", lambda: _check_tools(translator)),
        ("dicts", lambda: _check_dicts(translator)),
        ("locale", lambda: _check_locale(cfg, env_map, translator)),
        ("battery", lambda: _check_battery(battery_reader, translator)),
        ("partials", lambda: _check_partials(temp_path, translator)),
        (
            "settings",
            lambda: _check_settings(
                settings_path, settings_source, state_path, translator
            ),
        ),
        ("theme", lambda: _check_theme(translator)),
    ]
    rows: list[tuple[str, str, str]] = []
    for key, check in checks:
        if _is_cancelled(cancel):
            break
        status, detail = check()
        rows.append((status, translator.t(f"diagnostics.check.{key}"), detail))
    return rows


def _json_value(value: Any) -> Any:
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    if isinstance(value, Mapping):
        return {str(key): _json_value(item) for key, item in value.items()}
    return str(value)


def _config_snapshot(cfg: AppConfig) -> dict[str, Any]:
    snapshot: dict[str, Any] = {}
    for section_name, names in _CONFIG_ALLOWLIST.items():
        section = getattr(cfg, section_name, None)
        if section is None:
            continue
        data: dict[str, Any] = {}
        for name in names:
            if name == "extract" and section_name == "download":
                extract = getattr(section, "extract", None)
                if extract is None:
                    data["extract"] = {}
                else:
                    data["extract"] = {
                        field_name: _json_value(getattr(extract, field_name, None))
                        for field_name in _EXTRACT_ALLOWLIST
                    }
                continue
            data[name] = _json_value(getattr(section, name, None))
        if section_name == "llm":
            data["api_key"] = REDACTED
        snapshot[section_name] = data
    return snapshot


def _collect_secrets(
    cfg: AppConfig,
    env: Mapping[str, str] | None,
    secrets: Sequence[str] | None,
    config_path: str | os.PathLike[str] | None = None,
) -> list[str]:
    values: list[str] = []
    if secrets:
        items = [secrets] if isinstance(secrets, str) else secrets
        for item in items:
            if isinstance(item, str) and item:
                values.append(item)
    raw_cfg_key = getattr(getattr(cfg, "llm", None), "api_key", None)
    if isinstance(raw_cfg_key, str) and raw_cfg_key:
        values.append(raw_cfg_key)
    try:
        resolution = resolve_api_key(
            cfg,
            env=os.environ if env is None else env,
            project_root=PROJECT_ROOT,
            config_path=config_path,
        )
    except Exception:
        resolution = None
    if resolution is not None and resolution.key is not None:
        try:
            resolved_value = resolution.key.reveal()
        except Exception:
            resolved_value = ""
        if isinstance(resolved_value, str) and resolved_value:
            values.append(resolved_value)
    return sorted(set(values), key=lambda item: (-len(item), item))


def _redact(text: str, secrets: Sequence[str]) -> str:
    for secret in secrets:
        if secret:
            text = text.replace(secret, REDACTED)
    return text


def _format_now(now: Any) -> str:
    if callable(now):
        try:
            now = now()
        except Exception:
            now = None
    if now is None:
        moment = datetime.now(timezone.utc)
    elif isinstance(now, datetime):
        moment = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
        moment = moment.astimezone(timezone.utc)
    elif isinstance(now, (int, float)) and not isinstance(now, bool):
        try:
            moment = datetime.fromtimestamp(float(now), timezone.utc)
        except (OSError, OverflowError, ValueError):
            moment = datetime.now(timezone.utc)
    else:
        return str(now)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _battery_snapshot_text() -> str | None:
    fields = _battery_fields(_read_battery(None))
    if fields is None:
        return None
    capacity, charging, status_text = fields
    charging_text = "yes" if charging else "no"
    return (
        f"capacity={capacity}% charging={charging_text} status={status_text}"
    )


def _log_tail_lines(log_path: str | os.PathLike[str] | None) -> list[str]:
    if log_path is None:
        return []
    try:
        path = Path(log_path)
        if not path.is_file():
            return []
        with path.open("rb") as handle:
            raw_lines = deque(handle, maxlen=MAX_LOG_LINES)
        return [
            line.decode("utf-8", errors="replace").rstrip("\r\n")
            for line in raw_lines
        ]
    except (OSError, TypeError, ValueError):
        return []


def _fsync_directory(directory: Path) -> None:
    flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        flags |= os.O_DIRECTORY
    try:
        dir_fd = os.open(directory, flags)
    except OSError:
        return
    try:
        try:
            os.fsync(dir_fd)
        except OSError:
            pass
    finally:
        try:
            os.close(dir_fd)
        except OSError:
            pass


def write_report(
    path: str | os.PathLike[str],
    cfg: AppConfig,
    translator: Any,
    rows: Sequence[tuple[str, str, str]],
    *,
    env: Mapping[str, str] | None = None,
    log_path: str | os.PathLike[str] | None = None,
    secrets: Sequence[str] | None = None,
    now: Any = None,
    config_path: str | os.PathLike[str] | None = None,
) -> Path:
    """Write the redacted diagnostics report atomically and return its path."""
    target = Path(path)
    secret_values = _collect_secrets(cfg, env, secrets, config_path)
    try:
        title = translator.t("diagnostics.title")
    except Exception:
        title = "Diagnostics"
    status_labels: dict[str, str] = {}
    for status in ("ok", "warn", "fail"):
        try:
            status_labels[status] = translator.t(f"diagnostics.status.{status}")
        except Exception:
            status_labels[status] = status
    lines = [
        f"KnulliROM-Agent {__version__} - {title}",
        f"Generated: {_format_now(now)}",
        f"Python: {platform.python_version()}",
        f"Platform: {platform.platform()}",
        "",
        "[configuration]",
        json.dumps(
            _config_snapshot(cfg),
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        ),
        "",
        "[checks]",
    ]
    for status, row_title, detail in rows:
        label = status_labels.get(str(status), str(status))
        lines.append(f"[{label}] {row_title}: {detail}")
    battery_text = _battery_snapshot_text()
    if battery_text is not None:
        lines.extend(["", "[battery]", battery_text])
    log_lines = _log_tail_lines(log_path)
    if log_lines:
        lines.extend(["", f"[log tail: last {MAX_LOG_LINES} lines]", *log_lines])
    text = _redact("\n".join(lines) + "\n", secret_values)
    data = text.encode("utf-8", errors="replace")
    if len(data) >= MAX_REPORT_BYTES:
        marker = _TRUNCATION_MARKER.encode("utf-8")
        budget = MAX_REPORT_BYTES - 1 - len(marker)
        if budget < 0:
            budget = 0
        prefix = data[:budget].decode("utf-8", errors="ignore").encode("utf-8")
        data = prefix + marker
        if len(data) >= MAX_REPORT_BYTES:
            data = data[: MAX_REPORT_BYTES - 1]

    target.parent.mkdir(parents=True, exist_ok=True)
    temp_path: Path | None = None
    try:
        fd, temp_name = tempfile.mkstemp(
            dir=str(target.parent),
            prefix=f".{target.name}.",
            suffix=".tmp",
        )
        temp_path = Path(temp_name)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError as exc:
                if exc.errno not in _TOLERATED_FSYNC_ERRNOS:
                    raise
        os.replace(temp_path, target)
        temp_path = None
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink()
            except OSError:
                pass
    _fsync_directory(target.parent)
    return target


__all__ = [
    "MAX_LOG_LINES",
    "MAX_REPORT_BYTES",
    "REDACTED",
    "contrast_ratio",
    "relative_luminance",
    "run_diagnostics",
    "write_report",
]
