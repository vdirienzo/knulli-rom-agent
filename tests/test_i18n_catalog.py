"""Catalog delta rules for the English and Spanish i18n files."""

from __future__ import annotations

import json
import re
from pathlib import Path

from ui.canvas import Canvas

ROOT = Path(__file__).resolve().parent.parent
EN_PATH = ROOT / "i18n" / "en.json"
ES_PATH = ROOT / "i18n" / "es.json"

PLACEHOLDER_RE = re.compile(r"\{([^{}]*)\}")
PLACEHOLDER_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

M3_KEY_PLACEHOLDERS = {
    "settings.show_battery": (),
    "settings.show_clock": (),
    "settings.idle_timeout": (),
    "settings.idle_never": (),
    "settings.idle_minutes": ("minutes",),
    "settings.diagnostics": (),
    "settings.export_report": (),
    "settings.clear_history": (),
    "settings.clear_lexicon": (),
    "settings.discard_partials": (),
    "settings.confirm_clear_history": (),
    "settings.confirm_clear_lexicon": (),
    "settings.confirm_discard": (),
    "settings.done_clear_history": (),
    "settings.done_clear_lexicon": (),
    "settings.done_discard": (),
    "settings.done_report": ("file",),
    "settings.error_report": (),
    "settings.report_cancelled": (),
    "settings.diagnostics_running": (),
    "idle.warning": ("seconds",),
    "diagnostics.title": (),
    "diagnostics.status.ok": (),
    "diagnostics.status.warn": (),
    "diagnostics.status.fail": (),
    "diagnostics.check.python": (),
    "diagnostics.check.state_dir": (),
    "diagnostics.check.roms_root": (),
    "diagnostics.check.temp_dir": (),
    "diagnostics.check.space": (),
    "diagnostics.check.network": (),
    "diagnostics.check.llm_host": (),
    "diagnostics.check.api_key": (),
    "diagnostics.check.tools": (),
    "diagnostics.check.dicts": (),
    "diagnostics.check.locale": (),
    "diagnostics.check.battery": (),
    "diagnostics.check.partials": (),
    "diagnostics.check.settings": (),
    "diagnostics.check.theme": (),
    "diagnostics.detail.ok": (),
    "diagnostics.detail.missing": (),
    "diagnostics.detail.will_create": (),
    "diagnostics.detail.not_writable": (),
    "diagnostics.detail.reachable": (),
    "diagnostics.detail.unreachable": (),
    "diagnostics.detail.present": (),
    "diagnostics.detail.absent": (),
    "diagnostics.detail.from_env": ("source",),
    "diagnostics.detail.from_file": ("source",),
    "diagnostics.detail.missing_key": (),
    "diagnostics.detail.free": ("free", "total", "percent"),
    "diagnostics.detail.below_reserve": ("free", "reserve"),
    "diagnostics.detail.partials": ("count", "size"),
    "diagnostics.detail.none": (),
    "diagnostics.detail.language": ("language", "source"),
    "diagnostics.detail.battery": ("percent", "status"),
    "diagnostics.detail.battery_unknown": (),
    "diagnostics.detail.settings_default": (),
    "diagnostics.detail.settings_file": (),
    "diagnostics.detail.contrast": ("passed", "total"),
    "diagnostics.cancelled": (),
}

M3_SETTINGS_ROW_LABEL_KEYS = (
    "settings.show_battery",
    "settings.show_clock",
    "settings.idle_timeout",
    "settings.diagnostics",
    "settings.export_report",
    "settings.clear_history",
    "settings.clear_lexicon",
    "settings.discard_partials",
)

M3_SPOT_VALUES = {
    "settings.show_battery": ("Show battery", "Mostrar bater\u00eda"),
    "idle.warning": (
        "Exiting in {seconds} s. Press any button to stay.",
        "Saliendo en {seconds} s. Presion\u00e1 cualquier bot\u00f3n para quedarte.",
    ),
    "diagnostics.title": ("Diagnostics", "Diagn\u00f3stico"),
}

M4_KEY_PLACEHOLDERS = {
    "resume.available": ("percent",),
    "history.action_redownload": (),
    "history.action_delete": (),
    "history.action_cancel": (),
    "history.confirm_delete": (),
    "history.done_delete": (),
    "history.error_redownload": (),
}

M4_SPOT_VALUES = {
    "resume.available": (
        "A partial download exists ({percent}). It will be resumed.",
        "Existe una descarga parcial ({percent}). Se reanudar\u00e1.",
    ),
    "history.action_redownload": ("Download again", "Descargar de nuevo"),
    "history.action_delete": ("Delete from history", "Borrar del historial"),
    "history.action_cancel": ("Cancel", "Cancel" + "ar"),
    "history.confirm_delete": (
        "Delete this entry from the history?",
        "\u00bfBorrar esta entrada del historial?",
    ),
    "history.done_delete": ("Entry deleted.", "Entrada borrada."),
    "history.error_redownload": (
        "This entry cannot be downloaded again.",
        "Esta entrada no se puede volver a descargar.",
    ),
}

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


