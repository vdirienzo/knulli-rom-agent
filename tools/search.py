"""Internet Archive search provider, No-Intro tag parsing and ROM scoring.

The provider talks only to Internet Archive through the injected
``http_get_json`` callable (defaulting to the strict HTTPS client in
``utils.http``).  All network and provider failures are converted into
sanitized warning strings so callers never receive raw metadata or URLs.
"""

from __future__ import annotations

import inspect
import json
import math
import re
import threading
import time
import unicodedata
from collections import OrderedDict
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping
from urllib.parse import quote

from core.models import RomCandidate, SearchGroup, SearchResult
from core.systems import SystemInfo, load_systems
from core.worker import OperationCancelled
from tools import archive as _archive_tools
from tools.archive import find_seven_zip
from utils.http import HttpError, http_get_json
from utils.text import normalize, sanitize_filename, sanitize_untrusted, tokenize


PROVIDER_NAME = "archive_org"
ARCHIVE_SEARCH_URL = "https://archive.org/advancedsearch.php"
ARCHIVE_METADATA_URL = "https://archive.org/metadata/{identifier}/files"
ARCHIVE_DOWNLOAD_BASE = "https://archive.org/download"
USER_AGENT = "KnulliROM-Agent/1.0 (KNULLI; Anbernic RG40XX H)"

_SEARCH_FIELDS = [
    "identifier",
    "title",
    "item_size",
    "downloads",
    "mediatype",
    "subject",
    "format",
    "collection",
    "emulator",
    "emulator_ext",
]
_SEARCH_SORT = "downloads desc"
_MAX_ARCHIVE_RESULTS = 10000
_SEVEN_ZIP_DEFAULT_MB = 128

_LUCENE_SPECIAL = frozenset('+-!(){}[]^"~*?:\\/&|')
_LANGUAGE_CODES = frozenset(
    {
        "en",
        "fr",
        "de",
        "es",
        "it",
        "ja",
        "ko",
        "pt",
        "ru",
        "zh",
        "nl",
        "sv",
        "no",
        "da",
        "fi",
        "pl",
        "cs",
        "hu",
        "el",
        "tr",
        "ar",
        "he",
    }
)

_DEFAULT_REGIONS_EN = {
    "USA": ["usa", "us", "u.s.a.", "america", "north america", "american"],
    "World": ["world", "worldwide", "global", "all regions"],
    "Europe": ["europe", "eur", "eu", "pal"],
    "Japan": ["japan", "jp", "jpn", "japanese"],
    "France": ["france", "fr", "french"],
    "Germany": ["germany", "de", "ger", "german"],
    "Korea": ["korea", "kr", "kor", "korean"],
    "Spain": ["spain", "es", "spa", "spanish"],
    "Italy": ["italy", "it", "ita", "italian"],
    "Brazil": ["brazil", "br", "bra", "brazilian"],
    "Australia": ["australia", "au", "aus", "australian"],
    "Canada": ["canada", "ca", "can"],
    "Netherlands": ["netherlands", "nl", "nld", "dutch", "holland"],
    "Sweden": ["sweden", "se", "swe", "swedish"],
    "China": ["china", "cn", "chn", "chinese"],
    "Taiwan": ["taiwan", "tw", "twn"],
    "Russia": ["russia", "ru", "rus", "russian"],
    "Asia": ["asia", "asian"],
    "United Kingdom": ["united kingdom", "uk", "gb", "britain", "england", "english"],
    "Mexico": ["mexico", "mx", "mex"],
    "Portugal": ["portugal", "pt", "por", "portuguese"],
}

_NON_REGION_TAGS = frozenset(
    {
        "alpha",
        "alt",
        "alt1",
        "alt2",
        "alt3",
        "aftermarket",
        "bad",
        "beta",
        "bin",
        "bios",
        "chd",
        "cover",
        "covers",
        "cue",
        "debug",
        "demo",
        "disk",
        "disc",
        "fixed",
        "gdi",
        "hack",
        "hacked",
        "img",
        "iso",
        "kiosk",
        "manual",
        "manuals",
        "metadata",
        "m3u",
        "nrg",
        "ntsc",
        "overdump",
        "pbp",
        "pdf",
        "pirate",
        "preproduction",
        "prerelease",
        "promo",
        "promotion",
        "proto",
        "rar",
        "raw",
        "rev",
        "revision",
        "rom",
        "rumble",
        "sample",
        "save",
        "scan",
        "scans",
        "scanned",
        "screenshot",
        "screenshots",
        "secam",
        "side",
        "sides",
        "sub",
        "title",
        "titles",
        "toc",
        "trainer",
        "trainer1",
        "translation",
        "underdump",
        "unl",
        "unlicensed",
        "woff",
        "xml",
        "zip",
    }
)

_REVISION_RE = re.compile(r"^rev(?:ision)?\s*([0-9]+|[A-Za-z])$", re.IGNORECASE)
_VERSION_RE = re.compile(r"^v(\d+(?:\.\d+)*)$", re.IGNORECASE)
_DISC_TAG_RE = re.compile(
    r"[\(\[]\s*(?:disc|disk|cd)\s*(\d+)(?:\s+of\s+\d+)?\s*[\)\]]", re.IGNORECASE
)
_PAREN_RE = re.compile(r"\(([^()]*)\)")
_FALLBACK_REGION_RE = re.compile(r"^[A-Za-z][A-Za-z .'\-]{3,30}$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)

_BUNDLE_WORDS = frozenset(
    {
        "collection",
        "collections",
        "pack",
        "packs",
        "set",
        "sets",
        "roms",
        "bundle",
        "bundles",
        "anthology",
        "anthologies",
        "compilation",
        "compilations",
        "romset",
        "romsets",
        "multigame",
        "multigames",
    }
)
_EMULATOR_WORDS = frozenset(
    {
        "emulator",
        "emulators",
        "emulation",
        "retroarch",
        "emuelec",
        "batocera",
        "lakka",
        "recalbox",
        "retropie",
    }
)
_GAME_WORDS = frozenset({"game", "games", "rom", "roms", "title", "titles"})

_JUNK_NAME_TOKENS = frozenset(
    {
        "thumb",
        "thumbs",
        "thumbnail",
        "thumbnails",
        "scan",
        "scans",
        "scanned",
        "scanner",
        "scandata",
        "screenshot",
        "screenshots",
        "metadata",
    }
)
_BIOS_ARCHIVE_BASENAMES = frozenset({"neogeo.zip"})

_JUNK_NAME_SUFFIXES = (
    "_meta.xml",
    "_files.xml",
    "_meta.sqlite",
    "_meta.txt",
    "_meta.json",
    "_scandata.xml",
    "_reviews.xml",
    "_djvu.txt",
    "_djvu.xml",
)
_JUNK_FORMAT_TOKENS = frozenset(
    {
        "thumb",
        "thumbs",
        "thumbnail",
        "thumbnails",
        "jpeg",
        "jpg",
        "png",
        "gif",
        "bmp",
        "tiff",
        "metadata",
        "xml",
        "sqlite",
        "text",
        "torrent",
        "bittorrent",
        "spectrogram",
        "peaks",
        "tile",
        "scandata",
        "djvu",
        "html",
        "pdf",
        "screenshot",
        "scan",
    }
)
_JUNK_FORMAT_EXACT = frozenset(
    {"item tile", "metadata", "archive bittorrent", "columbia peaks"}
)

_FALLBACK_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "for",
        "from",
        "in",
        "of",
        "on",
        "or",
        "the",
        "to",
        "with",
        "game",
        "games",
        "rom",
        "roms",
        "version",
        "download",
        "search",
        "find",
        "get",
        "please",
    }
)

_REGION_ALIAS_CACHE: dict[str, str] | None = None
_STOPWORD_CACHE: frozenset[str] | None = None
_SYSTEM_ALIAS_CACHE: dict[str, frozenset[str]] | None = None
_SYSTEMS_CACHE: dict[str, SystemInfo] | None = None
_ORIGINAL_FIND_SEVEN_ZIP = find_seven_zip
_DEFAULT_HTTP_GET_JSON = http_get_json


def _archive_headers() -> dict[str, str]:
    return {
        "User-Agent": USER_AGENT,
        "Accept-Encoding": "identity",
        "Connection": "close",
    }


def _project_root() -> Path:
    try:
        from core import PROJECT_ROOT

        return Path(PROJECT_ROOT)
    except Exception:
        return Path(__file__).resolve().parent.parent


def _load_keywords_data() -> dict[str, Any]:
    path = _project_root() / "data" / "keywords.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _region_aliases() -> dict[str, str]:
    global _REGION_ALIAS_CACHE
    if _REGION_ALIAS_CACHE is not None:
        return _REGION_ALIAS_CACHE
    aliases: dict[str, str] = {}
    data = _load_keywords_data()
    regions = data.get("regions")
    if not isinstance(regions, dict):
        regions = {}
    for lang, table in regions.items():
        if not isinstance(table, dict):
            continue
        for canonical, values in table.items():
            if not isinstance(canonical, str) or not canonical.strip():
                continue
            canonical_name = canonical.strip()
            key = normalize(canonical_name)
            if key:
                aliases.setdefault(key, canonical_name)
            if isinstance(values, list):
                for alias in values:
                    if isinstance(alias, str):
                        alias_key = normalize(alias)
                        if alias_key:
                            aliases.setdefault(alias_key, canonical_name)
    if not aliases:
        for canonical, values in _DEFAULT_REGIONS_EN.items():
            aliases.setdefault(normalize(canonical), canonical)
            for alias in values:
                aliases.setdefault(normalize(alias), canonical)
    _REGION_ALIAS_CACHE = aliases
    return aliases


def _stopword_tokens() -> frozenset[str]:
    global _STOPWORD_CACHE
    if _STOPWORD_CACHE is not None:
        return _STOPWORD_CACHE
    words: set[str] = set()
    data = _load_keywords_data()
    table = data.get("detection_stopwords")
    if isinstance(table, dict):
        for values in table.values():
            if isinstance(values, list):
                for value in values:
                    if isinstance(value, str):
                        words.update(tokenize(value))
    if not words:
        words.update(_FALLBACK_STOPWORDS)
    _STOPWORD_CACHE = frozenset(words)
    return _STOPWORD_CACHE


def _cached_systems() -> dict[str, SystemInfo]:
    global _SYSTEMS_CACHE
    if _SYSTEMS_CACHE is None:
        try:
            loaded = load_systems()
        except Exception:
            loaded = {}
        _SYSTEMS_CACHE = dict(loaded)
    return _SYSTEMS_CACHE


