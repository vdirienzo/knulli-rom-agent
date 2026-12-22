"""Locale checks for the Brazilian Portuguese catalog."""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EN_PATH = ROOT / "i18n" / "en.json"
PT_BR_PATH = ROOT / "i18n" / "pt-BR.json"

LANGUAGE_TAGS_WITH_AUTO = "en|es|fr|de|it|pt-BR|auto"


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _flatten(data: dict, prefix: str = "") -> dict[str, str]:
    flat: dict[str, str] = {}
    for key, value in data.items():
        dotted = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict):
            flat.update(_flatten(value, dotted))
        else:
            assert isinstance(value, str), dotted
            flat[dotted] = value
    return flat


def test_pt_br_catalog_matches_english_keys_and_order() -> None:
    en_raw = _read_json(EN_PATH)
    pt_raw = _read_json(PT_BR_PATH)
    en = _flatten(en_raw)
    pt = _flatten(pt_raw)
    assert set(pt) == set(en)
    assert list(pt) == list(en)


def test_pt_br_catalog_has_no_empty_values() -> None:
    pt = _flatten(_read_json(PT_BR_PATH))
    for key, value in pt.items():
        assert value.strip(), key


def test_pt_br_spot_values() -> None:
    pt = _flatten(_read_json(PT_BR_PATH))
    assert pt["settings.title"] == "Ajustes"
    assert pt["canvas.home.settings"] == "Ajustes"
    assert pt["settings.language"] == "Idioma"
    assert pt["settings.language_auto"] == "Autom\u00e1tico"
    assert pt["settings.on"] == "SIM"
    assert pt["settings.off"] == "N\u00c3O"
    assert pt["units.b"] == "B"
    assert pt["units.kib"] == "KiB"
    assert pt["units.mib"] == "MiB"
    assert pt["units.gib"] == "GiB"
    assert pt["units.tib"] == "TiB"
    assert pt["units.mb"] == "MB"
    assert pt["settings.large_file_value"] == "{size} MB"
    assert pt["settings.show_battery"] == "Mostrar bateria"
    assert pt["settings.idle_timeout"] == "Sa\u00edda por inatividade"
    assert pt["idle.warning"] == (
        "Saindo em {seconds} s. Pressione qualquer bot\u00e3o para permanecer."
    )
    assert pt["diagnostics.title"] == "Diagn\u00f3stico"


def test_pt_br_help_body_lists_tags_and_endonyms() -> None:
    pt = _flatten(_read_json(PT_BR_PATH))
    body = pt["help.body"]
    assert LANGUAGE_TAGS_WITH_AUTO in body
    for endonym in (
        "English",
        "Espa\u00f1ol",
        "Fran\u00e7ais",
        "Deutsch",
        "Italiano",
        "Portugu\u00eas (Brasil)",
    ):
        assert endonym in body, endonym
    assert LANGUAGE_TAGS_WITH_AUTO in pt["language.usage"]
    assert LANGUAGE_TAGS_WITH_AUTO in pt["commands.language.usage"]


def test_pt_br_catalog_uses_portuguese_quotes() -> None:
    pt = _flatten(_read_json(PT_BR_PATH))
    assert any(
        "\u201c" in value and "\u201d" in value for value in pt.values()
    ), "expected one value with Portuguese curly quotes"
    assert pt["errors.rich_missing"] == (
        "O pacote \u201crich\u201d n\u00e3o est\u00e1 dispon\u00edvel. "
        "Execute scripts/bootstrap.sh ou instale as depend\u00eancias."
    )


def test_pt_br_m4_spot_values() -> None:
    pt = _flatten(_read_json(PT_BR_PATH))
    assert pt["resume.available"] == (
        "H\u00e1 um download parcial ({percent}). Ele ser\u00e1 retomado."
    )
    assert (
        pt["history.action_redownload"],
        pt["history.action_delete"],
    ) == (
        "Baixar novamente",
        "Remover do hist\u00f3rico",
    )
    assert (
        pt["history.confirm_delete"],
        pt["history.done_delete"],
    ) == (
        "Remover esta entrada do hist\u00f3rico?",
        "Entrada removida.",
    )
    assert pt["history.error_redownload"] == (
        "N\u00e3o \u00e9 poss\u00edvel baixar esta entrada novamente."
    )
