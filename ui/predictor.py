"""Predictive text sources for commands, prefixes, next words and learned words."""

from __future__ import annotations

import bisect
import heapq
import logging
import re
import time
import unicodedata
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

LOGGER = logging.getLogger(__name__)

MAX_LANGUAGE_CACHE = 2
MAX_FREQUENCY_WORD_LENGTH = 24
TITLE_TOKEN_LIMIT = 20
VALID_KINDS = ("prefix", "next_word", "command")


def fold(text: str) -> str:
    """Fold accents and case so matching ignores marks and letter case."""
    decomposed = unicodedata.normalize("NFD", text)
    stripped = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    return stripped.casefold()


def _is_letters_word(word: Any) -> bool:
    if not isinstance(word, str) or not word:
        return False
    return all(ch.isalpha() for ch in word)


def _is_learned_word(word: Any) -> bool:
    if not isinstance(word, str):
        return False
    if not 2 <= len(word) <= 24:
        return False
    if not word[0].isalpha():
        return False
    return all(ch.isalpha() or ch.isdecimal() for ch in word)


@dataclass(frozen=True)
class Suggestion:
    """One completion candidate shown by the input panel."""

    text: str
    insert: str
    kind: str

    def __post_init__(self) -> None:
        if self.kind not in VALID_KINDS:
            raise ValueError(f"invalid suggestion kind: {self.kind!r}")


class _LanguageData:
    __slots__ = ("domain", "frequency", "bigrams")

    def __init__(
        self,
        domain: list[tuple[str, str]],
        frequency: list[tuple[str, str, int]],
        bigrams: dict[str, list[tuple[int, str, str]]],
    ) -> None:
        self.domain = domain
        self.frequency = frequency
        self.bigrams = bigrams


class _CommandEntry:
    __slots__ = ("name", "folded_name", "folded_aliases")

    def __init__(self, name: str, aliases: Iterable[str] = ()) -> None:
        self.name = name
        self.folded_name = fold(name)
        cleaned: list[str] = []
        for alias in aliases:
            if isinstance(alias, str) and alias:
                cleaned.append(fold(alias))
        self.folded_aliases = tuple(cleaned)


def _normalize_commands(commands: Any) -> list[_CommandEntry]:
    if commands is None:
        return []
    items: Any = commands
    if isinstance(commands, Mapping) and "commands" in commands:
        items = commands.get("commands")
    if isinstance(items, Mapping):
        return []
    if not isinstance(items, Iterable) or isinstance(items, (str, bytes)):
        return []
    result: list[_CommandEntry] = []
    for item in items:
        name: Any = None
        aliases: Any = ()
        if isinstance(item, Mapping):
            name = item.get("name")
            aliases = item.get("aliases", ())
        else:
            name = getattr(item, "name", None)
            aliases = getattr(item, "aliases", ())
        if not isinstance(name, str) or not name:
            continue
        if isinstance(aliases, str):
            aliases = (aliases,)
        elif not isinstance(aliases, Iterable):
            aliases = ()
        result.append(_CommandEntry(name, aliases))
    return result


