"""Strict configuration parsing, validation, dotenv and API key resolution."""

from __future__ import annotations

import json
import math
import os
import re
import stat
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlsplit

import i18n

PROJECT_ROOT = Path(__file__).resolve().parent.parent
_IDENT_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_INT_RE = re.compile(r"^-?[0-9]+$")
_FLOAT_RE = re.compile(r"^-?[0-9]+\.[0-9]+$")
_HOST_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")


class ConfigError(ValueError):
    """Configuration or parser error with source position and key path."""

    def __init__(
        self,
        source: str,
        line: int,
        col: int,
        message: str,
        key_path: str = "",
        *,
        missing_file: bool = False,
    ) -> None:
        self.source = str(source)
        self.line = int(line)
        self.col = int(col)
        self.message = str(message)
        self.key_path = str(key_path)
        self.missing_file = bool(missing_file)
        location = f"{self.source}:{self.line}:{self.col}" if self.line > 0 else self.source
        path_part = f": {self.key_path}" if self.key_path else ""
        super().__init__(f"{location}{path_part}: {self.message}")


class _Line:
    __slots__ = ("number", "raw", "indent", "content")

    def __init__(self, number: int, raw: str, indent: int, content: str) -> None:
        self.number = number
        self.raw = raw
        self.indent = indent
        self.content = content


