"""Internationalization catalogs, language detection and automatic switching."""

from __future__ import annotations

import json
import logging
import os
import re
import unicodedata
from pathlib import Path
from typing import Any, Mapping

SUPPORTED_LANGUAGES = ("en", "es")
AUTO_SWITCH_TURNS = 3
AUTO_CONFIDENCE_MIN = 0.8
AUTO_MARGIN_MIN = 0.25
AUTO_MIN_TOKENS = 2

I18N_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = I18N_DIR.parent
DEFAULT_KEYWORDS_PATH = PROJECT_ROOT / "data" / "keywords.json"
LOGGER = logging.getLogger(__name__)

_PLACEHOLDER_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)
_URL_RE = re.compile(r"https?://[^\s<>\"']+|www\.[^\s<>\"']+", re.IGNORECASE)
_PATH_RE = re.compile(r"(?:^|[\s\"'(])(?:~?/|\.{1,2}/|[A-Za-z]:[\\/])\S+")
_EXTENSION_RE = re.compile(r"\b[\w-]+\.[A-Za-z][A-Za-z0-9]{1,4}\b", re.UNICODE)
_BRACKET_RE = re.compile(r"[\(\[][^\)\]]*[\)\]]")
_SPANISH_ACCENT_CODEPOINTS = frozenset(
    {0x00E1, 0x00E9, 0x00ED, 0x00F3, 0x00FA, 0x00FC}
)
_N_TILDE = chr(0x00F1)
_INVERTED_QUESTION = chr(0x00BF)
_INVERTED_EXCLAMATION = chr(0x00A1)


class CatalogFormatError(ValueError):
    """Raised when an i18n catalog is not strict UTF-8 JSON without a BOM."""


class DuplicateKeyError(CatalogFormatError):
    """Raised when a JSON catalog contains the same key twice."""


def _reject_duplicate_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise DuplicateKeyError(f"duplicate JSON key: {key!r}")
        result[key] = value
    return result


