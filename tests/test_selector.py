"""Tests for the deterministic local candidate selector."""

from __future__ import annotations

import json
from pathlib import Path

from core.models import RomCandidate
from core.selector import select_from_text

PROJECT_ROOT = Path(__file__).resolve().parent.parent
KEYWORDS = json.loads((PROJECT_ROOT / "data" / "keywords.json").read_text(encoding="utf-8"))


def _candidate(
    identifier: str,
    *,
    title: str = "Game",
    system: str = "snes",
    region: str | None = "USA",
    regions: list[str] | None = None,
    size_bytes: int | None = 1024,
) -> RomCandidate:
    if regions is None:
        regions = [region] if region is not None else []
    return RomCandidate(
        identifier=identifier,
        system=system,
        title=title,
        filename=f"{identifier}.zip",
        url=f"https://example.invalid/{identifier}",
        size_bytes=size_bytes,
        region=region,
        regions=regions,
        revision=None,
        disc=None,
        provider="fixture",
        ia_source=None,
        md5=None,
        sha1=None,
        downloads=None,
        is_archive=True,
        is_bundle=False,
        format="zip",
    )


def _base_candidates() -> list[RomCandidate]:
    return [
        _candidate("1", region="USA", size_bytes=100),
        _candidate("2", region="Europe", size_bytes=300),
        _candidate("3", region="Japan", size_bytes=200),
        _candidate("4", region="World", size_bytes=250),
        _candidate("5", region="USA", size_bytes=500),
    ]


def test_number_forms_return_original_one_based_index() -> None:
    candidates = _base_candidates()
    assert select_from_text("1", candidates, KEYWORDS) == 1
    assert select_from_text("2", candidates, KEYWORDS) == 2
    assert select_from_text(" 5 ", candidates, KEYWORDS) == 5
    assert select_from_text("#2", candidates, KEYWORDS) == 2
    assert select_from_text("# 3", candidates, KEYWORDS) == 3
    assert select_from_text("option 2", candidates, KEYWORDS) == 2
    assert select_from_text("OPTION 4", candidates, KEYWORDS) == 4
    assert select_from_text("number 3", candidates, KEYWORDS) == 3
    assert select_from_text("opción 2", candidates, KEYWORDS) == 2
    assert select_from_text("opcion 2", candidates, KEYWORDS) == 2
    assert select_from_text("¡Opción 2!", candidates, KEYWORDS) == 2


def test_invalid_numbers_return_none() -> None:
    candidates = _base_candidates()
    for text in ("0", "6", "999", "-1", "-2", "2.5", "1 2", ""):
        assert select_from_text(text, candidates, KEYWORDS) is None, text
    assert select_from_text("1", [], KEYWORDS) is None


def test_number_does_not_steal_titles_with_trailing_number() -> None:
    candidates = [
        _candidate("1", title="Mario 2", size_bytes=10),
        _candidate("2", title="Sonic 2", size_bytes=20),
    ]
    assert select_from_text("Mario 2", candidates, KEYWORDS) is None


def test_default_keyword_loading_matches_explicit_data() -> None:
    candidates = _base_candidates()
    assert select_from_text("2", candidates) == 2
    assert select_from_text("la primera", candidates) == 1


