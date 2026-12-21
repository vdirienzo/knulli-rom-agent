"""Tests for the deterministic local intent parser."""

from __future__ import annotations

import json
from pathlib import Path

from core.intent import parse_intent
from core.models import Intent
from core.systems import load_systems

PROJECT_ROOT = Path(__file__).resolve().parent.parent
KEYWORDS = json.loads((PROJECT_ROOT / "data" / "keywords.json").read_text(encoding="utf-8"))
SYSTEMS = load_systems()


def test_english_download_and_search_verbs_from_keywords_data() -> None:
    for verb in KEYWORDS["intent_verbs"]["download"]["en"]:
        intent = parse_intent(f"{verb} Super Mario World", SYSTEMS, KEYWORDS)
        assert intent == Intent("download", "Super Mario World", None, None), verb
    for verb in KEYWORDS["intent_verbs"]["search"]["en"]:
        intent = parse_intent(f"{verb} Super Mario World", SYSTEMS, KEYWORDS)
        assert intent == Intent("search", "Super Mario World", None, None), verb


def test_spanish_voseo_verbs_with_and_without_accents() -> None:
    for verb in KEYWORDS["intent_verbs"]["download"]["es"]:
        intent = parse_intent(f"{verb} Super Mario World", SYSTEMS, KEYWORDS)
        assert intent == Intent("download", "Super Mario World", None, None), verb
    for verb in KEYWORDS["intent_verbs"]["search"]["es"]:
        intent = parse_intent(f"{verb} Super Mario World", SYSTEMS, KEYWORDS)
        assert intent == Intent("search", "Super Mario World", None, None), verb


def test_explicit_accented_and_unaccented_voseo_pairs() -> None:
    for pair in (
        ("bajá", "baja"),
        ("descargá", "descarga"),
        ("buscá", "busca"),
        ("encontrá", "encontra"),
        ("traé", "trae"),
        ("instalá", "instala"),
    ):
        for verb in pair:
            expected_action = "search" if pair[0].startswith(("busc", "encontr")) else "download"
            intent = parse_intent(f"{verb} Sonic the Hedgehog", SYSTEMS, KEYWORDS)
            assert intent.action == expected_action, verb
            assert intent.title == "Sonic the Hedgehog", verb
            assert intent.system is None
            assert intent.region is None


def test_title_system_and_region_extraction() -> None:
    intent = parse_intent("Bajame Super Mario World de SNES", SYSTEMS, KEYWORDS)
    assert intent == Intent("download", "Super Mario World", "snes", None)

    intent = parse_intent("bajame Sonic 2 de la USA para megadrive", SYSTEMS, KEYWORDS)
    assert intent == Intent("download", "Sonic 2", "megadrive", "USA")

    intent = parse_intent("Bajame Super Mario World japonesa", SYSTEMS, KEYWORDS)
    assert intent == Intent("download", "Super Mario World", None, "Japan")

    intent = parse_intent("download Metal Gear Solid for psx from Europe", SYSTEMS, KEYWORDS)
    assert intent == Intent("download", "Metal Gear Solid", "psx", "Europe")

    intent = parse_intent("buscá Sonic the Hedgehog de la USA", SYSTEMS, KEYWORDS)
    assert intent == Intent("search", "Sonic the Hedgehog", None, "USA")


def test_quoted_titles_are_used_verbatim() -> None:
    intent = parse_intent('bajame "Super Mario World" de snes', SYSTEMS, KEYWORDS)
    assert intent == Intent("download", "Super Mario World", "snes", None)

    intent = parse_intent("bajame 'The Legend of Zelda'", SYSTEMS, KEYWORDS)
    assert intent == Intent("download", "The Legend of Zelda", None, None)

    intent = parse_intent("bajame \u201cSonic CD\u201d para segacd", SYSTEMS, KEYWORDS)
    assert intent == Intent("download", "Sonic CD", "segacd", None)

    intent = parse_intent('download "Sonic\'s Adventure"', SYSTEMS, KEYWORDS)
    assert intent == Intent("download", "Sonic's Adventure", None, None)

    intent = parse_intent("download Sonic's Adventure", SYSTEMS, KEYWORDS)
    assert intent == Intent("download", "Sonic's Adventure", None, None)