class _YamlParser:
    def __init__(self, text: str, source: str) -> None:
        self.source = source
        self.lines: list[_Line] = []
        self.positions: dict[tuple[Any, ...], tuple[int, int]] = {}
        self.index = 0
        if not isinstance(text, str):
            raise ConfigError(source, 1, 1, "YAML input must be text")
        if text.startswith("\ufeff"):
            raise ConfigError(source, 1, 1, "UTF-8 BOM is not allowed")
        for number, raw_line in enumerate(text.split("\n"), start=1):
            raw = raw_line[:-1] if raw_line.endswith("\r") else raw_line
            if "\r" in raw:
                raise ConfigError(source, number, raw.index("\r") + 1, "bare CR is not allowed")
            if "\t" in raw:
                raise ConfigError(source, number, raw.index("\t") + 1, "tabs are not allowed")
            stripped = raw.lstrip(" ")
            if not stripped.strip() or stripped.startswith("#"):
                continue
            indent = len(raw) - len(stripped)
            if indent % 2 != 0:
                raise ConfigError(source, number, indent + 1, "indentation must be a multiple of two spaces")
            content = stripped.rstrip(" ")
            if content in ("---", "...") or content.startswith("--- ") or content.startswith("... "):
                raise ConfigError(source, number, indent + 1, "unsupported YAML feature: multiple documents")
            self.lines.append(_Line(number, raw, indent, content))

    def _error(self, line: _Line, col: int, message: str) -> ConfigError:
        return ConfigError(self.source, line.number, col, message)

    def parse(self) -> tuple[dict[str, Any], dict[tuple[Any, ...], tuple[int, int]]]:
        if not self.lines:
            return {}, {}
        first = self.lines[0]
        if first.indent != 0:
            raise self._error(first, first.indent + 1, "document root must not be indented")
        value = self._parse_map(0, ())
        if self.index < len(self.lines):
            line = self.lines[self.index]
            raise self._error(line, line.indent + 1, "unexpected content")
        if not isinstance(value, dict):
            raise self._error(first, 1, "document root must be a mapping")
        return value, self.positions

    def _parse_map(self, indent: int, path: tuple[Any, ...]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        seen: dict[str, int] = {}
        while self.index < len(self.lines):
            line = self.lines[self.index]
            if line.indent < indent:
                break
            if line.indent > indent:
                raise self._error(line, line.indent + 1, "invalid indentation")
            content = line.content
            if content == "-" or content.startswith("- "):
                raise self._error(line, line.indent + 1, "sequence item is not allowed here")
            first_char = content[0]
            if first_char in "[{&*!|>%@`":
                raise self._error(line, line.indent + 1, "unsupported YAML feature")
            colon = content.find(":")
            if colon < 0:
                raise self._error(line, line.indent + 1, "expected 'key: value'")
            key = content[:colon]
            if not _IDENT_RE.match(key):
                raise self._error(line, line.indent + 1, "invalid key name")
            if colon + 1 < len(content) and content[colon + 1] != " ":
                raise self._error(line, line.indent + colon + 2, "expected a space after ':'")
            if key in seen:
                raise ConfigError(
                    self.source,
                    line.number,
                    line.indent + 1,
                    f"duplicate key (first defined at line {seen[key]})",
                    key_path=".".join(str(p) for p in path + (key,)),
                )
            seen[key] = line.number
            key_path = path + (key,)
            self.positions[key_path] = (line.number, line.indent + 1)
            rest = content[colon + 1:]
            if rest.strip() == "" or rest.lstrip(" ").startswith("#"):
                self.index += 1
                if self.index < len(self.lines) and self.lines[self.index].indent > indent:
                    child = self.lines[self.index]
                    if child.indent != indent + 2:
                        raise self._error(child, child.indent + 1, "invalid indentation")
                    if child.content == "-" or child.content.startswith("- "):
                        value = self._parse_sequence(indent + 2, key_path)
                    else:
                        value = self._parse_map(indent + 2, key_path)
                else:
                    value = None
            else:
                value_text = rest.lstrip(" ")
                value = self._parse_scalar(
                    value_text,
                    line,
                    line.indent + colon + 2,
                    key_path,
                )
                self.index += 1
                if self.index < len(self.lines) and self.lines[self.index].indent > indent:
                    nxt = self.lines[self.index]
                    raise self._error(nxt, nxt.indent + 1, "invalid indentation")
            result[key] = value
        return result

    def _parse_sequence(self, indent: int, path: tuple[Any, ...]) -> list[Any]:
        items: list[Any] = []
        while self.index < len(self.lines):
            line = self.lines[self.index]
            if line.indent < indent:
                break
            if line.indent > indent:
                raise self._error(line, line.indent + 1, "invalid indentation")
            content = line.content
            if not content.startswith("- "):
                raise self._error(line, line.indent + 1, "expected sequence item")
            item_text = content[2:].lstrip(" ")
            if not item_text.strip():
                raise self._error(line, line.indent + 1, "empty sequence item")
            if item_text.startswith("- ") or item_text == "-":
                raise self._error(line, line.indent + 3, "nested sequences are not supported")
            item_path = path + (len(items),)
            self.positions[item_path] = (line.number, line.indent + 3)
            value = self._parse_scalar(item_text, line, line.indent + 3, item_path)
            items.append(value)
            self.index += 1
        if not items:
            line = self.lines[self.index] if self.index < len(self.lines) else self.lines[-1]
            raise self._error(line, line.indent + 1, "sequence must not be empty")
        return items

    def _check_trailing(self, rest: str, line: _Line, col: int) -> None:
        if rest == "":
            return
        if rest.startswith(" ") and rest.lstrip(" ").startswith("#"):
            return
        raise self._error(line, col, "unexpected characters after quoted scalar")

    def _parse_scalar(self, text: str, line: _Line, col: int, path: tuple[Any, ...]) -> Any:
        text = text.rstrip(" ")
        if not text:
            raise self._error(line, col, "missing scalar value")
        if text.startswith('"'):
            i = 1
            escaped = False
            closed = -1
            while i < len(text):
                ch = text[i]
                if ch == "\\" and not escaped:
                    escaped = True
                    i += 1
                    continue
                if ch == '"' and not escaped:
                    closed = i
                    break
                escaped = False
                i += 1
            if closed < 0:
                raise self._error(line, col, "unterminated double-quoted string")
            raw_value = text[: closed + 1]
            if any(ord(ch) < 0x20 for ch in raw_value):
                raise self._error(line, col, "control characters are not allowed in strings")
            try:
                value = json.loads(raw_value)
            except json.JSONDecodeError as exc:
                raise self._error(line, col, "invalid double-quoted string") from exc
            if not isinstance(value, str):
                raise self._error(line, col, "invalid double-quoted string")
            self._check_trailing(text[closed + 1:], line, col + closed + 1)
            return value
        if text.startswith("'"):
            i = 1
            out: list[str] = []
            closed = -1
            while i < len(text):
                ch = text[i]
                if ch == "'":
                    if i + 1 < len(text) and text[i + 1] == "'":
                        out.append("'")
                        i += 2
                        continue
                    closed = i
                    break
                if ord(ch) < 0x20:
                    raise self._error(line, col, "control characters are not allowed in strings")
                out.append(ch)
                i += 1
            if closed < 0:
                raise self._error(line, col, "unterminated single-quoted string")
            self._check_trailing(text[closed + 1:], line, col + closed + 1)
            return "".join(out)
        first = text[0]
        if first in "[{&*!|>%@`":
            raise self._error(line, col, "unsupported YAML feature")
        if text in ("---", "...") or text.startswith("--- ") or text.startswith("... "):
            raise self._error(line, col, "unsupported YAML feature: multiple documents")
        if text.startswith("- "):
            raise self._error(line, col, "unsupported YAML feature: inline sequence")
        # Strip a trailing comment only when '#' is preceded by whitespace.
        cut = -1
        for idx, ch in enumerate(text):
            if ch == "#" and idx > 0 and text[idx - 1] == " ":
                cut = idx
                break
        if cut >= 0:
            text = text[:cut].rstrip(" ")
        if not text:
            return None
        if ": " in text:
            raise self._error(line, col, "plain scalar must not contain ': '")
        if text == "null" or text == "~":
            return None
        if text == "true":
            return True
        if text == "false":
            return False
        if _INT_RE.match(text):
            try:
                return int(text)
            except ValueError:
                return text
        if _FLOAT_RE.match(text):
            try:
                return float(text)
            except ValueError:
                return text
        return text


def parse_yaml(text: str, source: str = "<string>") -> dict[str, Any]:
    """Parse the strict YAML subset used by config.yaml."""
    parser = _YamlParser(text, source)
    data, _ = parser.parse()
    return data


def parse_yaml_with_positions(
    text: str, source: str = "<string>"
) -> tuple[dict[str, Any], dict[tuple[Any, ...], tuple[int, int]]]:
    parser = _YamlParser(text, source)
    return parser.parse()


def load_dotenv(path: str | os.PathLike[str]) -> dict[str, str]:
    """Load a dotenv file with explicit quoting and no shell expansion."""
    source = os.fspath(path)
    raw = Path(path).read_bytes()
    if raw.startswith(b"\xef\xbb\xbf"):
        raise ConfigError(source, 1, 1, "UTF-8 BOM is not allowed")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ConfigError(source, 1, 1, "file is not valid UTF-8") from exc
    values: dict[str, str] = {}
    seen: dict[str, int] = {}
    for number, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        work = line.lstrip(" ")
        offset = len(line) - len(work)
        if work.startswith("export "):
            work = work[7:]
            offset += 7
        if "=" not in work:
            raise ConfigError(source, number, offset + 1, "expected NAME=VALUE")
        name, rest = work.split("=", 1)
        name = name.strip()
        if not _ENV_NAME_RE.match(name):
            raise ConfigError(source, number, offset + 1, "invalid variable name")
        if name in seen:
            raise ConfigError(
                source,
                number,
                offset + 1,
                f"duplicate variable (first defined at line {seen[name]})",
            )
        seen[name] = number
        rest = rest.lstrip(" ")
        value_col = offset + len(work) - len(rest) + 1
        if rest.startswith("'"):
            i = 1
            out: list[str] = []
            closed = -1
            while i < len(rest):
                ch = rest[i]
                if ch == "'":
                    closed = i
                    break
                if ch in "\r\n":
                    raise ConfigError(source, number, value_col + i, "invalid single-quoted value")
                out.append(ch)
                i += 1
            if closed < 0:
                raise ConfigError(source, number, value_col, "unterminated single-quoted value")
            tail = rest[closed + 1:]
            if tail.strip() and not (tail.startswith(" ") and tail.lstrip(" ").startswith("#")):
                raise ConfigError(source, number, value_col + closed + 1, "unexpected characters after quoted value")
            value = "".join(out)
        elif rest.startswith('"'):
            i = 1
            out = []
            closed = -1
            while i < len(rest):
                ch = rest[i]
                if ch == "\\":
                    if i + 1 >= len(rest):
                        raise ConfigError(source, number, value_col + i, "unterminated escape")
                    nxt = rest[i + 1]
                    if nxt not in ("\\", '"'):
                        raise ConfigError(source, number, value_col + i, "unsupported escape sequence")
                    out.append(nxt)
                    i += 2
                    continue
                if ch == '"':
                    closed = i
                    break
                if ch in "\r\n":
                    raise ConfigError(source, number, value_col + i, "invalid double-quoted value")
                out.append(ch)
                i += 1
            if closed < 0:
                raise ConfigError(source, number, value_col, "unterminated double-quoted value")
            tail = rest[closed + 1:]
            if tail.strip() and not (tail.startswith(" ") and tail.lstrip(" ").startswith("#")):
                raise ConfigError(source, number, value_col + closed + 1, "unexpected characters after quoted value")
            value = "".join(out)
        else:
            cut = len(rest)
            for idx, ch in enumerate(rest):
                if ch == "#" and idx > 0 and rest[idx - 1] == " ":
                    cut = idx
                    break
                if ch == "#" and idx == 0:
                    cut = 0
                    break
            value = rest[:cut].strip(" ")
        values[name] = value
    return values


@dataclass(frozen=True)
class LLMConfig:
    base_url: str = "https://api.minimax.io/anthropic"
    api_key: str = field(default="", repr=False)
    api_key_env: str = "ANTHROPIC_API_KEY"
    model: str = "MiniMax-M4"
    max_tokens: int = 8192
    thinking: str | None = "adaptive"
    effort: str | None = "low"
    timeout_s: int = 60
    read_timeout_s: int = 10
    retries: int = 2
    anthropic_version: str = "2023-06-01"


@dataclass(frozen=True)
class UIConfig:
    language: str = "auto"
    max_results: int = 8
    preferred_regions: tuple[str, ...] = ("USA", "World", "Europe")
    large_file_mb: int = 512
    color: str = "auto"


@dataclass(frozen=True)
class PathsConfig:
    roms_root: Path = Path("/userdata/roms")
    state_dir: Path = Path("/userdata/system/knulli-rom-agent")
    temp_dir: Path | None = None
    bios_root: Path = Path("/userdata/bios")

    @property
    def effective_temp_dir(self) -> Path:
        if self.temp_dir is None:
            return self.state_dir / "tmp"
        return self.temp_dir

    @property
    def log_file(self) -> Path:
        return self.state_dir / "agent.log"


@dataclass(frozen=True)
class SearchConfig:
    max_items: int = 8
    max_files_per_item: int = 200
    max_candidates: int = 50
    page_size: int = 50
    max_pages: int = 2
    query_max_chars: int = 256
    metadata_delay_ms: int = 250
    cache_max_entries: int = 64
    cache_ttl_s: int = 3600
    timeout_s: int = 20
    retries: int = 2
    metadata_workers: int = 4
    dats_enabled: bool = True
    dats_refresh_days: int = 30


@dataclass(frozen=True)
class ExtractConfig:
    max_zip_entries: int = 200
    max_extract_file_mb: int = 1024
    max_extract_total_mb: int = 2048
    max_extract_ratio: int = 100
    max_7z_mb: int = 128


@dataclass(frozen=True)
class DownloadConfig:
    allowed_hosts: tuple[str, ...] = ("archive.org", "*.archive.org")
    connect_timeout_s: int = 20
    read_timeout_s: int = 30
    stall_timeout_s: int = 60
    max_attempts: int = 3
    retry_backoff_base_s: int = 2
    retry_backoff_max_s: int = 60
    max_redirects: int = 5
    chunk_size_bytes: int = 65536
    max_download_mb: int = 2048
    free_space_factor: float = 1.1
    min_free_reserve_mb: int = 1024
    cleanup_max_age_h: int = 24
    extract: ExtractConfig = field(default_factory=ExtractConfig)


@dataclass(frozen=True)
class InputConfig:
    predictor: bool = True
    max_suggestions: int = 4


@dataclass(frozen=True)
class StateConfig:
    history_limit: int = 200
    user_lexicon_limit: int = 2000
    max_state_file_bytes: int = 1048576
    log_max_bytes: int = 1048576
    log_backups: int = 2


@dataclass(frozen=True)
class AppConfig:
    llm: LLMConfig = field(default_factory=LLMConfig)
    ui: UIConfig = field(default_factory=UIConfig)
    paths: PathsConfig = field(default_factory=PathsConfig)
    search: SearchConfig = field(default_factory=SearchConfig)
    download: DownloadConfig = field(default_factory=DownloadConfig)
    input: InputConfig = field(default_factory=InputConfig)
    state: StateConfig = field(default_factory=StateConfig)


@dataclass(frozen=True)
class ConfigOverrides:
    roms_root: str | None = None
    state_dir: str | None = None
    lang: str | None = None
    color: str | None = None
    no_predictor: bool = False


@dataclass(frozen=True)
class ApiKey:
    _value: str = field(repr=False, compare=False)

    def __init__(self, value: str) -> None:
        if not isinstance(value, str):
            raise ValueError("API key must be a string")
        cleaned = value.strip(" \t")
        if not cleaned:
            raise ValueError("API key is empty")
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F or 0x80 <= ord(ch) <= 0x9F for ch in cleaned):
            raise ValueError("API key must not contain control characters")
        object.__setattr__(self, "_value", cleaned)

    def reveal(self) -> str:
        return self._value

    def __bool__(self) -> bool:
        return bool(self._value)

    def __repr__(self) -> str:
        return "<redacted>"

    def __str__(self) -> str:
        return "<redacted>"