def _system_alias_tokens() -> dict[str, frozenset[str]]:
    global _SYSTEM_ALIAS_CACHE
    if _SYSTEM_ALIAS_CACHE is not None:
        return _SYSTEM_ALIAS_CACHE
    result: dict[str, frozenset[str]] = {}
    for name, info in _cached_systems().items():
        tokens: set[str] = set(tokenize(name))
        for alias in getattr(info, "aliases", ()) or ():
            if isinstance(alias, str):
                tokens.update(tokenize(alias))
        result[name] = frozenset(tokens)
    _SYSTEM_ALIAS_CACHE = result
    return result


def _has_control(text: str) -> bool:
    for ch in text:
        code = ord(ch)
        if code < 0x20 or code == 0x7F or 0x80 <= code <= 0x9F:
            return True
        if unicodedata.category(ch) == "Cf":
            return True
    return False


def _title_case_region(text: str) -> str:
    parts = [part for part in text.split() if part]
    return " ".join(part[:1].upper() + part[1:].lower() for part in parts)


def _region_like_part(part: str) -> bool:
    key = normalize(part)
    if not key or key in _NON_REGION_TAGS or key in _LANGUAGE_CODES:
        return False
    if not _FALLBACK_REGION_RE.match(part.strip()):
        return False
    if len(key) < 4:
        return False
    return True


def _regions_from_tag(tag: str) -> list[str]:
    raw_parts = [part.strip() for part in tag.split(",")]
    if not raw_parts or any(not part for part in raw_parts):
        return []
    keys = [normalize(part) for part in raw_parts]
    if all(key in _LANGUAGE_CODES for key in keys):
        return []
    alias_map = _region_aliases()
    mapped: list[str] = []
    mapped_ok = True
    for key in keys:
        if key in alias_map:
            mapped.append(alias_map[key])
        elif key in _LANGUAGE_CODES:
            continue
        else:
            mapped_ok = False
            break
    if mapped_ok and mapped:
        return mapped
    if any(key in alias_map for key in keys):
        return []
    fallback: list[str] = []
    for part in raw_parts:
        if not _region_like_part(part):
            return []
        fallback.append(_title_case_region(part))
    return fallback


def extract_region(filename: str) -> tuple[str | None, list[str], str | None]:
    """Extract the primary region, all regions and revision from a filename.

    No-Intro parentheses are parsed: region tags such as ``(USA, Europe)``,
    revision tags ``(Rev 1)``, ``(Rev A)``, ``(Rev T)`` and ``(v1.1)``.
    Language lists ``(En,Fr,De)``, state tags ``(Beta)``, ``(Proto)``,
    ``(Sample)``, translations ``[T+...]`` and disc tags are never treated as
    regions or revisions.
    """
    if not isinstance(filename, str) or not filename:
        return None, [], None
    regions: list[str] = []
    seen_regions: set[str] = set()
    revision: str | None = None
    for match in _PAREN_RE.finditer(filename):
        raw_tag = match.group(1).strip()
        if not raw_tag:
            continue
        rev_match = _REVISION_RE.match(raw_tag)
        if rev_match:
            if revision is None:
                value = rev_match.group(1)
                if value.isalpha():
                    value = value.upper()
                revision = f"Rev {value}"
            continue
        version_match = _VERSION_RE.match(raw_tag)
        if version_match:
            if revision is None:
                revision = f"v{version_match.group(1)}"
            continue
        if _DISC_TAG_RE.fullmatch(match.group(0)):
            continue
        for canonical in _regions_from_tag(raw_tag):
            if canonical not in seen_regions:
                seen_regions.add(canonical)
                regions.append(canonical)
    primary = regions[0] if regions else None
    return primary, regions, revision


def extract_disc(filename: str) -> int | None:
    """Return the disc number from No-Intro style disc tags, if present."""
    if not isinstance(filename, str) or not filename:
        return None
    match = _DISC_TAG_RE.search(filename)
    if match is None:
        return None
    try:
        return int(match.group(1))
    except ValueError:
        return None


def is_bundle_candidate(title: str, filename: str) -> bool:
    """Return True when the title or filename looks like a multi-game bundle."""
    texts = [value for value in (title, filename) if isinstance(value, str) and value]
    for text in texts:
        tokens = set(tokenize(text))
        if tokens & _BUNDLE_WORDS:
            return True
        if (tokens & _EMULATOR_WORDS) and (tokens & _GAME_WORDS):
            return True
        if "multi" in tokens and (tokens & _GAME_WORDS):
            return True
        normalized = normalize(text)
        if re.search(r"\b(?:[2-9]|[1-9][0-9]+)\s*(?:in\s*1|in\s*one)\b", normalized):
            return True
        if re.search(r"\b(?:[2-9]|[1-9][0-9]+)\s*(?:games|roms|titles)\b", normalized):
            return True
        if re.search(r"\S\s+\+\s+\S", text):
            return True
    return False


def _query_token_list(
    query: str, system_name: str | None, *, systems: Mapping[str, Any] | None = None
) -> list[str]:
    if not isinstance(query, str) or not query.strip():
        return []
    excluded: set[str] = set(_stopword_tokens())
    if isinstance(system_name, str) and system_name:
        info: Any = None
        if isinstance(systems, Mapping):
            info = systems.get(system_name)
        if info is None:
            info = _cached_systems().get(system_name)
        if info is not None:
            names = [system_name, *(getattr(info, "aliases", ()) or ())]
        else:
            names = [system_name]
        alias_fallback = _system_alias_tokens().get(system_name)
        if alias_fallback:
            excluded.update(alias_fallback)
        for name in names:
            if isinstance(name, str):
                excluded.update(tokenize(name))
    return [token for token in tokenize(query) if token not in excluded]


def score_candidate(
    candidate: Any,
    query: str,
    preferred_regions: Iterable[str] | None,
    downloads: int | float | None = None,
    *,
    total_tokens: int | None = None,
) -> float:
    """Compute the deterministic candidate score described in section 7."""
    system_name = getattr(candidate, "system", None)
    tokens = _query_token_list(query, system_name if isinstance(system_name, str) else None)
    if total_tokens is not None and not isinstance(total_tokens, bool):
        try:
            total = int(total_tokens)
        except (TypeError, ValueError):
            total = len(tokens)
    else:
        total = len(tokens)
    target_tokens: set[str] = set()
    for attribute in ("title", "identifier", "filename"):
        value = getattr(candidate, attribute, "")
        if isinstance(value, str) and value:
            target_tokens.update(tokenize(value))
    matched = sum(1 for token in tokens if token in target_tokens)
    if total <= 0:
        token_match = 0.0
    else:
        token_match = 5.0 * (min(matched, total) / total)

    region_bonus = 0.0
    if preferred_regions:
        candidate_regions = getattr(candidate, "regions", None)
        if isinstance(candidate_regions, str):
            regions_list = [candidate_regions]
        elif isinstance(candidate_regions, (list, tuple, set, frozenset)):
            regions_list = list(candidate_regions)
        else:
            regions_list = []
        if not regions_list:
            single_region = getattr(candidate, "region", None)
            if isinstance(single_region, str) and single_region:
                regions_list = [single_region]
        candidate_keys = {
            key
            for key in (_region_match_key(region) for region in regions_list)
            if key
        }
        bonuses = (1.0, 0.6, 0.3)
        for index, preferred in enumerate(list(preferred_regions)[:3]):
            key = _region_match_key(preferred)
            if key and key in candidate_keys:
                region_bonus = bonuses[index]
                break

    if downloads is None:
        raw_downloads = getattr(candidate, "downloads", None)
    else:
        raw_downloads = downloads
    if isinstance(raw_downloads, bool) or raw_downloads is None:
        download_value = 0.0
    else:
        try:
            download_value = float(raw_downloads)
        except (TypeError, ValueError):
            download_value = 0.0
        if not math.isfinite(download_value):
            download_value = 0.0
    download_value = max(download_value, 0.0)
    downloads_bonus = min(math.log10(1.0 + download_value), 6.0) / 6.0

    bundle_penalty = 2.0 if bool(getattr(candidate, "is_bundle", False)) else 0.0
    score = token_match + region_bonus + downloads_bonus - bundle_penalty
    return round(score, 6)


def sort_candidates(
    candidates: Iterable[Any],
    query: str,
    preferred_regions: Iterable[str] | None,
) -> list[Any]:
    """Score candidates and return them in deterministic ranking order."""
    preferred = list(preferred_regions or [])
    items = []
    for candidate in candidates:
        candidate.score = score_candidate(candidate, query, preferred)
        items.append(candidate)
    items.sort(
        key=lambda c: (
            -float(getattr(c, "score", 0.0) or 0.0),
            str(getattr(c, "title", "") or "").casefold(),
            str(getattr(c, "identifier", "") or "").casefold(),
            str(getattr(c, "filename", "") or "").casefold(),
        )
    )
    return items


def _clean_query_text(text: Any) -> str:
    if not isinstance(text, str):
        return ""
    cleaned = sanitize_untrusted(text, max_len=max(1024, len(text) * 2 + 16))
    return " ".join(cleaned.split())


def escape_lucene(text: str) -> str:
    """Escape Lucene query syntax for a literal text fragment."""
    if not isinstance(text, str):
        return ""
    cleaned = _clean_query_text(text)
    pieces: list[str] = []
    for ch in cleaned:
        if ch in _LUCENE_SPECIAL:
            pieces.append("\\")
        pieces.append(ch)
    return "".join(pieces)


def _truncate_escaped(escaped: str, limit: int) -> str:
    if limit <= 0 or not escaped:
        return ""
    text = escaped[:limit].rstrip()
    while text:
        trailing = len(text) - len(text.rstrip("\\"))
        if trailing % 2 == 1:
            text = text[:-1].rstrip()
            continue
        break
    return text


def _system_hints(
    system: str | None, systems: Mapping[str, Any] | None
) -> list[str]:
    if not isinstance(system, str) or not system:
        return []
    info: Any = None
    if isinstance(systems, Mapping):
        info = systems.get(system)
    if info is None:
        info = _cached_systems().get(system)
    names = [system]
    if info is not None:
        names.extend(getattr(info, "aliases", ()) or ())
    hints: list[str] = []
    seen: set[str] = set()
    for name in names:
        if not isinstance(name, str):
            continue
        cleaned = _clean_query_text(name)
        if not cleaned:
            continue
        key = cleaned.casefold()
        if key in seen:
            continue
        seen.add(key)
        hints.append(cleaned)
    if system in ("fbneo", "mame", "neogeo") and "arcade" not in seen:
        hints.append("arcade")
    return hints