def test_english_ordinals_from_keywords_data() -> None:
    candidates = _base_candidates()
    expected = {"first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "last": 5}
    for ordinal_name, aliases in KEYWORDS["ordinals"]["en"].items():
        for alias in aliases:
            assert select_from_text(alias, candidates, KEYWORDS) == expected[ordinal_name], alias
    assert select_from_text("the first", candidates, KEYWORDS) == 1
    assert select_from_text("the last", candidates, KEYWORDS) == 5
    assert select_from_text("second", candidates, KEYWORDS) == 2
    assert select_from_text("last", candidates, KEYWORDS) == 5


def test_spanish_ordinals_from_keywords_data() -> None:
    candidates = _base_candidates()
    expected = {"first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "last": 5}
    for ordinal_name, aliases in KEYWORDS["ordinals"]["es"].items():
        for alias in aliases:
            assert select_from_text(alias, candidates, KEYWORDS) == expected[ordinal_name], alias
    assert select_from_text("la primera", candidates, KEYWORDS) == 1
    assert select_from_text("la última", candidates, KEYWORDS) == 5
    assert select_from_text("el último", candidates, KEYWORDS) == 5
    assert select_from_text("segunda", candidates, KEYWORDS) == 2
    assert select_from_text("2da", candidates, KEYWORDS) == 2


def test_out_of_range_and_conflicting_ordinals_return_none() -> None:
    candidates = _base_candidates()[:2]
    assert select_from_text("third", candidates, KEYWORDS) is None
    assert select_from_text("la tercera", candidates, KEYWORDS) is None
    full = _base_candidates()
    assert select_from_text("la primera o segunda", full, KEYWORDS) is None
    assert select_from_text("first and last", full, KEYWORDS) is None


def test_regions_in_english_and_spanish() -> None:
    candidates = _base_candidates()
    assert select_from_text("la europea", candidates, KEYWORDS) == 2
    assert select_from_text("europea", candidates, KEYWORDS) == 2
    assert select_from_text("the European", candidates, KEYWORDS) == 2
    assert select_from_text("Europe", candidates, KEYWORDS) == 2
    assert select_from_text("japonesa", candidates, KEYWORDS) == 3
    assert select_from_text("Japan", candidates, KEYWORDS) == 3
    assert select_from_text("la japonesa", candidates, KEYWORDS) == 3
    assert select_from_text("World", candidates, KEYWORDS) == 4
    assert select_from_text("la mundial", candidates, KEYWORDS) == 4
    assert select_from_text("the World", candidates, KEYWORDS) == 4
    assert select_from_text("región Europa", candidates, KEYWORDS) == 2
    assert select_from_text("región USA", candidates, KEYWORDS) is None


def test_region_alias_match_uses_candidate_region_and_regions_list() -> None:
    candidates = [
        _candidate("1", region="USA", regions=["USA", "Europe"], size_bytes=100),
        _candidate("2", region=None, regions=["Japan"], size_bytes=200),
        _candidate("3", region="USA", regions=[], size_bytes=300),
    ]
    assert select_from_text("la europea", candidates, KEYWORDS) == 1
    assert select_from_text("la japonesa", candidates, KEYWORDS) == 2
    assert select_from_text("la USA", candidates, KEYWORDS) is None


def test_region_ambiguity_and_conflict_return_none() -> None:
    candidates = _base_candidates()
    assert select_from_text("la USA", candidates, KEYWORDS) is None
    assert select_from_text("USA", candidates, KEYWORDS) is None
    assert select_from_text("la USA o europea", candidates, KEYWORDS) is None
    assert select_from_text("la europea o japonesa", candidates, KEYWORDS) is None
    shuffled = [
        _candidate("1", region="Europe", size_bytes=100),
        _candidate("2", region="Europe", size_bytes=200),
    ]
    assert select_from_text("la europea", shuffled, KEYWORDS) is None
    single = [_candidate("7", region="USA", size_bytes=None)]
    assert select_from_text("la USA", single, KEYWORDS) == 1
    no_match = [_candidate("1", region="Europe", size_bytes=100)]
    assert select_from_text("la USA", no_match, KEYWORDS) is None


def test_size_words_in_english_and_spanish() -> None:
    candidates = _base_candidates()
    assert select_from_text("smallest", candidates, KEYWORDS) == 1
    assert select_from_text("largest", candidates, KEYWORDS) == 5
    assert select_from_text("the smallest", candidates, KEYWORDS) == 1
    assert select_from_text("the largest", candidates, KEYWORDS) == 5
    assert select_from_text("la más chica", candidates, KEYWORDS) == 1
    assert select_from_text("la mas chica", candidates, KEYWORDS) == 1
    assert select_from_text("la más grande", candidates, KEYWORDS) == 5
    assert select_from_text("la mas grande", candidates, KEYWORDS) == 5


def test_size_uses_keywords_data_aliases() -> None:
    candidates = [
        _candidate("1", size_bytes=400),
        _candidate("2", size_bytes=100),
        _candidate("3", size_bytes=900),
    ]
    for alias in KEYWORDS["size_words"]["en"]["smallest"]:
        assert select_from_text(alias, candidates, KEYWORDS) == 2, alias
    for alias in KEYWORDS["size_words"]["es"]["smallest"]:
        assert select_from_text(alias, candidates, KEYWORDS) == 2, alias
    for alias in KEYWORDS["size_words"]["en"]["largest"]:
        assert select_from_text(alias, candidates, KEYWORDS) == 3, alias
    for alias in KEYWORDS["size_words"]["es"]["largest"]:
        assert select_from_text(alias, candidates, KEYWORDS) == 3, alias


def test_region_and_size_combine() -> None:
    candidates = _base_candidates()
    assert select_from_text("la USA más chica", candidates, KEYWORDS) == 1
    assert select_from_text("la USA más grande", candidates, KEYWORDS) == 5
    assert select_from_text("smallest USA", candidates, KEYWORDS) == 1
    assert select_from_text("la USA mas chica", candidates, KEYWORDS) == 1


def test_size_ties_and_unknown_sizes_return_none() -> None:
    tie_small = [
        _candidate("1", size_bytes=100),
        _candidate("2", size_bytes=100),
        _candidate("3", size_bytes=300),
    ]
    assert select_from_text("smallest", tie_small, KEYWORDS) is None
    assert select_from_text("la más chica", tie_small, KEYWORDS) is None
    assert select_from_text("largest", tie_small, KEYWORDS) == 3

    tie_large = [
        _candidate("1", size_bytes=300),
        _candidate("2", size_bytes=300),
        _candidate("3", size_bytes=100),
    ]
    assert select_from_text("largest", tie_large, KEYWORDS) is None
    assert select_from_text("smallest", tie_large, KEYWORDS) == 3

    unknowns = [
        _candidate("1", size_bytes=None),
        _candidate("2", size_bytes=200),
        _candidate("3", size_bytes=None),
    ]
    assert select_from_text("smallest", unknowns, KEYWORDS) == 2
    assert select_from_text("largest", unknowns, KEYWORDS) == 2

    all_unknown = [_candidate("1", size_bytes=None), _candidate("2", size_bytes=None)]
    assert select_from_text("smallest", all_unknown, KEYWORDS) is None
    assert select_from_text("largest", all_unknown, KEYWORDS) is None


def test_size_tie_after_region_filter_returns_none() -> None:
    candidates = [
        _candidate("1", region="USA", size_bytes=100),
        _candidate("2", region="USA", size_bytes=100),
        _candidate("3", region="Europe", size_bytes=50),
    ]
    assert select_from_text("la USA más chica", candidates, KEYWORDS) is None
    assert select_from_text("smallest", candidates, KEYWORDS) == 3


def test_accents_case_and_punctuation_are_ignored() -> None:
    candidates = _base_candidates()
    assert select_from_text("LA PRIMERA", candidates, KEYWORDS) == 1
    assert select_from_text("  La   Más   Chica  ", candidates, KEYWORDS) == 1
    assert select_from_text("LA EUROPEA", candidates, KEYWORDS) == 2
    assert select_from_text("¿la última?", candidates, KEYWORDS) == 5


def test_unknown_or_unparseable_text_returns_none() -> None:
    candidates = _base_candidates()
    for text in ("", "   ", "banana", "Super Mario World", "maybe"):
        assert select_from_text(text, candidates, KEYWORDS) is None, text
    assert select_from_text("1", candidates, {}) == 1
    assert select_from_text("la primera", candidates, {}) is None


def test_candidate_order_is_stable() -> None:
    candidates = [
        _candidate("a", region="Japan", size_bytes=500),
        _candidate("b", region="Europe", size_bytes=100),
        _candidate("c", region="USA", size_bytes=300),
    ]
    assert select_from_text("3", candidates, KEYWORDS) == 3
    assert select_from_text("la europea", candidates, KEYWORDS) == 2
    assert select_from_text("smallest", candidates, KEYWORDS) == 2
    assert select_from_text("la más grande", candidates, KEYWORDS) == 1
