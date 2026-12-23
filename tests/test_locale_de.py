"""Contract tests for the German i18n catalog."""

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EN_PATH = ROOT / "i18n" / "en.json"
DE_PATH = ROOT / "i18n" / "de.json"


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


def test_german_catalog_has_same_keys_and_no_empty_values() -> None:
    en = _flatten(_read_json(EN_PATH))
    de = _flatten(_read_json(DE_PATH))
    assert set(de) == set(en)
    for key, value in de.items():
        assert isinstance(value, str), key
        assert value.strip(), key


def test_german_catalog_spot_values() -> None:
    de = _flatten(_read_json(DE_PATH))
    expected = {
        "app.ready": "Bereit.",
        "app.goodbye": "Auf Wiedersehen.",
        "canvas.home.search": "Suchen",
        "canvas.home.history": "Verlauf",
        "canvas.home.exit": "Beenden",
        "canvas.home.settings": "Optionen",
        "history.header_size": "Gr\u00f6\u00dfe",
        "language.current": "Schnittstellensprache: {language}.",
        "settings.title": "Einstellungen",
        "settings.language": "Sprache",
        "settings.language_auto": "Auto",
        "settings.confirm_cancel": "Abbrechen",
        "settings.large_file_value": "{size} MB",
        "units.b": "B",
        "units.kib": "KiB",
        "units.mib": "MiB",
        "units.gib": "GiB",
        "units.tib": "TiB",
        "units.mb": "MB",
        "settings.show_battery": "Akku anzeigen",
        "settings.idle_timeout": "Beenden bei Inaktivit\u00e4t",
        "idle.warning": (
            "Beenden in {seconds} s. Beliebige Taste dr\u00fccken, um zu bleiben."
        ),
        "diagnostics.title": "Diagnose",
        "resume.available": (
            "Ein Teil-Download ist vorhanden ({percent}). Er wird fortgesetzt."
        ),
        "history.action_redownload": "Erneut herunterladen",
        "history.action_delete": "Aus dem Verlauf l\u00f6schen",
        "history.confirm_delete": (
            "Diesen Eintrag aus dem Verlauf l\u00f6schen?"
        ),
    }
    for key, value in expected.items():
        assert de[key] == value, key


def test_german_settings_toggle_labels() -> None:
    settings = _read_json(DE_PATH)["settings"]
    assert settings["on"] == "AN"
    assert settings["off"] == "AUS"
    assert settings["confirm_cancel"] == "Abbrechen"


def test_german_settings_labels_avoid_direct_address() -> None:
    de = _flatten(_read_json(DE_PATH))
    address = re.compile(
        r"\b(Sie|sie|Du|du|dir|dich|Ihr|Ihnen|dein\w*|euer\w*)\b"
    )
    for key, value in de.items():
        if key.startswith("settings.") or key.startswith("hints.settings_"):
            assert not address.search(value), (key, value)


def test_german_catalog_uses_german_quotes() -> None:
    de = _flatten(_read_json(DE_PATH))
    quoted = [
        value
        for value in de.values()
        if "\u201e" in value and "\u201c" in value
    ]
    assert quoted
    assert de["errors.rich_missing"] == (
        "Das Paket \u201erich\u201c ist nicht verf\u00fcgbar. "
        "scripts/bootstrap.sh ausf\u00fchren oder die "
        "Abh\u00e4ngigkeiten installieren."
    )


def test_german_help_body_lists_all_language_tags() -> None:
    de = _flatten(_read_json(DE_PATH))
    tags = "en|es|fr|de|it|pt-BR|auto"
    assert tags in de["help.body"]
    assert tags in de["language.usage"]
