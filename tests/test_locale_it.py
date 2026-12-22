"""Locale-specific checks for the Italian catalog."""

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EN_PATH = ROOT / "i18n" / "en.json"
IT_PATH = ROOT / "i18n" / "it.json"

PLACEHOLDER_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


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


def test_italian_catalog_has_same_keys_as_english() -> None:
    en = _flatten(_read_json(EN_PATH))
    it = _flatten(_read_json(IT_PATH))
    assert set(it) == set(en)


def test_italian_catalog_has_no_empty_values() -> None:
    it = _flatten(_read_json(IT_PATH))
    for key, value in it.items():
        assert isinstance(value, str), key
        assert value.strip(), key


def test_italian_catalog_spot_values() -> None:
    it = _flatten(_read_json(IT_PATH))
    assert it["settings.on"] == "S\u00cc"
    assert it["settings.off"] == "NO"
    assert it["canvas.home.settings"] == "Impostazioni"
    assert it["settings.title"] == "Impostazioni"
    assert it["settings.language_auto"] == "Auto"
    assert it["settings.large_file_value"] == "{size} MB"
    assert it["app.ready"] == "Pronto."
    assert it["language.current"] == "Lingua dell\u2019interfaccia: {language}."
    assert it["canvas.home.search"] == "Cerca"
    assert it["canvas.home.history"] == "Cronologia"
    assert it["help.title"] == "Aiuto"
    assert it["space.title"] == "Spazio su disco"
    assert it["units.kib"] == "KiB"
    assert it["units.mib"] == "MiB"
    assert "en|es|fr|de|it|pt-BR|auto" in it["help.body"]
    assert it["language.usage"] == "Uso: /lang en|es|fr|de|it|pt-BR|auto."
    assert it["settings.show_battery"] == "Mostra batteria"
    assert it["settings.idle_timeout"] == "Uscita per inattivit\u00e0"
    assert it["idle.warning"] == "Uscita tra {seconds} s. Premi un tasto per restare."
    assert it["diagnostics.title"] == "Diagnostica"
    assert it["resume.available"] == (
        "Esiste un download parziale ({percent}). Verr\u00e0 ripreso."
    )
    assert it["history.action_redownload"] == "Scarica di nuovo"
    assert it["history.action_delete"] == "Elimina dalla cronologia"
    assert it["history.confirm_delete"] == "Eliminare questa voce dalla cronologia?"


def test_italian_and_english_placeholders_match() -> None:
    en = _flatten(_read_json(EN_PATH))
    it = _flatten(_read_json(IT_PATH))
    for key in sorted(en):
        assert set(PLACEHOLDER_RE.findall(it[key])) == set(
            PLACEHOLDER_RE.findall(en[key])
        ), key
