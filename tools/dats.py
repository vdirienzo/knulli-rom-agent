"""No-Intro and Redump DAT parsing, indexing and cached catalog store.

Standard library only. All cache and network failures degrade to None or
DatError so DAT metadata never blocks a search or a download.
"""

from __future__ import annotations

import json
import os
import re
import stat
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, Iterable, Mapping

from utils.http import open_stream
from utils.text import UnsafeFilenameError, normalize, sanitize_filename, tokenize

_USER_AGENT = "KnulliROM-Agent/1.0"
_SOURCE_BASE = "https://raw.githubusercontent.com/libretro/libretro-database/"
_SOURCE_REF_PATTERN = re.compile(r"^[0-9a-f]{40}$")
_DAT_PATH_PATTERN = re.compile(r"^metadat/(no-intro|redump)/[^/]+\.dat$")
_DEFAULT_CATALOG = Path(__file__).resolve().parent.parent / "data" / "dats.json"
_MEMORY_CACHE_MAX = 8
_RETRY_BACKOFF_S = 300.0

_ROMAN_NUMERALS = {
    "ii": "2",
    "iii": "3",
    "iv": "4",
    "vi": "6",
    "vii": "7",
    "viii": "8",
    "ix": "9",
}

_TAG_GROUP_PATTERN = re.compile(r"\(([^()]*)\)|\[([^\[\]]*)\]")
_EXTENSION_PATTERN = re.compile(r"\.[A-Za-z0-9]{1,8}$")
_DISC_MARKER_PATTERN = re.compile(r"\b(disc|disk|cd|track)\s*(\d+)\b")


class DatError(Exception):
    """Raised for malformed DAT content or a failed DAT transfer."""


@dataclass(frozen=True)
class DatRom:
    name: str
    size: int | None = None
    crc: str | None = None
    md5: str | None = None
    sha1: str | None = None


@dataclass(frozen=True)
class DatGame:
    name: str
    region: str | None = None
    serial: str | None = None
    roms: tuple[DatRom, ...] = ()


