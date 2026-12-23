"""Tests for ClrMamePro DAT parsing, indexing, catalog and cache store."""

from __future__ import annotations

import ast
import json
import sys
import time
from pathlib import Path
from urllib.parse import quote

import pytest

from tools.dats import (
    DatError,
    DatGame,
    DatIndex,
    DatRom,
    DatStore,
    base_title,
    build_index,
    library_title_key,
    parse_dat,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CATALOG_PATH = PROJECT_ROOT / "data" / "dats.json"
PINNED_REF = "2e90a30e1d9c97d254d4a8cf1a73c0c92a33c6d8"
SOURCE_BASE = "https://raw.githubusercontent.com/libretro/libretro-database/"

PARSER_DAT = (
    "// leading comment\n"
    "clrmamepro (\n"
    '    name "Header"\n'
    ")\n"
    "game (\n"
    '    name "Game \\"Quoted\\" (Beta) (USA)" // trailing comment\n'
    '    region "USA"\n'
    '    serial "ABC-123"\n'
    '    disk ( name "ignored nested block" )\n'
    '    rom ( name "Game (Track 1).bin" size 1024 crc a1b2 md5 AbCd sha1 0f0f )\n'
    '    rom ( name "Game (Track 2).bin" size 2048 crc 00ff )\n'
    ")\n"
)

SAMPLE_DAT = (
    "clrmamepro (\n"
    '    name "Sample Header (Test)"\n'
    '    description "Header ignored"\n'
    ")\n"
    "game (\n"
    '    name "Street Fighter II (USA)"\n'
    '    region "USA"\n'
    '    serial "SNS-XYZ"\n'
    '    rom ( name "Street Fighter II (USA).sfc" size 2097152 crc a1b2c3d4 '
    "md5 aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa "
    "sha1 aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa )\n"
    ")\n"
    "game (\n"
    '    name "Street Fighter II (Europe)"\n'
    '    region "Europe"\n'
    '    rom ( name "Street Fighter II (Europe).sfc" size 2097152 crc b2c3d4e5 '
    "md5 bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb "
    "sha1 bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb )\n"
    ")\n"
    "game (\n"
    '    name "Street Fighter II Turbo (USA)"\n'
    '    region "USA"\n'
    '    rom ( name "Street Fighter II Turbo (USA).sfc" size 2097152 crc c3d4e5f6 '
    "md5 cccccccccccccccccccccccccccccccc "
    "sha1 cccccccccccccccccccccccccccccccccccccccc )\n"
    ")\n"
    "game (\n"
    '    name "The Legend of Zelda - A Link to the Past (USA)"\n'
    '    region "USA"\n'
    '    rom ( name "Legend of Zelda, The - A Link to the Past (USA).sfc" '
    "size 1048576 crc d4e5f6a7 "
    "md5 dddddddddddddddddddddddddddddddd "
    "sha1 dddddddddddddddddddddddddddddddddddddddd )\n"
    ")\n"
    "game (\n"
    '    name "Pok\u00e9mon Red Version (USA)"\n'
    '    region "USA"\n'
    '    rom ( name "Pok\u00e9mon Red Version (USA).gb" size 524288 crc e5f6a7b8 '
    "md5 eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee "
    "sha1 eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee )\n"
    ")\n"
    "game (\n"
    '    name "Game & Watch (USA)"\n'
    '    region "USA"\n'
    '    rom ( name "Game & Watch (USA).gb" size 32768 crc f6a7b8c9 '
    "md5 ffffffffffffffffffffffffffffffff "
    "sha1 ffffffffffffffffffffffffffffffffffffffff )\n"
    ")\n"
    "game (\n"
    '    name "Multi Disc (USA)"\n'
    '    region "USA"\n'
    '    rom ( name "Multi Disc (USA) (Disc 1).bin" size 1024 crc 11111111 )\n'
    '    rom ( name "Multi Disc (USA) (Disc 2).bin" size 1024 crc 22222222 )\n'
    ")\n"
    "game (\n"
    '    name "Bad Rom (USA)"\n'
    '    region "USA"\n'
    '    rom ( name "bad:name?.sfc" size 64 crc 33333333 )\n'
    ")\n"
)

VALID_DAT = (
    b'clrmamepro (\n    name "Cache Header"\n)\n'
    b'game (\n'
    b'    name "Cache Test (USA)"\n'
    b'    region "USA"\n'
    b'    rom ( name "Cache Test (USA).gb" size 1024 crc 12345678 '
    b"md5 0123456789abcdef0123456789abcdef "
    b"sha1 0123456789abcdef0123456789abcdef01234567 )\n"
    b")\n"
)


class _Clock:
    def __init__(self, value: float) -> None:
        self.value = float(value)

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += float(seconds)


def test_parser_handles_escapes_parentheses_comments_and_multiple_roms() -> None:
    games = parse_dat(PARSER_DAT)
    assert len(games) == 1
    game = games[0]
    assert game.name == 'Game "Quoted" (Beta) (USA)'
    assert game.region == "USA"
    assert game.serial == "ABC-123"
    assert len(game.roms) == 2
    first, second = game.roms
    assert first == DatRom(
        name="Game (Track 1).bin",
        size=1024,
        crc="A1B2",
        md5="ABCD",
        sha1="0F0F",
    )
    assert second == DatRom(
        name="Game (Track 2).bin",
        size=2048,
        crc="00FF",
        md5=None,
        sha1=None,
    )


def test_parser_accepts_crlf_and_returns_immutable_dataclasses() -> None:
    assert parse_dat(PARSER_DAT.replace("\n", "\r\n")) == parse_dat(PARSER_DAT)
    assert parse_dat("") == ()
    assert parse_dat("// comment only\n") == ()
    game = parse_dat(PARSER_DAT)[0]
    with pytest.raises(Exception):
        game.name = "changed"  # type: ignore[misc]
    rom = game.roms[0]
    with pytest.raises(Exception):
        rom.crc = "0000"  # type: ignore[misc]


@pytest.mark.parametrize(
    "source",
    [
        'game ( name "unterminated )',
        'game ( name "" )',
        'game ( name "bad\nname" )',
        'game ( name "x" rom ( name "x.bin" )',
        'game ( name "x" ) )',
        "game ( name )",
        'game name "x"',
        'game ( name "x" rom ( name "x.bin" size ) )',
        'game ( name "x" rom ( name "x.bin" )',
        ")",
        'game ( name "x" // )',
    ],
)
def test_parser_rejects_malformed_input(source: str) -> None:
    with pytest.raises(DatError):
        parse_dat(source)


def test_title_matching_normalizes_romans_accents_ampersands_and_the() -> None:
    index = build_index(parse_dat(SAMPLE_DAT))
    matches = index.match_title("Street Fighter 2")
    assert [game.name for game in matches] == [
        "Street Fighter II (Europe)",
        "Street Fighter II (USA)",
        "Street Fighter II Turbo (USA)",
    ]
    assert index.match_title("Street Fighter 2", limit=1)[0].name.startswith(
        "Street Fighter II"
    )
    assert index.match_title("Street Fighter 2", limit=0) == []
    assert index.match_title("   ") == []
    assert index.match_title("Sonic") == []

    zelda = index.match_title("Zelda Link to the Past")
    assert zelda and zelda[0].name == (
        "The Legend of Zelda - A Link to the Past (USA)"
    )
    assert index.match_title("The Legend of Zelda")[0].name == (
        "The Legend of Zelda - A Link to the Past (USA)"
    )
    assert index.match_title("Pokemon")[0].name == "Pok\u00e9mon Red Version (USA)"
    assert index.match_title("Game and Watch")[0].name == "Game & Watch (USA)"
    assert index.base_title("Street Fighter II (USA)") == "Street Fighter II"
    assert base_title("Game (USA) (Rev 1)") == "Game"
    assert DatIndex.base_title("Game (USA)") == "Game"


def test_title_suggestions_return_unique_base_titles() -> None:
    index = build_index(parse_dat(SAMPLE_DAT))
    assert index.title_suggestions("Street Fighter 2") == [
        "Street Fighter II",
        "Street Fighter II Turbo",
    ]
    assert index.title_suggestions("Street Fighter 2", limit=1) == [
        "Street Fighter II"
    ]
    assert index.title_suggestions("Street Fighter 2", limit=3) == [
        "Street Fighter II",
        "Street Fighter II Turbo",
    ]
    assert index.title_suggestions("") == []
    assert index.title_suggestions("Street Fighter 2", limit=0) == []


def test_hash_lookup_resolves_hashes_and_rejects_conflicts() -> None:
    index = build_index(parse_dat(SAMPLE_DAT))
    usa = next(
        game
        for game in index.match_title("Street Fighter 2")
        if game.name == "Street Fighter II (USA)"
    )
    europe = next(
        game
        for game in index.match_title("Street Fighter 2")
        if game.name == "Street Fighter II (Europe)"
    )
    md5 = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    sha1 = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    crc = "a1b2c3d4"

    assert index.lookup_hashes(md5=md5) is usa
    assert index.lookup_hashes(md5=md5.upper()) is usa
    assert index.lookup_hashes(sha1=sha1) is usa
    assert index.lookup_hashes(crc32=crc.lower()) is usa
    assert index.lookup_hashes(md5=md5, sha1=sha1, crc32=crc) is usa
    assert index.lookup_hashes(md5=md5, sha1="0" * 40) is usa
    assert index.lookup_hashes() is None
    assert index.lookup_hashes(md5="9" * 32) is None
    assert index.lookup_hashes(md5=md5, sha1="b" * 40) is None
    assert index.lookup_hashes(crc32=crc, sha1="b" * 40) is None
    assert index.lookup_hashes(md5=md5, crc32="b2c3d4e5") is None
    assert europe is not usa


def test_canonical_rom_name_only_single_rom_with_matching_extension() -> None:
    index = build_index(parse_dat(SAMPLE_DAT))
    usa = next(
        game
        for game in index.match_title("Street Fighter 2")
        if game.name == "Street Fighter II (USA)"
    )
    assert index.canonical_rom_name(usa, "sfc") == "Street Fighter II (USA).sfc"
    assert index.canonical_rom_name(usa, "SFC") == "Street Fighter II (USA).sfc"
    assert index.canonical_rom_name(usa, ".sfc") == "Street Fighter II (USA).sfc"
    assert index.canonical_rom_name(usa, "zip") is None
    assert index.canonical_rom_name(usa, "") is None

    multi = index.match_title("Multi Disc")[0]
    assert len(multi.roms) == 2
    assert index.canonical_rom_name(multi, "bin") is None

    bad = index.match_title("Bad Rom")[0]
    assert index.canonical_rom_name(bad, "sfc") == "bad_name_.sfc"

    no_roms = DatGame(name="Empty (USA)", roms=())
    assert index.canonical_rom_name(no_roms, "sfc") is None


def test_library_title_key_ignores_region_and_revision_but_keeps_disc() -> None:
    key = DatIndex.library_title_key
    assert key("Game (USA).sfc") == key("Game (Europe) (Rev 1).sfc")
    assert key("Game (USA) (Hack).sfc") == key("Game (Europe).sfc")
    assert key("Street Fighter II (USA).sfc") == key("Street Fighter 2 (Europe).sfc")
    assert key("Game & Watch (USA).gb") == key("Game and Watch (Europe).gb")
    assert key("Game (Disc 1) (USA).bin") == "game disc 1"
    assert key("Game (Disc 2) (USA).bin") == "game disc 2"
    assert key("Game (Disc 1) (USA).bin") != key("Game (Disc 2) (USA).bin")
    assert key("Game (Disk 1) (USA).bin") != key("Game (Disk 2) (USA).bin")
    assert key("Game (CD 1) (USA).bin") != key("Game (CD 2) (USA).bin")
    assert key("Game (Disc 1) (USA).bin") == key("Game (CD 1) (Europe).bin")
    assert key("Game (Disk 2) (USA).bin") == key("Game (Disc 2) (Europe).bin")
    assert key("Game (USA, Disc 1).bin") == "game disc 1"
    assert key("Game (Track 1).bin") != key("Game (Track 2).bin")
    assert key("Game (Disc 1) (Track 2).bin") == "game disc 1 track 2"
    assert library_title_key("Game (USA).sfc") == key("Game (USA).sfc")


def test_store_downloads_once_with_pinned_url_and_uses_cache(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    clock = _Clock(time.time())
    calls: list[str] = []

    def fetch(url: str) -> bytes:
        calls.append(url)
        return VALID_DAT

    store = DatStore(state_dir, fetch=fetch, clock=clock)
    index = store.get_index("gb")
    assert index is not None
    assert [game.name for game in index.games] == ["Cache Test (USA)"]

    catalog = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
    path = catalog["systems"]["gb"]["path"]
    expected_url = (
        SOURCE_BASE + quote(PINNED_REF) + "/" + quote(path, safe="/")
    )
    assert calls == [expected_url]

    cache_path = state_dir / "dats" / "gb.dat"
    assert cache_path.is_file()
    assert not cache_path.is_symlink()
    assert cache_path.read_bytes() == VALID_DAT

    second = store.get_index("gb")
    assert second is not None
    assert second.games == index.games
    assert calls == [expected_url]

    assert store.get_index("mame") is None
    assert calls == [expected_url]


def test_store_refreshes_stale_cache_after_clock_advance(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    clock = _Clock(time.time())
    calls: list[str] = []
    payloads = [VALID_DAT, VALID_DAT.replace(b"Cache Test", b"Fresh Test")]

    def fetch(url: str) -> bytes:
        calls.append(url)
        return payloads[min(len(calls) - 1, len(payloads) - 1)]

    store = DatStore(state_dir, fetch=fetch, clock=clock)
    first = store.get_index("gb")
    assert first is not None
    assert first.games[0].name == "Cache Test (USA)"
    assert len(calls) == 1

    clock.advance(31 * 86400)
    second = store.get_index("gb")
    assert second is not None
    assert second.games[0].name == "Fresh Test (USA)"
    assert len(calls) == 2
    assert (state_dir / "dats" / "gb.dat").read_bytes() == payloads[1]

    third = store.get_index("gb")
    assert third is not None
    assert third.games[0].name == "Fresh Test (USA)"
    assert len(calls) == 2


def test_store_falls_back_to_stale_cache_on_fetch_failure(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    clock = _Clock(time.time())
    calls: list[str] = []
    should_fail = False

    def fetch(url: str) -> bytes:
        calls.append(url)
        if should_fail:
            raise OSError("offline")
        return VALID_DAT

    store = DatStore(state_dir, fetch=fetch, clock=clock)
    first = store.get_index("gb")
    assert first is not None
    assert len(calls) == 1

    clock.advance(31 * 86400)
    should_fail = True
    second = store.get_index("gb")
    assert second is not None
    assert second.games[0].name == "Cache Test (USA)"
    assert len(calls) == 2
    cache_path = state_dir / "dats" / "gb.dat"
    assert cache_path.read_bytes() == VALID_DAT
    assert sorted(path.name for path in (state_dir / "dats").iterdir()) == ["gb.dat"]


@pytest.mark.parametrize(
    ("payload", "max_bytes"),
    [
        (b"clrmamepro ()\n" + b"x" * 200, 64),
        (b"<!DOCTYPE html><html><body>game ( x )</body></html>", 1024),
        (b'<html>game ( name "x" )</html>', 1024),
        (b"not a dat file", 1024),
        (b"", 1024),
    ],
)
def test_store_bad_fetch_leaves_no_cache(
    tmp_path: Path, payload: bytes, max_bytes: int
) -> None:
    state_dir = tmp_path / "state"
    calls: list[str] = []

    def fetch(url: str) -> bytes:
        calls.append(url)
        return payload

    store = DatStore(state_dir, fetch=fetch, max_file_bytes=max_bytes)
    assert store.get_index("gb") is None
    assert len(calls) == 1
    assert not state_dir.exists()


def test_store_disabled_and_read_only_never_fetch_or_create_state(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    calls: list[str] = []

    def fetch(url: str) -> bytes:
        calls.append(url)
        return VALID_DAT

    disabled = DatStore(state_dir, enabled=False, fetch=fetch)
    assert disabled.get_index("gb") is None
    assert calls == []
    assert not state_dir.exists()

    read_only = DatStore(state_dir, read_only=True, fetch=fetch)
    assert read_only.get_index("gb") is None
    assert calls == []
    assert not state_dir.exists()

    no_disk = DatStore(None, fetch=fetch)
    assert no_disk.get_index("gb") is None
    assert calls == []


def test_set_enabled_clears_cached_indexes(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    calls: list[str] = []

    def fetch(url: str) -> bytes:
        calls.append(url)
        return VALID_DAT

    store = DatStore(state_dir, fetch=fetch, clock=_Clock(time.time()))
    first = store.get_index("gb")
    assert first is not None
    assert len(calls) == 1
    # A fresh cache file is served from the in-memory index cache.
    assert store.get_index("gb") is first
    assert len(calls) == 1

    store.set_enabled(False)
    assert store.enabled is False
    assert store.get_index("gb") is None
    assert len(calls) == 1

    store.set_enabled(True)
    assert store.enabled is True
    second = store.get_index("gb")
    assert second is not None
    # The cached indexes were dropped, so the file is parsed again.
    assert second is not first
    assert second.games == first.games
    assert len(calls) == 1


def test_store_read_only_parses_existing_fresh_cache(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    dats_dir = state_dir / "dats"
    dats_dir.mkdir(parents=True)
    (dats_dir / "gb.dat").write_bytes(VALID_DAT)
    calls: list[str] = []

    def fetch(url: str) -> bytes:
        calls.append(url)
        raise AssertionError("read-only store must not fetch")

    store = DatStore(
        state_dir,
        read_only=True,
        fetch=fetch,
        clock=_Clock(time.time()),
    )
    index = store.get_index("gb")
    assert index is not None
    assert index.games[0].name == "Cache Test (USA)"
    assert calls == []


def test_store_prunes_oldest_cache_files_to_total_limit(tmp_path: Path) -> None:
    catalog_path = tmp_path / "catalog.json"
    catalog_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "source_ref": PINNED_REF,
                "source_base": SOURCE_BASE,
                "systems": {
                    "s1": {
                        "path": "metadat/no-intro/Test One.dat",
                        "kind": "no-intro",
                    },
                    "s2": {
                        "path": "metadat/no-intro/Test Two.dat",
                        "kind": "no-intro",
                    },
                    "s3": {
                        "path": "metadat/no-intro/Test Three.dat",
                        "kind": "no-intro",
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    state_dir = tmp_path / "state"
    clock = _Clock(time.time())
    limit = len(VALID_DAT) * 2 + 10

    def fetch(url: str) -> bytes:
        return VALID_DAT

    store = DatStore(
        state_dir,
        catalog_path=catalog_path,
        fetch=fetch,
        clock=clock,
        max_total_bytes=limit,
    )
    for offset, system in enumerate(("s1", "s2", "s3")):
        clock.value += 10
        index = store.get_index(system)
        assert index is not None
    dats_dir = state_dir / "dats"
    assert sorted(path.name for path in dats_dir.iterdir()) == ["s2.dat", "s3.dat"]
    total = sum(path.stat().st_size for path in dats_dir.iterdir())
    assert total <= limit


def test_catalog_integrity_and_schema() -> None:
    catalog = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
    systems_data = json.loads(
        (PROJECT_ROOT / "data" / "systems.json").read_text(encoding="utf-8")
    )
    known_systems = {entry["name"] for entry in systems_data["systems"]}
    assert catalog["schema_version"] == 1
    assert catalog["source_ref"] == PINNED_REF
    assert catalog["source_base"] == SOURCE_BASE
    systems = catalog["systems"]
    assert isinstance(systems, dict) and systems
    seen_entries: set[tuple[str, str]] = set()
    for name, entry in systems.items():
        assert name in known_systems, name
        assert set(entry) == {"path", "kind"}
        assert entry["kind"] in {"no-intro", "redump"}
        path = entry["path"]
        assert path.startswith(f"metadat/{entry['kind']}/")
        assert path.endswith(".dat")
        assert ".." not in Path(path).parts
        key = (name, path)
        assert key not in seen_entries
        seen_entries.add(key)
    expected = {
        "3do",
        "amiga",
        "amiga500",
        "amiga1200",
        "amigacd32",
        "amigacdtv",
        "atari2600",
        "cdi",
        "dreamcast",
        "fds",
        "gb",
        "gba",
        "gbc",
        "gamegear",
        "jaguar",
        "jaguarcd",
        "lynx",
        "mastersystem",
        "megadrive",
        "msx",
        "msx1",
        "msx2",
        "msx2+",
        "n64",
        "n64dd",
        "nds",
        "neogeocd",
        "nes",
        "ngp",
        "ngpc",
        "o2em",
        "pcengine",
        "pcenginecd",
        "pc98",
        "pico",
        "pokemini",
        "psp",
        "psx",
        "saturn",
        "scv",
        "sega32x",
        "segacd",
        "sg1000",
        "snes",
        "satellaview",
        "sufami",
        "supergrafx",
        "supervision",
        "vectrex",
        "virtualboy",
        "vsmile",
        "wswan",
        "wswanc",
        "x1",
        "x68000",
    }
    assert expected <= set(systems)


def test_module_imports_are_standard_library_and_source_is_ascii() -> None:
    source = (PROJECT_ROOT / "tools" / "dats.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    allowed = set(sys.stdlib_module_names) | {
        "__future__",
        "core",
        "tools",
        "utils",
    }
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                continue
            roots.add((node.module or "").split(".")[0])
    assert roots <= allowed, roots - allowed
    assert source.isascii()


def test_hash_lookup_requires_one_rom_to_match_all_known_hashes() -> None:
    index = build_index(
        (
            DatGame(
                name="Multi Disc (USA)",
                region="USA",
                serial=None,
                roms=(
                    DatRom(
                        name="Multi Disc (USA) (Disc 1).bin",
                        size=10,
                        crc="11111111",
                        md5="1" * 32,
                        sha1="1" * 40,
                    ),
                    DatRom(
                        name="Multi Disc (USA) (Disc 2).bin",
                        size=10,
                        crc="22222222",
                        md5="2" * 32,
                        sha1="2" * 40,
                    ),
                ),
            ),
        )
    )
    game = index.games[0]
    assert index.lookup_hashes(md5="1" * 32, sha1="1" * 40, crc32="11111111") is game
    assert index.lookup_hashes(md5="2" * 32, sha1="2" * 40) is game
    assert index.lookup_hashes(md5="1" * 32, sha1="2" * 40) is None
    assert index.lookup_hashes(sha1="1" * 40, crc32="22222222") is None
    assert index.lookup_hashes(md5="1" * 32, sha1="f" * 40) is game


def test_store_retries_failed_refresh_after_backoff(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    clock = _Clock(time.time())
    calls: list[str] = []
    fail = {"value": False}
    payload = VALID_DAT.replace(b"Cache Test", b"Backoff Test")

    def fetch(url: str) -> bytes:
        calls.append(url)
        if fail["value"]:
            raise OSError("offline")
        return payload

    store = DatStore(state_dir, fetch=fetch, clock=clock)
    assert store.get_index("gb") is not None
    assert len(calls) == 1
    clock.advance(31 * 86400)
    fail["value"] = True
    assert store.get_index("gb") is not None
    assert len(calls) == 2
    assert store.get_index("gb") is not None
    assert len(calls) == 2
    fail["value"] = False
    clock.advance(301)
    refreshed = store.get_index("gb")
    assert refreshed is not None
    assert refreshed.games[0].name == "Backoff Test (USA)"
    assert len(calls) == 3


def test_store_rejects_symlinked_cache_directory(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    target = tmp_path / "outside"
    target.mkdir()
    (state_dir / "dats").symlink_to(target, target_is_directory=True)
    calls: list[str] = []

    def fetch(url: str) -> bytes:
        calls.append(url)
        return VALID_DAT

    store = DatStore(state_dir, fetch=fetch)
    assert store.get_index("gb") is None
    assert calls == []
    assert list(target.iterdir()) == []


def test_catalog_rejects_tampered_sources_and_paths(tmp_path: Path) -> None:
    catalog = tmp_path / "catalog.json"
    catalog.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "source_ref": PINNED_REF,
                "source_base": "https://evil.example/",
                "systems": {
                    "gb": {
                        "path": "metadat/no-intro/Nintendo - Game Boy.dat",
                        "kind": "no-intro",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    calls: list[str] = []
    store = DatStore(
        tmp_path / "state",
        catalog_path=catalog,
        fetch=lambda url: calls.append(url) or VALID_DAT,
    )
    assert store.get_index("gb") is None
    assert calls == []

    bad_path = tmp_path / "catalog-path.json"
    bad_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "source_ref": PINNED_REF,
                "source_base": SOURCE_BASE,
                "systems": {
                    "gb": {
                        "path": "metadat/no-intro/../../evil.dat",
                        "kind": "no-intro",
                    },
                    "sfc": {
                        "path": "metadat/redump/Wrong Kind.dat",
                        "kind": "no-intro",
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    store2 = DatStore(
        tmp_path / "state2",
        catalog_path=bad_path,
        fetch=lambda url: calls.append(url) or VALID_DAT,
    )
    assert store2.get_index("gb") is None
    assert store2.get_index("sfc") is None
    assert calls == []


def test_default_fetch_rejects_untrusted_hosts_before_network() -> None:
    import tools.dats as dats_module

    with pytest.raises(DatError):
        dats_module._default_fetch(
            "https://evil.example/libretro/libretro-database/x.dat",
            timeout_s=0.1,
            max_file_bytes=16,
        )
    with pytest.raises(DatError):
        dats_module._default_fetch(
            "http://raw.githubusercontent.com/libretro/libretro-database/x.dat",
            timeout_s=0.1,
            max_file_bytes=16,
        )