def test_m3_keys_exist_in_both_catalogs_with_expected_placeholders() -> None:
    en = _flatten(_read_json(EN_PATH))
    es = _flatten(_read_json(ES_PATH))
    for key, expected in M3_KEY_PLACEHOLDERS.items():
        assert key in en, f"en missing {key}"
        assert key in es, f"es missing {key}"
        assert isinstance(en[key], str) and en[key].strip(), ("en", key)
        assert isinstance(es[key], str) and es[key].strip(), ("es", key)
        assert tuple(_placeholders(en[key])) == expected, ("en", key)
        assert tuple(_placeholders(es[key])) == expected, ("es", key)


def test_m3_nested_catalogs_have_matching_shape() -> None:
    en_raw = _read_json(EN_PATH)
    es_raw = _read_json(ES_PATH)
    assert isinstance(en_raw.get("idle"), dict)
    assert isinstance(es_raw.get("idle"), dict)
    assert set(en_raw["idle"]) == set(es_raw["idle"])
    assert isinstance(en_raw.get("diagnostics"), dict)
    assert isinstance(es_raw.get("diagnostics"), dict)
    assert set(en_raw["diagnostics"]) == set(es_raw["diagnostics"])
    for section in ("status", "check", "detail"):
        assert isinstance(en_raw["diagnostics"].get(section), dict), section
        assert isinstance(es_raw["diagnostics"].get(section), dict), section
        assert set(en_raw["diagnostics"][section]) == set(
            es_raw["diagnostics"][section]
        ), section


def test_idle_warning_has_seconds_placeholder() -> None:
    for path in (EN_PATH, ES_PATH):
        flat = _flatten(_read_json(path))
        assert "idle.warning" in flat, path.name
        assert _placeholders(flat["idle.warning"]) == ["seconds"], path.name


def test_m3_spot_values_are_localized() -> None:
    en = _flatten(_read_json(EN_PATH))
    es = _flatten(_read_json(ES_PATH))
    for key, (english, spanish) in M3_SPOT_VALUES.items():
        assert en.get(key) == english, key
        assert es.get(key) == spanish, key
        assert es[key] != en[key], key


def test_m3_settings_row_labels_fit_300px_in_normal() -> None:
    canvas = Canvas(640, 480)
    for path in (EN_PATH, ES_PATH):
        flat = _flatten(_read_json(path))
        for key in M3_SETTINGS_ROW_LABEL_KEYS:
            label = flat.get(key)
            assert isinstance(label, str) and label.strip(), (path.name, key)
            assert canvas.text_width(label, "normal") <= 300, (
                path.name,
                key,
                label,
            )


def test_m4_keys_exist_in_both_catalogs_with_expected_placeholders() -> None:
    en = _flatten(_read_json(EN_PATH))
    es = _flatten(_read_json(ES_PATH))
    for key, expected in M4_KEY_PLACEHOLDERS.items():
        assert key in en, f"en missing {key}"
        assert key in es, f"es missing {key}"
        assert isinstance(en[key], str) and en[key].strip(), ("en", key)
        assert isinstance(es[key], str) and es[key].strip(), ("es", key)
        assert tuple(_placeholders(en[key])) == expected, ("en", key)
        assert tuple(_placeholders(es[key])) == expected, ("es", key)


def test_m4_nested_catalogs_have_matching_shape() -> None:
    en_raw = _read_json(EN_PATH)
    es_raw = _read_json(ES_PATH)
    assert isinstance(en_raw.get("resume"), dict)
    assert isinstance(es_raw.get("resume"), dict)
    assert set(en_raw["resume"]) == set(es_raw["resume"])
    assert isinstance(en_raw.get("history"), dict)
    assert isinstance(es_raw.get("history"), dict)
    assert set(en_raw["history"]) == set(es_raw["history"])


def test_m4_spot_values_are_localized() -> None:
    en = _flatten(_read_json(EN_PATH))
    es = _flatten(_read_json(ES_PATH))
    for key, (english, spanish) in M4_SPOT_VALUES.items():
        assert en.get(key) == english, key
        assert es.get(key) == spanish, key
        assert es[key] != en[key], key


def test_settings_hint_labels_fit_their_budget() -> None:
    canvas = Canvas(640, 480)
    for path in (EN_PATH, ES_PATH):
        flat = _flatten(_read_json(path))
        hint_keys = sorted(key for key in flat if key.startswith("hints.settings_"))
        assert hint_keys, path.name
        for key in hint_keys:
            assert canvas.text_width(flat[key], "normal") <= 612, (
                path.name,
                key,
            )
            assert canvas.text_width(flat[key], "small") <= 612, (
                path.name,
                key,
            )
