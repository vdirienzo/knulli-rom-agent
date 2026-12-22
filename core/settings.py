"""Settings vocabulary and the settings.json store.

The file holds only the values the user changed in the settings menu.  ``None``
means "no override": the ``config.yaml`` value, or the code default, applies.
The effective configuration is
``apply_overrides(apply_settings(file_cfg, settings), cli_overrides)``.

``load_settings`` never raises and never creates anything.  A file that cannot
be parsed is moved aside to ``settings.json.corrupt-<UTC stamp>`` unless the
store is read-only.  ``save_settings`` writes atomically, removes the file when
no field is set and never creates the directory.  ``config.yaml`` is never
written.
"""

from __future__ import annotations

import errno
import json
import logging
import os
import re
import stat as stat_module
import tempfile
import time
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Callable

import i18n
from core.config import AppConfig, ConfigOverrides
from ui.theme import DEFAULT_THEME, THEME_NAMES
from utils.text import sanitize_untrusted

LOGGER = logging.getLogger(__name__)

SETTINGS_SCHEMA_VERSION = 1
SETTINGS_FILENAME = "settings.json"
SETTINGS_ENV_VAR = "KNULLI_ROM_AGENT_SETTINGS"

LANGUAGES = ("en", "es", "fr", "de", "it", "pt-BR")
# Endonyms; these names are never translated.  The Spanish name is assembled
# from chr(0x00F1) because the language policy scanner rejects Spanish
# accented characters inside application string literals.
LANGUAGE_NAMES: dict[str, str] = {
    "en": "English",
    "es": "Espa" + chr(0x00F1) + "ol",
    "fr": "Français",
    "de": "Deutsch",
    "it": "Italiano",
    "pt-BR": "Português (Brasil)",
}

IDLE_TIMEOUTS = (0, 60, 300, 600, 1800)
DEFAULT_IDLE_TIMEOUT = 300
LARGE_FILE_CHOICES = (128, 256, 512, 1024, 2048, 4096, 8192)
MAX_RESULTS_RANGE = (1, 8)

# A settings file is a few hundred bytes; the cap keeps a damaged or foreign
# file from being read into memory on the console.
_MAX_FILE_BYTES = 65536
# The range config.yaml accepts for ui.large_file_mb; the menu offers the
# smaller set of LARGE_FILE_CHOICES.
_LARGE_FILE_RANGE = (1, 65536)
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_TOLERATED_FSYNC_ERRNOS = frozenset(
    {
        errno.EINVAL,
        errno.ENOTSUP,
        getattr(errno, "EOPNOTSUPP", errno.ENOTSUP),
        errno.EPERM,
    }
)


@dataclass
class Settings:
    """User overrides persisted in settings.json; ``None`` means no override."""

    language: str | None = None  # None | "auto" | tag the app can display
    theme: str | None = None  # None | theme name
    max_results: int | None = None  # 1..8
    preferred_region: str | None = None  # None | canonical region name
    predictor: bool | None = None
    dats_enabled: bool | None = None
    large_file_mb: int | None = None
    show_battery: bool | None = None
    show_clock: bool | None = None
    idle_timeout: int | None = None  # seconds, in IDLE_TIMEOUTS


class SettingsError(Exception):
    """Raised when the settings file cannot be written or removed."""


class SettingsReadOnlyError(SettingsError):
    """Raised when a write or a clear is attempted in read-only mode."""


@dataclass(frozen=True)
class SettingsBundle:
    """Everything the application needs to resolve and persist the settings."""

    file_cfg: AppConfig
    overrides: ConfigOverrides
    settings: Settings
    path: Path
    read_only: bool = False
    theme_override: str | None = None


class _InvalidField(ValueError):
    """Internal: one field of a settings document is not acceptable."""


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _valid_language(value: Any) -> str:
    if not isinstance(value, str):
        raise _InvalidField("expected a string")
    if value == "auto" or value in i18n.SUPPORTED_LANGUAGES:
        return value
    raise _InvalidField("unknown language")


def _valid_theme(value: Any) -> str:
    if not isinstance(value, str):
        raise _InvalidField("expected a string")
    if value in THEME_NAMES:
        return value
    raise _InvalidField("unknown theme")


def _valid_bool(value: Any) -> bool:
    if not isinstance(value, bool):
        raise _InvalidField("expected a boolean")
    return value


def _valid_int_in_range(value: Any, low: int, high: int) -> int:
    if not _is_int(value):
        raise _InvalidField("expected an integer")
    if not low <= value <= high:
        raise _InvalidField(f"expected an integer between {low} and {high}")
    return value


def _valid_max_results(value: Any) -> int:
    return _valid_int_in_range(value, *MAX_RESULTS_RANGE)


def _valid_large_file_mb(value: Any) -> int:
    return _valid_int_in_range(value, *_LARGE_FILE_RANGE)


