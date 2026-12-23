"""Tests for the French i18n catalog."""

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EN_PATH = ROOT / "i18n" / "en.json"
FR_PATH = ROOT / "i18n" / "fr.json"

LANGUAGE_TAG_LIST = "en|es|fr|de|it|pt-BR|auto"
LANGUAGE_TAGS = ("en", "es", "fr", "de", "it", "pt-BR", "auto")
LANGUAGE_ENDONYMS = (
    "English",
    "Espa\u00f1ol",
    "Fran\u00e7ais",
    "Deutsch",
    "Italiano",
    "Portugu\u00eas (Brasil)",
)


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


def test_french_catalog_has_same_keys_and_no_empty_values() -> None:
    en = _flatten(_read_json(EN_PATH))
    fr = _flatten(_read_json(FR_PATH))
    assert set(fr) == set(en)
    for key, value in fr.items():
        assert isinstance(value, str), key
        assert value.strip(), key


def test_french_spot_values() -> None:
    fr = _flatten(_read_json(FR_PATH))
    assert fr["settings.title"] == "R\u00e9glages"
    assert fr["canvas.home.settings"] == "R\u00e9glages"
    assert fr["settings.on"] == "OUI"
    assert fr["settings.off"] == "NON"
    assert fr["settings.language"] == "Langue"
    assert fr["settings.language_auto"] == "Auto"
    assert fr["settings.large_file_value"] == "{size} Mo"
    assert fr["settings.show_battery"] == "Afficher la batterie"
    assert fr["settings.idle_timeout"] == "Sortie en cas d\u2019inactivit\u00e9"
    assert fr["idle.warning"] == (
        "Sortie dans {seconds} s. Appuyez sur n\u2019importe quel bouton pour rester."
    )
    assert fr["diagnostics.title"] == "Diagnostic"
    assert fr["units.b"] == "o"
    assert fr["units.kib"] == "Kio"
    assert fr["units.mib"] == "Mio"
    assert fr["units.gib"] == "Gio"
    assert fr["units.tib"] == "Tio"
    assert fr["units.mb"] == "Mo"
    assert fr["canvas.buttons.dpad"] == "D-pad"
    assert fr["canvas.buttons.east"] == "A"
    assert fr["canvas.buttons.south"] == "B"
    assert fr["canvas.buttons.north"] == "X"
    assert fr["canvas.buttons.west"] == "Y"
    assert fr["canvas.buttons.l1r1"] == "L1/R1"
    assert fr["canvas.buttons.start"] == "Start"
    assert fr["canvas.buttons.select"] == "Select"
    assert fr["resume.available"] == (
        "Un t\u00e9l\u00e9chargement partiel existe ({percent}). Il sera repris."
    )
    assert fr["history.action_redownload"] == "T\u00e9l\u00e9charger \u00e0 nouveau"
    assert fr["history.action_delete"] == "Supprimer de l\u2019historique"
    assert fr["history.confirm_delete"] == (
        "Supprimer cette entr\u00e9e de l\u2019historique\u00a0?"
    )
    body = fr["help.body"]
    assert LANGUAGE_TAG_LIST in body
    for tag in LANGUAGE_TAGS:
        assert tag in body, tag
    for endonym in LANGUAGE_ENDONYMS:
        assert endonym in body, endonym


def test_french_typography() -> None:
    fr = _flatten(_read_json(FR_PATH))
    values = "\n".join(fr.values())
    assert "\u00ab\u00a0rich\u00a0\u00bb" in fr["errors.rich_missing"]
    assert "\u2019" in values
    assert "'" not in values
    assert "\u202f" not in values
    assert "\u2020" not in values
    structural_keys = {
        "errors.config_at",
        "help.state_line",
        "help.command_line",
    }
    for key, value in fr.items():
        if key in structural_keys:
            continue
        for match in re.finditer(r"[:;!?%]", value):
            assert value[match.start() - 1] == "\u00a0", (key, value)


def test_french_register_avoids_tu() -> None:
    fr = _flatten(_read_json(FR_PATH))
    tu_pronouns = re.compile(
        r"(?<!\w)(?:tu|ton|ta|tes|toi|te|t\u2019)(?!\w)",
        re.IGNORECASE,
    )
    for key, value in fr.items():
        assert not tu_pronouns.search(value), (key, value)
    tu_imperatives = re.compile(
        r"(?<!\w)(?:tape|choisis|appuie|utilise|essaie|colle|saisis|"
        r"v\u00e9rifie|t\u00e9l\u00e9charge|efface|annule|confirme|"
        r"actualise|red\u00e9marre|ferme|r\u00e9essaie|ex\u00e9cute|"
        r"installe|pr\u00e9f\u00e8re|rouvre|connecte|reformule)(?!\w)",
        re.IGNORECASE,
    )
    settings_values = {
        key: value for key, value in fr.items() if key.startswith("settings.")
    }
    assert settings_values
    for key, value in settings_values.items():
        assert not tu_imperatives.search(value), (key, value)