def parse_catalog_json(text: str) -> dict[str, Any]:
    """Parse strict UTF-8 JSON object text, rejecting BOM and duplicate keys."""
    if not isinstance(text, str):
        raise CatalogFormatError("catalog content must be text")
    if text.startswith("\ufeff"):
        raise CatalogFormatError("catalog must not start with a UTF-8 BOM")
    try:
        data = json.loads(text, object_pairs_hook=_reject_duplicate_pairs)
    except DuplicateKeyError:
        raise
    except json.JSONDecodeError as exc:
        raise CatalogFormatError(f"invalid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise CatalogFormatError("catalog root must be a JSON object")
    return data


def load_catalog_json(path: str | os.PathLike[str]) -> dict[str, Any]:
    """Load a strict UTF-8 JSON object from a file path."""
    raw = Path(path).read_bytes()
    if raw.startswith(b"\xef\xbb\xbf"):
        raise CatalogFormatError("catalog must not start with a UTF-8 BOM")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CatalogFormatError(f"catalog is not valid UTF-8: {exc}") from exc
    return parse_catalog_json(text)


def load_catalog(lang: str) -> dict[str, Any]:
    """Load the bundled catalog for one supported language."""
    if lang not in SUPPORTED_LANGUAGES:
        raise ValueError(f"unsupported language: {lang!r}")
    return load_catalog_json(I18N_DIR / f"{lang}.json")


def available_languages() -> list[str]:
    """Return the supported UI languages in display order."""
    return list(SUPPORTED_LANGUAGES)


def fold_text(text: str) -> str:
    """Fold case and accents for language matching."""
    decomposed = unicodedata.normalize("NFD", text)
    stripped = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    return stripped.casefold()


def _tokenize(text: str) -> list[str]:
    return _TOKEN_RE.findall(text)


def _load_keywords_source(keywords: Any) -> dict[str, Any]:
    if keywords is None:
        try:
            return load_catalog_json(DEFAULT_KEYWORDS_PATH)
        except (OSError, ValueError):
            return {}
    if isinstance(keywords, (str, os.PathLike)):
        try:
            return load_catalog_json(keywords)
        except (OSError, ValueError):
            return {}
    if isinstance(keywords, Mapping):
        return dict(keywords)
    return {}


def _vocab_for(keywords: Mapping[str, Any], lang: str) -> set[str]:
    vocab: set[str] = set()
    stopwords = keywords.get("detection_stopwords")
    if isinstance(stopwords, Mapping):
        entries = stopwords.get(lang) or []
        if isinstance(entries, list):
            for entry in entries:
                if isinstance(entry, str) and entry.strip():
                    for token in _tokenize(entry):
                        vocab.add(fold_text(token))
    intent = keywords.get("intent_verbs")
    if isinstance(intent, Mapping):
        for group in intent.values():
            if not isinstance(group, Mapping):
                continue
            entries = group.get(lang) or []
            if isinstance(entries, list):
                for entry in entries:
                    if isinstance(entry, str) and entry.strip():
                        for token in _tokenize(entry):
                            vocab.add(fold_text(token))
    return vocab


def _request_verbs_for(keywords: Mapping[str, Any], lang: str) -> set[str]:
    verbs: set[str] = set()
    intent = keywords.get("intent_verbs")
    if isinstance(intent, Mapping):
        for group in intent.values():
            if not isinstance(group, Mapping):
                continue
            entries = group.get(lang) or []
            if isinstance(entries, list):
                for entry in entries:
                    if isinstance(entry, str) and entry.strip():
                        for token in _tokenize(entry):
                            verbs.add(fold_text(token))
    return verbs


def _release_tag_set(keywords: Mapping[str, Any]) -> set[str]:
    tags: set[str] = set()
    raw_tags = keywords.get("release_tags")
    if isinstance(raw_tags, list):
        for tag in raw_tags:
            if not isinstance(tag, str) or not tag.strip():
                continue
            folded = fold_text(tag.strip())
            tags.add(folded)
            for part in re.split(r"[\s,/+]+", folded):
                if part:
                    tags.add(part)
    return tags


def is_natural_text(
    text: str, keywords: Mapping[str, Any] | None = None
) -> bool:
    """Return True when text looks like natural user language for auto-switch."""
    if not isinstance(text, str):
        return False
    stripped = text.strip()
    if not stripped:
        return False
    if stripped.startswith("/"):
        return False
    tokens = _tokenize(stripped)
    if len(tokens) < AUTO_MIN_TOKENS:
        return False
    if _URL_RE.search(stripped):
        return False
    if "\\" in stripped or _PATH_RE.search(stripped):
        return False
    if any("/" in token for token in tokens):
        return False
    if _EXTENSION_RE.search(stripped):
        return False
    source = _load_keywords_source(keywords)
    tags = _release_tag_set(source)
    for match in _BRACKET_RE.finditer(stripped):
        content = match.group(0)[1:-1]
        stripped_content = content.strip()
        folded_content = fold_text(stripped_content)
        if folded_content.startswith("t+"):
            return False
        if re.search(
            r"\b(?:rev|v|disc|disk|cd|side)\s*[0-9]",
            stripped_content,
            re.IGNORECASE,
        ):
            return False
        if folded_content in tags:
            return False
        for part in re.split(r"[\s,/+]+", content):
            if part and fold_text(part) in tags:
                return False
    request_verbs = _request_verbs_for(source, "en") | _request_verbs_for(
        source, "es"
    )
    folded_tokens = [fold_text(token) for token in tokens]
    has_request_verb = any(token in request_verbs for token in folded_tokens)
    alpha_words = [token for token in tokens if any(ch.isalpha() for ch in token)]
    if (
        len(alpha_words) >= 2
        and not has_request_verb
        and alpha_words[0][0].isupper()
    ):
        stopword_vocab = _vocab_for(source, "en") | _vocab_for(source, "es")
        capitalized = sum(1 for token in alpha_words if token[0].isupper())
        lowercase_stopwords = sum(
            1
            for token in alpha_words
            if token[0].islower() and fold_text(token) in stopword_vocab
        )
        if capitalized == len(alpha_words):
            return False
        if capitalized >= 1 and capitalized + lowercase_stopwords == len(alpha_words):
            return False
    return True


def resolve_initial_language(
    setting: str | None, env: Mapping[str, str] | None = None
) -> tuple[str, bool]:
    """Resolve ui.language into (language, fixed_for_auto_switch)."""
    if setting is None:
        normalized = "auto"
    elif isinstance(setting, str):
        normalized = setting.strip().lower()
    else:
        raise ValueError("language setting must be a string")
    if normalized in SUPPORTED_LANGUAGES:
        return normalized, True
    if normalized not in ("auto", ""):
        raise ValueError(f"unsupported language setting: {setting!r}")
    environ: Mapping[str, str] = os.environ if env is None else env
    locale = ""
    for name in ("LC_ALL", "LC_MESSAGES", "LANG"):
        value = environ.get(name)
        if value is not None and str(value).strip():
            locale = str(value).strip()
            break
    lowered = locale.lower()
    if lowered.startswith("es"):
        return "es", False
    if lowered.startswith("en"):
        return "en", False
    return "es", False


def _interpolate(template: str, values: Mapping[str, Any]) -> str:
    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name in values:
            return str(values[name])
        return match.group(0)

    return _PLACEHOLDER_RE.sub(replace, template)


def _lookup(catalog: Mapping[str, Any], key: str) -> str | None:
    current: Any = catalog
    for part in key.split("."):
        if not isinstance(current, Mapping) or part not in current:
            return None
        current = current[part]
    if isinstance(current, str):
        return current
    return None


class Translator:
    """Catalog-backed translator with language detection and auto-switch."""

    def __init__(
        self,
        default_lang: str = "en",
        *,
        env: Mapping[str, str] | None = None,
        keywords: Any = None,
        fixed: bool = False,
    ) -> None:
        if default_lang not in SUPPORTED_LANGUAGES and default_lang != "auto":
            raise ValueError(f"unsupported language: {default_lang!r}")
        self._catalogs: dict[str, dict[str, Any]] = {
            lang: load_catalog(lang) for lang in SUPPORTED_LANGUAGES
        }
        if default_lang == "auto":
            language, resolved_fixed = resolve_initial_language("auto", env)
            self._language = language
            self._fixed = bool(fixed) or resolved_fixed
            self._auto_enabled = not self._fixed
        else:
            self._language = default_lang
            self._fixed = True
            self._auto_enabled = False
        self._keywords = _load_keywords_source(keywords)
        self._vocab = {
            lang: _vocab_for(self._keywords, lang)
            for lang in SUPPORTED_LANGUAGES
        }
        self._request_verbs = {
            lang: _request_verbs_for(self._keywords, lang)
            for lang in SUPPORTED_LANGUAGES
        }
        self._auto_candidate: str | None = None
        self._auto_count = 0

    @property
    def language(self) -> str:
        return self._language

    @property
    def fixed(self) -> bool:
        return self._fixed

    @property
    def auto_enabled(self) -> bool:
        return self._auto_enabled

    @staticmethod
    def available_languages() -> list[str]:
        return list(SUPPORTED_LANGUAGES)

    def set_language(self, lang: str) -> None:
        if not isinstance(lang, str):
            raise ValueError(f"unsupported language: {lang!r}")
        normalized = lang.strip().lower()
        if normalized not in SUPPORTED_LANGUAGES:
            raise ValueError(f"unsupported language: {lang!r}")
        self._language = normalized
        self._fixed = True
        self._auto_enabled = False
        self._reset_auto()

    def enable_auto(self) -> None:
        self._fixed = False
        self._auto_enabled = True
        self._reset_auto()

    def t(self, key: str, **kwargs: Any) -> str:
        value = _lookup(self._catalogs.get(self._language, {}), key)
        if value is None:
            if self._language != "en":
                value = _lookup(self._catalogs.get("en", {}), key)
            if value is None:
                LOGGER.warning(
                    "Missing translation key %r for language %r",
                    key,
                    self._language,
                )
                return key
            if self._language != "en":
                LOGGER.warning(
                    "Missing translation key %r in language %r; using English fallback",
                    key,
                    self._language,
                )
        return _interpolate(value, kwargs)

    def _reset_auto(self) -> None:
        self._auto_candidate = None
        self._auto_count = 0

    def _analyze(self, text: str) -> tuple[str | None, float, float, int]:
        if not isinstance(text, str):
            return None, 0.0, 0.0, 0
        tokens = _tokenize(text)
        if not tokens:
            return None, 0.0, 0.0, 0
        scores = {"en": 0.0, "es": 0.0}
        for token in tokens:
            folded = fold_text(token)
            in_en = folded in self._vocab["en"]
            in_es = folded in self._vocab["es"]
            if in_en and not in_es:
                scores["en"] += 1.0
            elif in_es and not in_en:
                scores["es"] += 1.0
        lowered = text.casefold()
        spanish_cues = 0.0
        if _N_TILDE in lowered:
            spanish_cues += 1.0
        if _INVERTED_QUESTION in lowered:
            spanish_cues += 0.5
        if _INVERTED_EXCLAMATION in lowered:
            spanish_cues += 0.5
        accented_tokens = sum(
            1
            for token in tokens
            if any(
                ord(ch.casefold()) in _SPANISH_ACCENT_CODEPOINTS
                for ch in token
            )
        )
        if accented_tokens:
            spanish_cues += min(accented_tokens * 0.5, 2.0)
        scores["es"] += spanish_cues
        total = scores["en"] + scores["es"]
        if total <= 0.0:
            return None, 0.0, 0.0, len(tokens)
        diff = scores["en"] - scores["es"]
        if abs(diff) < 1e-9:
            return None, 0.0, 0.0, len(tokens)
        winner = "en" if diff > 0.0 else "es"
        confidence = scores[winner] / total
        margin = abs(diff) / total
        return winner, confidence, margin, len(tokens)

    def detect_language(self, text: str) -> tuple[str | None, float]:
        """Return (language, confidence) where confidence is winner score / total.

        Ties and text with no language evidence return (None, 0.0).
        """
        language, confidence, _margin, _tokens = self._analyze(text)
        if language is None:
            return None, 0.0
        return language, confidence

    def is_natural_text(self, text: str) -> bool:
        return is_natural_text(text, keywords=self._keywords)

    def observe_user_text(self, text: str) -> bool:
        """Observe one natural user turn for automatic interface switching.

        Only natural text is considered. Commands, URLs, paths, file names,
        release-tag titles and short texts reset the consecutive counter.
        A qualifying turn needs AUTO_MIN_TOKENS tokens, confidence at least
        AUTO_CONFIDENCE_MIN (winner score / total) and margin at least
        AUTO_MARGIN_MIN (|en - es| / total). Three consecutive qualifying turns
        for the other language switch the interface and return True. A
        qualifying turn in the current language, or any doubtful turn, resets
        the counter to 0. Fixed or explicit languages never switch.
        """
        if self._fixed or not self._auto_enabled:
            return False
        if not self.is_natural_text(text):
            self._reset_auto()
            return False
        language, confidence, margin, token_count = self._analyze(text)
        if (
            language is None
            or token_count < AUTO_MIN_TOKENS
            or confidence < AUTO_CONFIDENCE_MIN
            or margin < AUTO_MARGIN_MIN
        ):
            self._reset_auto()
            return False
        if language == self._language:
            self._reset_auto()
            return False
        if self._auto_candidate != language:
            self._auto_candidate = language
            self._auto_count = 1
        else:
            self._auto_count += 1
        if self._auto_count >= AUTO_SWITCH_TURNS:
            self._language = language
            self._reset_auto()
            return True
        return False


__all__ = [
    "AUTO_CONFIDENCE_MIN",
    "AUTO_MARGIN_MIN",
    "AUTO_MIN_TOKENS",
    "AUTO_SWITCH_TURNS",
    "CatalogFormatError",
    "DuplicateKeyError",
    "SUPPORTED_LANGUAGES",
    "Translator",
    "available_languages",
    "fold_text",
    "is_natural_text",
    "load_catalog",
    "load_catalog_json",
    "parse_catalog_json",
    "resolve_initial_language",
]