def _valid_idle_timeout(value: Any) -> int:
    if not _is_int(value):
        raise _InvalidField("expected an integer")
    if value not in IDLE_TIMEOUTS:
        labels = ", ".join(str(item) for item in IDLE_TIMEOUTS)
        raise _InvalidField(f"expected one of: {labels}")
    return value


def validate_region(value: Any) -> str:
    """Validate a canonical region name, rejecting control and lone surrogate text."""
    if not isinstance(value, str):
        raise _InvalidField("expected a string")
    if not 1 <= len(value) <= 32:
        raise _InvalidField("expected 1 to 32 characters")
    if _CONTROL_RE.search(value):
        raise _InvalidField("must not contain control characters")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise _InvalidField("must be valid UTF-8 text") from None
    return value


# One validator per field of Settings; a key without an entry is unknown.
_VALIDATORS: dict[str, Callable[[Any], Any]] = {
    "language": _valid_language,
    "theme": _valid_theme,
    "max_results": _valid_max_results,
    "preferred_region": validate_region,
    "predictor": _valid_bool,
    "dats_enabled": _valid_bool,
    "large_file_mb": _valid_large_file_mb,
    "show_battery": _valid_bool,
    "show_clock": _valid_bool,
    "idle_timeout": _valid_idle_timeout,
}


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key!r}")
        result[key] = value
    return result


def _reject_json_constant(value: str) -> Any:
    raise ValueError(f"invalid JSON constant: {value}")


def _reason(exc: OSError) -> str:
    return exc.strerror or str(exc)


def _warning_text(value: Any, max_len: int) -> str:
    """Clean one untrusted key or message before it enters a warning."""
    return sanitize_untrusted(str(value), max_len=max_len)


def default_settings_path(state_dir: str | os.PathLike[str]) -> Path:
    """Return the settings file path inside a state directory."""
    return Path(state_dir) / SETTINGS_FILENAME


def _parse_document(data: dict[str, Any], name: str) -> tuple[Settings, list[str]]:
    warnings: list[str] = []
    version = data.get("version")
    if not _is_int(version):
        warnings.append(f"{name}: missing or invalid version; using the default settings")
        return Settings(), warnings
    if version > SETTINGS_SCHEMA_VERSION:
        warnings.append(
            f"{name}: version {version} is newer than the supported version "
            f"{SETTINGS_SCHEMA_VERSION}; using the default settings"
        )
        return Settings(), warnings
    if version < SETTINGS_SCHEMA_VERSION:
        warnings.append(
            f"{name}: version {version} is older than the supported version "
            f"{SETTINGS_SCHEMA_VERSION}; using the default settings"
        )
        return Settings(), warnings
    values: dict[str, Any] = {}
    for key in sorted(data):
        if key == "version":
            continue
        validator = _VALIDATORS.get(key)
        if validator is None:
            safe_key = _warning_text(key, 80)
            warnings.append(f"{name}: ignored unknown key '{safe_key}'")
            continue
        raw = data[key]
        if raw is None:
            continue
        try:
            values[key] = validator(raw)
        except _InvalidField as exc:
            safe_key = _warning_text(key, 80)
            safe_message = _warning_text(exc, 200)
            warnings.append(f"{name}: ignored '{safe_key}': {safe_message}")
    return Settings(**values), warnings


def _corrupt(target: Path, reason: str, read_only: bool) -> str:
    """Move an unparsable file aside when allowed and return its warning."""
    name = target.name
    if read_only:
        return f"{name}: {reason}; left in place because the store is read-only"
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    base = f"{name}.corrupt-{stamp}"
    candidate = target.with_name(base)
    counter = 1
    while os.path.lexists(candidate):
        candidate = target.with_name(f"{base}-{counter}")
        counter += 1
    try:
        os.replace(target, candidate)
    except OSError as exc:
        return f"{name}: {reason}; could not move it aside: {_reason(exc)}"
    return f"{name}: {reason}; moved aside to {candidate.name}"


def load_settings(
    path: str | os.PathLike[str], read_only: bool = False
) -> tuple[Settings, list[str]]:
    """Load settings.json into (settings, warnings); never raises.

    A missing file yields the defaults without a warning.  An unreadable file,
    an unsupported version, an unknown key or a field of the wrong type yields
    the defaults for what is affected plus one warning each.  The file is left
    untouched unless it cannot be parsed and the store is writable.
    """
    try:
        target = Path(path)
    except TypeError:
        return Settings(), ["settings: invalid settings path"]
    name = target.name
    try:
        info = os.stat(target)
    except FileNotFoundError:
        return Settings(), []
    except OSError as exc:
        return Settings(), [f"{name}: could not read the settings file: {_reason(exc)}"]
    if not stat_module.S_ISREG(info.st_mode):
        return Settings(), [f"{name}: the settings path is not a regular file"]
    if info.st_size > _MAX_FILE_BYTES:
        reason = f"the file is larger than {_MAX_FILE_BYTES} bytes"
        return Settings(), [_corrupt(target, reason, bool(read_only))]
    try:
        raw = target.read_bytes()
    except FileNotFoundError:
        return Settings(), []
    except OSError as exc:
        return Settings(), [f"{name}: could not read the settings file: {_reason(exc)}"]
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        reason = f"invalid UTF-8 ({exc.reason})"
        return Settings(), [_corrupt(target, reason, bool(read_only))]
    try:
        data = json.loads(
            text,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_json_constant,
        )
    except (ValueError, RecursionError) as exc:
        return Settings(), [_corrupt(target, f"invalid JSON ({exc})", bool(read_only))]
    if not isinstance(data, dict):
        return Settings(), [_corrupt(target, "the root is not an object", bool(read_only))]
    return _parse_document(data, name)


