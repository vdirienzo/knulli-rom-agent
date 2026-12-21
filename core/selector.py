"""Deterministic local candidate selector.

The selector resolves short user replies (numbers, ordinals, regions and
sizes) against the pending ROM candidates without calling a language model.
All language-specific vocabulary is read from ``data/keywords.json``.
"""

from __future__ import annotations

import json
import re
import unicodedata
from pathlib import Path
from typing import Any

from core.models import RomCandidate
from utils.text import normalize, tokenize


class KeywordsDataError(ValueError):
    """Raised when ``data/keywords.json`` is missing or structurally invalid."""


_PROJECT_ROOT = Path(__file__).resolve().parent.parent

_ORDINAL_VALUES: dict[str, int | None] = {
    "first": 1,
    "second": 2,
    "third": 3,
    "fourth": 4,
    "fifth": 5,
    "last": None,
}

_SIZE_DIRECTIONS = frozenset({"smallest", "largest"})

_NUMBER_PREFIX_WORDS = frozenset(
    {"option", "number", "pick", "choice", "item", "entry", "select", "choose"}
)

def _default_keywords_path() -> Path:
    return _PROJECT_ROOT / "data" / "keywords.json"


def load_keywords(path: Path | None = None) -> dict[str, Any]:
    """Load and validate the keyword tables from ``data/keywords.json``."""
    source = Path(path) if path is not None else _default_keywords_path()
    try:
        raw_text = source.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise KeywordsDataError(f"cannot read keyword data from {source}: {exc}") from exc
    try:
        document = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise KeywordsDataError(f"invalid JSON in {source}: {exc}") from exc
    if not isinstance(document, dict):
        raise KeywordsDataError(f"keyword data in {source} must be a JSON object")
    return document


def _resolve_keywords(keywords: dict[str, Any] | None) -> dict[str, Any]:
    if keywords is None:
        return load_keywords()
    if not isinstance(keywords, dict):
        raise TypeError("keywords must be a dictionary or None")
    return keywords


def _collapse(text: str) -> str:
    if not isinstance(text, str):
        return ""
    return normalize(text)


def _strip_surrounding_punctuation(text: str) -> str:
    current = text.strip()
    while current:
        first = current[0]
        signed_number = first in "+-" and len(current) > 1 and current[1].isdigit()
        if first == "#" or first.isalnum() or signed_number:
            break
        if unicodedata.category(first)[0] in ("P", "S", "Z"):
            current = current[1:].lstrip()
        else:
            break
    while current:
        last = current[-1]
        if last == "#" or last.isalnum():
            break
        if unicodedata.category(last)[0] in ("P", "S", "Z"):
            current = current[:-1].rstrip()
        else:
            break
    return " ".join(current.split())


def _iter_language_groups(
    table: Any,
) -> list[tuple[str, Any]]:
    """Flatten a language-nested keyword table into (key, aliases) pairs."""
    groups: list[tuple[str, Any]] = []
    if not isinstance(table, dict):
        return groups
    for outer_key, outer_value in table.items():
        if isinstance(outer_value, dict):
            for inner_key, inner_value in outer_value.items():
                groups.append((str(inner_key), inner_value))
        else:
            groups.append((str(outer_key), outer_value))
    return groups


def _ordinal_index(keywords: dict[str, Any]) -> dict[tuple[str, ...], set[str]]:
    index: dict[tuple[str, ...], set[str]] = {}
    for ordinal_name, aliases in _iter_language_groups(keywords.get("ordinals")):
        if ordinal_name not in _ORDINAL_VALUES:
            continue
        if not isinstance(aliases, list):
            continue
        for alias in aliases:
            if isinstance(alias, str):
                key = tuple(tokenize(alias))
                if key:
                    index.setdefault(key, set()).add(ordinal_name)
    return index


def _scan_aliases(
    tokens: list[str], index: dict[tuple[str, ...], set[str]]
) -> set[str]:
    """Return every alias value matched by a token sequence (longest first)."""
    keys = sorted(index, key=lambda item: (-len(item), item))
    matched: set[str] = set()
    position = 0
    while position < len(tokens):
        found: set[str] | None = None
        for key in keys:
            length = len(key)
            if position + length <= len(tokens) and tuple(tokens[position : position + length]) == key:
                found = index[key]
                position += length
                break
        if found:
            matched.update(found)
        else:
            position += 1
    return matched