@dataclass(frozen=True)
class KeyWarning:
    code: str
    source: str
    i18n_key: str
    params: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class KeyResolution:
    key: ApiKey | None
    source: str
    warnings: list[KeyWarning] = field(default_factory=list)


def _pos(positions: Mapping[tuple[Any, ...], tuple[int, int]], path: tuple[Any, ...]) -> tuple[int, int]:
    if path in positions:
        return positions[path]
    for length in range(len(path) - 1, -1, -1):
        sub = path[:length]
        if sub in positions:
            return positions[sub]
    return (1, 1)


def _schema_error(
    source: str,
    positions: Mapping[tuple[Any, ...], tuple[int, int]],
    path: tuple[Any, ...],
    message: str,
) -> ConfigError:
    line, col = _pos(positions, path)
    key_path = ".".join(str(p) for p in path)
    return ConfigError(source, line, col, f"config_error: {message}", key_path=key_path)


def _section(
    data: Mapping[str, Any],
    key: str,
    allowed: tuple[str, ...],
    positions: Mapping[tuple[Any, ...], tuple[int, int]],
    source: str,
) -> dict[str, Any]:
    value = data.get(key, {})
    if not isinstance(value, dict):
        raise _schema_error(source, positions, (key,), "expected a mapping")
    for child in value:
        if child not in allowed:
            raise _schema_error(source, positions, (key, child), "unknown key")
    return value


