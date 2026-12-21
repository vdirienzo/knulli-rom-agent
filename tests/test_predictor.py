"""Tests for the predictive text engine and dictionary fetch script."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import types
from pathlib import Path
from typing import Any

import pytest

from core.commands import Command
from core.state import StateStore
from scripts import fetch_dicts
from ui.predictor import Predictor, Suggestion, fold

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
LEXICON_DIR = DATA_DIR / "lexicon"

_DEFAULT = object()


class FakeStateStore:
    """In-memory stand-in for the learned lexicon methods of StateStore."""

    def __init__(
        self,
        entries: list[dict[str, Any]] | None = None,
        *,
        read_only: bool = False,
    ) -> None:
        self.entries = [dict(entry) for entry in (entries or [])]
        self.read_only = read_only
        self.added: list[list[str]] = []
        self.load_calls = 0

    def load_user_lexicon(self) -> list[dict[str, Any]]:
        self.load_calls += 1
        return [dict(entry) for entry in self.entries]

    def add_user_words(self, words: Any) -> None:
        values = list(words)
        self.added.append(values)
        if self.read_only:
            return
        index = {fold(entry["word"]): entry for entry in self.entries}
        for word in values:
            key = fold(word)
            if not key:
                continue
            if key in index:
                index[key]["count"] = int(index[key]["count"]) + 1
                index[key]["last_seen"] = 500
            else:
                entry = {"word": word, "count": 1, "last_seen": 500}
                self.entries.append(entry)
                index[key] = entry


def write_lines(path: Path, lines: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def build_predictor(
    tmp_path: Path,
    *,
    lexicon: dict[str, list[str]] | None = None,
    bigrams: dict[str, list[str]] | None = None,
    dictionaries: dict[str, list[str]] | None = None,
    lang: str = "en",
    max_suggestions: int = 4,
    commands: Any = None,
    keywords: dict[str, Any] | None = None,
    state_store: Any = _DEFAULT,
    create_dirs: bool = True,
) -> tuple[Predictor, Any]:
    lexicon_dir = tmp_path / "lexicon"
    dict_dir = tmp_path / "dict"
    if create_dirs:
        lexicon_dir.mkdir(parents=True, exist_ok=True)
        dict_dir.mkdir(parents=True, exist_ok=True)
    for code, words in (lexicon or {}).items():
        write_lines(lexicon_dir / f"{code}.txt", words)
    for code, lines in (bigrams or {}).items():
        write_lines(lexicon_dir / f"{code}.bigrams", lines)
    for code, lines in (dictionaries or {}).items():
        write_lines(dict_dir / f"{code}.txt", lines)
    store = FakeStateStore() if state_store is _DEFAULT else state_store
    if keywords is None:
        keywords = {"release_tags": ["USA", "Europe", "Japan", "World", "Rev", "Beta"]}
    predictor = Predictor(
        lexicon_dir,
        dict_dir,
        store,
        keywords,
        lang,
        max_suggestions=max_suggestions,
        commands=commands,
        clock=lambda: 0.0,
    )
    return predictor, store


def load_commands_data() -> list[dict[str, Any]]:
    payload = json.loads((DATA_DIR / "commands.json").read_text(encoding="utf-8"))
    return payload["commands"]


def test_suggestion_is_frozen_and_validates_kind() -> None:
    suggestion = Suggestion(text="Mario", insert="Mario", kind="prefix")
    assert suggestion.text == "Mario"
    assert suggestion.insert == "Mario"
    assert suggestion.kind == "prefix"
    with pytest.raises(dataclasses.FrozenInstanceError):
        suggestion.text = "Luigi"  # type: ignore[misc]
    with pytest.raises(ValueError):
        Suggestion(text="x", insert="x", kind="unknown")


def test_prefix_folding_inserts_accented_canonical_form(tmp_path: Path) -> None:
    predictor, _store = build_predictor(
        tmp_path,
        lexicon={"es": ["canción", "camión", "corazón", "niño", "jardín"]},
        lang="es",
    )
    result = predictor.suggest("canci", 5)
    assert result == [Suggestion(text="canción", insert="canción", kind="prefix")]
    assert predictor.suggest("CANCI", 5)[0].insert == "canción"
    assert predictor.suggest("nino", 4)[0].insert == "niño"
    assert predictor.suggest("jardin", 6)[0].insert == "jardín"
    assert predictor.accept(result[0], "canci", 5) == ("canción", 7)

    en_predictor, _ = build_predictor(
        tmp_path / "en_case",
        lexicon={"en": ["Mario", "Metroid", "Mega"]},
        lang="en",
    )
    assert en_predictor.suggest("mar", 3)[0] == Suggestion(
        text="Mario", insert="Mario", kind="prefix"
    )


def test_priority_learned_domain_frequency_and_dedupe(tmp_path: Path) -> None:
    store = FakeStateStore(
        [
            {"word": "Zeta", "count": 5, "last_seen": 10},
            {"word": "Zelda", "count": 4, "last_seen": 11},
        ]
    )
    predictor, _ = build_predictor(
        tmp_path,
        lexicon={"en": ["Zulu", "Zebra", "Zelda"]},
        dictionaries={"en": ["zulu 1000", "zebra 900", "zulu 2000", "zoe 500"]},
        state_store=store,
    )
    suggestions = predictor.suggest("z", 1, limit=10)
    assert [item.insert for item in suggestions] == [
        "Zeta",
        "Zelda",
        "Zulu",
        "Zebra",
        "zoe",
    ]
    assert all(item.kind == "prefix" for item in suggestions)
    assert len({fold(item.insert) for item in suggestions}) == len(suggestions)
    assert [item.insert for item in predictor.suggest("z", 1, limit=2)] == [
        "Zeta",
        "Zelda",
    ]
    assert [item.insert for item in predictor.suggest("z", 1, limit=1)] == ["Zeta"]
    assert predictor.suggest("z", 1, limit=0) == []


def test_domain_file_order_and_frequency_tie_determinism(tmp_path: Path) -> None:
    predictor, _ = build_predictor(
        tmp_path, lexicon={"en": ["Zulu", "Zebra", "Zeta"]}
    )
    assert [item.insert for item in predictor.suggest("z", 1, limit=5)] == [
        "Zulu",
        "Zebra",
        "Zeta",
    ]

    first, _ = build_predictor(
        tmp_path / "freq_a",
        dictionaries={"en": ["zeta 5", "zebra 5", "zulu 5", "zoe 5"]},
    )
    second, _ = build_predictor(
        tmp_path / "freq_b",
        dictionaries={"en": ["zoe 5", "zulu 5", "zebra 5", "zeta 5"]},
    )
    expected = ["zebra", "zeta", "zoe", "zulu"]
    assert [item.insert for item in first.suggest("z", 1, limit=4)] == expected
    assert [item.insert for item in second.suggest("z", 1, limit=4)] == expected
    assert [item.insert for item in first.suggest("z", 1, limit=4)] == expected


def test_next_word_bigrams_ordering_accept_and_first_char(tmp_path: Path) -> None:
    predictor, _ = build_predictor(
        tmp_path,
        bigrams={
            "en": [
                "super mario 120",
                "super metroid 80",
                "super zelda 40",
                "mario world 100",
            ]
        },
        max_suggestions=4,
    )
    suggestions = predictor.suggest("super ", 6)
    assert [item.insert for item in suggestions] == ["mario", "metroid", "zelda"]
    assert all(item.kind == "next_word" for item in suggestions)
    assert [item.insert for item in predictor.suggest("super ", 6, limit=2)] == [
        "mario",
        "metroid",
    ]
    assert predictor.accept(suggestions[0], "super ", 6) == ("super mario ", 12)

    first_char = predictor.suggest("super m", 7)
    assert [item.insert for item in first_char] == ["mario", "metroid"]
    assert predictor.accept(first_char[0], "super m", 7) == ("super mario ", 12)
    assert predictor.accept(first_char[0], "super m x", 7) == ("super mario x", 12)
    assert predictor.suggest("super q", 7) == []
    assert predictor.suggest("super ma", 8) == []


def test_bigram_loader_filters_invalid_lines_and_dedupes(tmp_path: Path) -> None:
    predictor, _ = build_predictor(
        tmp_path,
        bigrams={
            "en": [
                "super mario 0",
                "super mario -5",
                "super mario nope",
                "super mario 10 extra",
                "bad1 word 10",
                "super mario 50",
                "super mario 90",
                "super luigi 60",
            ]
        },
    )
    result = predictor.suggest("super ", 6)
    assert [(item.insert, item.kind) for item in result] == [
        ("mario", "next_word"),
        ("luigi", "next_word"),
    ]


def test_commands_from_data_aliases_and_accept(tmp_path: Path) -> None:
    commands = load_commands_data()
    predictor, _ = build_predictor(
        tmp_path,
        lexicon={"en": ["download"]},
        commands=commands,
        max_suggestions=10,
    )
    names = [item["name"] for item in commands]
    assert len(names) == 8
    all_suggestions = predictor.complete_command("/", limit=50)
    assert [item.insert for item in all_suggestions] == names
    assert all(item.kind == "command" for item in all_suggestions)
    assert all(item.text == item.insert for item in all_suggestions)

    for item in commands:
        name = item["name"]
        exact = predictor.complete_command(name, limit=50)
        assert any(suggestion.insert == name for suggestion in exact)
        by_prefix = predictor.complete_command(name[:2], limit=50)
        assert any(suggestion.insert == name for suggestion in by_prefix)
        by_uppercase = predictor.complete_command(name[:3].upper(), limit=50)
        assert any(suggestion.insert == name for suggestion in by_uppercase)
        for alias in item["aliases"]:
            by_alias = predictor.complete_command(alias, limit=50)
            assert any(suggestion.insert == name for suggestion in by_alias)

    inline = predictor.suggest("/", 1)
    assert [item.insert for item in inline] == names
    default_predictor, _ = build_predictor(
        tmp_path / "default_limit", commands=commands
    )
    assert [item.insert for item in default_predictor.suggest("/", 1)] == names[:4]
    indented = "  " + names[0][:2]
    assert any(
        item.insert == names[0]
        for item in predictor.suggest(indented, len(indented))
    )
    spaced_line = names[0] + " extra"
    assert predictor.suggest(spaced_line, len(spaced_line)) == []
    assert predictor.accept(all_suggestions[0], "old text", 3) == (
        names[0],
        len(names[0]),
    )

    source = (Path(__file__).resolve().parent.parent / "ui" / "predictor.py").read_text(
        encoding="utf-8"
    )
    for item in commands:
        for token in [item["name"], *item["aliases"]]:
            assert token not in source, token


def test_commands_accept_command_objects_and_none(tmp_path: Path) -> None:
    commands = load_commands_data()
    objects = [
        Command(
            item["id"],
            item["name"],
            tuple(item["aliases"]),
            item["i18n_key"],
            item["usage_key"],
        )
        for item in commands
    ]
    commands_predictor, _ = build_predictor(
        tmp_path / "objects", commands=objects, max_suggestions=10
    )
    first = commands[0]
    assert commands_predictor.complete_command(first["name"], limit=50)[0] == Suggestion(
        text=first["name"], insert=first["name"], kind="command"
    )
    with_namespaces, _ = build_predictor(
        tmp_path / "namespaces",
        commands=[
            types.SimpleNamespace(name=item["name"], aliases=item["aliases"])
            for item in commands
        ],
        max_suggestions=10,
    )
    assert [
        item.insert for item in with_namespaces.complete_command("/", limit=50)
    ] == [item["name"] for item in commands]
    none_predictor, _ = build_predictor(tmp_path / "none", commands=None)
    assert none_predictor.complete_command("/", limit=50) == []
    assert none_predictor.complete_command("", limit=50) == []


def test_learned_lexicon_is_neutral_and_learn_from_title(tmp_path: Path) -> None:
    store = FakeStateStore([{"word": "Mario", "count": 3, "last_seen": 10}])
    predictor, _ = build_predictor(
        tmp_path,
        lexicon={"en": ["download"], "es": ["descargar"]},
        lang="en",
        state_store=store,
    )
    assert [item.insert for item in predictor.suggest("mar", 3)] == ["Mario"]
    predictor.set_language("es")
    assert [item.insert for item in predictor.suggest("mar", 3)] == ["Mario"]

    fresh_store = FakeStateStore()
    fresh, _ = build_predictor(
        tmp_path / "learn",
        state_store=fresh_store,
        keywords={"release_tags": ["USA", "World", "Rev", "En,Fr,De", "Beta"]},
    )
    tokens = fresh.learn_from_title(
        "USA World Rev En Fr De Super Mario 1234 ab a "
        + "z" * 30
        + " Café! Mario"
    )
    assert tokens == ["Super", "Mario", "ab", "Café", "Mario"]
    assert fresh_store.added == [tokens]
    assert fresh_store.load_calls == 2
    assert "Super" in [item.insert for item in fresh.suggest("sup", 3)]
    assert fresh.learn_from_title("USA World Rev") == []

    many = " ".join(f"word{chr(ord('a') + index)}" for index in range(25))
    cap_store = FakeStateStore()
    capped, _ = build_predictor(tmp_path / "cap", state_store=cap_store)
    added = capped.learn_from_title(many)
    assert len(added) == 20
    assert cap_store.added == [added]


def test_learn_from_title_skips_none_and_read_only(tmp_path: Path) -> None:
    none_predictor, _ = build_predictor(
        tmp_path / "none_state", state_store=None
    )
    assert none_predictor.learn_from_title("Super Mario") == []
    assert list((tmp_path / "none_state").rglob("*.json")) == []

    read_only_store = FakeStateStore([], read_only=True)
    read_only_predictor, _ = build_predictor(
        tmp_path / "read_only", state_store=read_only_store
    )
    assert read_only_predictor.learn_from_title("Super Mario") == []
    assert read_only_store.added == []
    assert read_only_store.load_calls == 1

    state_dir = tmp_path / "real_state"
    writable = StateStore(state_dir)
    keywords = json.loads((DATA_DIR / "keywords.json").read_text(encoding="utf-8"))
    real_predictor = Predictor(
        tmp_path / "real_lexicon",
        tmp_path / "real_dict",
        writable,
        keywords,
        "en",
        commands=[],
    )
    learned = real_predictor.learn_from_title("Super Mario World")
    assert "Super" in learned
    assert "Mario" in learned
    assert "World" not in learned
    assert (state_dir / "user_lexicon.json").is_file()
    assert [item.insert for item in real_predictor.suggest("sup", 3)] == ["Super"]

    frozen = StateStore(state_dir, read_only=True)
    before = (state_dir / "user_lexicon.json").read_bytes()
    frozen_predictor = Predictor(
        tmp_path / "real_lexicon",
        tmp_path / "real_dict",
        frozen,
        keywords,
        "en",
        commands=[],
    )
    assert frozen_predictor.learn_from_title("Zelda") == []
    assert (state_dir / "user_lexicon.json").read_bytes() == before
    assert [item.insert for item in frozen_predictor.suggest("sup", 3)] == ["Super"]


def test_missing_dictionary_still_works(tmp_path: Path) -> None:
    predictor, _ = build_predictor(
        tmp_path,
        lexicon={"en": ["download", "game"]},
        bigrams={"en": ["download game 50"]},
        commands=load_commands_data(),
    )
    assert [item.insert for item in predictor.suggest("do", 2)] == ["download"]
    first_command = load_commands_data()[0]["name"]
    assert predictor.complete_command("/", limit=1)[0].insert == first_command
    assert [item.insert for item in predictor.suggest("download ", 9)] == ["game"]


def test_missing_domain_lexicon_logs_warning_and_uses_frequency(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    predictor, _ = build_predictor(
        tmp_path,
        lexicon={},
        dictionaries={"en": ["download 50", "dragon 20"]},
    )
    with caplog.at_level(logging.WARNING):
        result = predictor.suggest("d", 1, limit=5)
    assert [item.insert for item in result] == ["download", "dragon"]
    warnings = [record.getMessage() for record in caplog.records]
    assert any("Domain lexicon missing" in message for message in warnings)


def test_language_cache_is_lazy_and_evicts_least_recently_used(
    tmp_path: Path,
) -> None:
    predictor, _ = build_predictor(
        tmp_path,
        lexicon={
            "en": ["alpha"],
            "es": ["beta"],
            "de": ["gamma"],
        },
    )
    assert predictor.loaded_languages == ()
    assert predictor.suggest("", 0) == []
    assert predictor.loaded_languages == ()
    assert [item.insert for item in predictor.suggest("al", 2)] == ["alpha"]
    assert predictor.loaded_languages == ("en",)

    predictor.set_language("es")
    assert predictor.loaded_languages == ("en",)
    assert [item.insert for item in predictor.suggest("be", 2)] == ["beta"]
    assert predictor.loaded_languages == ("en", "es")

    predictor.set_language("de")
    assert [item.insert for item in predictor.suggest("ga", 2)] == ["gamma"]
    assert predictor.loaded_languages == ("es", "de")

    predictor.set_language("es")
    assert [item.insert for item in predictor.suggest("be", 2)] == ["beta"]
    assert predictor.loaded_languages == ("de", "es")

    predictor.set_language("en")
    assert [item.insert for item in predictor.suggest("al", 2)] == ["alpha"]
    assert predictor.loaded_languages == ("es", "en")


def test_only_active_language_file_is_read(tmp_path: Path) -> None:
    lexicon_dir = tmp_path / "lexicon"
    dict_dir = tmp_path / "dict"
    lexicon_dir.mkdir()
    dict_dir.mkdir()
    write_lines(lexicon_dir / "en.txt", ["alpha"])
    (lexicon_dir / "es.txt").write_bytes(b"\xff\xfe broken")
    predictor = Predictor(
        lexicon_dir, dict_dir, FakeStateStore(), {}, "en", commands=[]
    )
    assert [item.insert for item in predictor.suggest("al", 2)] == ["alpha"]
    assert predictor.loaded_languages == ("en",)
    predictor.set_language("es")
    assert predictor.suggest("al", 2) == []
    assert predictor.loaded_languages == ("en", "es")


def test_load_frequency_list_filters_and_matches_naive_search(
    tmp_path: Path,
) -> None:
    raw_lines = [
        "alpha 5",
        "alps 10",
        "alpine 20",
        "alto 7",
        "beta 30",
        "álbum 15",
        "album 3",
        "zeta 2",
        "alpha 9",
        "ALPHA 100",
        "alp'ha 50",
        "123 40",
        "g" * 25 + " 30",
        "gamma -3",
        "delta",
        "omega 12x",
        "ñandú 4",
    ]
    dict_dir = tmp_path / "dict"
    dict_dir.mkdir()
    write_lines(dict_dir / "en.txt", raw_lines)
    predictor = Predictor(
        tmp_path / "lexicon", dict_dir, FakeStateStore(), {}, "en", commands=[]
    )
    entries = predictor.load_frequency_list(dict_dir / "en.txt")
    assert entries == [
        ("album", "álbum", 15),
        ("alpha", "alpha", 9),
        ("alpine", "alpine", 20),
        ("alps", "alps", 10),
        ("alto", "alto", 7),
        ("beta", "beta", 30),
        ("nandu", "ñandú", 4),
        ("zeta", "zeta", 2),
    ]
    assert predictor.load_frequency_list(tmp_path / "missing.txt") == []

    for prefix in ["a", "al", "alp", "alpi", "b", "z", "n", "nan", "q"]:
        for limit in [1, 2, 3, 10]:
            naive_candidates = [
                item for item in entries if item[0].startswith(prefix)
            ]
            naive = [
                item[1]
                for item in sorted(
                    naive_candidates,
                    key=lambda item: (-item[2], item[0], item[1]),
                )[:limit]
            ]
            actual = [
                item.insert
                for item in predictor.suggest(prefix, len(prefix), limit=limit)
            ]
            assert actual == naive, (prefix, limit)


def test_accept_prefix_and_cursor_cases(tmp_path: Path) -> None:
    predictor, _ = build_predictor(
        tmp_path, lexicon={"en": ["Mario", "Metroid", "Zelda"]}
    )
    suggestion = predictor.suggest("play mar", 8)[0]
    assert suggestion == Suggestion(text="Mario", insert="Mario", kind="prefix")
    assert predictor.accept(suggestion, "play mar now", 8) == (
        "play Mario now",
        10,
    )
    assert predictor.accept(suggestion, "play mar", 999) == ("play Mario", 10)
    with pytest.raises(ValueError):
        predictor.accept(
            types.SimpleNamespace(kind="bogus", insert="x"), "text", 2
        )


def test_duplicate_folded_forms_are_deduplicated(tmp_path: Path) -> None:
    store = FakeStateStore([{"word": "CAFE", "count": 9, "last_seen": 1}])
    predictor, _ = build_predictor(
        tmp_path,
        lexicon={"en": ["Café", "cafe"]},
        dictionaries={"en": ["café 100", "cafe 50"]},
        state_store=store,
    )
    result = predictor.suggest("caf", 3, limit=10)
    assert [(item.insert, item.kind) for item in result] == [("CAFE", "prefix")]
    assert len(result) == 1


def test_suggest_handles_clamped_cursor_and_limits(tmp_path: Path) -> None:
    predictor, _ = build_predictor(
        tmp_path,
        lexicon={"en": ["Mario"]},
        max_suggestions=1,
    )
    assert predictor.suggest("", 0) == []
    assert predictor.suggest("   ", 2) == []
    assert predictor.suggest(None, 0) == []  # type: ignore[arg-type]
    assert [item.insert for item in predictor.suggest("mar", 999)] == ["Mario"]
    assert predictor.suggest("mar", -5) == []
    assert predictor.suggest("mar", 3, limit=-1) == []
    zero, _ = build_predictor(
        tmp_path / "zero", lexicon={"en": ["Mario"]}, max_suggestions=0
    )
    assert zero.suggest("mar", 3) == []


def test_lexicon_and_bigram_data_files_are_valid() -> None:
    en_words = [
        line.strip()
        for line in (LEXICON_DIR / "en.txt").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    es_words = [
        line.strip()
        for line in (LEXICON_DIR / "es.txt").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert 300 <= len(en_words) <= 500
    assert len(en_words) == len(set(en_words))
    assert all(word.isascii() and word.isalpha() and word.islower() for word in en_words)
    assert 300 <= len(es_words) <= 500
    assert len(es_words) == len(set(es_words))
    assert all(word.isalpha() for word in es_words)
    assert any(not word.isascii() for word in es_words)
    assert sum(1 for word in es_words if not word.isascii()) >= 20

    for name in ("en.bigrams", "es.bigrams"):
        lines = [
            line.strip()
            for line in (LEXICON_DIR / name)
            .read_text(encoding="utf-8")
            .splitlines()
            if line.strip()
        ]
        assert 150 <= len(lines) <= 300, name
        pairs = []
        for line in lines:
            fields = line.split()
            assert len(fields) == 3, line
            assert fields[0].isalpha() and fields[1].isalpha(), line
            assert fields[2].isdigit() and int(fields[2]) > 0, line
            pairs.append((fields[0], fields[1]))
        assert len(pairs) == len(set(pairs)), name
        if name == "en.bigrams":
            assert all(line.isascii() for line in lines)

    readme = (LEXICON_DIR / "README.md").read_text(encoding="utf-8")
    assert "CC0-1.0" in readme
    assert "CC-BY-SA 4.0" in readme
    assert "en.bigrams" in readme and "es.bigrams" in readme


def test_real_lexicon_works_without_dictionary(tmp_path: Path) -> None:
    predictor = Predictor(
        LEXICON_DIR,
        tmp_path / "missing_dict",
        FakeStateStore(),
        json.loads((DATA_DIR / "keywords.json").read_text(encoding="utf-8")),
        "en",
        commands=load_commands_data(),
    )
    en_words = [
        line.strip()
        for line in (LEXICON_DIR / "en.txt").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    sample = en_words[0]
    result = predictor.suggest(sample[:4], 4, limit=50)
    assert any(item.insert == sample for item in result)

    es_words = [
        line.strip()
        for line in (LEXICON_DIR / "es.txt").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    accented = next(word for word in es_words if fold(word) != word)
    predictor.set_language("es")
    prefix = fold(accented)[:4]
    result = predictor.suggest(prefix, len(prefix), limit=100)
    assert any(item.insert == accented for item in result)
    assert any(item.kind == "next_word" for item in predictor.suggest("super ", 6))


# Dictionary fetch script -------------------------------------------------


def make_source_bytes(lines: list[str]) -> bytes:
    return ("\n".join(lines) + "\n").encode("utf-8")


def make_repeated_source(word: str, line_count: int = 50000) -> bytes:
    return make_source_bytes([f"{word} 1"] * line_count)


def test_fetch_dicts_constants_and_source_urls() -> None:
    assert fetch_dicts.COMMIT == "525f9b560de45753a5ea01069454e72e9aa541c6"
    assert fetch_dicts.EXPECTED_SHA256 == {
        "en": "5351ff405b1126ef555791dd4d9798a48e3e9a501a9fc481a9da957752cfb458",
        "es": "dcff3ad4316192f4dc4ff7d26e637c6ff314ef1ca0f3f720c5649018a71056c0",
    }
    url = fetch_dicts.source_url("en")
    assert url.startswith("https://raw.githubusercontent.com/hermitdave/FrequencyWords/")
    assert fetch_dicts.COMMIT in url
    assert url.endswith("/content/2018/en/en_50k.txt")
    assert fetch_dicts.source_url("es").endswith("/content/2018/es/es_50k.txt")


def test_fetch_dicts_fixture_filters_dedupes_and_writes_notice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    special = [
        "alpha 5",
        "Alpha 99",
        "beta's 50",
        "gamma1 20",
        "12345 99",
        "delta 0",
        "epsilon 10",
        "epsilon 30",
        "café 10",
        "cafe 25",
    ]
    raw = make_source_bytes(
        special + [f"omega {index}" for index in range(49990)]
    )
    assert len([line for line in raw.decode("utf-8").splitlines() if line.strip()]) == 50000
    digest = hashlib.sha256(raw).hexdigest()
    monkeypatch.setitem(fetch_dicts.EXPECTED_SHA256, "en", digest)
    fixture = tmp_path / "raw_en_50k.txt"
    fixture.write_bytes(raw)
    out_dir = tmp_path / "out"

    code = fetch_dicts.main(
        ["--lang", "en", "--out", str(out_dir), "--fixture", str(fixture)]
    )
    assert code == 0
    output_text = (out_dir / "en.txt").read_text(encoding="utf-8")
    assert output_text.splitlines() == [
        "alpha 5",
        "delta 0",
        "epsilon 30",
        "cafe 25",
        "omega 49989",
    ]
    notice = (out_dir / "NOTICE.md").read_text(encoding="utf-8")
    assert fetch_dicts.COMMIT in notice
    assert "hermitdave" in notice
    assert "CC-BY-SA 4.0" in notice
    assert fetch_dicts.source_url("en") in notice
    assert digest in notice
    assert "5 entries from 50000 source lines" in notice
    assert not list(out_dir.glob("*.part"))
    assert not list(out_dir.glob(".*"))
    captured = capsys.readouterr()
    assert "wrote en.txt (5 entries)" in captured.out


def test_fetch_dicts_fake_downloader_for_both_languages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    en_raw = make_source_bytes(["alpha 5"] * 50000)
    es_raw = make_source_bytes(["beta 7"] * 50000)
    en_hash = hashlib.sha256(en_raw).hexdigest()
    es_hash = hashlib.sha256(es_raw).hexdigest()
    monkeypatch.setattr(
        fetch_dicts,
        "EXPECTED_SHA256",
        {"en": en_hash, "es": es_hash},
    )
    calls: list[str] = []

    def fake_fetch(url: str) -> bytes:
        calls.append(url)
        if "/en/" in url:
            return en_raw
        if "/es/" in url:
            return es_raw
        raise AssertionError(url)

    out_dir = tmp_path / "out"
    code = fetch_dicts.main(
        ["--lang", "all", "--out", str(out_dir)], fetch=fake_fetch
    )
    assert code == 0
    assert calls == [fetch_dicts.source_url("en"), fetch_dicts.source_url("es")]
    assert (out_dir / "en.txt").read_text(encoding="utf-8") == "alpha 5\n"
    assert (out_dir / "es.txt").read_text(encoding="utf-8") == "beta 7\n"
    notice = (out_dir / "NOTICE.md").read_text(encoding="utf-8")
    assert en_hash in notice and es_hash in notice
    assert "1 entries from 50000 source lines" in notice
    assert not list(out_dir.glob("*.part"))


def test_fetch_dicts_bad_hash_fails_cleanly_and_preserves_existing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    raw = make_repeated_source("alpha")
    monkeypatch.setitem(fetch_dicts.EXPECTED_SHA256, "en", "0" * 64)
    fixture = tmp_path / "en_50k.txt"
    fixture.write_bytes(raw)
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    (out_dir / "en.txt").write_text("sentinel\n", encoding="utf-8")
    code = fetch_dicts.main(
        ["--lang", "en", "--out", str(out_dir), "--fixture", str(fixture)]
    )
    assert code == 1
    err = capsys.readouterr().err
    assert "SHA256 mismatch" in err
    assert "en" in err
    assert (out_dir / "en.txt").read_text(encoding="utf-8") == "sentinel\n"
    assert not (out_dir / "NOTICE.md").exists()
    assert not list(out_dir.glob("*.part"))
    assert sorted(path.name for path in out_dir.iterdir()) == ["en.txt"]

    fresh = tmp_path / "fresh"
    assert fetch_dicts.main(
        ["--lang", "en", "--out", str(fresh), "--fixture", str(fixture)]
    ) == 1
    assert not fresh.exists()


@pytest.mark.parametrize(
    "case",
    ["line_count", "two_fields", "frequency", "bad_utf8"],
)
def test_fetch_dicts_validation_errors_leave_no_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    case: str,
) -> None:
    if case == "line_count":
        raw = make_source_bytes(["alpha 1"] * 49999)
        expected_message = "non-empty lines"
    elif case == "two_fields":
        lines = ["alpha 1"] * 49999 + ["broken"]
        raw = make_source_bytes(lines)
        expected_message = "two fields"
    elif case == "frequency":
        lines = ["alpha 1"] * 49999 + ["alpha nope"]
        raw = make_source_bytes(lines)
        expected_message = "invalid frequency"
    else:
        raw = b"\xff\xfe" + make_source_bytes(["alpha 1"] * 49999)
        expected_message = "invalid UTF-8"
    digest = hashlib.sha256(raw).hexdigest()
    monkeypatch.setitem(fetch_dicts.EXPECTED_SHA256, "en", digest)
    fixture = tmp_path / "raw_en_50k.txt"
    fixture.write_bytes(raw)
    out_dir = tmp_path / "out"
    code = fetch_dicts.main(
        ["--lang", "en", "--out", str(out_dir), "--fixture", str(fixture)]
    )
    assert code == 1
    err = capsys.readouterr().err
    assert "error:" in err
    assert expected_message in err
    assert not out_dir.exists() or not list(out_dir.iterdir())


def test_fetch_dicts_download_failure_and_fixture_errors_are_clear(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def failing_fetch(url: str) -> bytes:
        raise OSError("offline test")

    out_dir = tmp_path / "out"
    code = fetch_dicts.main(
        ["--lang", "en", "--out", str(out_dir)], fetch=failing_fetch
    )
    assert code == 1
    err = capsys.readouterr().err
    assert "failed to download" in err
    assert "en" in err
    assert "OSError" in err
    assert not out_dir.exists()

    wrong_type = fetch_dicts.main(
        ["--lang", "en", "--out", str(out_dir)],
        fetch=lambda url: "not bytes",  # type: ignore[arg-type,return-value]
    )
    assert wrong_type == 1
    assert "did not return bytes" in capsys.readouterr().err

    missing = fetch_dicts.main(
        [
            "--lang",
            "en",
            "--out",
            str(out_dir),
            "--fixture",
            str(tmp_path / "missing.txt"),
        ]
    )
    assert missing == 1
    assert "cannot read fixture" in capsys.readouterr().err

    both_fixture = fetch_dicts.main(
        [
            "--lang",
            "all",
            "--out",
            str(out_dir),
            "--fixture",
            str(tmp_path / "missing.txt"),
        ]
    )
    assert both_fixture == 1
    assert "fixture" in capsys.readouterr().err
    assert not out_dir.exists()

    with pytest.raises(fetch_dicts.FetchDictsError):
        fetch_dicts.download_source("http://example.invalid/list.txt")


def test_fetch_dicts_fixture_infers_language_and_process_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = make_source_bytes(["café 30", "cafe 20", "ALPHA 5"] + ["omega 3"] * 49997)
    digest = hashlib.sha256(raw).hexdigest()
    monkeypatch.setitem(fetch_dicts.EXPECTED_SHA256, "en", digest)
    entries, actual_digest = fetch_dicts.process_source(raw, "en")
    assert actual_digest == digest
    assert entries == [("café", 30), ("omega", 3)]
    assert fetch_dicts.render_entries(entries) == "café 30\nomega 3\n"
    fixture = tmp_path / "fw_en_50k.txt"
    fixture.write_bytes(raw)
    out_dir = tmp_path / "out"
    assert fetch_dicts.main(["--out", str(out_dir), "--fixture", str(fixture)]) == 0
    assert (out_dir / "en.txt").read_text(encoding="utf-8") == "café 30\nomega 3\n"