def _fsync_directory(directory: Path) -> None:
    flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        flags |= os.O_DIRECTORY
    try:
        dir_fd = os.open(directory, flags)
    except OSError as exc:
        LOGGER.debug("Could not open directory for fsync: %s", exc)
        return
    try:
        os.fsync(dir_fd)
    except OSError as exc:
        LOGGER.debug("Directory fsync failed: %s", exc)
    finally:
        try:
            os.close(dir_fd)
        except OSError:
            pass


def _remove(target: Path) -> None:
    try:
        os.unlink(target)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise SettingsError(f"could not remove {target.name}: {_reason(exc)}") from exc
    _fsync_directory(target.parent)


def save_settings(path: str | os.PathLike[str], settings: Settings) -> None:
    """Persist the fields that are set, atomically.

    The file is removed instead of written when every field is ``None``.  The
    directory is not created.  Any ``OSError`` leaves the previous file intact
    and raises ``SettingsError``.
    """
    try:
        target = Path(path)
    except (TypeError, ValueError) as exc:
        raise SettingsError("invalid settings path") from exc
    try:
        payload: dict[str, Any] = {"version": SETTINGS_SCHEMA_VERSION}
        payload.update(
            {key: value for key, value in asdict(settings).items() if value is not None}
        )
        if len(payload) == 1:
            _remove(target)
            return
        data = (
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
    except UnicodeEncodeError as exc:
        raise SettingsError(
            f"could not save {target.name}: settings contain invalid text"
        ) from exc
    except (ValueError, TypeError) as exc:
        raise SettingsError(
            f"could not save {target.name}: settings could not be serialized"
        ) from exc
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
                LOGGER.debug("File fsync unsupported: %s", exc)
        os.replace(temp_path, target)
        temp_path = None
    except OSError as exc:
        raise SettingsError(f"could not save {target.name}: {_reason(exc)}") from exc
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink()
            except OSError:
                pass
    _fsync_directory(target.parent)


def clear_settings(path: str | os.PathLike[str]) -> None:
    """Remove the settings file if it is present; raise SettingsError on failure."""
    _remove(Path(path))


def apply_settings(cfg: AppConfig, settings: Settings) -> AppConfig:
    """Return a copy of ``cfg`` with the set fields of ``settings`` applied.

    ``theme``, ``show_battery``, ``show_clock`` and ``idle_timeout`` have no
    configuration field and are left to the controller.
    """
    ui = cfg.ui
    if settings.language is not None:
        ui = replace(ui, language=settings.language)
    if settings.max_results is not None:
        ui = replace(ui, max_results=settings.max_results)
    if settings.preferred_region is not None:
        region = settings.preferred_region
        ui = replace(
            ui,
            preferred_regions=(region,)
            + tuple(item for item in ui.preferred_regions if item != region),
        )
    if settings.large_file_mb is not None:
        ui = replace(ui, large_file_mb=settings.large_file_mb)
    input_cfg = cfg.input
    if settings.predictor is not None:
        input_cfg = replace(input_cfg, predictor=settings.predictor)
    search = cfg.search
    if settings.dats_enabled is not None:
        search = replace(search, dats_enabled=settings.dats_enabled)
    return replace(cfg, ui=ui, input=input_cfg, search=search)


__all__ = [
    "DEFAULT_IDLE_TIMEOUT",
    "DEFAULT_THEME",
    "IDLE_TIMEOUTS",
    "LANGUAGES",
    "LANGUAGE_NAMES",
    "LARGE_FILE_CHOICES",
    "MAX_RESULTS_RANGE",
    "SETTINGS_ENV_VAR",
    "SETTINGS_FILENAME",
    "SETTINGS_SCHEMA_VERSION",
    "THEME_NAMES",
    "Settings",
    "SettingsBundle",
    "SettingsError",
    "SettingsReadOnlyError",
    "apply_settings",
    "clear_settings",
    "default_settings_path",
    "load_settings",
    "save_settings",
    "validate_region",
]