def build_query(
    query: str,
    system: str | None = None,
    max_chars: int = 256,
    *,
    systems: Mapping[str, Any] | None = None,
    aliases: Iterable[str] | str | None = None,
) -> str:
    """Build an Internet Archive query within ``max_chars``.

    Field values use quoted phrases so Lucene operators such as ``-``, ``:``
    and ``+`` remain literal text and Internet Archive does not reject the
    query with a backend parser error. Only backslash and double quote are
    escaped inside each phrase.
    """
    cleaned = _clean_query_text(query)
    if not cleaned:
        return ""
    try:
        limit = int(max_chars)
    except (TypeError, ValueError):
        limit = 256
    if limit <= 0:
        return ""

    def phrase_inner(text: str) -> str:
        return text.replace("\\", "\\\\").replace('"', '\\"')

    def field_clauses(inner: str, alias_inners: list[str]) -> list[str]:
        clauses = [
            f'title:("{inner}")',
            f'identifier:("{inner}")',
            f'subject:("{inner}")',
        ]
        for alias in alias_inners:
            clauses.extend(
                (
                    f'title:("{alias}")',
                    f'identifier:("{alias}")',
                    f'subject:("{alias}")',
                )
            )
        return clauses

    def assemble(inner: str, alias_inners: list[str]) -> str:
        joined = " OR ".join(field_clauses(inner, alias_inners))
        return f"(({joined}) AND mediatype:software)"

    def title_only(inner: str) -> str:
        return f'(title:("{inner}") AND mediatype:software)'

    def bare_phrase(inner: str) -> str:
        return f'("{inner}" AND mediatype:software)'

    def fit_prefix(
        text: str, builder: Callable[[str], str]
    ) -> tuple[str, str] | None:
        """Return the largest non-empty raw prefix and escaped phrase fitting."""
        low, high = 1, len(text)
        best: tuple[str, str] | None = None
        while low <= high:
            middle = (low + high) // 2
            prefix = text[:middle].rstrip()
            if not prefix:
                low = middle + 1
                continue
            inner = phrase_inner(prefix)
            if len(builder(inner)) <= limit:
                best = (prefix, inner)
                low = middle + 1
            else:
                high = middle - 1
        return best

    inner_full = phrase_inner(cleaned)
    core_query = assemble(inner_full, [])
    used_cleaned = cleaned
    used_inner = inner_full
    if len(core_query) > limit:
        fitted = fit_prefix(cleaned, lambda inner: assemble(inner, []))
        if fitted is None:
            title_fitted = fit_prefix(cleaned, title_only)
            if title_fitted is not None:
                return title_only(title_fitted[1])
            bare_fitted = fit_prefix(cleaned, bare_phrase)
            if bare_fitted is not None:
                return bare_phrase(bare_fitted[1])
            return ""
        used_cleaned, used_inner = fitted
        core_query = assemble(used_inner, [])

    used_aliases: list[str] = []
    seen: set[str] = {used_cleaned.casefold()}
    alias_values: list[Any]
    if aliases is None:
        alias_values = []
    elif isinstance(aliases, str):
        alias_values = [aliases]
    else:
        try:
            alias_values = list(aliases)
        except TypeError:
            alias_values = []
    for raw_alias in alias_values:
        if not isinstance(raw_alias, str):
            continue
        cleaned_alias = _clean_query_text(raw_alias)
        if not cleaned_alias:
            continue
        key = cleaned_alias.casefold()
        if key in seen:
            continue
        alias_inner = phrase_inner(cleaned_alias)
        trial_aliases = used_aliases + [alias_inner]
        trial = assemble(used_inner, trial_aliases)
        if len(trial) <= limit:
            seen.add(key)
            used_aliases = trial_aliases
            core_query = trial
    return core_query