def test_multiword_system_alias_and_legacy_alias() -> None:
    intent = parse_intent("bajame Sonic CD de Sega CD", SYSTEMS, KEYWORDS)
    assert intent == Intent("download", "Sonic CD", "segacd", None)

    intent = parse_intent("bajame Sonic el megacd", SYSTEMS, KEYWORDS)
    assert intent == Intent("download", "Sonic", "segacd", None)

    intent = parse_intent("download Sonic for Mega Drive", SYSTEMS, KEYWORDS)
    assert intent == Intent("download", "Sonic", "megadrive", None)

    intent = parse_intent("download Super Mario World for Super Nintendo", SYSTEMS, KEYWORDS)
    assert intent == Intent("download", "Super Mario World", "snes", None)

    intent = parse_intent("download Sonic (Mega-CD)", SYSTEMS, KEYWORDS)
    assert intent == Intent("download", "Sonic", "segacd", None)


def test_ambiguous_systems_return_unknown_without_guessing() -> None:
    intent = parse_intent("bajame Sonic de snes o megadrive", SYSTEMS, KEYWORDS)
    assert intent.action == "unknown"
    assert intent.system is None
    assert intent.region is None
    assert intent.title == "Sonic"

    intent = parse_intent("download Sonic for snes or mega drive", SYSTEMS, KEYWORDS)
    assert intent.action == "unknown"
    assert intent.system is None
    assert intent.title == "Sonic"

    intent = parse_intent("download Sonic for snes and megadrive", SYSTEMS, KEYWORDS)
    assert intent.action == "unknown"
    assert intent.system is None


def test_ambiguous_regions_return_unknown_without_guessing() -> None:
    intent = parse_intent("bajame Sonic de la USA o japonesa", SYSTEMS, KEYWORDS)
    assert intent.action == "unknown"
    assert intent.region is None
    assert intent.system is None
    assert intent.title == "Sonic"

    intent = parse_intent("download Sonic from USA or Europe", SYSTEMS, KEYWORDS)
    assert intent.action == "unknown"
    assert intent.region is None
    assert intent.title == "Sonic"


def test_empty_title_returns_unknown_with_safe_fields() -> None:
    assert parse_intent("bajame snes", SYSTEMS, KEYWORDS) == Intent(
        "unknown", None, "snes", None
    )
    assert parse_intent("download for snes", SYSTEMS, KEYWORDS) == Intent(
        "unknown", None, "snes", None
    )
    assert parse_intent("bajame de la USA", SYSTEMS, KEYWORDS) == Intent(
        "unknown", None, None, "USA"
    )
    assert parse_intent("bajame", SYSTEMS, KEYWORDS) == Intent(
        "unknown", None, None, None
    )


def test_unknown_system_name_is_never_invented() -> None:
    intent = parse_intent("bajame Sonic de hyperscan", SYSTEMS, KEYWORDS)
    assert intent.action == "download"
    assert intent.system is None
    assert intent.title == "Sonic de hyperscan"
    assert intent.region is None

    intent = parse_intent("download Foo for imaginary console", SYSTEMS, KEYWORDS)
    assert intent.action == "download"
    assert intent.system is None
    assert intent.title == "Foo for imaginary console"

    intent = parse_intent("bajame Sonic de Sega genesis", SYSTEMS, KEYWORDS)
    assert intent.action == "download"
    assert intent.title == "Sonic"
    assert intent.system == "megadrive"


def test_text_without_verb_is_unknown_even_if_title_like() -> None:
    for text in (
        "Super Mario World",
        "The Legend of Zelda",
        "Sonic the Hedgehog",
        "SNES",
        "Metal Gear Solid for psx",
    ):
        intent = parse_intent(text, SYSTEMS, KEYWORDS)
        assert intent == Intent("unknown", None, None, None), text


def test_empty_and_non_string_input_is_unknown() -> None:
    for text in ("", "   ", "\n\t "):
        assert parse_intent(text, SYSTEMS, KEYWORDS) == Intent("unknown", None, None, None)
    assert parse_intent(None, SYSTEMS, KEYWORDS) == Intent("unknown", None, None, None)


def test_selection_phrases_are_classified_as_select() -> None:
    for text in ("1", "#2", "la primera", "the second", "la última", "la USA", "the European", "la más chica"):
        intent = parse_intent(text, SYSTEMS, KEYWORDS)
        assert intent == Intent("select", None, None, None), text


def test_confirm_and_cancel_words_from_keywords_data() -> None:
    for word in KEYWORDS["confirm_yes"]:
        intent = parse_intent(word, SYSTEMS, KEYWORDS)
        assert intent == Intent("confirm", None, None, None), word
        assert parse_intent(f"  {word.upper()}!  ", SYSTEMS, KEYWORDS).action == "confirm"
    for word in KEYWORDS["confirm_no"]:
        intent = parse_intent(word, SYSTEMS, KEYWORDS)
        assert intent == Intent("cancel", None, None, None), word
        assert parse_intent(f"  {word.upper()}!  ", SYSTEMS, KEYWORDS).action == "cancel"


