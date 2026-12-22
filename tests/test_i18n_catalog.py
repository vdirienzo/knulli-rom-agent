"""Catalog delta rules for the English and Spanish i18n files."""

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EN_PATH = ROOT / "i18n" / "en.json"
ES_PATH = ROOT / "i18n" / "es.json"

PLACEHOLDER_RE = re.compile(r"\{([^{}]*)\}")
PLACEHOLDER_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

EXPECTED_UNITS = {
    "units.b": "B",
    "units.kib": "KiB",
    "units.mib": "MiB",
    "units.gib": "GiB",
    "units.tib": "TiB",
    "units.mb": "MB",
}

CHANGED_TEMPLATE_KEYS = (
    "space.summary",
    "space.insufficient",
    "download.insufficient_space",
    "download.success_files.one",
    "download.success_files.other",
    "warnings.large_file",
    "warnings.disk_usage",
    "progress.percent",
    "progress.download",
    "progress.speed",
    "progress.eta_seconds",
    "canvas.disk",
    "language.usage",
    "language.current",
    "language.changed",
    "language.auto",
)

LANGUAGE_TAGS = ("en", "es", "fr", "de", "it", "pt-BR", "auto")
LANGUAGE_TAG_LIST = "|".join(LANGUAGE_TAGS)


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _flatten(data: dict, prefix: str = "") -> dict[str, str]:
    flat: dict[str, str] = {}
    for key, value in data.items():
        dotted = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict):
            flat.update(_flatten(value, dotted))
        else:
            flat[dotted] = value
    return flat


def _placeholders(value: str) -> list[str]:
    return PLACEHOLDER_RE.findall(value)


def test_units_and_plural_keys_exist_in_both_catalogs() -> None:
    en_raw = _read_json(EN_PATH)
    es_raw = _read_json(ES_PATH)
    en = _flatten(en_raw)
    es = _flatten(es_raw)

    for key, expected in EXPECTED_UNITS.items():
        assert en.get(key) == expected, key
        assert es.get(key) == expected, key

    assert "download.success_files" not in en
    assert "download.success_files" not in es
    for raw in (en_raw, es_raw):
        assert isinstance(raw["download"]["success_files"], dict)
        assert set(raw["download"]["success_files"]) == {"one", "other"}

    assert en["download.success_files.one"] == "Saved {count} file to {path}."
    assert en["download.success_files.other"] == "Saved {count} files to {path}."
    for flat in (en, es):
        one = flat["download.success_files.one"]
        other = flat["download.success_files.other"]
        assert one.strip() and other.strip()
        assert one != other
        assert _placeholders(one) == ["count", "path"]
        assert _placeholders(other) == ["count", "path"]


def test_templates_carry_no_english_units_or_percent_words() -> None:
    for path in (EN_PATH, ES_PATH):
        flat = _flatten(_read_json(path))
        for key in CHANGED_TEMPLATE_KEYS:
            value = flat[key]
            assert "{percent}%" not in value, (path.name, key)
            assert "{missing_bytes}" not in value, (path.name, key)
            without_placeholders = PLACEHOLDER_RE.sub("", value)
            without_allowed_rule = without_placeholders.replace(
                "90 %", ""
            ).replace("90%", "")
            assert "bytes" not in without_allowed_rule.lower(), (path.name, key)
            assert "percent" not in without_allowed_rule.lower(), (path.name, key)
            assert " MB" not in without_allowed_rule, (path.name, key)
            assert "%" not in without_allowed_rule, (path.name, key)


def test_english_and_spanish_placeholders_match_for_every_key() -> None:
    en = _flatten(_read_json(EN_PATH))
    es = _flatten(_read_json(ES_PATH))
    assert set(en) == set(es)
    for key in sorted(en):
        en_placeholders = _placeholders(en[key])
        es_placeholders = _placeholders(es[key])
        assert set(en_placeholders) == set(es_placeholders), key
        assert len(en_placeholders) == len(es_placeholders), key
        for placeholder in en_placeholders + es_placeholders:
            assert PLACEHOLDER_IDENTIFIER_RE.match(placeholder), (key, placeholder)
        for value in (en[key], es[key]):
            assert value.count("{") == value.count("}"), (key, value)
            assert value.count("{") == len(_placeholders(value)), (key, value)


def test_help_body_lists_all_six_language_tags() -> None:
    for path in (EN_PATH, ES_PATH):
        flat = _flatten(_read_json(path))
        body = flat["help.body"]
        assert LANGUAGE_TAG_LIST in body, path.name
        for tag in LANGUAGE_TAGS:
            assert tag in body, (path.name, tag)
        usage = flat["language.usage"]
        assert LANGUAGE_TAG_LIST in usage, path.name


def test_spanish_catalog_keeps_voseo() -> None:
    es_values = "\n".join(_flatten(_read_json(ES_PATH)).values())
    en_values = "\n".join(_flatten(_read_json(EN_PATH)).values())
    voseo_forms = (
        "Eleg\u00ed",
        "Descarg\u00e1",
        "Busc\u00e1",
        "Ten\u00e9s",
        "Prob\u00e1",
        "Us\u00e1",
        "Cancel" + chr(0xE1),
        "Limpi\u00e1",
        "Sal\u00ed",
    )
    for form in voseo_forms:
        assert form in es_values, form
        assert form not in en_values, form