def _normalize_hash(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip().upper()
    return cleaned or None


def _normalize_hex(value: str) -> str | None:
    cleaned = value.strip().upper()
    if cleaned and all(char in "0123456789ABCDEF" for char in cleaned):
        return cleaned
    return None


def _strip_tag_groups(text: str) -> str:
    current = text
    while True:
        updated = _TAG_GROUP_PATTERN.sub(" ", current)
        if updated == current:
            return current
        current = updated


def _title_tokens(text: str) -> tuple[str, ...]:
    if not isinstance(text, str):
        return ()
    cleaned = _strip_tag_groups(text).replace("&", " and ")
    tokens = [token for token in tokenize(cleaned) if token]
    mapped = [_ROMAN_NUMERALS.get(token, token) for token in tokens]
    if mapped and mapped[0] == "the":
        mapped = mapped[1:]
    return tuple(mapped)


def _base_title(name: str) -> str:
    if not isinstance(name, str):
        return ""
    cleaned = " ".join(_strip_tag_groups(name).split())
    return cleaned.strip(" -_:;,.~")


def _library_title_key(filename: str) -> str:
    if not isinstance(filename, str):
        return ""
    text = _EXTENSION_PATTERN.sub("", filename.strip())
    markers: list[str] = []

    def replace_tag(match: re.Match[str]) -> str:
        content = match.group(1) if match.group(1) is not None else match.group(2)
        if content is None:
            return " "
        normalized = normalize(content)
        for marker_match in _DISC_MARKER_PATTERN.finditer(normalized):
            kind = marker_match.group(1)
            number = int(marker_match.group(2))
            if kind == "track":
                marker = f"track {number}"
            else:
                marker = f"disc {number}"
            if marker not in markers:
                markers.append(marker)
        return " "

    current = text
    while True:
        updated = _TAG_GROUP_PATTERN.sub(replace_tag, current)
        if updated == current:
            break
        current = updated
    base_tokens = list(_title_tokens(current))
    return " ".join(base_tokens + markers)


def _canonical_rom_name(game: DatGame, extension: str) -> str | None:
    if not isinstance(extension, str):
        return None
    wanted = extension.strip().lower().lstrip(".")
    if not wanted:
        return None
    roms = getattr(game, "roms", None)
    if roms is None or len(roms) != 1:
        return None
    rom = roms[0]
    name = getattr(rom, "name", None)
    if not isinstance(name, str):
        return None
    suffix = os.path.splitext(name)[1].lower().lstrip(".")
    if suffix != wanted:
        return None
    try:
        cleaned = sanitize_filename(name)
    except (UnsafeFilenameError, ValueError):
        return None
    return cleaned or None


@dataclass(frozen=True)
class DatIndex:
    games: tuple[DatGame, ...] = ()
    _entries: tuple[tuple[DatGame, tuple[str, ...], str, frozenset[str]], ...] = field(
        init=False,
        repr=False,
        compare=False,
        hash=False,
    )
    _by_md5: Mapping[str, tuple[int, ...]] = field(
        init=False,
        repr=False,
        compare=False,
        hash=False,
    )
    _by_sha1: Mapping[str, tuple[int, ...]] = field(
        init=False,
        repr=False,
        compare=False,
        hash=False,
    )
    _by_crc: Mapping[str, tuple[int, ...]] = field(
        init=False,
        repr=False,
        compare=False,
        hash=False,
    )

    def __post_init__(self) -> None:
        games = tuple(self.games)
        object.__setattr__(self, "games", games)
        entries: list[tuple[DatGame, tuple[str, ...], str, frozenset[str]]] = []
        hash_lists: dict[str, dict[str, list[int]]] = {
            "md5": {},
            "sha1": {},
            "crc": {},
        }
        for game_index, game in enumerate(games):
            tokens = _title_tokens(getattr(game, "name", ""))
            entries.append((game, tokens, " ".join(tokens), frozenset(tokens)))
            for rom in getattr(game, "roms", ()):
                values = (
                    ("md5", getattr(rom, "md5", None)),
                    ("sha1", getattr(rom, "sha1", None)),
                    ("crc", getattr(rom, "crc", None)),
                )
                for kind, raw_value in values:
                    value = _normalize_hash(raw_value)
                    if value is None:
                        continue
                    bucket = hash_lists[kind].setdefault(value, [])
                    if game_index not in bucket:
                        bucket.append(game_index)
        object.__setattr__(self, "_entries", tuple(entries))
        for kind in ("md5", "sha1", "crc"):
            table = {
                key: tuple(indices) for key, indices in hash_lists[kind].items()
            }
            object.__setattr__(self, f"_by_{kind}", MappingProxyType(table))

    def __len__(self) -> int:
        return len(self.games)

    @staticmethod
    def base_title(name: str) -> str:
        return _base_title(name)

    @staticmethod
    def library_title_key(filename: str) -> str:
        return _library_title_key(filename)

    @staticmethod
    def canonical_rom_name(game: DatGame, extension: str) -> str | None:
        return _canonical_rom_name(game, extension)

    @staticmethod
    def build_index(games: Iterable[DatGame]) -> "DatIndex":
        return DatIndex(tuple(games))

    def lookup_hashes(
        self,
        md5: str | None = None,
        sha1: str | None = None,
        crc32: str | None = None,
    ) -> DatGame | None:
        supplied = (
            ("md5", _normalize_hash(md5)),
            ("sha1", _normalize_hash(sha1)),
            ("crc", _normalize_hash(crc32)),
        )
        known_sets: list[set[int]] = []
        known_pairs: list[tuple[str, str]] = []
        for kind, value in supplied:
            if value is None:
                continue
            table = getattr(self, f"_by_{kind}")
            matches = table.get(value)
            if matches:
                known_sets.append(set(matches))
                known_pairs.append((kind, value))
        if not known_sets:
            return None
        common = set(known_sets[0])
        for candidate_set in known_sets[1:]:
            common &= candidate_set
        if not common:
            return None
        for game_index in sorted(common):
            game = self.games[game_index]
            for rom in game.roms:
                if all(
                    _normalize_hash(getattr(rom, kind, None)) == value
                    for kind, value in known_pairs
                ):
                    return game
        return None

    def _ranked_games(self, query: str) -> list[DatGame]:
        query_tokens = _title_tokens(query)
        if not query_tokens:
            return []
        query_key = " ".join(query_tokens)
        query_set = set(query_tokens)
        exact: list[tuple[tuple[str, str, int], DatGame]] = []
        partial: list[tuple[tuple[int, str, str, int], DatGame]] = []
        for game_index, (game, tokens, key, token_set) in enumerate(self._entries):
            if not tokens:
                continue
            if not query_set.issubset(token_set):
                continue
            extra = len(token_set - query_set)
            title = _base_title(getattr(game, "name", "")) or getattr(game, "name", "")
            sort_title = normalize(title)
            name_key = str(getattr(game, "name", "")).casefold()
            if key == query_key:
                exact.append(((sort_title, name_key, game_index), game))
            else:
                partial.append(((extra, sort_title, name_key, game_index), game))
        exact.sort(key=lambda item: item[0])
        partial.sort(key=lambda item: item[0])
        return [game for _, game in exact] + [game for _, game in partial]

    def match_title(self, query: str, limit: int = 8) -> list[DatGame]:
        if not isinstance(query, str) or limit <= 0:
            return []
        return self._ranked_games(query)[:limit]

    def title_suggestions(self, query: str, limit: int = 3) -> list[str]:
        if not isinstance(query, str) or limit <= 0:
            return []
        suggestions: list[str] = []
        seen: set[str] = set()
        for game in self._ranked_games(query):
            basis = _base_title(getattr(game, "name", ""))
            if not basis:
                continue
            key = " ".join(_title_tokens(basis)) or normalize(basis)
            if not key or key in seen:
                continue
            seen.add(key)
            suggestions.append(basis)
            if len(suggestions) >= limit:
                break
        return suggestions


def base_title(name: str) -> str:
    """Return the display title with parenthetical and bracket tags removed."""
    return _base_title(name)


def library_title_key(filename: str) -> str:
    """Return a normalized title key for installed-game comparison."""
    return _library_title_key(filename)


def build_index(games: Iterable[DatGame]) -> DatIndex:
    """Build an immutable lookup index from parsed DAT games."""
    return DatIndex(tuple(games))


def _tokenize_dat(text: str) -> list[tuple[str, str | None]]:
    tokens: list[tuple[str, str | None]] = []
    index = 0
    length = len(text)
    escapes = {"n": "\n", "r": "\r", "t": "\t"}
    while index < length:
        char = text[index]
        if char.isspace():
            index += 1
            continue
        if char == "/" and index + 1 < length and text[index + 1] == "/":
            index += 2
            while index < length and text[index] not in "\r\n":
                index += 1
            continue
        if char == "(":
            tokens.append(("(", None))
            index += 1
            continue
        if char == ")":
            tokens.append((")", None))
            index += 1
            continue
        if char == '"':
            index += 1
            chars: list[str] = []
            closed = False
            while index < length:
                current = text[index]
                if current == "\\":
                    if index + 1 >= length:
                        raise DatError("unterminated escape in quoted string")
                    following = text[index + 1]
                    chars.append(escapes.get(following, following))
                    index += 2
                    continue
                if current == '"':
                    index += 1
                    closed = True
                    break
                if current in "\r\n":
                    raise DatError("unterminated quoted string")
                chars.append(current)
                index += 1
            if not closed:
                raise DatError("unterminated quoted string")
            if not chars:
                raise DatError("empty quoted string")
            tokens.append(("value", "".join(chars)))
            continue
        start = index
        while (
            index < length
            and not text[index].isspace()
            and text[index] not in '()"'
        ):
            index += 1
        if index == start:
            raise DatError("unexpected character in DAT input")
        tokens.append(("value", text[start:index]))
    return tokens


class _DatParser:
    def __init__(self, tokens: list[tuple[str, str | None]]) -> None:
        self.tokens = tokens
        self.position = 0

    def _peek(self) -> tuple[str, str | None] | None:
        if self.position >= len(self.tokens):
            return None
        return self.tokens[self.position]

    def _next(self) -> tuple[str, str | None] | None:
        token = self._peek()
        if token is not None:
            self.position += 1
        return token

    def _skip_block_contents(self) -> None:
        depth = 1
        while depth:
            token = self._next()
            if token is None:
                raise DatError("unbalanced block")
            if token[0] == "(":
                depth += 1
            elif token[0] == ")":
                depth -= 1

    def parse(self) -> tuple[DatGame, ...]:
        games: list[DatGame] = []
        while True:
            keyword = self._next()
            if keyword is None:
                break
            if keyword[0] != "value":
                raise DatError("unexpected token at top level")
            opening = self._next()
            if opening is None or opening[0] != "(":
                raise DatError(f"expected block after {keyword[1]!r}")
            name = (keyword[1] or "").lower()
            if name == "game":
                game = self._parse_game()
                if game is not None:
                    games.append(game)
            else:
                self._skip_block_contents()
        return tuple(games)

    def _parse_game(self) -> DatGame | None:
        name: str | None = None
        region: str | None = None
        serial: str | None = None
        roms: list[DatRom] = []
        scalar_keys = {"name", "region", "serial"}
        while True:
            token = self._next()
            if token is None:
                raise DatError("unterminated game block")
            kind, raw_key = token
            if kind == ")":
                break
            if kind != "value":
                raise DatError("unexpected token in game block")
            key = (raw_key or "").lower()
            following = self._peek()
            if following is None:
                raise DatError("unterminated game block")
            if following[0] == "(":
                self._next()
                if key == "rom":
                    rom = self._parse_rom()
                    if rom is not None:
                        roms.append(rom)
                elif key in scalar_keys:
                    raise DatError(f"expected value for {key}")
                else:
                    self._skip_block_contents()
                continue
            if following[0] == ")":
                raise DatError(f"missing value for {key}")
            self._next()
            value = following[1] or ""
            if key == "name":
                name = value
            elif key == "region":
                region = value
            elif key == "serial":
                serial = value
            elif key == "rom":
                raise DatError("expected rom block")
        if name is None or not name.strip():
            return None
        return DatGame(name=name, region=region, serial=serial, roms=tuple(roms))

    def _parse_rom(self) -> DatRom | None:
        name: str | None = None
        size: int | None = None
        crc: str | None = None
        md5: str | None = None
        sha1: str | None = None
        scalar_keys = {"name", "size", "crc", "md5", "sha1"}
        while True:
            token = self._next()
            if token is None:
                raise DatError("unterminated rom block")
            kind, raw_key = token
            if kind == ")":
                break
            if kind != "value":
                raise DatError("unexpected token in rom block")
            key = (raw_key or "").lower()
            following = self._peek()
            if following is None:
                raise DatError("unterminated rom block")
            if following[0] == "(":
                self._next()
                if key in scalar_keys:
                    raise DatError(f"expected value for {key}")
                self._skip_block_contents()
                continue
            if following[0] == ")":
                raise DatError(f"missing value for {key}")
            self._next()
            value = following[1] or ""
            if key == "name":
                name = value
            elif key == "size":
                stripped = value.strip()
                if stripped.isdigit():
                    size = int(stripped)
            elif key == "crc":
                crc = _normalize_hex(value)
            elif key == "md5":
                md5 = _normalize_hex(value)
            elif key == "sha1":
                sha1 = _normalize_hex(value)
        if name is None or not name.strip():
            return None
        return DatRom(name=name, size=size, crc=crc, md5=md5, sha1=sha1)


def parse_dat(text: str) -> tuple[DatGame, ...]:
    """Parse ClrMamePro DAT text into immutable games and ROM entries."""
    if not isinstance(text, str):
        raise DatError("DAT input must be text")
    tokens = _tokenize_dat(text)
    return _DatParser(tokens).parse()


def _load_catalog(path: Path) -> tuple[dict[str, dict[str, str]], str, str]:
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}, "", ""
    if not isinstance(data, dict):
        return {}, "", ""
    version = data.get("schema_version", 1)
    if isinstance(version, bool) or version != 1:
        return {}, "", ""
    source_ref = data.get("source_ref")
    source_base = data.get("source_base")
    if not isinstance(source_ref, str) or not isinstance(source_base, str):
        return {}, "", ""
    if not _SOURCE_REF_PATTERN.match(source_ref):
        return {}, "", ""
    if source_base != _SOURCE_BASE:
        return {}, "", ""
    raw_systems = data.get("systems")
    if not isinstance(raw_systems, dict):
        return {}, "", ""
    systems: dict[str, dict[str, str]] = {}
    for name, entry in raw_systems.items():
        if not isinstance(name, str) or not name:
            continue
        if "/" in name or "\\" in name or "\x00" in name or name in (".", ".."):
            continue
        if not isinstance(entry, dict):
            continue
        path_value = entry.get("path")
        kind = entry.get("kind")
        if not isinstance(path_value, str) or not isinstance(kind, str):
            continue
        if kind not in ("no-intro", "redump"):
            continue
        match = _DAT_PATH_PATTERN.match(path_value)
        if match is None or match.group(1) != kind:
            continue
        systems[name] = {"path": path_value, "kind": kind}
    return systems, source_ref, source_base


