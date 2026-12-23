"""Internationalization catalogs, locale resolution and local formatting."""

from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path
from typing import Any, Mapping

from .format import plural_category

SUPPORTED_LANGUAGES = ("en", "es", "fr", "de", "it", "pt-BR")

I18N_DIR = Path(__file__).resolve().parent
LOGGER = logging.getLogger(__name__)

_PLACEHOLDER_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
_MISSING = object()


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


_LANGUAGE_NAMES_RAW = load_catalog_json(I18N_DIR / "languages.json")
LANGUAGE_NAMES: dict[str, str] = {
    tag: str(_LANGUAGE_NAMES_RAW[tag]) for tag in SUPPORTED_LANGUAGES
}


def available_languages() -> list[str]:
    """Return the supported UI languages in display order."""
    return list(SUPPORTED_LANGUAGES)


def normalize_language_tag(value: str) -> str | None:
    """Return the shipped language tag for a locale-like value, or None."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    for separator in (".", "@"):
        if separator in text:
            text = text.split(separator, 1)[0]
    text = text.replace("_", "-")
    parts = [part for part in text.split("-") if part]
    if not parts:
        return None
    language = parts[0].lower()
    canonical = "pt-BR" if language == "pt" else language
    if canonical in SUPPORTED_LANGUAGES:
        return canonical
    return None


def resolve_initial_language(
    setting: str | None, env: Mapping[str, str] | None = None
) -> tuple[str, bool]:
    """Resolve ui.language into (language, fixed_for_explicit_setting)."""
    if setting is None:
        normalized_setting = "auto"
    elif isinstance(setting, str):
        normalized_setting = setting.strip().lower()
    else:
        raise ValueError("language setting must be a string")
    if normalized_setting not in ("auto", ""):
        tag = normalize_language_tag(setting)
        if tag is not None:
            return tag, True
        raise ValueError(f"unsupported language setting: {setting!r}")
    environ: Mapping[str, str] = os.environ if env is None else env
    language_list = environ.get("LANGUAGE")
    if language_list is not None:
        for entry in str(language_list).split(":"):
            entry = entry.strip()
            if not entry:
                continue
            tag = normalize_language_tag(entry)
            if tag is not None:
                return tag, False
    for name in ("LC_ALL", "LC_MESSAGES", "LANG"):
        value = environ.get(name)
        if value is None:
            continue
        text = str(value).strip()
        if not text:
            continue
        tag = normalize_language_tag(text)
        if tag is not None:
            return tag, False
        return "es", False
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
    """Catalog-backed translator with lazy, per-language catalog loading."""

    def __init__(
        self,
        default_lang: str = "en",
        *,
        env: Mapping[str, str] | None = None,
        keywords: Any = None,
        fixed: bool = False,
    ) -> None:
        self._env = env
        self._catalogs: dict[str, dict[str, Any]] = {}
        if not isinstance(default_lang, str):
            raise ValueError(f"unsupported language: {default_lang!r}")
        if default_lang.strip().lower() == "auto":
            language, resolved_fixed = resolve_initial_language("auto", env)
            self._language = language
            self._fixed = bool(fixed) or resolved_fixed
        else:
            language = normalize_language_tag(default_lang)
            if language is None:
                raise ValueError(f"unsupported language: {default_lang!r}")
            self._language = language
            self._fixed = True

    @property
    def language(self) -> str:
        return self._language

    @property
    def fixed(self) -> bool:
        return self._fixed

    @property
    def auto_enabled(self) -> bool:
        """Return False; the automatic language switch was removed."""
        return False

    @staticmethod
    def available_languages() -> list[str]:
        return list(SUPPORTED_LANGUAGES)

    def set_language(self, lang: str) -> None:
        if not isinstance(lang, str):
            raise ValueError(f"unsupported language: {lang!r}")
        if lang.strip().lower() == "auto":
            language, _resolved_fixed = resolve_initial_language(
                "auto", self._env
            )
            self._language = language
            self._fixed = False
            return
        language = normalize_language_tag(lang)
        if language is None:
            raise ValueError(f"unsupported language: {lang!r}")
        self._language = language
        self._fixed = True

    def _language_chain(self) -> list[str]:
        chain = [self._language]
        base = self._language.split("-", 1)[0]
        if base and base != self._language:
            chain.append(base)
        if "en" not in chain:
            chain.append("en")
        return chain

    def _catalog(self, lang: str) -> dict[str, Any]:
        cached = self._catalogs.get(lang)
        if cached is not None:
            return cached
        try:
            if lang in SUPPORTED_LANGUAGES:
                data = load_catalog(lang)
            else:
                path = I18N_DIR / f"{lang}.json"
                if not path.is_file():
                    raise FileNotFoundError(str(path))
                data = load_catalog_json(path)
        except OSError:
            data = {}
        self._catalogs[lang] = data
        return data

    def t(self, key: str, **kwargs: Any) -> str:
        for candidate in self._language_chain():
            value = _lookup(self._catalog(candidate), key)
            if value is not None:
                if candidate == "en" and self._language != "en":
                    LOGGER.warning(
                        "Missing translation key %r in language %r; "
                        "using English fallback",
                        key,
                        self._language,
                    )
                return _interpolate(value, kwargs)
        LOGGER.warning(
            "Missing translation key %r for language %r", key, self._language
        )
        return key

    def tn(
        self, key: str, count: Any = _MISSING, /, **kwargs: Any
    ) -> str:
        if count is _MISSING:
            if "count" not in kwargs:
                raise TypeError("tn() missing required argument: 'count'")
            count = kwargs.pop("count")
        category = plural_category(self._language, count)
        categories = (
            ["other"] if category == "other" else [category, "other"]
        )
        values: dict[str, Any] = dict(kwargs)
        values["count"] = count
        for candidate in self._language_chain():
            catalog = self._catalog(candidate)
            for variant in categories:
                value = _lookup(catalog, f"{key}.{variant}")
                if value is not None:
                    if candidate == "en" and self._language != "en":
                        LOGGER.warning(
                            "Missing plural translation key %r in language %r; "
                            "using English fallback",
                            key,
                            self._language,
                        )
                    return _interpolate(value, values)
        LOGGER.warning(
            "Missing plural translation key %r for language %r",
            key,
            self._language,
        )
        return key

    def units(self) -> dict[str, str]:
        return {
            name: self.t(f"units.{name}")
            for name in ("b", "kib", "mib", "gib", "tib", "mb")
        }


__all__ = [
    "CatalogFormatError",
    "DuplicateKeyError",
    "LANGUAGE_NAMES",
    "SUPPORTED_LANGUAGES",
    "Translator",
    "available_languages",
    "load_catalog",
    "load_catalog_json",
    "normalize_language_tag",
    "parse_catalog_json",
    "resolve_initial_language",
]