class Predictor:
    """Suggest completions from domain data, frequency lists and learned words."""

    def __init__(
        self,
        lexicon_dir: str | Path | None,
        dict_dir: str | Path | None,
        state_store: Any,
        keywords: Mapping[str, Any] | None,
        lang: str,
        max_suggestions: int = 4,
        *,
        commands: Any = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.lexicon_dir = Path(lexicon_dir) if lexicon_dir is not None else None
        self.dict_dir = Path(dict_dir) if dict_dir is not None else None
        self.state_store = state_store
        self.keywords = keywords if isinstance(keywords, Mapping) else {}
        self.clock = clock
        try:
            self.max_suggestions = max(0, int(max_suggestions))
        except (TypeError, ValueError):
            self.max_suggestions = 0
        self.lang = self._normalize_lang(lang)
        self._commands = _normalize_commands(commands)
        self._excluded_tokens = self._build_exclusions()
        self._language_cache: OrderedDict[str, _LanguageData] = OrderedDict()
        self._learned: list[tuple[str, str]] = []
        self._refresh_learned()

    @staticmethod
    def _normalize_lang(lang: Any) -> str:
        if lang is None:
            return ""
        return str(lang).strip().lower()

    def _build_exclusions(self) -> set[str]:
        exclusions: set[str] = set()
        raw_tags = self.keywords.get("release_tags", [])
        if isinstance(raw_tags, str):
            raw_tags = [raw_tags]
        if not isinstance(raw_tags, Iterable):
            return exclusions
        for tag in raw_tags:
            if not isinstance(tag, str) or not tag.strip():
                continue
            folded = fold(tag.strip())
            if not folded:
                continue
            exclusions.add(folded)
            for part in re.split(r"[\s,/+]+", folded):
                if part:
                    exclusions.add(part)
        return exclusions

    # Learned lexicon -----------------------------------------------------

    def _refresh_learned(self) -> None:
        entries: list[tuple[str, str, int, int]] = []
        store = self.state_store
        if store is not None:
            try:
                raw = store.load_user_lexicon()
            except Exception as exc:  # pragma: no cover - defensive path
                LOGGER.warning(
                    "Could not load learned lexicon: %s", exc.__class__.__name__
                )
                raw = []
            if isinstance(raw, list):
                for item in raw:
                    if isinstance(item, Mapping):
                        word = item.get("word")
                        count = item.get("count", 0)
                        last_seen = item.get("last_seen", 0)
                    elif isinstance(item, str):
                        word = item
                        count = 1
                        last_seen = 0
                    else:
                        continue
                    if not _is_learned_word(word):
                        continue
                    if not isinstance(count, int) or isinstance(count, bool):
                        count = 0
                    if not isinstance(last_seen, int) or isinstance(last_seen, bool):
                        last_seen = 0
                    key = fold(word)
                    if not key:
                        continue
                    entries.append((key, word, count, last_seen))
        entries.sort(key=lambda item: (-item[2], -item[3], item[0], item[1]))
        learned: list[tuple[str, str]] = []
        seen: set[str] = set()
        for key, word, _count, _last_seen in entries:
            if key in seen:
                continue
            seen.add(key)
            learned.append((key, word))
        self._learned = learned

    def learn_from_title(self, title: str) -> list[str]:
        """Add up to 20 useful tokens from a title to the learned lexicon."""
        if not isinstance(title, str) or not title:
            return []
        store = self.state_store
        if store is None or getattr(store, "read_only", False):
            return []
        add_words = getattr(store, "add_user_words", None)
        if not callable(add_words):
            return []
        raw_tokens: list[str] = []
        buffer: list[str] = []
        for ch in unicodedata.normalize("NFC", title):
            if ch.isalnum():
                buffer.append(ch)
            elif buffer:
                raw_tokens.append("".join(buffer))
                buffer = []
        if buffer:
            raw_tokens.append("".join(buffer))
        tokens: list[str] = []
        for token in raw_tokens:
            if not _is_learned_word(token):
                continue
            key = fold(token)
            if not key or key in self._excluded_tokens:
                continue
            tokens.append(token)
            if len(tokens) >= TITLE_TOKEN_LIMIT:
                break
        if not tokens:
            return []
        try:
            add_words(tokens)
        except Exception as exc:
            LOGGER.warning(
                "Could not store learned words: %s", exc.__class__.__name__
            )
            return []
        self._refresh_learned()
        return tokens

    # Language selection and lazy loading ---------------------------------

    def set_language(self, lang: str) -> None:
        """Switch the active language without eagerly loading its files."""
        self.lang = self._normalize_lang(lang)

    @property
    def loaded_languages(self) -> tuple[str, ...]:
        """Return cached language codes from least to most recently used."""
        return tuple(self._language_cache.keys())

    def _get_language(self, lang: str) -> _LanguageData:
        key = self._normalize_lang(lang)
        cached = self._language_cache.get(key)
        if cached is not None:
            self._language_cache.move_to_end(key)
            return cached
        domain: list[tuple[str, str]] = []
        frequency: list[tuple[str, str, int]] = []
        bigrams: dict[str, list[tuple[int, str, str]]] = {}
        if self.lexicon_dir is not None:
            domain = self._load_domain(self.lexicon_dir / f"{key}.txt", key)
            bigrams = self._load_bigrams(self.lexicon_dir / f"{key}.bigrams")
        if self.dict_dir is not None:
            frequency = self.load_frequency_list(self.dict_dir / f"{key}.txt")
        data = _LanguageData(domain, frequency, bigrams)
        self._language_cache[key] = data
        while len(self._language_cache) > MAX_LANGUAGE_CACHE:
            self._language_cache.popitem(last=False)
        return data

    @staticmethod
    def _load_domain(path: Path, lang: str) -> list[tuple[str, str]]:
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            LOGGER.warning("Domain lexicon missing for language %s: %s", lang, path)
            return []
        except (OSError, UnicodeDecodeError) as exc:
            LOGGER.warning(
                "Could not read domain lexicon for language %s (%s): %s",
                lang,
                path.name,
                exc.__class__.__name__,
            )
            return []
        entries: list[tuple[str, str]] = []
        seen: set[str] = set()
        for line in text.splitlines():
            token = line.strip()
            if not _is_letters_word(token):
                continue
            key = fold(token)
            if not key or key in seen:
                continue
            seen.add(key)
            entries.append((key, token))
        return entries

    @staticmethod
    def _load_bigrams(path: Path) -> dict[str, list[tuple[int, str, str]]]:
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        except (OSError, UnicodeDecodeError) as exc:
            LOGGER.warning(
                "Could not read bigram file %s: %s", path.name, exc.__class__.__name__
            )
            return {}
        pairs: dict[tuple[str, str], tuple[int, str]] = {}
        for line in text.splitlines():
            parts = line.split()
            if len(parts) != 3:
                continue
            first, second, weight_text = parts
            if not _is_letters_word(first) or not _is_letters_word(second):
                continue
            if not weight_text.isascii() or not weight_text.isdigit():
                continue
            weight = int(weight_text)
            if weight <= 0:
                continue
            first_key = fold(first)
            second_key = fold(second)
            if not first_key or not second_key:
                continue
            pair_key = (first_key, second_key)
            existing = pairs.get(pair_key)
            if existing is None:
                pairs[pair_key] = (weight, second)
            elif weight > existing[0]:
                pairs[pair_key] = (weight, existing[1])
        result: dict[str, list[tuple[int, str, str]]] = {}
        for (first_key, second_key), (weight, second) in pairs.items():
            result.setdefault(first_key, []).append((weight, second_key, second))
        for items in result.values():
            items.sort(key=lambda item: (-item[0], item[1], item[2]))
        return result

    def load_frequency_list(
        self, path: str | Path
    ) -> list[tuple[str, str, int]]:
        """Load and validate a frequency list as sorted (fold, word, freq) rows."""
        source = Path(path)
        try:
            text = source.read_text(encoding="utf-8")
        except FileNotFoundError:
            return []
        except (OSError, UnicodeDecodeError) as exc:
            LOGGER.warning(
                "Could not read frequency list %s: %s",
                source.name,
                exc.__class__.__name__,
            )
            return []
        best: dict[str, tuple[str, int]] = {}
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            parts = stripped.split()
            if len(parts) != 2:
                continue
            word, freq_text = parts
            if not 1 <= len(word) <= MAX_FREQUENCY_WORD_LENGTH:
                continue
            if not word.isalpha() or not word.islower():
                continue
            if not freq_text.isascii() or not freq_text.isdigit():
                continue
            try:
                freq = int(freq_text)
            except ValueError:
                continue
            if freq < 0:
                continue
            key = fold(word)
            if not key:
                continue
            existing = best.get(key)
            if existing is None:
                best[key] = (word, freq)
            elif freq > existing[1]:
                best[key] = (word, freq)
        entries = [
            (key, word, freq) for key, (word, freq) in best.items()
        ]
        entries.sort(key=lambda item: (item[0], item[1], item[2]))
        return entries

    @staticmethod
    def _frequency_matches(
        entries: list[tuple[str, str, int]], prefix: str, count: int
    ) -> list[tuple[str, str, int]]:
        if count <= 0 or not entries or not prefix:
            return []
        low = bisect.bisect_left(entries, (prefix,))
        high = bisect.bisect_left(entries, (prefix + "\uffff",))
        if low >= high:
            return []
        window = sorted(entries[low:high], key=lambda item: (item[0], item[1]))
        return heapq.nlargest(count, window, key=lambda item: item[2])

    # Commands ------------------------------------------------------------

    def _resolve_limit(self, limit: int | None) -> int:
        if limit is None:
            return self.max_suggestions
        try:
            value = int(limit)
        except (TypeError, ValueError):
            return 0
        return max(0, value)

    def complete_command(
        self, prefix: str, limit: int | None = None
    ) -> list[Suggestion]:
        """Return slash-command suggestions matching a folded prefix."""
        if not isinstance(prefix, str):
            return []
        text = prefix.strip()
        if not text or any(ch.isspace() for ch in text):
            return []
        if not text.startswith("/"):
            text = "/" + text
        folded_prefix = fold(text)
        if not folded_prefix:
            return []
        max_count = self._resolve_limit(limit)
        if max_count <= 0:
            return []
        suggestions: list[Suggestion] = []
        seen: set[str] = set()
        for entry in self._commands:
            matched = entry.folded_name.startswith(folded_prefix) or any(
                alias.startswith(folded_prefix) for alias in entry.folded_aliases
            )
            if not matched:
                continue
            key = fold(entry.name)
            if key in seen:
                continue
            seen.add(key)
            suggestions.append(
                Suggestion(text=entry.name, insert=entry.name, kind="command")
            )
            if len(suggestions) >= max_count:
                break
        return suggestions

    # Suggestions ---------------------------------------------------------

    @staticmethod
    def _word_start(clipped: str) -> int:
        for index in range(len(clipped) - 1, -1, -1):
            if clipped[index].isspace():
                return index + 1
        return 0

    @staticmethod
    def _previous_word(before: str) -> str:
        trimmed = before.rstrip()
        if not trimmed:
            return ""
        pivot = len(trimmed) - 1
        while pivot >= 0 and not trimmed[pivot].isspace():
            pivot -= 1
        return trimmed[pivot + 1 :]

    def suggest(
        self, line: str, cursor: int, limit: int | None = None
    ) -> list[Suggestion]:
        """Return up to limit suggestions for the text and cursor position."""
        if not isinstance(line, str):
            return []
        try:
            position = int(cursor)
        except (TypeError, ValueError):
            return []
        position = max(0, min(position, len(line)))
        max_count = self._resolve_limit(limit)
        if max_count <= 0:
            return []

        left_trimmed = line.lstrip()
        if left_trimmed.startswith("/") and not any(
            ch.isspace() for ch in left_trimmed
        ):
            return self.complete_command(left_trimmed, max_count)

        clipped = line[:position]
        start = self._word_start(clipped)
        current = clipped[start:]
        previous = self._previous_word(clipped[:start])
        current_folded = fold(current) if current else ""
        if not current and not previous:
            return []
        if current and not current_folded:
            return []

        need_language = bool(current_folded) or bool(previous)
        language: _LanguageData | None = (
            self._get_language(self.lang) if need_language else None
        )
        if language is None:
            return []

        suggestions: list[Suggestion] = []
        seen: set[str] = set()

        def add(word: str, kind: str) -> None:
            key = fold(word)
            if not key or key in seen:
                return
            seen.add(key)
            suggestions.append(Suggestion(text=word, insert=word, kind=kind))

        if current_folded:
            for key, word in self._learned:
                if key.startswith(current_folded):
                    add(word, "prefix")
                    if len(suggestions) >= max_count:
                        return suggestions
            for key, word in language.domain:
                if key.startswith(current_folded):
                    add(word, "prefix")
                    if len(suggestions) >= max_count:
                        return suggestions
            remaining = max_count - len(suggestions) + len(seen)
            for _key, word, _freq in self._frequency_matches(
                language.frequency, current_folded, remaining
            ):
                add(word, "prefix")
                if len(suggestions) >= max_count:
                    return suggestions

        typing_first = len(current) == 1 and start > 0 and clipped[start - 1].isspace()
        if previous and (not current or typing_first):
            previous_key = fold(previous)
            for _weight, next_key, next_word in language.bigrams.get(
                previous_key, ()
            ):
                if current_folded and not next_key.startswith(current_folded):
                    continue
                add(next_word, "next_word")
                if len(suggestions) >= max_count:
                    return suggestions
        return suggestions

    # Acceptance ----------------------------------------------------------

    def accept(
        self, suggestion: Suggestion, line: str, cursor: int
    ) -> tuple[str, int]:
        """Apply a suggestion and return the new line and cursor position."""
        if not isinstance(line, str):
            line = ""
        try:
            position = int(cursor)
        except (TypeError, ValueError):
            position = len(line)
        position = max(0, min(position, len(line)))
        kind = getattr(suggestion, "kind", "")
        insert = getattr(suggestion, "insert", "")
        if not isinstance(insert, str):
            insert = str(insert)
        if kind == "command":
            return insert, len(insert)
        start = self._word_start(line[:position])
        if kind == "prefix":
            new_line = line[:start] + insert + line[position:]
            return new_line, start + len(insert)
        if kind == "next_word":
            new_line = line[:start] + insert + line[position:]
            new_cursor = start + len(insert)
            if new_cursor >= len(new_line) or not new_line[new_cursor].isspace():
                new_line = new_line[:new_cursor] + " " + new_line[new_cursor:]
            if new_cursor < len(new_line) and new_line[new_cursor].isspace():
                new_cursor += 1
            return new_line, new_cursor
        raise ValueError(f"invalid suggestion kind: {kind!r}")


__all__ = ["Suggestion", "Predictor", "fold"]