def _region_match_key(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    key = normalize(value)
    if not key:
        return None
    canonical = _region_aliases().get(key)
    if canonical is not None:
        return canonical.casefold()
    return key


def normalize_region(value: str) -> str | None:
    """Resolve a region name or alias to its canonical keyword name."""
    if not isinstance(value, str):
        return None
    key = normalize(value)
    if not key:
        return None
    return _region_aliases().get(key)


def _parse_optional_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        if math.isfinite(value) and value.is_integer() and value >= 0:
            return int(value)
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            parsed = int(text)
        except ValueError:
            return None
        return parsed if parsed >= 0 else None
    return None


def _parse_downloads(value: Any) -> int | None:
    parsed = _parse_optional_int(value)
    return parsed


def _optional_hash(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def _doc_identifier(doc: Mapping[str, Any]) -> str | None:
    value = doc.get("identifier")
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def _doc_title(doc: Mapping[str, Any]) -> str:
    raw = doc.get("title")
    if isinstance(raw, str):
        return raw
    if isinstance(raw, list):
        pieces = [item for item in raw if isinstance(item, str) and item.strip()]
        return " ".join(pieces)
    return ""


def _doc_field_tokens(doc: Mapping[str, Any], field: str) -> set[str]:
    value = doc.get(field)
    tokens: set[str] = set()
    if isinstance(value, str):
        tokens.update(tokenize(value))
    elif isinstance(value, list):
        for item in value:
            if isinstance(item, str):
                tokens.update(tokenize(item))
    return tokens


def _strip_title_tags(title: str) -> str:
    text = title
    previous = None
    while text != previous:
        previous = text
        text = re.sub(r"[\(\[][^\(\)\[\]]*[\)\]]", " ", text)
    return " ".join(text.split())


_PLATFORM_STOP_TOKENS = frozenset(
    {
        "and",
        "arts",
        "atari",
        "bandai",
        "bally",
        "boy",
        "capcom",
        "casio",
        "classic",
        "coleco",
        "commodore",
        "computer",
        "computers",
        "console",
        "consoles",
        "data",
        "east",
        "electronic",
        "emulation",
        "emulator",
        "emulators",
        "entertainment",
        "epoch",
        "factory",
        "family",
        "for",
        "funtech",
        "game",
        "gameboy",
        "gamepark",
        "games",
        "gear",
        "home",
        "idea",
        "konami",
        "leapfrog",
        "library",
        "libraries",
        "magnavox",
        "mattel",
        "midway",
        "microsoft",
        "namco",
        "nec",
        "nintendo",
        "nokia",
        "one",
        "panasonic",
        "philips",
        "playstation",
        "sammy",
        "sega",
        "sharp",
        "siemens",
        "sinclair",
        "snk",
        "software",
        "softwarelibrary",
        "sony",
        "super",
        "system",
        "systems",
        "taito",
        "technos",
        "the",
        "tiger",
        "tose",
        "ubisoft",
        "video",
        "vintage",
        "vtech",
        "watara",
        "williams",
        "with",
    }
)

_EXTRA_PLATFORM_MARKERS: dict[str, frozenset[str]] = {
    "amiga": frozenset({"amiga"}),
    "amiga500": frozenset({"amiga", "amiga500"}),
    "amiga1200": frozenset({"amiga", "amiga1200"}),
    "amigacd32": frozenset({"amiga", "cd32"}),
    "amigacdtv": frozenset({"amiga", "cdtv"}),
    "apple2": frozenset({"apple", "apple2", "appleii"}),
    "atari2600": frozenset({"atari2600", "vcs"}),
    "c64": frozenset({"c64", "cbm", "commodore64"}),
    "dos": frozenset({"dos", "msdos", "dosbox"}),
    "fbneo": frozenset(
        {"arcade", "internetarcade", "fbneo", "finalburn", "finalburnneo", "mame"}
    ),
    "flash": frozenset({"flash", "swf", "miniclip"}),
    "gba": frozenset({"gba", "gameboyadvance"}),
    "gb": frozenset({"gb", "gameboy"}),
    "gbc": frozenset({"gbc", "gameboycolor", "gbcolor"}),
    "gamegear": frozenset({"gamegear"}),
    "mame": frozenset(
        {"arcade", "internetarcade", "fbneo", "finalburn", "mame"}
    ),
    "mastersystem": frozenset({"mastersystem", "sms", "smsj"}),
    "megadrive": frozenset({"megadrive", "genesis", "megadriv"}),
    "msx": frozenset({"msx"}),
    "msx1": frozenset({"msx"}),
    "msx2": frozenset({"msx", "msx2"}),
    "msx2+": frozenset({"msx", "msx2"}),
    "n64": frozenset({"n64", "nintendo64"}),
    "nes": frozenset({"nes", "famicom"}),
    "neogeo": frozenset({"arcade", "internetarcade", "neogeo"}),
    "pcengine": frozenset({"pcengine", "tg16", "turbografx", "pce"}),
    "psp": frozenset({"psp", "pspgames"}),
    "psx": frozenset({"psx", "ps1", "psone", "psxgames"}),
    "saturn": frozenset({"saturn", "segasaturn"}),
    "segacd": frozenset({"segacd", "megacd"}),
    "snes": frozenset({"snes", "sfc"}),
    "zxspectrum": frozenset({"zx", "zxspectrum", "spectrum", "spec128"}),
}

# Internet Archive software items often expose a custom ``emulator`` field.
# Map only known libretro/IA emulator ids; unknown values stay unverified.
_EMULATOR_SYSTEM_MAP: dict[str, str] = {
    "snes": "snes",
    "snes9x": "snes",
    "bsnes": "snes",
    "sfc": "snes",
    "nes": "nes",
    "fceumm": "nes",
    "nestopia": "nes",
    "gb": "gb",
    "gameboy": "gb",
    "gambatte": "gb",
    "gbcolor": "gbc",
    "gbc": "gbc",
    "gba": "gba",
    "mgba": "gba",
    "n64": "n64",
    "mupen64": "n64",
    "mupen64plus": "n64",
    "genesis": "megadrive",
    "megadriv": "megadrive",
    "megadrive": "megadrive",
    "sms": "mastersystem",
    "smsj": "mastersystem",
    "mastersystem": "mastersystem",
    "gamegear": "gamegear",
    "psx": "psx",
    "ps1": "psx",
    "psp": "psp",
    "ppsspp": "psp",
    "dreamcast": "dreamcast",
    "flycast": "dreamcast",
    "reicast": "dreamcast",
    "saturn": "saturn",
    "yabause": "saturn",
    "segacd": "segacd",
    "vice": "c64",
    "vice-resid": "c64",
    "vice-resid64": "c64",
    "vice_x64": "c64",
    "c64": "c64",
    "sae": "amiga500",
    "sae-a500p": "amiga500",
    "uae": "amiga500",
    "puae": "amiga500",
    "amiga": "amiga500",
    "dosbox": "dos",
    "dosbox-pure": "dos",
    "spectrum": "zxspectrum",
    "spec128": "zxspectrum",
    "fuse": "zxspectrum",
    "tg16": "pcengine",
    "pcengine": "pcengine",
    "pce": "pcengine",
    "atari2600": "atari2600",
    "stella": "atari2600",
}

_PREFERRED_SYSTEM_ORDER = (
    "fbneo",
    "mame",
    "neogeo",
    "snes",
    "nes",
    "gb",
    "gbc",
    "gba",
    "n64",
    "nds",
    "megadrive",
    "mastersystem",
    "gamegear",
    "segacd",
    "saturn",
    "dreamcast",
    "psx",
    "psp",
    "pcengine",
    "c64",
    "amiga500",
    "amiga1200",
    "amiga",
    "dos",
    "atari2600",
    "zxspectrum",
)

_VIRTUAL_PLATFORM_PHRASES: dict[str, tuple[tuple[str, ...], ...]] = {
    "platform:ps2": (("playstation", "2"), ("ps2",)),
    "platform:ps3": (("playstation", "3"), ("ps3",)),
    "platform:ps4": (("playstation", "4"), ("ps4",)),
    "platform:ps5": (("playstation", "5"), ("ps5",)),
    "platform:pc": (
        ("pc", "port"),
        ("pc", "game"),
        ("windows", "games"),
        ("windows", "game"),
        ("windows",),
        ("operating", "system"),
        ("ibm", "pc"),
        ("classicpcgames",),
    ),
    "platform:android": (
        ("android",),
        ("apk",),
        ("apkarchive",),
        ("phonesoftware",),
    ),
    "platform:ios": (
        ("ios",),
        ("ipa",),
        ("ipaarchive",),
        ("iphone",),
        ("ipad",),
    ),
    "platform:wiiu": (("wii", "u"), ("wiiu",)),
    "platform:wii": (("wii",),),
    "platform:gamecube": (("gamecube",), ("game", "cube")),
    "platform:xbox": (("xbox",),),
    "platform:switch": (("nintendo", "switch"),),
    "platform:3ds": (("nintendo", "3ds"), ("3ds",)),
}

_AMBIGUOUS_PLATFORM_EXTENSIONS = frozenset(
    {
        "7z",
        "bin",
        "ccd",
        "cdi",
        "chd",
        "cso",
        "cue",
        "dsk",
        "gdi",
        "img",
        "iso",
        "m3u",
        "mdf",
        "nrg",
        "pbp",
        "rar",
        "toc",
        "zip",
    }
)


def _system_platform_markers(
    systems: Mapping[str, Any] | None,
) -> dict[str, set[str]]:
    source: Mapping[str, Any] = systems if isinstance(systems, Mapping) and systems else _cached_systems()
    result: dict[str, set[str]] = {}
    for name, info in source.items():
        if not isinstance(name, str) or not name:
            continue
        if not bool(getattr(info, "downloadable", True)):
            continue
        markers: set[str] = set()
        for token in tokenize(name):
            if token in _PLATFORM_STOP_TOKENS:
                continue
            if len(token) >= 3 or token == name:
                markers.add(token)
        markers.update(_EXTRA_PLATFORM_MARKERS.get(name, ()))
        if markers:
            result[name] = markers
    return result


def _ordered_system_names(systems: Mapping[str, Any] | None) -> list[str]:
    source: Mapping[str, Any] = systems if isinstance(systems, Mapping) and systems else _cached_systems()
    names = [
        name
        for name, info in source.items()
        if isinstance(name, str)
        and name
        and bool(getattr(info, "downloadable", True))
    ]
    rank = {name: index for index, name in enumerate(_PREFERRED_SYSTEM_ORDER)}
    return sorted(names, key=lambda name: (rank.get(name, len(rank)), name))


def _platform_values(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, (list, tuple, set, frozenset)):
        return [item for item in value if isinstance(item, str) and item.strip()]
    return []


def _doc_emulator_systems(doc: Mapping[str, Any]) -> set[str]:
    if not isinstance(doc, Mapping):
        return set()
    systems: set[str] = set()
    for raw in _platform_values(doc.get("emulator")):
        mapped = _EMULATOR_SYSTEM_MAP.get(raw.strip().casefold())
        if mapped:
            systems.add(mapped)
    return systems


def _contains_platform_phrase(sequence: list[str], phrase: tuple[str, ...]) -> bool:
    width = len(phrase)
    if not width or width > len(sequence):
        return False
    return any(
        tuple(sequence[index : index + width]) == phrase
        for index in range(len(sequence) - width + 1)
    )


def _virtual_platform_keys(text: str) -> set[str]:
    if not isinstance(text, str) or not text.strip():
        return set()
    sequence = tokenize(text)
    if not sequence:
        return set()
    keys: set[str] = set()
    for key, phrases in _VIRTUAL_PLATFORM_PHRASES.items():
        if any(_contains_platform_phrase(sequence, phrase) for phrase in phrases):
            keys.add(key)
    return keys


def _text_platform_systems(
    text: str, markers_by_system: Mapping[str, set[str]]
) -> set[str]:
    if not isinstance(text, str) or not text.strip():
        return set()
    tokens = set(tokenize(text))
    systems = {
        system
        for system, markers in markers_by_system.items()
        if markers & tokens
    }
    systems.update(_virtual_platform_keys(text))
    return systems


def _doc_platform_systems(
    doc: Mapping[str, Any], markers_by_system: Mapping[str, set[str]]
) -> set[str]:
    if not isinstance(doc, Mapping):
        return set()
    markers: set[str] = set()
    if markers_by_system:
        for field in ("subject", "collection", "title", "identifier"):
            for text in _platform_values(doc.get(field)):
                tokens = set(tokenize(text))
                markers.update(
                    system
                    for system, system_markers in markers_by_system.items()
                    if system_markers & tokens
                )
                markers.update(_virtual_platform_keys(text))
    markers.update(_doc_emulator_systems(doc))
    return markers


def _platform_allows_candidate(
    system: str | None,
    doc_systems: set[str],
    markers_by_system: Mapping[str, set[str]],
) -> bool:
    if not isinstance(system, str) or not system:
        return True
    platforms = {str(item) for item in doc_systems if isinstance(item, str) and item}
    if any(item.startswith("platform:") for item in platforms):
        return False
    if not platforms:
        return True
    if system == "gb" and (platforms & {"gbc", "gba"}):
        return False
    return system in platforms


def _systems_by_extension(systems: Mapping[str, Any]) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    for name in _ordered_system_names(systems):
        info = systems.get(name)
        if info is None or not bool(getattr(info, "downloadable", False)):
            continue
        for ext in _search_extensions(info):
            result.setdefault(ext, []).append(name)
    return result


def _classify_all_systems_candidate(
    doc_platforms: set[str],
    record: Mapping[str, Any],
    ext: str,
    markers_by_system: Mapping[str, set[str]],
    systems_by_ext: Mapping[str, list[str]],
) -> str | None:
    valid = systems_by_ext.get(ext)
    if not valid:
        return None
    name = record.get("name")
    fmt = record.get("format")
    file_text = f"{name if isinstance(name, str) else ''} {fmt if isinstance(fmt, str) else ''}"
    file_platforms = _text_platform_systems(file_text, markers_by_system)
    platforms = doc_platforms | file_platforms
    if any(str(item).startswith("platform:") for item in platforms):
        return None
    valid_set = set(valid)
    # Emulator mappings are folded into doc_platforms; restrict evidence to
    # systems that accept this extension. Unambiguous extensions are the only
    # fallback when no platform evidence exists.
    known = {item for item in platforms if item in valid_set}
    if known:
        for candidate in valid:
            if candidate in known:
                return candidate
        return sorted(known)[0]
    if len(valid) == 1:
        return valid[0]
    return None


def _system_hint_tokens(
    system: str | None, systems: Mapping[str, Any] | None
) -> set[str]:
    if not isinstance(system, str) or not system:
        return set()
    info: Any = None
    if isinstance(systems, Mapping):
        info = systems.get(system)
    if info is None:
        info = _cached_systems().get(system)
    names = [system]
    if info is not None:
        names.extend(getattr(info, "aliases", ()) or ())
    tokens: set[str] = set()
    for name in names:
        if not isinstance(name, str):
            continue
        for token in tokenize(name):
            if len(token) >= 3:
                tokens.add(token)
    return tokens


def _extract_metadata_files(data: Any) -> list[Any] | None:
    if data is None:
        return []
    if isinstance(data, list):
        return data
    if not isinstance(data, dict):
        return None
    if not data:
        return []
    files = data.get("files")
    if isinstance(files, list):
        return files
    if "result" in data:
        result = data.get("result")
        if isinstance(result, list):
            if (
                len(result) == 1
                and isinstance(result[0], dict)
                and isinstance(result[0].get("files"), list)
            ):
                return result[0]["files"]
            return result
        if isinstance(result, dict):
            nested_files = result.get("files")
            if isinstance(nested_files, list):
                return nested_files
            if not result:
                return []
        if result is None:
            return []
    return []


def _normalize_metadata_record(entry: Any) -> dict[str, Any] | None:
    if not isinstance(entry, dict):
        return None
    name = entry.get("name")
    if not isinstance(name, str) or not name:
        return None
    fmt = entry.get("format")
    if isinstance(fmt, str):
        fmt = fmt.strip() or None
    else:
        fmt = None
    source = entry.get("source")
    if isinstance(source, str):
        source = source.strip() or None
    else:
        source = None
    return {
        "name": name,
        "size": _parse_optional_int(entry.get("size")),
        "format": fmt,
        "md5": _optional_hash(entry.get("md5")),
        "sha1": _optional_hash(entry.get("sha1")),
        "source": source,
    }


def _normalize_extensions(extensions: Any) -> set[str]:
    if extensions is None:
        return set()
    if isinstance(extensions, str):
        values: Iterable[Any] = (extensions,)
    else:
        try:
            values = list(extensions)
        except TypeError:
            return set()
    allowed: set[str] = set()
    for value in values:
        if not isinstance(value, str):
            continue
        token = value.strip().lower().lstrip(".")
        if token:
            allowed.add(token)
    return allowed


def _file_extension(name: str) -> str | None:
    if not isinstance(name, str) or not name:
        return None
    base = name.rsplit("/", 1)[-1]
    if "." not in base:
        return None
    stem, ext = base.rsplit(".", 1)
    if not stem or not ext:
        return None
    return ext.lower()


def _search_extensions(info: Any) -> set[str]:
    """Return the normalized searchable extensions of one system."""
    if info is None:
        return set()
    return _normalize_extensions(getattr(info, "extensions", ()) or ())


def _is_safe_archive_name(name: str) -> bool:
    if not isinstance(name, str) or not name:
        return False
    if _has_control(name) or "\\" in name:
        return False
    if name.startswith("/") or name.endswith("/"):
        return False
    for segment in name.split("/"):
        if segment in ("", ".", ".."):
            return False
    return True


def _is_junk_archive_name(name: str) -> bool:
    low = name.casefold()
    base = low.rsplit("/", 1)[-1]
    if "__ia_thumb" in low or "item tile" in low or "item_tile" in base:
        return True
    if base in _BIOS_ARCHIVE_BASENAMES:
        return True
    if any(base.endswith(suffix) for suffix in _JUNK_NAME_SUFFIXES):
        return True
    if "/thumbs/" in low or base.startswith("thumb") or base.endswith(".torrent"):
        return True
    if base.endswith(".sqlite") or base.endswith(".sqlite3"):
        return True
    tokens = set(tokenize(base))
    if tokens & _JUNK_NAME_TOKENS:
        return True
    return False


def _is_junk_format(fmt: Any) -> bool:
    if fmt is None:
        return False
    if not isinstance(fmt, str):
        return True
    folded = normalize(fmt)
    if not folded:
        return False
    if folded in _JUNK_FORMAT_EXACT:
        return True
    tokens = set(tokenize(fmt))
    if tokens & _JUNK_FORMAT_TOKENS:
        return True
    return False


def _is_compatible_record(record: Mapping[str, Any], allowed: set[str]) -> bool:
    name = record.get("name")
    if not isinstance(name, str) or not _is_safe_archive_name(name):
        return False
    source = record.get("source")
    if not isinstance(source, str) or source.strip().lower() != "original":
        return False
    if "[bios]" in name.casefold():
        return False
    if _is_junk_archive_name(name):
        return False
    if _is_junk_format(record.get("format")):
        return False
    ext = _file_extension(name)
    if ext is None or ext == "rar":
        return False
    return ext in allowed


def _filter_item_records(
    records: list[dict[str, Any]], allowed: set[str], count: int
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for record in records[:count]:
        if _is_compatible_record(record, allowed):
            result.append(dict(record))
    return result


def _build_download_url(identifier: str, name: str) -> str:
    encoded_identifier = quote(identifier, safe="")
    encoded_name = "/".join(quote(part, safe="") for part in name.split("/"))
    return f"{ARCHIVE_DOWNLOAD_BASE}/{encoded_identifier}/{encoded_name}"


def _filename_stem(name: str) -> str:
    base = name.rsplit("/", 1)[-1]
    if "." in base:
        stem = base.rsplit(".", 1)[0]
        if stem:
            return stem
    return base


def _preselect_docs(
    docs: list[dict[str, Any]],
    query: str,
    system: str | None,
    max_items: int,
    *,
    systems: Mapping[str, Any] | None = None,
    all_systems: bool = False,
) -> list[dict[str, Any]]:
    if max_items <= 0 or not docs:
        return []
    query_tokens = set(_query_token_list(query, system, systems=systems))
    normalized_query = normalize(query) if isinstance(query, str) else ""
    markers_by_system = _system_platform_markers(systems)
    hint_tokens = _system_hint_tokens(system, systems)
    if isinstance(system, str):
        hint_tokens = hint_tokens | markers_by_system.get(system, set())
    ranked: list[tuple[float, str, int, dict[str, Any]]] = []
    for index, doc in enumerate(docs):
        identifier = _doc_identifier(doc) or ""
        title = _doc_title(doc)
        title_tokens = set(tokenize(title))
        base_title = _strip_title_tags(title)
        base_title_tokens = set(tokenize(base_title))
        identifier_tokens = set(tokenize(identifier))
        subject_tokens = _doc_field_tokens(doc, "subject")
        collection_tokens = _doc_field_tokens(doc, "collection")
        combined_tokens = title_tokens | identifier_tokens | subject_tokens | collection_tokens
        if query_tokens:
            coverage = len(query_tokens & combined_tokens) / len(query_tokens)
            title_overlap = len(query_tokens & title_tokens) / len(query_tokens)
            exact_bonus = 1.0 if normalize(base_title) == normalized_query else 0.0
            extra_tokens = base_title_tokens - query_tokens
        else:
            coverage = 0.0
            title_overlap = 0.0
            exact_bonus = 0.0
            extra_tokens = set()
        extra_penalty = min(2.0, 0.25 * len(extra_tokens))
        hint_matches = hint_tokens & (
            title_tokens | identifier_tokens | subject_tokens | collection_tokens
        )
        hint_bonus = min(1.5, 0.5 * len(hint_matches))
        doc_platforms = _doc_platform_systems(doc, markers_by_system)
        platform_penalty = 0.0
        if isinstance(system, str) and doc_platforms:
            has_virtual = any(
                str(item).startswith("platform:") for item in doc_platforms
            )
            gb_conflict = system == "gb" and bool(doc_platforms & {"gbc", "gba"})
            if not has_virtual and not gb_conflict and system in doc_platforms:
                hint_bonus = min(2.5, hint_bonus + 1.0)
            else:
                platform_penalty = 3.0
        bundle_penalty = 2.0 if is_bundle_candidate(title, identifier) else 0.0
        mediatype = doc.get("mediatype")
        if isinstance(mediatype, list):
            mediatype = " ".join(item for item in mediatype if isinstance(item, str))
        non_software_penalty = 0.0
        if isinstance(mediatype, str) and mediatype.strip():
            if normalize(mediatype) != "software":
                non_software_penalty = 1.0
        downloads = _parse_downloads(doc.get("downloads")) or 0
        download_tie = 0.2 * min(math.log10(1.0 + max(downloads, 0)), 6.0) / 6.0
        score = (
            3.0 * coverage
            + 2.0 * title_overlap
            + exact_bonus
            - extra_penalty
            + hint_bonus
            - platform_penalty
            - bundle_penalty
            - non_software_penalty
            + download_tie
        )
        ranked.append((-round(score, 6), identifier.casefold(), index, doc))
    ranked.sort(key=lambda item: item[:3])
    if not all_systems:
        return [item[3] for item in ranked[:max_items]]
    ordered_systems = _ordered_system_names(systems)
    buckets: dict[str, list[dict[str, Any]]] = {}
    for _negscore, _identifier, _index, doc in ranked:
        doc_platforms = _doc_platform_systems(doc, markers_by_system)
        if any(str(item).startswith("platform:") for item in doc_platforms):
            continue
        emulator_systems = _doc_emulator_systems(doc)
        bucket = ""
        for name in ordered_systems:
            if name in emulator_systems:
                bucket = name
                break
        if not bucket:
            for name in ordered_systems:
                if name in doc_platforms:
                    bucket = name
                    break
        buckets.setdefault(bucket, []).append(doc)
    keys = [key for key in buckets if key]
    selected: list[dict[str, Any]] = []
    while len(selected) < max_items and any(buckets[key] for key in keys):
        for key in keys:
            if len(selected) >= max_items:
                break
            if buckets[key]:
                selected.append(buckets[key].pop(0))
    unknown = buckets.get("", [])
    while len(selected) < max_items and unknown:
        selected.append(unknown.pop(0))
    return selected


def _is_cancelled(cancel: Any) -> bool:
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


def _sanitize_warning_text(text: Any) -> str:
    cleaned = sanitize_untrusted("" if text is None else str(text), max_len=300)
    cleaned = _URL_RE.sub("[url]", cleaned)
    return cleaned.strip()


def _http_error_warning(prefix: str, exc: BaseException) -> str:
    message = getattr(exc, "message", None)
    if not isinstance(message, str) or not message.strip():
        message = str(exc)
    safe = _sanitize_warning_text(message) or "request failed"
    if prefix in ("search", "metadata"):
        area = "search" if prefix == "search" else "metadata"
        if bool(getattr(exc, "provider_error", False)):
            return _sanitize_warning_text(f"provider_error: {safe}") or (
                f"{area}_error: provider returned an error"
            )
        return _sanitize_warning_text(f"{area}_error: {safe}") or f"{area}_error"
    return _sanitize_warning_text(f"{prefix}_error: {safe}") or f"{prefix}_error"


def _unexpected_warning(prefix: str, exc: BaseException) -> str:
    raw = str(exc) or exc.__class__.__name__
    safe = _sanitize_warning_text(raw) or "request failed"
    return f"{prefix}_error: {safe}"


def _provider_error_message(value: Any) -> str:
    if isinstance(value, str):
        raw = value
    elif isinstance(value, Mapping):
        raw = ""
        for key in ("message", "error", "detail", "reason"):
            candidate = value.get(key)
            if isinstance(candidate, str) and candidate.strip():
                raw = candidate
                break
    else:
        raw = ""
    return _sanitize_warning_text(raw) or "provider returned an error"


def _append_unique_warning(warnings: list[str], message: Any) -> None:
    safe = _sanitize_warning_text(message)
    if safe and safe not in warnings:
        warnings.append(safe)


def _current_find_seven_zip() -> str | None:
    if find_seven_zip is not _ORIGINAL_FIND_SEVEN_ZIP:
        result = find_seven_zip()
    else:
        result = _archive_tools.find_seven_zip()
    if result is None:
        return None
    text = str(result).strip()
    return text or None


def _max_7z_bytes(cfg: Any) -> int:
    value: Any = _SEVEN_ZIP_DEFAULT_MB
    try:
        value = cfg.download.extract.max_7z_mb
    except AttributeError:
        value = _SEVEN_ZIP_DEFAULT_MB
    try:
        mb = float(value)
    except (TypeError, ValueError):
        mb = float(_SEVEN_ZIP_DEFAULT_MB)
    if not math.isfinite(mb) or mb < 0:
        mb = 0.0
    return int(mb * 1024 * 1024)


def _utc_timestamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class ArchiveOrgProvider:
    """Internet Archive advanced search plus bounded metadata probing."""

    def __init__(
        self,
        http_get_json: Callable[..., Any] = http_get_json,
        *,
        cache: Any = None,
        sleep: Callable[[float], Any] = time.sleep,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if (
            http_get_json is _DEFAULT_HTTP_GET_JSON
            and globals().get("http_get_json") is not _DEFAULT_HTTP_GET_JSON
        ):
            http_get_json = globals()["http_get_json"]
        self._http_get_json = http_get_json
        self._sleep = sleep if callable(sleep) else time.sleep
        self._clock = clock if callable(clock) else time.time
        if cache is None:
            self._cache: Any = OrderedDict()
        else:
            self._cache = cache
        self._metadata_requests = 0
        self._systems_override: Mapping[str, Any] | None = None
        self._lock = threading.RLock()
        self._sleep_lock = threading.Lock()
        self.last_warnings: list[str] = []
        self.last_truncated: bool = False
        self.last_total_found: int | None = None
        self.last_cancelled: bool = False

    def _add_warning(self, message: Any) -> None:
        with self._lock:
            _append_unique_warning(self.last_warnings, message)

    def _mark_cancelled(self) -> None:
        with self._lock:
            self.last_cancelled = True
            _append_unique_warning(self.last_warnings, "cancelled")

    def _call_http_json(
        self,
        url: str,
        params: Mapping[str, Any],
        cfg: Any,
        cancel: Any,
    ) -> Any:
        timeout = getattr(cfg, "timeout_s", 20)
        retries = getattr(cfg, "retries", 2)
        kwargs: dict[str, Any] = {
            "params": dict(params),
            "timeout": timeout,
            "retries": retries,
            "headers": _archive_headers(),
            "sleep": self._sleep,
            "cancel": cancel,
        }
        try:
            signature = inspect.signature(self._http_get_json)
        except (TypeError, ValueError):
            signature = None
        if signature is not None:
            accepts_var_kw = any(
                parameter.kind == inspect.Parameter.VAR_KEYWORD
                for parameter in signature.parameters.values()
            )
            if not accepts_var_kw:
                kwargs = {
                    key: value
                    for key, value in kwargs.items()
                    if key in signature.parameters
                }
        return self._http_get_json(url, **kwargs)

    def _cache_get(self, identifier: str, cfg: Any) -> list[dict[str, Any]] | None:
        with self._lock:
            cache = self._cache
            if cache is None:
                return None
            try:
                if identifier not in cache:
                    return None
                entry = cache[identifier]
            except Exception:
                return None
            if not isinstance(entry, (tuple, list)) or len(entry) != 2:
                return None
            timestamp, records = entry
            if isinstance(timestamp, bool) or not isinstance(timestamp, (int, float)):
                return None
            if not isinstance(records, list):
                return None
            try:
                ttl = float(getattr(cfg, "cache_ttl_s", 3600))
            except (TypeError, ValueError):
                ttl = 3600.0
            now = float(self._clock())
            if ttl <= 0 or now - float(timestamp) >= ttl:
                try:
                    del cache[identifier]
                except Exception:
                    pass
                return None
            # Move to most-recently-used position.
            try:
                del cache[identifier]
                cache[identifier] = (timestamp, records)
            except Exception:
                pass
            return records

    def _cache_set(
        self, identifier: str, records: list[dict[str, Any]], cfg: Any
    ) -> None:
        with self._lock:
            cache = self._cache
            if cache is None:
                return
            try:
                max_entries = int(getattr(cfg, "cache_max_entries", 64))
            except (TypeError, ValueError):
                max_entries = 64
            if max_entries <= 0:
                return
            timestamp = float(self._clock())
            stored = [dict(record) for record in records]
            try:
                if identifier in cache:
                    del cache[identifier]
                cache[identifier] = (timestamp, stored)
                while len(cache) > max_entries:
                    oldest = next(iter(cache))
                    del cache[oldest]
            except Exception:
                return

    def list_item_files(
        self,
        identifier: str,
        extensions: Iterable[str] | str,
        cfg: Any,
        *,
        cancel: Any = None,
        _quiet_cancel: bool = False,
    ) -> list[dict[str, Any]]:
        """Return filtered original files for one Internet Archive item."""
        if not isinstance(identifier, str):
            return []

        def stopped() -> bool:
            if not _is_cancelled(cancel):
                return False
            if not _quiet_cancel:
                self._mark_cancelled()
            return True
        ident = identifier.strip()
        if not ident or _has_control(ident) or "/" in ident or "\\" in ident:
            return []
        allowed = _normalize_extensions(extensions)
        if not allowed:
            return []
        if stopped():
            return []
        try:
            count = int(getattr(cfg, "max_files_per_item", 200))
        except (TypeError, ValueError):
            count = 200
        if count <= 0:
            return []

        cached = self._cache_get(ident, cfg)
        if cached is not None:
            return _filter_item_records(cached, allowed, count)

        try:
            delay_ms = float(getattr(cfg, "metadata_delay_ms", 250))
        except (TypeError, ValueError):
            delay_ms = 250.0
        with self._lock:
            request_index = self._metadata_requests
            self._metadata_requests += 1
        if request_index > 0 and delay_ms > 0:
            if stopped():
                return []
            while True:
                if self._sleep_lock.acquire(timeout=0.05):
                    break
                if stopped():
                    return []
            try:
                if stopped():
                    return []
                self._sleep(delay_ms / 1000.0)
            finally:
                self._sleep_lock.release()
            if stopped():
                return []

        url = ARCHIVE_METADATA_URL.format(identifier=quote(ident, safe=""))
        params = {"start": 0, "count": count}
        try:
            data = self._call_http_json(url, params, cfg, cancel)
        except OperationCancelled:
            if _quiet_cancel and _is_cancelled(cancel):
                return []
            self._mark_cancelled()
            return []
        except HttpError as exc:
            if _is_cancelled(cancel):
                if not _quiet_cancel:
                    self._mark_cancelled()
            else:
                self._add_warning(_http_error_warning("metadata", exc))
            return []
        except Exception as exc:
            if _is_cancelled(cancel):
                if not _quiet_cancel:
                    self._mark_cancelled()
            else:
                self._add_warning(_unexpected_warning("metadata", exc))
            return []
        if stopped():
            return []
        if isinstance(data, dict) and data.get("error") not in (None, ""):
            message = _provider_error_message(data.get("error"))
            self._add_warning(_sanitize_warning_text(f"provider_error: {message}"))
            return []
        files = _extract_metadata_files(data)
        if files is None:
            self._add_warning("invalid_metadata_response")
            return []
        if len(files) >= count:
            with self._lock:
                self.last_truncated = True
        if not files:
            self._cache_set(ident, [], cfg)
            return []
        records: list[dict[str, Any]] = []
        for entry in files[:count]:
            record = _normalize_metadata_record(entry)
            if record is not None:
                records.append(record)
        self._cache_set(ident, records, cfg)
        return _filter_item_records(records, allowed, count)

    def _systems_for_search(self) -> Mapping[str, Any]:
        with self._lock:
            override = self._systems_override
        if isinstance(override, Mapping):
            return override
        return _cached_systems()

    def _resolve_item_system(
        self,
        title: str,
        ext: str,
        systems: Mapping[str, Any],
    ) -> tuple[str | None, Any]:
        try:
            from tools.system_detector import detect_system

            detection = detect_system(title, systems)
        except Exception:
            detection = None
        ordered_names: list[str] = []
        if detection is not None and isinstance(getattr(detection, "system", None), str):
            ordered_names.append(detection.system)
            for alternative in getattr(detection, "alternatives", None) or []:
                if isinstance(alternative, Mapping):
                    name = alternative.get("system")
                else:
                    name = getattr(alternative, "system", None)
                if isinstance(name, str) and name and name not in ordered_names:
                    ordered_names.append(name)
        if ordered_names:
            for name in ordered_names:
                info = systems.get(name)
                if info is None:
                    continue
                if not bool(getattr(info, "downloadable", False)):
                    continue
                if ext in _search_extensions(info):
                    return name, info
            # The title map already identified a system family: never remap an
            # incompatible extension (for example an .exe) to an unrelated system.
            return None, None
        matches: list[tuple[str, Any]] = []
        for name, info in systems.items():
            if not bool(getattr(info, "downloadable", False)):
                continue
            if ext in _search_extensions(info):
                matches.append((name, info))
        if len(matches) == 1:
            return matches[0]
        return None, None

    def search(
        self,
        query: str,
        system: str | None,
        region: str | None,
        max_results: int,
        cfg: Any,
        cancel: Any = None,
        *,
        dat_titles: Iterable[str] | None = None,
        progress: Callable[[int, int], Any] | None = None,
        all_systems: bool = False,
    ) -> list[RomCandidate]:
        """Search Internet Archive and return scored candidates.

        Region filtering and preferred-region bonuses are applied by
        ``search_roms``; this method only produces candidates up to
        ``max_results`` (after an initial score with no region bonus).
        """
        with self._lock:
            self.last_warnings = []
            self.last_truncated = False
            self.last_total_found = None
            self.last_cancelled = False
        if _is_cancelled(cancel):
            self._mark_cancelled()
            return []
        if not isinstance(query, str) or not query.strip():
            self._add_warning("empty_query")
            return []
        try:
            limit = int(max_results)
        except (TypeError, ValueError):
            limit = 0
        if limit <= 0:
            with self._lock:
                self.last_total_found = 0
            return []

        systems = self._systems_for_search()
        if all_systems and system is not None:
            self._add_warning("invalid_arguments")
            return []
        system_info: Any = None
        if system is not None:
            if not isinstance(system, str) or system not in systems:
                self._add_warning("unknown_system")
                return []
            system_info = systems[system]
            if not bool(getattr(system_info, "downloadable", True)):
                self._add_warning("not_downloadable")
                return []
            allowed_extensions = _search_extensions(system_info)
            if not allowed_extensions:
                self._add_warning("no_extensions")
                return []
        else:
            union: set[str] = set()
            for info in systems.values():
                if not bool(getattr(info, "downloadable", False)):
                    continue
                union.update(_search_extensions(info))
            allowed_extensions = union

        max_chars = getattr(cfg, "query_max_chars", 256)
        q = build_query(query, system, max_chars, systems=systems, aliases=dat_titles)
        if not q:
            self._add_warning("empty_query")
            return []
        try:
            rows = int(getattr(cfg, "page_size", 50))
        except (TypeError, ValueError):
            rows = 0
        if rows <= 0:
            self._add_warning("invalid_rows")
            return []
        try:
            max_pages = int(getattr(cfg, "max_pages", 2))
        except (TypeError, ValueError):
            max_pages = 0
        if max_pages <= 0:
            with self._lock:
                self.last_total_found = 0
            return []

        docs: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for page in range(1, max_pages + 1):
            if _is_cancelled(cancel):
                self._mark_cancelled()
                return []
            if page * rows > _MAX_ARCHIVE_RESULTS:
                break
            params = {
                "q": q,
                "fl[]": list(_SEARCH_FIELDS),
                "sort[]": _SEARCH_SORT,
                "rows": rows,
                "page": page,
                "output": "json",
            }
            try:
                response = self._call_http_json(ARCHIVE_SEARCH_URL, params, cfg, cancel)
            except OperationCancelled:
                self._mark_cancelled()
                return []
            except HttpError as exc:
                if _is_cancelled(cancel):
                    self._mark_cancelled()
                    return []
                self._add_warning(_http_error_warning("search", exc))
                break
            except Exception as exc:
                if _is_cancelled(cancel):
                    self._mark_cancelled()
                    return []
                self._add_warning(_unexpected_warning("search", exc))
                break
            if _is_cancelled(cancel):
                self._mark_cancelled()
                return []
            if not isinstance(response, dict):
                self._add_warning("invalid_search_response")
                break
            if response.get("error") not in (None, ""):
                message = _provider_error_message(response.get("error"))
                self._add_warning(_sanitize_warning_text(f"provider_error: {message}"))
                break
            response_body = response.get("response")
            if not isinstance(response_body, dict):
                self._add_warning("invalid_search_response: missing response")
                break
            page_docs = response_body.get("docs")
            if not isinstance(page_docs, list):
                self._add_warning("invalid_search_response: missing docs")
                break
            if "rows" in response_body:
                body_rows = response_body.get("rows")
                if (
                    isinstance(body_rows, bool)
                    or not isinstance(body_rows, int)
                    or body_rows < 0
                ):
                    self._add_warning("invalid_search_response: invalid rows")
                    break
            for raw_doc in page_docs:
                if not isinstance(raw_doc, dict):
                    self._add_warning("invalid_search_response: invalid doc")
                    continue
                ident = _doc_identifier(raw_doc)
                if not ident:
                    self._add_warning("invalid_search_response: invalid doc")
                    continue
                if ident in seen_ids:
                    continue
                seen_ids.add(ident)
                if (
                    "[bios]" in _doc_title(raw_doc).casefold()
                    or "[bios]" in ident.casefold()
                ):
                    continue
                docs.append(raw_doc)
            if len(page_docs) < rows:
                break

        if not docs:
            with self._lock:
                self.last_total_found = 0
            return []
        try:
            max_items = int(getattr(cfg, "max_items", 8))
        except (TypeError, ValueError):
            max_items = 8
        if max_items <= 0:
            with self._lock:
                self.last_total_found = 0
            return []
        selected = _preselect_docs(
            docs,
            query,
            system,
            max_items,
            systems=systems,
            all_systems=all_systems,
        )
        platform_markers = _system_platform_markers(systems)
        systems_by_ext = _systems_by_extension(systems) if all_systems else {}

        def report_progress(done: int, total: int) -> None:
            if not callable(progress):
                return
            try:
                progress(done, total)
            except Exception:
                pass

        try:
            workers = int(getattr(cfg, "metadata_workers", 4))
        except (TypeError, ValueError):
            workers = 4
        if workers < 1:
            workers = 1
        total_items = len(selected)
        fetched: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
        if workers <= 1 or total_items < 2:
            for doc in selected:
                if _is_cancelled(cancel):
                    self._mark_cancelled()
                    return []
                ident = _doc_identifier(doc) or ""
                files = self.list_item_files(
                    ident,
                    allowed_extensions,
                    cfg,
                    cancel=cancel,
                    _quiet_cancel=True,
                )
                with self._lock:
                    cancelled_flag = self.last_cancelled
                if cancelled_flag or _is_cancelled(cancel):
                    self._mark_cancelled()
                    return []
                fetched.append((doc, files))
                report_progress(len(fetched), total_items)
        else:
            results: dict[int, list[dict[str, Any]]] = {}
            futures: dict[Any, int] = {}
            cancelled_now = False
            executor = ThreadPoolExecutor(max_workers=workers)
            try:
                for index, doc in enumerate(selected):
                    ident = _doc_identifier(doc) or ""
                    future = executor.submit(
                        self.list_item_files,
                        ident,
                        allowed_extensions,
                        cfg,
                        cancel=cancel,
                        _quiet_cancel=True,
                    )
                    futures[future] = index
                pending = set(futures)
                completed = 0
                while pending:
                    with self._lock:
                        cancelled_flag = self.last_cancelled
                    if cancelled_flag or _is_cancelled(cancel):
                        cancelled_now = True
                        break
                    done, pending = wait(
                        pending, timeout=0.05, return_when=FIRST_COMPLETED
                    )
                    if not done:
                        continue
                    for future in done:
                        if cancelled_now or _is_cancelled(cancel):
                            cancelled_now = True
                            break
                        index = futures[future]
                        try:
                            files = future.result()
                        except Exception as exc:
                            with self._lock:
                                cancelled_flag = self.last_cancelled
                            if cancelled_flag or _is_cancelled(cancel):
                                cancelled_now = True
                                break
                            self._add_warning(_unexpected_warning("metadata", exc))
                            files = []
                        with self._lock:
                            cancelled_flag = self.last_cancelled
                        if cancelled_flag or _is_cancelled(cancel):
                            cancelled_now = True
                            break
                        results[index] = files
                        completed += 1
                        report_progress(completed, total_items)
                    if cancelled_now:
                        break
            finally:
                for future in futures:
                    if cancelled_now:
                        future.cancel()
                executor.shutdown(wait=not cancelled_now, cancel_futures=cancelled_now)
            if cancelled_now:
                self._mark_cancelled()
                return []
            with self._lock:
                cancelled_flag = self.last_cancelled
            if cancelled_flag or _is_cancelled(cancel):
                self._mark_cancelled()
                return []
            for index, doc in enumerate(selected):
                fetched.append((doc, results.get(index, [])))

        candidates: list[RomCandidate] = []
        for doc, files in fetched:
            if _is_cancelled(cancel):
                self._mark_cancelled()
                return []
            ident = _doc_identifier(doc) or ""
            doc_platforms = _doc_platform_systems(doc, platform_markers)
            raw_title = _doc_title(doc)
            doc_title = sanitize_untrusted(raw_title, max_len=300) if raw_title else ""
            downloads = _parse_downloads(doc.get("downloads"))
            for record in files:
                name = record.get("name")
                if not isinstance(name, str) or not name:
                    continue
                ext = _file_extension(name)
                if ext is None or ext == "rar":
                    continue
                if "[bios]" in name.casefold():
                    continue
                file_platforms = _text_platform_systems(
                    f"{name} {record.get('format') or ''}", platform_markers
                )
                candidate_platforms = doc_platforms | file_platforms
                if system is None:
                    if all_systems:
                        candidate_system = _classify_all_systems_candidate(
                            doc_platforms,
                            record,
                            ext,
                            platform_markers,
                            systems_by_ext,
                        )
                        if candidate_system is None:
                            continue
                        candidate_info = systems.get(candidate_system)
                        if candidate_info is None:
                            continue
                    else:
                        title_for_detect = doc_title or _filename_stem(name)
                        resolved_name, resolved_info = self._resolve_item_system(
                            title_for_detect, ext, systems
                        )
                        if resolved_name is None or resolved_info is None:
                            continue
                        candidate_system = resolved_name
                        candidate_info = resolved_info
                else:
                    candidate_system = system
                    candidate_info = system_info
                if ext in _AMBIGUOUS_PLATFORM_EXTENSIONS:
                    if not _platform_allows_candidate(
                        candidate_system, candidate_platforms, platform_markers
                    ):
                        continue
                raw_region, regions, revision = extract_region(name)
                disc = extract_disc(name)
                fallback_title = _filename_stem(name)
                title = (
                    doc_title
                    or sanitize_untrusted(fallback_title, max_len=300)
                    or sanitize_untrusted(ident, max_len=300)
                )
                filename = sanitize_untrusted(name, max_len=300)
                if not filename:
                    continue
                if not title:
                    title = filename
                container_extensions = (
                    getattr(candidate_info, "container_extensions", None)
                    if candidate_info is not None
                    else None
                )
                if isinstance(container_extensions, (list, tuple, set, frozenset)):
                    is_archive = ext in container_extensions
                else:
                    is_archive = ext in ("zip", "7z")
                candidate = RomCandidate(
                    identifier=ident,
                    system=candidate_system,
                    title=title,
                    filename=filename,
                    url=_build_download_url(ident, name),
                    size_bytes=record.get("size"),
                    region=raw_region,
                    regions=list(regions),
                    revision=revision,
                    disc=disc,
                    provider=PROVIDER_NAME,
                    ia_source=record.get("source"),
                    md5=record.get("md5"),
                    sha1=record.get("sha1"),
                    downloads=downloads,
                    is_archive=bool(is_archive),
                    is_bundle=is_bundle_candidate(title, filename),
                    format=ext,
                    score=0.0,
                )
                candidates.append(candidate)

        if _is_cancelled(cancel):
            self._mark_cancelled()
            return []
        scored = sort_candidates(candidates, query, [])
        total = len(scored)
        with self._lock:
            self.last_total_found = total
            if total > limit:
                self.last_truncated = True
        return scored[:limit]


def _group_limited_candidates(
    sorted_candidates: list[Any], limit: int
) -> list[SearchGroup]:
    if limit <= 0:
        return []
    grouped: dict[str, list[Any]] = {}
    for candidate in sorted_candidates:
        system = str(getattr(candidate, "system", "") or "")
        if not system:
            continue
        grouped.setdefault(system, []).append(candidate)
    if not grouped:
        return []
    counts = {system: 0 for system in grouped}
    remaining = int(limit)
    while remaining > 0:
        progressed = False
        for system in grouped:
            if remaining <= 0:
                break
            if counts[system] < len(grouped[system]):
                counts[system] += 1
                remaining -= 1
                progressed = True
        if not progressed:
            break
    groups: list[SearchGroup] = []
    for system, items in grouped.items():
        count = counts[system]
        if count <= 0:
            continue
        groups.append(
            SearchGroup(
                system=system,
                candidates=items[:count],
                total_found=len(items),
            )
        )
    return groups


def search_roms(
    query: str,
    system: str | None,
    region: str | None,
    cfg: Any,
    systems: Mapping[str, Any],
    provider: Any = None,
    *,
    max_results: int | None = None,
    cancel: Any = None,
    dat_store: Any = None,
    progress: Callable[[int, int], Any] | None = None,
    all_systems: bool = False,
) -> SearchResult:
    """Search Internet Archive and return sanitized, scored, filtered results."""
    created_at = _utc_timestamp()
    query_text = query if isinstance(query, str) else ""
    region_text = region if isinstance(region, str) else None
    catalog: Mapping[str, Any] = systems if isinstance(systems, Mapping) else {}

    def empty_result(
        warnings: Iterable[str],
        truncated: bool = False,
        total_found: int | None = None,
    ) -> SearchResult:
        return SearchResult(
            query=query_text,
            system=system,
            region=region_text,
            provider=PROVIDER_NAME,
            candidates=[],
            total_found=total_found,
            truncated=truncated,
            warnings=list(warnings),
            created_at=created_at,
        )

    if not query_text.strip():
        return empty_result(["empty_query"])
    if all_systems and system is not None:
        return empty_result(["invalid_arguments"])
    if system is not None:
        if not isinstance(system, str) or system not in catalog:
            return empty_result(["unknown_system"])
        if not bool(getattr(catalog[system], "downloadable", True)):
            return empty_result(["not_downloadable"])
    if _is_cancelled(cancel):
        return empty_result(["cancelled"])

    search_cfg = getattr(cfg, "search", None)
    ui_cfg = getattr(cfg, "ui", None)
    if max_results is None:
        desired = getattr(ui_cfg, "max_results", 8) if ui_cfg is not None else 8
    else:
        desired = max_results
    try:
        desired_int = int(desired)
    except (TypeError, ValueError):
        desired_int = 0
    try:
        pending_cap = int(getattr(search_cfg, "max_candidates", 50))
    except (TypeError, ValueError):
        pending_cap = 50
    if pending_cap < 0:
        pending_cap = 0
    effective = max(0, min(desired_int, pending_cap))

    dat_index: Any = None
    dat_titles: list[str] = []
    if dat_store is not None and isinstance(system, str) and system:
        try:
            dat_index = dat_store.get_index(system)
        except Exception:
            dat_index = None
        if dat_index is not None:
            try:
                raw_titles = dat_index.title_suggestions(query_text, limit=3)
            except Exception:
                raw_titles = []
            if isinstance(raw_titles, str):
                title_values: list[Any] = [raw_titles]
            else:
                try:
                    title_values = list(raw_titles)
                except TypeError:
                    title_values = []
            for title in title_values[:3]:
                if isinstance(title, str) and title.strip():
                    dat_titles.append(title)

    if provider is None:
        provider = ArchiveOrgProvider()
    if isinstance(provider, ArchiveOrgProvider):
        with provider._lock:
            provider._systems_override = catalog

    warnings: list[str] = []
    raw_candidates: Any = []
    search_method = provider.search
    call_kwargs: dict[str, Any] = {}
    try:
        signature = inspect.signature(search_method)
    except (TypeError, ValueError):
        signature = None
    if signature is None:
        call_kwargs["cancel"] = cancel
    else:
        parameters = signature.parameters
        accepts_var_kw = any(
            parameter.kind == inspect.Parameter.VAR_KEYWORD
            for parameter in parameters.values()
        )

        def accepts_keyword(name: str) -> bool:
            return name in parameters or accepts_var_kw

        if accepts_keyword("cancel"):
            call_kwargs["cancel"] = cancel
        if accepts_keyword("dat_titles"):
            call_kwargs["dat_titles"] = dat_titles
        if accepts_keyword("progress"):
            call_kwargs["progress"] = progress
        if all_systems and accepts_keyword("all_systems"):
            call_kwargs["all_systems"] = True
    try:
        raw_candidates = search_method(
            query_text,
            system,
            region_text,
            effective,
            search_cfg,
            **call_kwargs,
        )
    except OperationCancelled:
        raw_candidates = []
        warnings.append("cancelled")
    except HttpError as exc:
        if _is_cancelled(cancel):
            raw_candidates = []
            warnings.append("cancelled")
        else:
            raw_candidates = []
            _append_unique_warning(warnings, _http_error_warning("search", exc))
    except Exception as exc:
        raw_candidates = []
        if _is_cancelled(cancel):
            warnings.append("cancelled")
        else:
            _append_unique_warning(warnings, _unexpected_warning("search", exc))

    provider_warnings = getattr(provider, "last_warnings", None)
    if isinstance(provider_warnings, (list, tuple)):
        for warning in provider_warnings:
            _append_unique_warning(warnings, warning)

    cancelled_lower = {warning.casefold() for warning in warnings}
    if (
        _is_cancelled(cancel)
        or bool(getattr(provider, "last_cancelled", False))
        or "cancelled" in cancelled_lower
    ):
        return empty_result(["cancelled"])

    if raw_candidates is None:
        raw_list: list[Any] = []
    else:
        try:
            raw_list = list(raw_candidates)
        except TypeError:
            raw_list = []

    if effective <= 0:
        raw_list = []

    max_7z_bytes = _max_7z_bytes(cfg)
    seven_zip_checked = False
    seven_zip_binary: str | None = None
    dat_indexes: dict[str, Any] = {}
    if dat_index is not None and isinstance(system, str):
        dat_indexes[system] = dat_index

    def candidate_dat_index(candidate_system: str) -> Any:
        if dat_store is None or not all_systems or not candidate_system:
            return None
        if candidate_system in dat_indexes:
            return dat_indexes[candidate_system]
        try:
            loaded = dat_store.get_index(candidate_system)
        except Exception:
            loaded = None
        dat_indexes[candidate_system] = loaded
        return loaded

    filtered: list[Any] = []

    for candidate in raw_list:
        if not hasattr(candidate, "filename"):
            continue
        filename_raw = getattr(candidate, "filename", None)
        if not isinstance(filename_raw, str) or not filename_raw:
            continue
        title_raw = getattr(candidate, "title", None)
        identifier_raw = getattr(candidate, "identifier", None)
        filename = sanitize_untrusted(filename_raw, max_len=300)
        if not filename:
            continue
        title = sanitize_untrusted(
            title_raw if isinstance(title_raw, str) else "", max_len=300
        )
        if not title:
            title = sanitize_untrusted(_filename_stem(filename), max_len=300) or filename
        identifier_text = identifier_raw if isinstance(identifier_raw, str) else ""
        identifier_safe = sanitize_untrusted(identifier_text, max_len=200)
        if (
            "[bios]" in filename.casefold()
            or "[bios]" in title.casefold()
            or "[bios]" in identifier_safe.casefold()
        ):
            continue
        ext = _file_extension(filename)
        if ext is None:
            continue
        if ext == "rar":
            continue
        effective_system = system if isinstance(system, str) and system else getattr(candidate, "system", None)
        if not isinstance(effective_system, str) or not effective_system:
            continue
        if isinstance(system, str) and system:
            candidate_system = getattr(candidate, "system", None)
            if isinstance(candidate_system, str) and candidate_system and candidate_system != system:
                continue
        info = systems.get(effective_system) if isinstance(systems, Mapping) else None
        if info is None or not bool(getattr(info, "downloadable", False)):
            continue
        if ext not in _search_extensions(info):
            continue
        if ext == "7z":
            if not seven_zip_checked:
                seven_zip_checked = True
                try:
                    seven_zip_binary = _current_find_seven_zip()
                except Exception:
                    seven_zip_binary = None
            if not seven_zip_binary:
                continue
            size = getattr(candidate, "size_bytes", None)
            if isinstance(size, bool) or not isinstance(size, int) or size < 0:
                continue
            if size > max_7z_bytes:
                continue
        candidate.filename = filename
        candidate.title = title
        active_dat_index = dat_index
        if all_systems and effective_system:
            active_dat_index = candidate_dat_index(effective_system)
        if active_dat_index is not None:
            md5_value = getattr(candidate, "md5", None)
            sha1_value = getattr(candidate, "sha1", None)
            if md5_value or sha1_value:
                game = None
                try:
                    game = active_dat_index.lookup_hashes(
                        md5=md5_value, sha1=sha1_value
                    )
                except Exception:
                    game = None
                if game is not None:
                    candidate.dat_verified = True
                    game_name = getattr(game, "name", None)
                    candidate.dat_name = game_name if isinstance(game_name, str) else None
                    if not bool(getattr(candidate, "is_archive", False)):
                        canonical = None
                        try:
                            canonical = active_dat_index.canonical_rom_name(game, ext)
                        except Exception:
                            canonical = None
                        if isinstance(canonical, str) and canonical:
                            try:
                                clean_canonical = sanitize_filename(canonical)
                            except Exception:
                                clean_canonical = ""
                            if (
                                clean_canonical
                                and _file_extension(clean_canonical) == ext
                            ):
                                candidate.filename = clean_canonical
        filtered.append(candidate)

    if isinstance(region_text, str) and region_text.strip():
        requested_key = _region_match_key(region_text)
        if requested_key:
            matched: list[Any] = []
            for candidate in filtered:
                regions = getattr(candidate, "regions", None)
                if isinstance(regions, str):
                    regions_list = [regions]
                elif isinstance(regions, (list, tuple, set, frozenset)):
                    regions_list = list(regions)
                else:
                    regions_list = []
                if not regions_list:
                    single = getattr(candidate, "region", None)
                    if isinstance(single, str) and single:
                        regions_list = [single]
                keys = {
                    key
                    for key in (
                        _region_match_key(item)
                        for item in regions_list
                        if isinstance(item, str)
                    )
                    if key
                }
                if requested_key in keys:
                    matched.append(candidate)
            if matched:
                filtered = matched
            else:
                _append_unique_warning(warnings, "region_not_found")

    preferred = getattr(ui_cfg, "preferred_regions", ()) if ui_cfg is not None else ()
    if isinstance(preferred, str):
        preferred_list = [preferred]
    elif isinstance(preferred, (list, tuple)):
        preferred_list = list(preferred)
    else:
        preferred_list = []
    sorted_candidates = sort_candidates(filtered, query_text, preferred_list)

    if all_systems:
        groups = _group_limited_candidates(sorted_candidates, effective)
        result_candidates = [
            candidate for group in groups for candidate in group.candidates
        ]
        return SearchResult(
            query=query_text,
            system=system,
            region=region_text,
            provider=PROVIDER_NAME,
            candidates=result_candidates,
            total_found=len(sorted_candidates),
            truncated=bool(getattr(provider, "last_truncated", False))
            or len(sorted_candidates) > effective,
            warnings=warnings,
            created_at=created_at,
            groups=groups,
        )

    provider_total = getattr(provider, "last_total_found", None)
    if (
        isinstance(provider_total, int)
        and not isinstance(provider_total, bool)
        and provider_total >= 0
    ):
        total_found = max(provider_total, len(sorted_candidates))
    else:
        total_found = len(sorted_candidates)
    truncated = bool(getattr(provider, "last_truncated", False)) or (
        len(sorted_candidates) > effective
    )
    result_candidates = sorted_candidates[:effective] if effective > 0 else []
    return SearchResult(
        query=query_text,
        system=system,
        region=region_text,
        provider=PROVIDER_NAME,
        candidates=result_candidates,
        total_found=total_found,
        truncated=truncated,
        warnings=warnings,
        created_at=created_at,
    )


__all__ = [
    "ARCHIVE_DOWNLOAD_BASE",
    "ARCHIVE_METADATA_URL",
    "ARCHIVE_SEARCH_URL",
    "ArchiveOrgProvider",
    "PROVIDER_NAME",
    "USER_AGENT",
    "build_query",
    "escape_lucene",
    "extract_disc",
    "extract_region",
    "find_seven_zip",
    "is_bundle_candidate",
    "normalize_region",
    "score_candidate",
    "search_roms",
    "sort_candidates",
]