def _number_match(
    text: str, candidates: list[RomCandidate]
) -> tuple[bool, int | None]:
    """Return ``(found, value)`` for a numeric selection reply."""
    collapsed = _collapse(text)
    stripped = _strip_surrounding_punctuation(collapsed)
    if not stripped:
        return False, None
    if re.fullmatch(r"[+-]?\d+", stripped):
        value = int(stripped)
        if 1 <= value <= len(candidates):
            return True, value
        return True, None
    hashed = re.fullmatch(r"#\s*([+-]?\d+)", stripped)
    if hashed:
        value = int(hashed.group(1))
        if 1 <= value <= len(candidates):
            return True, value
        return True, None
    prefixed = re.fullmatch(r"([a-z]+)\s*#?\s*([+-]?\d+)", stripped)
    if prefixed:
        word = prefixed.group(1)
        title_tokens: set[str] = set()
        for candidate in candidates:
            title_tokens.update(tokenize(getattr(candidate, "title", "") or ""))
        if word in _NUMBER_PREFIX_WORDS or word not in title_tokens:
            value = int(prefixed.group(2))
            if 1 <= value <= len(candidates):
                return True, value
            return True, None
    return False, None


def _ordinal_match(
    text: str, index: dict[tuple[str, ...], set[str]], candidate_count: int
) -> tuple[bool, int | None]:
    tokens = tokenize(text)
    if not tokens or not index:
        return False, None
    matched = _scan_aliases(tokens, index)
    if not matched:
        return False, None
    if len(matched) > 1:
        return True, None
    ordinal_name = next(iter(matched))
    if ordinal_name == "last":
        if candidate_count <= 0:
            return True, None
        return True, candidate_count
    number = _ORDINAL_VALUES.get(ordinal_name)
    if number is None or not (1 <= number <= candidate_count):
        return True, None
    return True, int(number)


def derived_region_forms(canonical: str) -> set[tuple[str, ...]]:
    """Return regular English adjective forms derived from a region name."""
    forms: set[tuple[str, ...]] = set()
    word = normalize(canonical)
    if not word or " " in word:
        return forms
    candidates: list[str] = []
    if word.endswith("e"):
        candidates.append(word + "an")
        candidates.append(word[:-1] + "an")
        candidates.append(word + "n")
    if word.endswith("a"):
        candidates.append(word[:-1] + "an")
        candidates.append(word[:-1] + "ian")
        candidates.append(word + "n")
    if word.endswith("o"):
        candidates.append(word[:-1] + "an")
    candidates.append(word + "ese")
    candidates.append(word + "ian")
    for candidate in candidates:
        key = tuple(tokenize(candidate))
        if key:
            forms.add(key)
    return forms


def _region_index(keywords: dict[str, Any]) -> dict[tuple[str, ...], set[str]]:
    index: dict[tuple[str, ...], set[str]] = {}
    for canonical, aliases in _iter_language_groups(keywords.get("regions")):
        if not isinstance(canonical, str):
            continue
        canonical_key = tuple(tokenize(canonical))
        if canonical_key:
            index.setdefault(canonical_key, set()).add(canonical)
        for key in derived_region_forms(canonical):
            index.setdefault(key, set()).add(canonical)
        if not isinstance(aliases, list):
            continue
        for alias in aliases:
            if isinstance(alias, str):
                key = tuple(tokenize(alias))
                if key:
                    index.setdefault(key, set()).add(canonical)
    return index


_REGION_MARKERS = frozenset({"region", "regions", "release"})


def _region_match(
    text: str,
    index: dict[tuple[str, ...], set[str]],
    stopwords: frozenset[str],
) -> tuple[bool, set[str]]:
    if not index:
        return False, set()
    tokens = tokenize(text)
    keys = sorted(index, key=lambda item: (-len(item), item))
    matched: set[str] = set()
    position = 0
    while position < len(tokens):
        found: tuple[str, ...] | None = None
        for key in keys:
            length = len(key)
            if position + length <= len(tokens) and tuple(
                tokens[position : position + length]
            ) == key:
                found = key
                break
        if found is None:
            position += 1
            continue
        canonicals = index[found]
        is_world_alias = found == ("world",) and any(
            canonical.casefold() == "world" for canonical in canonicals
        )
        if is_world_alias:
            entire_text = position == 0 and len(found) == len(tokens)
            previous = tokens[position - 1] if position > 0 else None
            has_context = entire_text or previous in _REGION_MARKERS or previous in stopwords
            if not has_context:
                position += 1
                continue
        matched.update(canonicals)
        position += len(found)
    return bool(matched), matched