def _default_fetch(url: str, *, timeout_s: float, max_file_bytes: int) -> bytes:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.lower() != "https":
        raise DatError("DAT URL must use HTTPS")
    try:
        response = open_stream(
            url,
            allowed_hosts=("raw.githubusercontent.com",),
            headers={"User-Agent": _USER_AGENT, "Accept": "application/octet-stream"},
            timeout_s=timeout_s,
        )
    except Exception as exc:
        raise DatError("DAT fetch failed") from exc
    try:
        status = getattr(response, "status", None)
        if status is None:
            status = response.getcode()
        if status is not None and int(status) != 200:
            raise DatError("DAT fetch returned an HTTP error")
        data = response.read(max_file_bytes + 1)
    except DatError:
        raise
    except Exception as exc:
        raise DatError("DAT fetch failed") from exc
    finally:
        close = getattr(response, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass
    if not isinstance(data, (bytes, bytearray)):
        raise DatError("DAT fetch did not return bytes")
    payload = bytes(data)
    if len(payload) > max_file_bytes:
        raise DatError("DAT file exceeds the size limit")
    return payload


def _validate_payload(data: Any, max_file_bytes: int) -> tuple[bytes, str]:
    if not isinstance(data, (bytes, bytearray)):
        raise DatError("DAT fetch did not return bytes")
    payload = bytes(data)
    if len(payload) > max_file_bytes:
        raise DatError("DAT file exceeds the size limit")
    try:
        text = payload.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise DatError("DAT file is not valid UTF-8") from exc
    lowered = text.lower()
    if "<!doctype" in lowered or "<html" in lowered:
        raise DatError("DAT fetch returned HTML")
    if "clrmamepro" not in lowered and "game (" not in lowered:
        raise DatError("DAT fetch content is not ClrMamePro")
    return payload, text


class DatStore:
    """Download, cache and parse per-system DAT indexes."""

    def __init__(
        self,
        state_dir: Any,
        *,
        enabled: bool = True,
        refresh_days: int = 30,
        read_only: bool = False,
        catalog_path: Any = None,
        clock: Callable[[], float] = time.time,
        fetch: Callable[[str], bytes] | None = None,
        max_file_bytes: int = 8 * 1024 * 1024,
        max_total_bytes: int = 64 * 1024 * 1024,
        timeout_s: float = 20,
    ) -> None:
        self.state_dir = Path(state_dir) if state_dir is not None else None
        self.enabled = bool(enabled)
        self.refresh_days = refresh_days
        self.read_only = bool(read_only)
        self._clock = clock if callable(clock) else time.time
        self._fetch = fetch
        self._max_file_bytes = int(max_file_bytes)
        self._max_total_bytes = int(max_total_bytes)
        self._timeout_s = float(timeout_s)
        catalog_file = Path(catalog_path) if catalog_path is not None else _DEFAULT_CATALOG
        self._systems, self._source_ref, self._source_base = _load_catalog(catalog_file)
        self._lock = threading.RLock()
        self._lru: OrderedDict[tuple[str, int, int], DatIndex] = OrderedDict()
        self._retry_after: dict[str, float] = {}

    def _now(self) -> float:
        try:
            return float(self._clock())
        except Exception:
            return time.time()

    def get_index(self, system: str) -> DatIndex | None:
        if not self.enabled or not isinstance(system, str):
            return None
        name = system.strip()
        if not name or name not in self._systems:
            return None
        if self.state_dir is None:
            return None
        with self._lock:
            return self._get_index_locked(name)

    def set_enabled(self, enabled: bool) -> None:
        """Set the DAT verification flag and drop the cached indexes."""
        with self._lock:
            self.enabled = bool(enabled)
            self._lru.clear()

    def _get_index_locked(self, system: str) -> DatIndex | None:
        entry = self._systems.get(system)
        if entry is None:
            return None
        dats_dir = self.state_dir / "dats" if self.state_dir is not None else None
        if dats_dir is None:
            return None
        try:
            dir_stat = dats_dir.lstat()
        except FileNotFoundError:
            dir_stat = None
        except OSError:
            return None
        if dir_stat is not None and not stat.S_ISDIR(dir_stat.st_mode):
            return None
        cache_path = dats_dir / f"{system}.dat"
        cache_stat = self._stat_cache(cache_path)
        now = self._now()
        fresh_window = float(self.refresh_days) * 86400.0
        if cache_stat is not None:
            age = now - float(cache_stat.st_mtime)
            if age <= fresh_window:
                return self._read_cache_index(system, cache_path, cache_stat)
        if self.read_only:
            return None
        if now < self._retry_after.get(system, 0.0):
            return self._read_stale_index(cache_path, cache_stat)
        try:
            url = (
                self._source_base
                + urllib.parse.quote(self._source_ref)
                + "/"
                + urllib.parse.quote(entry["path"], safe="/")
            )
            if self._fetch is not None:
                raw_data = self._fetch(url)
            else:
                raw_data = _default_fetch(
                    url,
                    timeout_s=self._timeout_s,
                    max_file_bytes=self._max_file_bytes,
                )
            payload, text = _validate_payload(raw_data, self._max_file_bytes)
            fetched_index = build_index(parse_dat(text))
        except Exception:
            retry_seconds = min(_RETRY_BACKOFF_S, max(60.0, self._timeout_s * 3.0))
            self._retry_after[system] = now + retry_seconds
            return self._read_stale_index(cache_path, cache_stat)
        self._retry_after.pop(system, None)
        self._write_cache(cache_path, payload, now)
        new_stat = self._stat_cache(cache_path)
        if new_stat is not None:
            self._remember_lru(
                (system, self._stat_mtime_ns(new_stat), int(new_stat.st_size)),
                fetched_index,
            )
        return fetched_index

    @staticmethod
    def _stat_mtime_ns(cache_stat: os.stat_result) -> int:
        value = getattr(cache_stat, "st_mtime_ns", None)
        if value is not None:
            return int(value)
        return int(float(cache_stat.st_mtime) * 1_000_000_000)

    @staticmethod
    def _stat_cache(cache_path: Path) -> os.stat_result | None:
        try:
            cache_stat = cache_path.lstat()
        except OSError:
            return None
        if not stat.S_ISREG(cache_stat.st_mode):
            return None
        return cache_stat

    def _remember_lru(self, key: tuple[str, int, int], index: DatIndex) -> None:
        self._lru.pop(key, None)
        self._lru[key] = index
        while len(self._lru) > _MEMORY_CACHE_MAX:
            self._lru.popitem(last=False)

    def _read_cache_index(
        self,
        system: str,
        cache_path: Path,
        cache_stat: os.stat_result,
    ) -> DatIndex | None:
        key = (
            system,
            self._stat_mtime_ns(cache_stat),
            int(cache_stat.st_size),
        )
        cached = self._lru.get(key)
        if cached is not None:
            self._lru.move_to_end(key)
            return cached
        try:
            raw = cache_path.read_bytes()
            text = raw.decode("utf-8-sig")
            index = build_index(parse_dat(text))
        except Exception:
            return None
        self._remember_lru(key, index)
        return index

    def _read_stale_index(
        self,
        cache_path: Path,
        cache_stat: os.stat_result | None,
    ) -> DatIndex | None:
        if cache_stat is None:
            return None
        try:
            raw = cache_path.read_bytes()
            text = raw.decode("utf-8-sig")
            return build_index(parse_dat(text))
        except Exception:
            return None

    def _write_cache(self, cache_path: Path, payload: bytes, now: float) -> None:
        temp_name: str | None = None
        try:
            dats_dir = cache_path.parent
            try:
                existing = dats_dir.lstat()
            except FileNotFoundError:
                dats_dir.mkdir(parents=True, exist_ok=True)
                existing = dats_dir.lstat()
            if not stat.S_ISDIR(existing.st_mode):
                return
            fd, temp_name = tempfile.mkstemp(
                prefix=f".{cache_path.name}.",
                suffix=".tmp",
                dir=str(dats_dir),
            )
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                try:
                    os.fsync(handle.fileno())
                except (OSError, ValueError):
                    pass
            os.replace(temp_name, cache_path)
            temp_name = None
            try:
                os.utime(cache_path, (now, now))
            except OSError:
                pass
            self._prune_cache(dats_dir)
        except Exception:
            pass
        finally:
            if temp_name is not None:
                try:
                    os.unlink(temp_name)
                except OSError:
                    pass

    def _prune_cache(self, dats_dir: Path) -> None:
        try:
            entries = list(dats_dir.iterdir())
        except OSError:
            return
        files: list[tuple[int, str, Path, int]] = []
        total = 0
        for path in entries:
            if path.suffix != ".dat":
                continue
            try:
                info = path.lstat()
            except OSError:
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            size = int(info.st_size)
            total += size
            mtime_ns = getattr(info, "st_mtime_ns", None)
            if mtime_ns is None:
                mtime_ns = int(float(info.st_mtime) * 1_000_000_000)
            files.append((int(mtime_ns), path.name, path, size))
        if total <= self._max_total_bytes:
            return
        files.sort(key=lambda item: (item[0], item[1]))
        for _mtime_ns, _name, path, size in files:
            if total <= self._max_total_bytes:
                break
            try:
                path.unlink()
            except OSError:
                continue
            total -= size