def _bool(value: Any, source: str, positions: Mapping[tuple[Any, ...], tuple[int, int]], path: tuple[Any, ...]) -> bool:
    if not isinstance(value, bool):
        raise _schema_error(source, positions, path, "expected a boolean")
    return value


def _int(
    value: Any,
    source: str,
    positions: Mapping[tuple[Any, ...], tuple[int, int]],
    path: tuple[Any, ...],
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise _schema_error(source, positions, path, "expected an integer")
    if minimum is not None and maximum is not None and not (minimum <= value <= maximum):
        raise _schema_error(source, positions, path, f"expected an integer between {minimum} and {maximum}")
    if minimum is not None and value < minimum:
        raise _schema_error(source, positions, path, f"expected an integer >= {minimum}")
    if maximum is not None and value > maximum:
        raise _schema_error(source, positions, path, f"expected an integer <= {maximum}")
    return value


def _float(
    value: Any,
    source: str,
    positions: Mapping[tuple[Any, ...], tuple[int, int]],
    path: tuple[Any, ...],
    minimum: float,
    maximum: float,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _schema_error(source, positions, path, "expected a number")
    result = float(value)
    if not math.isfinite(result) or not (minimum <= result <= maximum):
        raise _schema_error(source, positions, path, f"expected a number between {minimum} and {maximum}")
    return result


def _str(
    value: Any,
    source: str,
    positions: Mapping[tuple[Any, ...], tuple[int, int]],
    path: tuple[Any, ...],
    *,
    allow_empty: bool = False,
    min_len: int = 0,
    max_len: int | None = None,
    no_controls: bool = False,
    secret: bool = False,
) -> str:
    if not isinstance(value, str):
        raise _schema_error(source, positions, path, "expected a string")
    if not allow_empty and value == "":
        raise _schema_error(source, positions, path, "expected a non-empty string")
    if min_len and len(value) < min_len:
        raise _schema_error(source, positions, path, f"expected a string of at least {min_len} characters")
    if max_len is not None and len(value) > max_len:
        raise _schema_error(source, positions, path, f"expected a string of at most {max_len} characters")
    if no_controls and _CONTROL_RE.search(value):
        raise _schema_error(source, positions, path, "must not contain control characters")
    if secret and _CONTROL_RE.search(value):
        raise _schema_error(source, positions, path, "must not contain control characters")
    return value


def _enum(
    value: Any,
    allowed: tuple[Any, ...],
    source: str,
    positions: Mapping[tuple[Any, ...], tuple[int, int]],
    path: tuple[Any, ...],
    nullable: bool = False,
) -> Any:
    if value is None and nullable:
        return None
    if value not in allowed:
        labels = ", ".join(str(a) for a in allowed)
        suffix = ", null" if nullable else ""
        raise _schema_error(source, positions, path, f"expected one of: {labels}{suffix}")
    return value


def _str_list(
    value: Any,
    source: str,
    positions: Mapping[tuple[Any, ...], tuple[int, int]],
    path: tuple[Any, ...],
) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise _schema_error(source, positions, path, "expected a list of strings")
    return list(value)


def _validate_host_pattern(pattern: str) -> bool:
    if not pattern or pattern != pattern.lower() or _CONTROL_RE.search(pattern):
        return False
    if "://" in pattern or "/" in pattern or ":" in pattern or "@" in pattern or " " in pattern:
        return False
    base = pattern[2:] if pattern.startswith("*.") else pattern
    if "." not in base:
        return False
    labels = base.split(".")
    if any(not _HOST_LABEL_RE.match(label) for label in labels):
        return False
    return True


def _validate_paths(
    paths: PathsConfig,
    source: str,
    positions: Mapping[tuple[Any, ...], tuple[int, int]],
) -> None:
    for label in ("roms_root", "state_dir", "bios_root"):
        value = getattr(paths, label)
        if not value.is_absolute() or str(value).startswith("~"):
            raise _schema_error(source, positions, ("paths", label), "expected an absolute path")
    if paths.temp_dir is not None:
        if not paths.temp_dir.is_absolute() or str(paths.temp_dir).startswith("~"):
            raise _schema_error(source, positions, ("paths", "temp_dir"), "expected an absolute path or an empty value")
    roms = os.path.normpath(os.fspath(paths.roms_root))
    state = os.path.normpath(os.fspath(paths.state_dir))
    try:
        roms_in_state = os.path.commonpath([roms, state]) == state
        state_in_roms = os.path.commonpath([roms, state]) == roms
    except ValueError:
        raise _schema_error(source, positions, ("paths", "state_dir"), "paths must share a filesystem root")
    if roms_in_state or state_in_roms:
        raise _schema_error(
            source,
            positions,
            ("paths", "state_dir"),
            "state_dir and roms_root must not be nested",
        )
    if paths.temp_dir is not None:
        temp = os.path.normpath(os.fspath(paths.temp_dir))
        try:
            inside = os.path.commonpath([state, temp]) == state
        except ValueError:
            inside = False
        if not inside:
            raise _schema_error(
                source,
                positions,
                ("paths", "temp_dir"),
                "must be inside paths.state_dir; leave paths.temp_dir empty to derive <state_dir>/tmp",
            )


def _build_config(
    data: dict[str, Any],
    positions: Mapping[tuple[Any, ...], tuple[int, int]],
    source: str,
) -> AppConfig:
    """Build the configuration of the file; the caller validates the paths."""
    top_allowed = ("llm", "ui", "paths", "search", "download", "input", "state")
    if not isinstance(data, dict):
        raise ConfigError(source, 1, 1, "config_error: root must be a mapping", key_path="")
    for key in data:
        if key not in top_allowed:
            raise _schema_error(source, positions, (key,), "unknown key")

    llm_raw = _section(
        data,
        "llm",
        (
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
        positions,
        source,
    )
    base_url = _str(llm_raw.get("base_url", LLMConfig.base_url), source, positions, ("llm", "base_url"), no_controls=True)
    parsed_url = urlsplit(base_url)
    if (
        parsed_url.scheme != "https"
        or not parsed_url.hostname
        or parsed_url.username is not None
        or parsed_url.password is not None
        or parsed_url.query
        or parsed_url.fragment
    ):
        raise _schema_error(source, positions, ("llm", "base_url"), "expected an https URL with a host and no userinfo, query or fragment")
    api_key = _str(llm_raw.get("api_key", ""), source, positions, ("llm", "api_key"), allow_empty=True, no_controls=True, secret=True)
    api_key_env = _str(llm_raw.get("api_key_env", LLMConfig.api_key_env), source, positions, ("llm", "api_key_env"), no_controls=True)
    if not _ENV_NAME_RE.match(api_key_env):
        raise _schema_error(source, positions, ("llm", "api_key_env"), "expected an environment variable name")
    model = _str(llm_raw.get("model", LLMConfig.model), source, positions, ("llm", "model"), min_len=1, max_len=128, no_controls=True)
    max_tokens = _int(llm_raw.get("max_tokens", LLMConfig.max_tokens), source, positions, ("llm", "max_tokens"), 1024, 16384)
    thinking = _enum(
        llm_raw.get("thinking", LLMConfig.thinking),
        ("adaptive", "disabled"),
        source,
        positions,
        ("llm", "thinking"),
        nullable=True,
    )
    effort = _enum(
        llm_raw.get("effort", LLMConfig.effort),
        ("low", "medium", "high", "xhigh", "max"),
        source,
        positions,
        ("llm", "effort"),
        nullable=True,
    )
    timeout_s = _int(llm_raw.get("timeout_s", LLMConfig.timeout_s), source, positions, ("llm", "timeout_s"), 1, 300)
    read_timeout_s = _int(llm_raw.get("read_timeout_s", LLMConfig.read_timeout_s), source, positions, ("llm", "read_timeout_s"), 5, 20)
    retries = _int(llm_raw.get("retries", LLMConfig.retries), source, positions, ("llm", "retries"), 0, 5)
    anthropic_version = _str(
        llm_raw.get("anthropic_version", LLMConfig.anthropic_version),
        source,
        positions,
        ("llm", "anthropic_version"),
        no_controls=True,
    )
    llm = LLMConfig(
        base_url=base_url,
        api_key=api_key,
        api_key_env=api_key_env,
        model=model,
        max_tokens=max_tokens,
        thinking=thinking,
        effort=effort,
        timeout_s=timeout_s,
        read_timeout_s=read_timeout_s,
        retries=retries,
        anthropic_version=anthropic_version,
    )

    ui_raw = _section(data, "ui", ("language", "max_results", "preferred_regions", "large_file_mb", "color"), positions, source)
    language = _enum(
        ui_raw.get("language", UIConfig.language),
        ("auto", *i18n.SUPPORTED_LANGUAGES),
        source,
        positions,
        ("ui", "language"),
    )
    max_results = _int(ui_raw.get("max_results", UIConfig.max_results), source, positions, ("ui", "max_results"), 1, 8)
    preferred = _str_list(
        ui_raw.get("preferred_regions", list(UIConfig.preferred_regions)),
        source,
        positions,
        ("ui", "preferred_regions"),
    )
    if not preferred:
        raise _schema_error(source, positions, ("ui", "preferred_regions"), "must not be empty")
    seen_regions: set[str] = set()
    for item in preferred:
        if not (1 <= len(item) <= 32) or _CONTROL_RE.search(item):
            raise _schema_error(source, positions, ("ui", "preferred_regions"), "each region must be 1 to 32 characters without controls")
        folded = item.casefold()
        if folded in seen_regions:
            raise _schema_error(source, positions, ("ui", "preferred_regions"), "regions must be unique")
        seen_regions.add(folded)
    large_file_mb = _int(ui_raw.get("large_file_mb", UIConfig.large_file_mb), source, positions, ("ui", "large_file_mb"), 1, 65536)
    color = _enum(ui_raw.get("color", UIConfig.color), ("auto", "always", "never"), source, positions, ("ui", "color"))
    ui = UIConfig(
        language=language,
        max_results=max_results,
        preferred_regions=tuple(preferred),
        large_file_mb=large_file_mb,
        color=color,
    )

    paths_raw = _section(data, "paths", ("roms_root", "state_dir", "temp_dir", "bios_root"), positions, source)

    def _path_value(key: str, default: str, allow_empty: bool = False) -> Path | None:
        raw_value = paths_raw.get(key, default)
        text = _str(
            raw_value,
            source,
            positions,
            ("paths", key),
            allow_empty=allow_empty,
            no_controls=True,
        )
        if text == "":
            return None
        if text.startswith("~") or not os.path.isabs(text):
            raise _schema_error(source, positions, ("paths", key), "expected an absolute path")
        return Path(os.path.normpath(text))

    roms_root = _path_value("roms_root", "/userdata/roms")
    state_dir = _path_value("state_dir", "/userdata/system/knulli-rom-agent")
    temp_dir = _path_value("temp_dir", "", allow_empty=True)
    bios_root = _path_value("bios_root", "/userdata/bios")
    paths = PathsConfig(
        roms_root=roms_root,  # type: ignore[arg-type]
        state_dir=state_dir,  # type: ignore[arg-type]
        temp_dir=temp_dir,
        bios_root=bios_root,  # type: ignore[arg-type]
    )

    search_raw = _section(
        data,
        "search",
        (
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
        positions,
        source,
    )
    page_size = _int(search_raw.get("page_size", SearchConfig.page_size), source, positions, ("search", "page_size"), 1, 100)
    max_pages = _int(search_raw.get("max_pages", SearchConfig.max_pages), source, positions, ("search", "max_pages"), 1, 5)
    if page_size * max_pages > 10000:
        raise _schema_error(source, positions, ("search", "max_pages"), "page_size * max_pages must not exceed 10000")
    search = SearchConfig(
        max_items=_int(search_raw.get("max_items", SearchConfig.max_items), source, positions, ("search", "max_items"), 1, 20),
        max_files_per_item=_int(search_raw.get("max_files_per_item", SearchConfig.max_files_per_item), source, positions, ("search", "max_files_per_item"), 1, 500),
        max_candidates=_int(search_raw.get("max_candidates", SearchConfig.max_candidates), source, positions, ("search", "max_candidates"), 1, 100),
        page_size=page_size,
        max_pages=max_pages,
        query_max_chars=_int(search_raw.get("query_max_chars", SearchConfig.query_max_chars), source, positions, ("search", "query_max_chars"), 32, 512),
        metadata_delay_ms=_int(search_raw.get("metadata_delay_ms", SearchConfig.metadata_delay_ms), source, positions, ("search", "metadata_delay_ms"), 0, 5000),
        cache_max_entries=_int(search_raw.get("cache_max_entries", SearchConfig.cache_max_entries), source, positions, ("search", "cache_max_entries"), 1, 512),
        cache_ttl_s=_int(search_raw.get("cache_ttl_s", SearchConfig.cache_ttl_s), source, positions, ("search", "cache_ttl_s"), 1, 86400),
        timeout_s=_int(search_raw.get("timeout_s", SearchConfig.timeout_s), source, positions, ("search", "timeout_s"), 5, 120),
        retries=_int(search_raw.get("retries", SearchConfig.retries), source, positions, ("search", "retries"), 0, 5),
        metadata_workers=_int(search_raw.get("metadata_workers", SearchConfig.metadata_workers), source, positions, ("search", "metadata_workers"), 1, 8),
        dats_enabled=_bool(search_raw.get("dats_enabled", SearchConfig.dats_enabled), source, positions, ("search", "dats_enabled")),
        dats_refresh_days=_int(search_raw.get("dats_refresh_days", SearchConfig.dats_refresh_days), source, positions, ("search", "dats_refresh_days"), 1, 365),
    )

    download_raw = _section(
        data,
        "download",
        (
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
        positions,
        source,
    )
    allowed_hosts = _str_list(
        download_raw.get("allowed_hosts", list(DownloadConfig.allowed_hosts)),
        source,
        positions,
        ("download", "allowed_hosts"),
    )
    if not allowed_hosts:
        raise _schema_error(source, positions, ("download", "allowed_hosts"), "must not be empty")
    seen_hosts: set[str] = set()
    for host in allowed_hosts:
        if not _validate_host_pattern(host):
            raise _schema_error(source, positions, ("download", "allowed_hosts"), "each host pattern must be a lowercase host or *.host with at least one dot")
        if host in seen_hosts:
            raise _schema_error(source, positions, ("download", "allowed_hosts"), "hosts must be unique")
        seen_hosts.add(host)
    extract_raw = download_raw.get("extract", {})
    if not isinstance(extract_raw, dict):
        raise _schema_error(source, positions, ("download", "extract"), "expected a mapping")
    for key in extract_raw:
        if key not in ("max_zip_entries", "max_extract_file_mb", "max_extract_total_mb", "max_extract_ratio", "max_7z_mb"):
            raise _schema_error(source, positions, ("download", "extract", key), "unknown key")
    extract = ExtractConfig(
        max_zip_entries=_int(extract_raw.get("max_zip_entries", ExtractConfig.max_zip_entries), source, positions, ("download", "extract", "max_zip_entries"), 1, 10000),
        max_extract_file_mb=_int(extract_raw.get("max_extract_file_mb", ExtractConfig.max_extract_file_mb), source, positions, ("download", "extract", "max_extract_file_mb"), 1, 8192),
        max_extract_total_mb=_int(extract_raw.get("max_extract_total_mb", ExtractConfig.max_extract_total_mb), source, positions, ("download", "extract", "max_extract_total_mb"), 1, 16384),
        max_extract_ratio=_int(extract_raw.get("max_extract_ratio", ExtractConfig.max_extract_ratio), source, positions, ("download", "extract", "max_extract_ratio"), 10, 1000),
        max_7z_mb=_int(extract_raw.get("max_7z_mb", ExtractConfig.max_7z_mb), source, positions, ("download", "extract", "max_7z_mb"), 1, 1024),
    )
    download = DownloadConfig(
        allowed_hosts=tuple(allowed_hosts),
        connect_timeout_s=_int(download_raw.get("connect_timeout_s", DownloadConfig.connect_timeout_s), source, positions, ("download", "connect_timeout_s"), 1, 60),
        read_timeout_s=_int(download_raw.get("read_timeout_s", DownloadConfig.read_timeout_s), source, positions, ("download", "read_timeout_s"), 1, 120),
        stall_timeout_s=_int(download_raw.get("stall_timeout_s", DownloadConfig.stall_timeout_s), source, positions, ("download", "stall_timeout_s"), 5, 300),
        max_attempts=_int(download_raw.get("max_attempts", DownloadConfig.max_attempts), source, positions, ("download", "max_attempts"), 1, 5),
        retry_backoff_base_s=_int(download_raw.get("retry_backoff_base_s", DownloadConfig.retry_backoff_base_s), source, positions, ("download", "retry_backoff_base_s"), 1, 60),
        retry_backoff_max_s=_int(download_raw.get("retry_backoff_max_s", DownloadConfig.retry_backoff_max_s), source, positions, ("download", "retry_backoff_max_s"), 1, 60),
        max_redirects=_int(download_raw.get("max_redirects", DownloadConfig.max_redirects), source, positions, ("download", "max_redirects"), 0, 10),
        chunk_size_bytes=_int(download_raw.get("chunk_size_bytes", DownloadConfig.chunk_size_bytes), source, positions, ("download", "chunk_size_bytes"), 4096, 1048576),
        max_download_mb=_int(download_raw.get("max_download_mb", DownloadConfig.max_download_mb), source, positions, ("download", "max_download_mb"), 1, 16384),
        free_space_factor=_float(download_raw.get("free_space_factor", DownloadConfig.free_space_factor), source, positions, ("download", "free_space_factor"), 1.0, 3.0),
        min_free_reserve_mb=_int(download_raw.get("min_free_reserve_mb", DownloadConfig.min_free_reserve_mb), source, positions, ("download", "min_free_reserve_mb"), 0, 8192),
        cleanup_max_age_h=_int(download_raw.get("cleanup_max_age_h", DownloadConfig.cleanup_max_age_h), source, positions, ("download", "cleanup_max_age_h"), 1, 720),
        extract=extract,
    )

    input_raw = _section(data, "input", ("predictor", "max_suggestions"), positions, source)
    input_cfg = InputConfig(
        predictor=_bool(input_raw.get("predictor", InputConfig.predictor), source, positions, ("input", "predictor")),
        max_suggestions=_int(input_raw.get("max_suggestions", InputConfig.max_suggestions), source, positions, ("input", "max_suggestions"), 1, 6),
    )

    state_raw = _section(
        data,
        "state",
        ("history_limit", "user_lexicon_limit", "max_state_file_bytes", "log_max_bytes", "log_backups"),
        positions,
        source,
    )
    state = StateConfig(
        history_limit=_int(state_raw.get("history_limit", StateConfig.history_limit), source, positions, ("state", "history_limit"), 10, 1000),
        user_lexicon_limit=_int(state_raw.get("user_lexicon_limit", StateConfig.user_lexicon_limit), source, positions, ("state", "user_lexicon_limit"), 100, 10000),
        max_state_file_bytes=_int(state_raw.get("max_state_file_bytes", StateConfig.max_state_file_bytes), source, positions, ("state", "max_state_file_bytes"), 1024, 16777216),
        log_max_bytes=_int(state_raw.get("log_max_bytes", StateConfig.log_max_bytes), source, positions, ("state", "log_max_bytes"), 4096, 16777216),
        log_backups=_int(state_raw.get("log_backups", StateConfig.log_backups), source, positions, ("state", "log_backups"), 0, 10),
    )

    return AppConfig(llm=llm, ui=ui, paths=paths, search=search, download=download, input=input_cfg, state=state)


def _apply_overrides(
    cfg: AppConfig,
    overrides: ConfigOverrides,
    source: str,
    positions: Mapping[tuple[Any, ...], tuple[int, int]],
) -> AppConfig:
    paths = cfg.paths
    roms_root = paths.roms_root
    state_dir = paths.state_dir
    ui = cfg.ui
    input_cfg = cfg.input
    if overrides.roms_root is not None:
        value = overrides.roms_root
        if not isinstance(value, str) or not value or _CONTROL_RE.search(value):
            raise _schema_error(source, positions, ("paths", "roms_root"), "override must be a non-empty path without controls")
        roms_root = Path(os.path.abspath(value))
    if overrides.state_dir is not None:
        value = overrides.state_dir
        if not isinstance(value, str) or not value or _CONTROL_RE.search(value):
            raise _schema_error(source, positions, ("paths", "state_dir"), "override must be a non-empty path without controls")
        state_dir = Path(os.path.abspath(value))
    if overrides.lang is not None:
        language = _enum(
            overrides.lang,
            i18n.SUPPORTED_LANGUAGES,
            source,
            positions,
            ("ui", "language"),
        )
        ui = replace(ui, language=language)
    if overrides.color is not None:
        color = _enum(overrides.color, ("auto", "always", "never"), source, positions, ("ui", "color"))
        ui = replace(ui, color=color)
    if overrides.no_predictor:
        input_cfg = replace(input_cfg, predictor=False)
    paths = replace(paths, roms_root=roms_root, state_dir=state_dir)
    _validate_paths(paths, source, positions)
    return replace(cfg, ui=ui, paths=paths, input=input_cfg)


def apply_overrides(cfg: AppConfig, overrides: ConfigOverrides) -> AppConfig:
    """Return a copy of ``cfg`` with the command-line overrides applied.

    An override names the ROMs root, the state directory, the language, the
    color mode or the predictor; every other value stays as it is.  The paths
    are validated again after the override.
    """
    return _apply_overrides(cfg, overrides, "<overrides>", {})


def load_config(
    path: str | os.PathLike[str] | None = None,
    *,
    overrides: ConfigOverrides | None = None,
    env: Mapping[str, str] | None = None,
    project_root: str | os.PathLike[str] | None = None,
) -> AppConfig:
    """Load config.yaml with strict schema validation and defaults."""
    root = Path(project_root) if project_root is not None else PROJECT_ROOT
    explicit = path is not None
    config_path = Path(path) if explicit else root / "config.yaml"
    source = os.fspath(config_path)
    try:
        raw = config_path.read_bytes()
    except FileNotFoundError as exc:
        raise ConfigError(source, 0, 0, "configuration file not found", key_path="config", missing_file=True) from exc
    except OSError as exc:
        raise ConfigError(source, 0, 0, "configuration file is not readable", key_path="config", missing_file=True) from exc
    if config_path.is_dir():
        raise ConfigError(source, 0, 0, "configuration path is not a file", key_path="config", missing_file=True)
    if raw.startswith(b"\xef\xbb\xbf"):
        raise ConfigError(source, 1, 1, "UTF-8 BOM is not allowed", key_path="config")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ConfigError(source, 1, 1, "file is not valid UTF-8", key_path="config") from exc
    data, positions = parse_yaml_with_positions(text, source=source)
    cfg = _build_config(data, positions, source)
    if overrides is None:
        _validate_paths(cfg.paths, source, positions)
        return cfg
    return _apply_overrides(cfg, overrides, source, positions)


def resolve_api_key(
    cfg: AppConfig,
    *,
    env: Mapping[str, str] | None = None,
    project_root: str | os.PathLike[str] | None = None,
    config_path: str | os.PathLike[str] | None = None,
) -> KeyResolution:
    """Resolve the API key from env, dotenv files or config, with warnings."""
    environ = os.environ if env is None else env
    root = Path(project_root) if project_root is not None else PROJECT_ROOT
    cfg_path = Path(config_path) if config_path is not None else root / "config.yaml"
    env_name = cfg.llm.api_key_env
    raw_value: str | None = None
    source = "missing"
    origin_file: Path | None = None
    origin_kind: str | None = None
    env_value = environ.get(env_name) if environ is not None else None
    if isinstance(env_value, str) and env_value.strip(" \t"):
        raw_value = env_value
        source = f"env:{env_name}"
    if raw_value is None:
        candidates: list[Path] = []
        local_dotenv = cfg_path.parent / ".env"
        project_dotenv = root / ".env"
        for candidate in (local_dotenv, project_dotenv):
            if candidate not in candidates:
                candidates.append(candidate)
        for dotenv_path in candidates:
            if not dotenv_path.is_file():
                continue
            values = load_dotenv(dotenv_path)
            candidate_value = values.get(env_name)
            if isinstance(candidate_value, str) and candidate_value.strip(" \t"):
                raw_value = candidate_value
                source = f"dotenv:{dotenv_path}"
                origin_file = dotenv_path
                origin_kind = "dotenv"
                break
    if raw_value is None and isinstance(cfg.llm.api_key, str) and cfg.llm.api_key.strip(" \t"):
        raw_value = cfg.llm.api_key
        source = f"config:{cfg_path}"
        origin_file = cfg_path
        origin_kind = "config"
    if raw_value is None:
        return KeyResolution(key=None, source="missing", warnings=[])
    try:
        key = ApiKey(raw_value)
    except ValueError as exc:
        origin_source = str(origin_file) if origin_file is not None else source
        raise ConfigError(origin_source, 0, 0, f"invalid API key: {exc}", key_path="llm.api_key") from exc
    warnings: list[KeyWarning] = []
    if origin_kind == "dotenv":
        warnings.append(
            KeyWarning(
                code="key_from_dotenv",
                source=source,
                i18n_key="key_warnings.dotenv",
                params={"source": str(origin_file), "env_var": env_name},
            )
        )
    elif origin_kind == "config":
        warnings.append(
            KeyWarning(
                code="key_from_config",
                source=source,
                i18n_key="key_warnings.config",
                params={"source": str(origin_file), "env_var": env_name},
            )
        )
    if origin_file is not None:
        try:
            st = os.stat(origin_file)
        except OSError:
            st = None
        if st is not None and (st.st_mode & 0o044):
            warnings.append(
                KeyWarning(
                    code="key_file_permissions",
                    source=str(origin_file),
                    i18n_key="key_warnings.permissions",
                    params={"source": str(origin_file), "env_var": env_name},
                )
            )
    return KeyResolution(key=key, source=source, warnings=warnings)