def _keyword_stopwords(keywords: dict[str, Any]) -> frozenset[str]:
    table = keywords.get("detection_stopwords")
    if not isinstance(table, dict):
        return frozenset()
    tokens: set[str] = set()
    values: list[Any] = list(table.values())
    while values:
        value = values.pop()
        if isinstance(value, str):
            tokens.update(tokenize(value))
        elif isinstance(value, list):
            values.extend(value)
        elif isinstance(value, dict):
            values.extend(value.values())
    return frozenset(tokens)


def _candidate_region_match(
    candidate: RomCandidate, canonical: str, index: dict[tuple[str, ...], set[str]]
) -> bool:
    raw_values: list[str] = []
    region = getattr(candidate, "region", None)
    if isinstance(region, str):
        raw_values.append(region)
    regions = getattr(candidate, "regions", None)
    if isinstance(regions, list):
        for value in regions:
            if isinstance(value, str):
                raw_values.append(value)
    for raw in raw_values:
        key = tuple(tokenize(raw))
        if key:
            mapped = index.get(key)
            if mapped and canonical in mapped:
                return True
        matched = _scan_aliases(tokenize(raw), index)
        if canonical in matched:
            return True
    return False


def _size_index(keywords: dict[str, Any]) -> dict[tuple[str, ...], set[str]]:
    index: dict[tuple[str, ...], set[str]] = {}
    for canonical, aliases in _iter_language_groups(keywords.get("size_words")):
        if canonical not in _SIZE_DIRECTIONS or not isinstance(aliases, list):
            continue
        for alias in aliases:
            if isinstance(alias, str):
                key = tuple(tokenize(alias))
                if key:
                    index.setdefault(key, set()).add(canonical)
    return index


def _size_match(
    text: str, index: dict[tuple[str, ...], set[str]]
) -> tuple[bool, str | None]:
    if not index:
        return False, None
    matched = _scan_aliases(tokenize(text), index)
    if not matched:
        return False, None
    if len(matched) > 1:
        return True, None
    direction = next(iter(matched))
    return True, direction if direction in _SIZE_DIRECTIONS else None


def _valid_size(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def select_from_text(
    text: str,
    candidates: list[RomCandidate],
    keywords: dict[str, Any] | None = None,
) -> int | None:
    """Resolve a local selection reply to a 1-based candidate index.

    Returns ``None`` when the reply is not understood, refers to an invalid
    index, or is ambiguous (for example a tie between two equally sized
    candidates). Candidate order is never changed.
    """
    if not isinstance(text, str) or not text.strip():
        return None
    if not isinstance(candidates, list) or not candidates:
        return None
    resolved_keywords = _resolve_keywords(keywords)
    count = len(candidates)

    number_found, number_value = _number_match(text, candidates)
    if number_found:
        return number_value

    ordinal_index = _ordinal_index(resolved_keywords)
    ordinal_found, ordinal_value = _ordinal_match(text, ordinal_index, count)
    if ordinal_found:
        return ordinal_value

    region_index = _region_index(resolved_keywords)
    region_found, requested_regions = _region_match(
        text, region_index, _keyword_stopwords(resolved_keywords)
    )
    requested_region: str | None = None
    if region_found:
        if len(requested_regions) != 1:
            return None
        requested_region = next(iter(requested_regions))

    size_index = _size_index(resolved_keywords)
    size_found, requested_size = _size_match(text, size_index)
    if size_found and requested_size is None:
        return None

    indexed: list[tuple[int, RomCandidate]] = list(enumerate(candidates, 1))
    if requested_region is not None:
        indexed = [
            (index, candidate)
            for index, candidate in indexed
            if _candidate_region_match(candidate, requested_region, region_index)
        ]
        if not indexed:
            return None
        if len(indexed) == 1:
            return indexed[0][0]

    if requested_size is not None:
        known = [
            (index, candidate.size_bytes)
            for index, candidate in indexed
            if _valid_size(candidate.size_bytes)
        ]
        if not known:
            return None
        sizes = [size for _, size in known]
        target = min(sizes) if requested_size == "smallest" else max(sizes)
        winners = [index for index, size in known if size == target]
        if len(winners) != 1:
            return None
        return winners[0]

    if requested_region is not None:
        return None
    return None


__all__ = [
    "KeywordsDataError",
    "derived_region_forms",
    "load_keywords",
    "select_from_text",
]