def test_confirm_and_cancel_require_exact_match() -> None:
    for word in KEYWORDS["confirm_yes"]:
        intent = parse_intent(f"{word} please", SYSTEMS, KEYWORDS)
        assert intent.action not in ("confirm", "cancel"), word
    for word in KEYWORDS["confirm_no"]:
        intent = parse_intent(f"{word} now", SYSTEMS, KEYWORDS)
        assert intent.action not in ("confirm", "cancel"), word


def test_accents_case_and_punctuation_are_irrelevant() -> None:
    intent = parse_intent("  BAJAME   super mario world  ", SYSTEMS, KEYWORDS)
    assert intent == Intent("download", "super mario world", None, None)

    intent = parse_intent("Bajáme Super Mario World", SYSTEMS, KEYWORDS)
    assert intent == Intent("download", "Super Mario World", None, None)

    intent = parse_intent("¡Buscá Sonic!", SYSTEMS, KEYWORDS)
    assert intent == Intent("search", "Sonic", None, None)

    intent = parse_intent("DESCARGAME Sonic de la USA", SYSTEMS, KEYWORDS)
    assert intent == Intent("download", "Sonic", None, "USA")


def test_filler_phrases_are_removed_conservatively() -> None:
    for text, expected_title in (
        ("bajame por favor Super Mario World", "Super Mario World"),
        ("bajame che Super Mario World", "Super Mario World"),
        ("bajame Super Mario World por favor", "Super Mario World"),
        ("bajame Super Mario World gracias", "Super Mario World"),
        ("download please Super Mario World", "Super Mario World"),
        ("can you download Super Mario World", "Super Mario World"),
        ("download Super Mario World please", "Super Mario World"),
        ("bajame necesito Super Mario World", "Super Mario World"),
    ):
        intent = parse_intent(text, SYSTEMS, KEYWORDS)
        assert intent == Intent("download", expected_title, None, None), text


def test_title_articles_and_ambiguous_region_words_are_preserved() -> None:
    intent = parse_intent("download The Legend of Zelda", SYSTEMS, KEYWORDS)
    assert intent == Intent("download", "The Legend of Zelda", None, None)

    intent = parse_intent("download The Last of Us", SYSTEMS, KEYWORDS)
    assert intent == Intent("download", "The Last of Us", None, None)

    intent = parse_intent("Bajame Super Mario World", SYSTEMS, KEYWORDS)
    assert intent == Intent("download", "Super Mario World", None, None)

    intent = parse_intent("bajame Super Mario World (World)", SYSTEMS, KEYWORDS)
    assert intent == Intent("download", "Super Mario World", None, "World")

    intent = parse_intent("bajame Super Mario World region World", SYSTEMS, KEYWORDS)
    assert intent == Intent("download", "Super Mario World", None, "World")

    intent = parse_intent("bajame Super Mario World europea", SYSTEMS, KEYWORDS)
    assert intent == Intent("download", "Super Mario World", None, "Europe")


def test_region_short_codes_do_not_match_common_title_words() -> None:
    intent = parse_intent("download The Last of Us", SYSTEMS, KEYWORDS)
    assert intent.region is None
    assert intent.title == "The Last of Us"

    intent = parse_intent("download Sonic de megadrive", SYSTEMS, KEYWORDS)
    assert intent.region is None
    assert intent.system == "megadrive"
    assert intent.title == "Sonic"

    intent = parse_intent("download Sonic (US)", SYSTEMS, KEYWORDS)
    assert intent.region == "USA"
    assert intent.title == "Sonic"

    intent = parse_intent("download Sonic US", SYSTEMS, KEYWORDS)
    assert intent.region == "USA"
    assert intent.title == "Sonic"


def test_filler_words_that_are_region_aliases_do_not_set_region() -> None:
    intent = parse_intent("bajame por favor Super Mario World", SYSTEMS, KEYWORDS)
    assert intent.region is None
    assert intent.title == "Super Mario World"

    intent = parse_intent("can you download Super Mario World", SYSTEMS, KEYWORDS)
    assert intent.region is None
    assert intent.title == "Super Mario World"


def test_empty_systems_catalog_still_parses_regions_and_titles() -> None:
    intent = parse_intent("bajame Sonic de la USA", {}, KEYWORDS)
    assert intent == Intent("download", "Sonic", None, "USA")

    intent = parse_intent("bajame Sonic para megadrive", {}, KEYWORDS)
    assert intent.action == "download"
    assert intent.system is None
    assert intent.region is None
    assert intent.title == "Sonic para megadrive"
