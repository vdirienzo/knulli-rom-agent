"""Deterministic local intent parser.

The parser handles simple download and search requests without a language
model. Verbs, confirmation words, regions and filler stopwords come from
``data/keywords.json``; system aliases come from the systems catalog passed
by the caller.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Any

from core.models import Intent
from core.selector import derived_region_forms, load_keywords
from core.systems import SystemInfo
from utils.text import normalize, tokenize


@dataclass(frozen=True)
class _Token:
    norm: str
    start: int
    end: int
    raw: str


_ENGLISH_ARTICLES = frozenset({"the", "a", "an"})

_ENGLISH_TRAILING_FILLERS = frozenset(
    {"please", "thanks", "thank", "pls", "plz"}
)

_REGION_MARKERS = frozenset(
    {"region", "regions", "release", "version", "tag", "zone", "territory", "area"}
)

_REGION_PUNCTUATION = frozenset("([,;:/-")

_QUOTE_PATTERNS = (
    re.compile(r'"([^"\n]+)"'),
    re.compile(r"(?:^|(?<=\s))'([^'\n]+)'(?=$|[\s.,!?;:])"),
    re.compile("\u201c([^\u201d\n]+)\u201d"),
    re.compile("\u2018([^\u2019\n]+)\u2019"),
    re.compile("\u00ab([^\u00bb\n]+)\u00bb"),
)

_NUMBER_RE = re.compile(r"^[+-]?\d+$")
_HASH_NUMBER_RE = re.compile(r"^#\s*([+-]?\d+)$")
_PREFIXED_NUMBER_RE = re.compile(r"^([a-z]+)\s*#?\s*([+-]?\d+)$")


def _is_word_char(char: str) -> bool:
    if char.isalnum():
        return True
    return unicodedata.category(char).startswith("M")


def _tokenize_with_spans(text: str) -> list[_Token]:
    tokens: list[_Token] = []
    index = 0
    length = len(text)
    while index < length:
        if not _is_word_char(text[index]):
            index += 1
            continue
        start = index
        while index < length and _is_word_char(text[index]):
            index += 1
        raw = text[start:index]
        norm = "".join(normalize(raw).split())
        if norm:
            tokens.append(_Token(norm=norm, start=start, end=index, raw=raw))
    return tokens


def _flatten_strings(value: Any) -> list[str]:
    result: list[str] = []
    if isinstance(value, str):
        result.append(value)
    elif isinstance(value, list):
        for item in value:
            result.extend(_flatten_strings(item))
    elif isinstance(value, dict):
        for item in value.values():
            result.extend(_flatten_strings(item))
    return result


def _normalized_phrase(value: str) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(tokenize(value))


def _normalized_phrase_set(values: Any) -> set[str]:
    result: set[str] = set()
    for raw in _flatten_strings(values):
        phrase = _normalized_phrase(raw)
        if phrase:
            result.add(phrase)
    return result


def _stopword_sets(
    keywords: dict[str, Any],
) -> tuple[frozenset[str], frozenset[str], frozenset[str]]:
    """Return (all, english, spanish) stopword token sets from the data."""
    table = keywords.get("detection_stopwords")
    english: set[str] = set()
    spanish: set[str] = set()
    if isinstance(table, dict):
        for language, values in table.items():
            target: set[str] | None = None
            if isinstance(language, str) and language.casefold() == "en":
                target = english
            elif isinstance(language, str) and language.casefold() == "es":
                target = spanish
            if target is None:
                continue
            for raw in _flatten_strings(values):
                target.update(tokenize(raw))
    return frozenset(english | spanish), frozenset(english), frozenset(spanish)


def _stopword_tokens(keywords: dict[str, Any]) -> frozenset[str]:
    return _stopword_sets(keywords)[0]


def _iter_keyword_groups(table: Any) -> list[tuple[str, Any]]:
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


def _alias_key(alias: str) -> tuple[str, ...]:
    return tuple(tokenize(alias))


def _ordered_keys(index: dict[tuple[str, ...], Any]) -> list[tuple[str, ...]]:
    return sorted(index, key=lambda item: (-len(item), item))


def _verb_index(keywords: dict[str, Any]) -> dict[tuple[str, ...], set[str]]:
    index: dict[tuple[str, ...], set[str]] = {}
    table = keywords.get("intent_verbs")
    if not isinstance(table, dict):
        return index
    for category, values in table.items():
        if category not in ("download", "search"):
            continue
        for raw in _flatten_strings(values):
            key = _alias_key(raw)
            if key:
                index.setdefault(key, set()).add(str(category))
    return index


def _first_verb(
    tokens: list[_Token], index: dict[tuple[str, ...], set[str]]
) -> tuple[int, int, set[str]] | None:
    if not index:
        return None
    keys = _ordered_keys(index)
    for position in range(len(tokens)):
        for key in keys:
            length = len(key)
            if position + length > len(tokens):
                continue
            if tuple(token.norm for token in tokens[position : position + length]) == key:
                return position, position + length, set(index[key])
    return None


def _system_index(
    systems: dict[str, SystemInfo] | None,
) -> dict[tuple[str, ...], set[str]]:
    index: dict[tuple[str, ...], set[str]] = {}
    if not isinstance(systems, dict):
        return index
    for canonical, info in systems.items():
        if not isinstance(canonical, str):
            continue
        names: list[str] = [canonical]
        aliases = getattr(info, "aliases", None)
        if isinstance(aliases, (list, tuple)):
            names.extend(alias for alias in aliases if isinstance(alias, str))
        for name in names:
            key = _alias_key(name)
            if key:
                index.setdefault(key, set()).add(canonical)
    return index


def _find_system_spans(
    tokens: list[_Token], index: dict[tuple[str, ...], set[str]]
) -> list[tuple[int, int, set[str]]]:
    spans: list[tuple[int, int, set[str]]] = []
    if not index:
        return spans
    keys = _ordered_keys(index)
    position = 0
    while position < len(tokens):
        matched: tuple[str, ...] | None = None
        for key in keys:
            length = len(key)
            if position + length <= len(tokens) and tuple(
                token.norm for token in tokens[position : position + length]
            ) == key:
                matched = key
                break
        if matched is None:
            position += 1
            continue
        length = len(matched)
        spans.append((position, position + length, set(index[matched])))
        position += length
    return spans


def _region_index(keywords: dict[str, Any]) -> dict[tuple[str, ...], set[str]]:
    index: dict[tuple[str, ...], set[str]] = {}
    for canonical, aliases in _iter_keyword_groups(keywords.get("regions")):
        if not isinstance(canonical, str):
            continue
        canonical_key = _alias_key(canonical)
        if canonical_key:
            index.setdefault(canonical_key, set()).add(canonical)
        for key in derived_region_forms(canonical):
            index.setdefault(key, set()).add(canonical)
        for alias in _flatten_strings(aliases):
            key = _alias_key(alias)
            if key:
                index.setdefault(key, set()).add(canonical)
    return index


def _region_key_allowed(
    key: tuple[str, ...],
    canonicals: set[str],
    tokens: list[_Token],
    position: int,
    source_text: str,
    stopwords: frozenset[str],
) -> bool:
    is_world_alias = key == ("world",) and any(
        canonical.casefold() == "world" for canonical in canonicals
    )
    is_short_alias = len(key) == 1 and len(key[0]) <= 2
    is_stopword_alias = len(key) == 1 and key[0] in stopwords
    requires_context = is_world_alias or is_short_alias or is_stopword_alias
    if not requires_context:
        return True
    has_punctuation = False
    if position > 0:
        between = source_text[tokens[position - 1].end : tokens[position].start]
        has_punctuation = any(char in _REGION_PUNCTUATION for char in between)
    previous_norm = tokens[position - 1].norm if position > 0 else None
    has_marker = previous_norm in _REGION_MARKERS
    if has_punctuation or has_marker:
        return True
    raw = tokens[position].raw
    return len(raw) > 1 and raw.isupper()


def _find_region_spans(
    tokens: list[_Token],
    index: dict[tuple[str, ...], set[str]],
    source_text: str,
    stopwords: frozenset[str],
) -> list[tuple[int, int, set[str]]]:
    spans: list[tuple[int, int, set[str]]] = []
    if not index:
        return spans
    keys = _ordered_keys(index)
    position = 0
    while position < len(tokens):
        matched: tuple[str, ...] | None = None
        for key in keys:
            length = len(key)
            if position + length <= len(tokens) and tuple(
                token.norm for token in tokens[position : position + length]
            ) == key:
                matched = key
                break
        if matched is None:
            position += 1
            continue
        canonicals = set(index[matched])
        if not _region_key_allowed(
            matched, canonicals, tokens, position, source_text, stopwords
        ):
            position += 1
            continue
        length = len(matched)
        spans.append((position, position + length, canonicals))
        position += length
    return spans


def _extract_quoted_title(text: str) -> tuple[str | None, str]:
    best: tuple[int, int, str] | None = None
    for pattern in _QUOTE_PATTERNS:
        match = pattern.search(text)
        if match is None:
            continue
        span_start = match.start()
        span_end = match.end()
        inner = " ".join(match.group(1).split())
        if not inner:
            continue
        if best is None or span_start < best[0]:
            best = (span_start, span_end, inner)
    if best is None:
        return None, text
    span_start, span_end, inner = best
    masked = text[:span_start] + (" " * (span_end - span_start)) + text[span_end:]
    return inner, masked


def _absorbable(token: _Token, stopwords: frozenset[str]) -> bool:
    if token.norm in _REGION_MARKERS:
        return True
    if token.norm in stopwords and token.raw.islower():
        return True
    return False


def _remove_spans_and_extract_title(
    source_text: str,
    tokens: list[_Token],
    verb_end: int,
    attribute_spans: list[tuple[int, int]],
    stopwords: frozenset[str],
    trailing_fillers: frozenset[str],
) -> str | None:
    total = len(tokens)
    removed = [False] * total
    for index in range(min(verb_end, total)):
        removed[index] = True
    for start, end in attribute_spans:
        for index in range(max(start, 0), min(end, total)):
            removed[index] = True
    for start, end in attribute_spans:
        left = start - 1
        steps = 0
        while (
            left >= verb_end
            and steps < 3
            and not removed[left]
            and _absorbable(tokens[left], stopwords)
        ):
            removed[left] = True
            left -= 1
            steps += 1
        right = end
        steps = 0
        while (
            right < total
            and steps < 3
            and not removed[right]
            and _absorbable(tokens[right], stopwords)
        ):
            removed[right] = True
            right += 1
            steps += 1
    for index in range(verb_end, total):
        if removed[index]:
            continue
        if tokens[index].norm in stopwords and tokens[index].norm not in _ENGLISH_ARTICLES:
            removed[index] = True
        else:
            break
    for index in range(total - 1, verb_end - 1, -1):
        if removed[index]:
            continue
        if tokens[index].norm in trailing_fillers:
            removed[index] = True
        else:
            break
    remaining = [index for index in range(verb_end, total) if not removed[index]]
    if not remaining:
        return None
    characters = list(source_text)
    for index in range(total):
        if removed[index]:
            token = tokens[index]
            for char_index in range(token.start, token.end):
                characters[char_index] = " "
    first = tokens[remaining[0]]
    last = tokens[remaining[-1]]
    title = " ".join("".join(characters[first.start : last.end]).split())
    return title or None


def _looks_like_selection(text: str, keywords: dict[str, Any]) -> bool:
    collapsed = normalize(text)
    stripped = collapsed.strip()
    if not stripped:
        return False
    if _NUMBER_RE.fullmatch(stripped):
        try:
            return int(stripped) > 0
        except ValueError:
            return False
    hashed = _HASH_NUMBER_RE.fullmatch(stripped)
    if hashed:
        try:
            return int(hashed.group(1)) > 0
        except ValueError:
            return False
    prefixed = _PREFIXED_NUMBER_RE.fullmatch(stripped)
    if prefixed:
        try:
            return int(prefixed.group(2)) > 0
        except ValueError:
            return False
    tokens = tokenize(text)
    if not tokens:
        return False
    combined: dict[tuple[str, ...], str] = {}
    for canonical, aliases in _iter_keyword_groups(keywords.get("ordinals")):
        if not isinstance(canonical, str):
            continue
        for alias in _flatten_strings(aliases):
            key = _alias_key(alias)
            if key:
                combined.setdefault(key, "ordinal")
    for canonical, aliases in _iter_keyword_groups(keywords.get("size_words")):
        if not isinstance(canonical, str):
            continue
        for alias in _flatten_strings(aliases):
            key = _alias_key(alias)
            if key:
                combined.setdefault(key, "size")
    for canonical, aliases in _iter_keyword_groups(keywords.get("regions")):
        if not isinstance(canonical, str):
            continue
        canonical_key = _alias_key(canonical)
        if canonical_key:
            combined.setdefault(canonical_key, "region")
        for key in derived_region_forms(canonical):
            combined.setdefault(key, "region")
        for alias in _flatten_strings(aliases):
            key = _alias_key(alias)
            if key:
                combined.setdefault(key, "region")
    if not combined:
        return False
    keys = _ordered_keys(combined)
    covered = [False] * len(tokens)
    found = False
    position = 0
    while position < len(tokens):
        matched: tuple[str, ...] | None = None
        for key in keys:
            length = len(key)
            if position + length <= len(tokens) and tuple(
                tokens[position : position + length]
            ) == key:
                matched = key
                break
        if matched is None:
            position += 1
            continue
        for index in range(position, position + len(matched)):
            covered[index] = True
        found = True
        position += len(matched)
    if not found:
        return False
    allowed_fillers = _stopword_tokens(keywords) | _REGION_MARKERS | _ENGLISH_ARTICLES
    return all(
        covered[index] or tokens[index] in allowed_fillers
        for index in range(len(tokens))
    )


def parse_intent(
    text: str,
    systems: dict[str, SystemInfo],
    keywords: dict[str, Any] | None = None,
) -> Intent:
    """Parse a single user request into a conservative local Intent."""
    if not isinstance(text, str) or not text.strip():
        return Intent(action="unknown")
    resolved_keywords = load_keywords() if keywords is None else keywords
    if not isinstance(resolved_keywords, dict):
        raise TypeError("keywords must be a dictionary or None")

    normalized_text = _normalized_phrase(text)
    confirm_yes = _normalized_phrase_set(resolved_keywords.get("confirm_yes"))
    confirm_no = _normalized_phrase_set(resolved_keywords.get("confirm_no"))
    if normalized_text in confirm_yes and normalized_text not in confirm_no:
        return Intent(action="confirm")
    if normalized_text in confirm_no and normalized_text not in confirm_yes:
        return Intent(action="cancel")

    quoted_title, masked_text = _extract_quoted_title(text)
    tokens = _tokenize_with_spans(masked_text)
    if not tokens:
        return Intent(action="unknown")

    verbs = _verb_index(resolved_keywords)
    verb_match = _first_verb(tokens, verbs)
    if verb_match is None:
        if quoted_title is None and _looks_like_selection(text, resolved_keywords):
            return Intent(action="select")
        return Intent(action="unknown")

    verb_start, verb_end, categories = verb_match
    del verb_start
    if categories == {"search"}:
        action = "search"
    elif categories == {"download"}:
        action = "download"
    else:
        action = "unknown"

    stopwords, english_stopwords, spanish_stopwords = _stopword_sets(resolved_keywords)
    trailing_fillers = (spanish_stopwords - english_stopwords) | _ENGLISH_TRAILING_FILLERS
    region_index = _region_index(resolved_keywords)
    system_index = _system_index(systems)
    region_spans = _find_region_spans(tokens, region_index, masked_text, stopwords)
    system_spans = _find_system_spans(tokens, system_index)

    region_names: set[str] = set()
    for _, _, canonicals in region_spans:
        region_names.update(canonicals)
    system_names: set[str] = set()
    for _, _, canonicals in system_spans:
        system_names.update(canonicals)
    ambiguous_region = len(region_names) > 1
    ambiguous_system = len(system_names) > 1
    region = next(iter(region_names)) if len(region_names) == 1 else None
    system = next(iter(system_names)) if len(system_names) == 1 else None

    attribute_spans = [(start, end) for start, end, _ in system_spans]
    attribute_spans.extend((start, end) for start, end, _ in region_spans)

    if quoted_title is not None:
        title: str | None = quoted_title
    else:
        title = _remove_spans_and_extract_title(
            masked_text,
            tokens,
            verb_end,
            attribute_spans,
            stopwords,
            trailing_fillers,
        )

    if ambiguous_region:
        region = None
    if ambiguous_system:
        system = None

    if action == "unknown" or ambiguous_region or ambiguous_system or not title:
        return Intent(
            action="unknown",
            title=title if title else None,
            system=system,
            region=region,
        )
    return Intent(action=action, title=title, system=system, region=region)


__all__ = ["parse_intent"]
