"""Network-free tests for all-console search, platform evidence and quotas."""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote

import pytest

from core.config import AppConfig, DownloadConfig, ExtractConfig, SearchConfig, UIConfig
from core.models import RomCandidate
from core.systems import SystemInfo, load_systems
from tools import tool_schemas, validate_tool_arguments
from tools.search import (
    ARCHIVE_SEARCH_URL,
    ArchiveOrgProvider,
    _doc_platform_systems,
    _preselect_docs,
    _system_platform_markers,
    search_roms,
)


def _search_cfg(**overrides: Any) -> SearchConfig:
    return SearchConfig(**overrides)


def _app_cfg(*, max_results: int = 8, search: SearchConfig | None = None) -> AppConfig:
    return AppConfig(
        ui=UIConfig(max_results=max_results),
        search=search if search is not None else _search_cfg(metadata_delay_ms=0),
        download=DownloadConfig(extract=ExtractConfig()),
    )


def _doc(
    identifier: str,
    title: str,
    *,
    downloads: int = 10,
    subject: Any = None,
    collection: Any = None,
    emulator: str | None = None,
    emulator_ext: str | None = None,
) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "identifier": identifier,
        "title": title,
        "mediatype": "software",
        "downloads": downloads,
        "format": ["ZIP"],
    }
    if subject is not None:
        doc["subject"] = subject
    if collection is not None:
        doc["collection"] = collection
    if emulator is not None:
        doc["emulator"] = emulator
    if emulator_ext is not None:
        doc["emulator_ext"] = emulator_ext
    return doc


def _metadata(name: str, fmt: str = "ZIP", size: int = 1024) -> dict[str, Any]:
    return {
        "files": [
            {
                "name": name,
                "source": "original",
                "format": fmt,
                "size": size,
                "md5": "0" * 32,
                "sha1": "0" * 40,
            }
        ]
    }


class ArchiveFake:
    def __init__(self, docs: list[dict[str, Any]], metadata: dict[str, Any]) -> None:
        self.docs = docs
        self.metadata = metadata
        self.search_calls: list[dict[str, Any]] = []
        self.metadata_calls: list[str] = []

    def __call__(
        self,
        url: str,
        params: Any = None,
        timeout: Any = None,
        retries: Any = None,
        headers: Any = None,
        sleep: Any = None,
        cancel: Any = None,
        **kwargs: Any,
    ) -> Any:
        if url == ARCHIVE_SEARCH_URL:
            self.search_calls.append(dict(params or {}))
            return {
                "response": {
                    "docs": copy.deepcopy(self.docs),
                    "rows": 50,
                    "numFound": len(self.docs),
                }
            }
        if url.startswith("https://archive.org/metadata/") and url.endswith("/files"):
            identifier = unquote(url[len("https://archive.org/metadata/") : -len("/files")])
            self.metadata_calls.append(identifier)
            return copy.deepcopy(self.metadata.get(identifier, {}))
        raise AssertionError(f"unexpected url: {url}")


def _provider(fake: ArchiveFake) -> ArchiveOrgProvider:
    return ArchiveOrgProvider(http_get_json=fake, sleep=lambda _: None)


@pytest.fixture(scope="module")
def systems() -> dict[str, SystemInfo]:
    return load_systems()


def test_platform_markers_do_not_collide_between_nes_snes_or_generic_words(
    systems: dict[str, SystemInfo],
) -> None:
    markers = _system_platform_markers(systems)
    assert "nes" in markers["nes"]
    assert "nes" not in markers["snes"]
    assert "snes" in markers["snes"]
    assert "mega" not in markers["megadrive"]
    assert "final" not in markers["fbneo"]

    nes_doc = _doc(
        "nes-doc",
        "Super Mario Bros",
        collection=["softwarelibrary_nes_games"],
    )
    assert "nes" in _doc_platform_systems(nes_doc, markers)
    assert "snes" not in _doc_platform_systems(nes_doc, markers)

    megaman = _doc("mega-man", "Mega Man")
    assert "megadrive" not in _doc_platform_systems(megaman, markers)
    final_fantasy = _doc("final-fantasy", "Final Fantasy")
    assert "fbneo" not in _doc_platform_systems(final_fantasy, markers)


def test_explicit_snes_rejects_pc_android_and_nes_leaks(
    systems: dict[str, SystemInfo], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "tools.search.find_seven_zip", lambda: "/usr/bin/7zr"
    )
    docs = [
        _doc(
            "commando-pc-floppy",
            "Commando IBM PC Floppy Image",
            downloads=500,
            subject=["IBM PC", "Floppy"],
        ),
        _doc(
            "commando-android",
            "Frontline Commando 1.1.1 (Android)",
            downloads=400,
            subject=["Android"],
        ),
        _doc(
            "commando-nes-file",
            "Bionic Commando - The Return of Hitler",
            downloads=300,
            subject=["NES"],
        ),
        _doc(
            "commando-snes-valid",
            "Commando (USA)",
            downloads=100,
            collection=["softwarelibrary_snes_games"],
        ),
    ]
    metadata = {
        "commando-pc-floppy": _metadata("000178_commando.7z", "7z"),
        "commando-android": _metadata("data.zip", "ZIP"),
        "commando-nes-file": _metadata(
            "Bionic Commando - The Return of Hitler.nes.7z", "7z"
        ),
        "commando-snes-valid": _metadata("Commando (USA).zip", "ZIP"),
    }
    fake = ArchiveFake(docs, metadata)
    provider = _provider(fake)
    candidates = provider.search(
        "commando", "snes", None, 8, _search_cfg(metadata_delay_ms=0, max_items=8)
    )
    assert [(c.system, c.filename) for c in candidates] == [
        ("snes", "Commando (USA).zip")
    ]


def test_all_systems_provider_classifies_by_evidence_and_groups_results(
    systems: dict[str, SystemInfo], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("tools.search.find_seven_zip", lambda: "/usr/bin/7zr")
    docs = [
        _doc(
            "commando-arcade",
            "Commando (Arcade)",
            downloads=900,
            collection=["internetarcade", "emulation"],
        ),
        _doc(
            "commando-c64",
            "Commando (USA)",
            downloads=800,
            collection=["softwarelibrary_c64_games"],
        ),
        _doc(
            "commando-amiga",
            "Commando (1989)(Elite)",
            downloads=700,
            collection=["softwarelibrary_amiga_games"],
            emulator="sae-a500p",
            emulator_ext="adf",
        ),
        _doc(
            "commando-nes",
            "Commando (USA)",
            downloads=600,
            emulator="nes",
            emulator_ext="nes",
        ),
        _doc(
            "commando-pc",
            "Commando (2004)",
            downloads=5000,
            subject=["Windows games", "Action games"],
            collection=["classicpcgames"],
        ),
        _doc(
            "commando-unverified",
            "Commando",
            downloads=4000,
        ),
        _doc(
            "commando-amiga-plain",
            "Thompson Commando",
            downloads=4500,
            collection=["softwarelibrary_amiga_games"],
        ),
    ]
    metadata = {
        "commando-arcade": _metadata("commando.zip"),
        "commando-c64": _metadata("Commando.tap", "TAP"),
        "commando-amiga": _metadata("Commando.adf", "ADF"),
        "commando-nes": _metadata("Commando (USA).nes", "NES ROM"),
        "commando-pc": _metadata("commando04.zip"),
        "commando-unverified": _metadata("Commando.zip"),
        "commando-amiga-plain": _metadata("Thompson Commando.adf", "ADF"),
    }
    fake = ArchiveFake(docs, metadata)
    provider = _provider(fake)
    cfg = _search_cfg(metadata_delay_ms=0, max_items=8)
    result = search_roms(
        "commando",
        None,
        None,
        _app_cfg(max_results=8, search=cfg),
        systems,
        provider=provider,
        max_results=8,
        all_systems=True,
    )
    assert result.system is None
    assert result.groups
    assert {group.system for group in result.groups} == {
        "fbneo",
        "c64",
        "amiga500",
        "nes",
    }
    grouped_systems = [group.system for group in result.groups]
    flat_systems = [candidate.system for candidate in result.candidates]
    expected_flat: list[str] = []
    for group in result.groups:
        expected_flat.extend([group.system] * len(group.candidates))
        assert group.candidates
        assert all(candidate.system == group.system for candidate in group.candidates)
        assert group.total_found == len(group.candidates)
    assert flat_systems == expected_flat
    assert set(grouped_systems) == {"fbneo", "c64", "amiga500", "nes"}
    assert "commando-pc" not in {c.identifier for c in result.candidates}
    assert "commando-unverified" not in {c.identifier for c in result.candidates}
    assert len(result.candidates) <= 8
    assert len(fake.metadata_calls) <= cfg.max_items
    assert all("emulator" in call["fl[]"] for call in fake.search_calls)


def test_preselect_all_systems_distributes_metadata_budget_across_platforms(
    systems: dict[str, SystemInfo],
) -> None:
    docs = [
        _doc(
            f"arcade-{index}",
            "Commando",
            downloads=1000 - index,
            collection=["internetarcade"],
        )
        for index in range(5)
    ]
    docs.extend(
        [
            _doc("c64", "Commando", collection=["softwarelibrary_c64_games"]),
            _doc("nes", "Commando", emulator="nes"),
            _doc("amiga", "Commando", emulator="sae-a500p"),
            _doc("unknown", "Commando"),
        ]
    )
    selected = _preselect_docs(
        docs, "commando", None, 4, systems=systems, all_systems=True
    )
    assert len(selected) == 4
    identifiers = [doc["identifier"] for doc in selected]
    assert "unknown" not in identifiers
    assert any(identifier.startswith("arcade-") for identifier in identifiers)
    assert "c64" in identifiers and "nes" in identifiers and "amiga" in identifiers


def test_all_systems_round_robin_quota_and_region_filter(
    systems: dict[str, SystemInfo],
) -> None:
    candidates = [
        _candidate("snes-1", "snes", "Game (USA)", "game.sfc", "sfc", downloads=90),
        _candidate("snes-2", "snes", "Game (USA) (Rev 1)", "game1.sfc", "sfc", downloads=80),
        _candidate("snes-3", "snes", "Game (Europe)", "game-eu.sfc", "sfc", region="Europe", downloads=70),
        _candidate("c64-1", "c64", "Game (USA)", "game.d64", "d64", downloads=85),
        _candidate("c64-2", "c64", "Game (Europe)", "game-eu.d64", "d64", region="Europe", downloads=75),
        _candidate("psx-1", "psx", "Game (USA)", "game.chd", "chd", downloads=60),
    ]
    provider = StaticProvider(candidates)
    result = search_roms(
        "game",
        None,
        "USA",
        _app_cfg(max_results=8),
        systems,
        provider=provider,
        max_results=5,
        all_systems=True,
    )
    assert [group.system for group in result.groups] == ["snes", "c64", "psx"]
    assert [len(group.candidates) for group in result.groups] == [2, 1, 1]
    assert [c.system for c in result.candidates] == ["snes", "snes", "c64", "psx"]
    assert result.truncated is False
    assert result.total_found == 4

    # Without region filtering, five slots split 2/2/1 across the three groups.
    all_regions = search_roms(
        "game",
        None,
        None,
        _app_cfg(max_results=8),
        systems,
        provider=StaticProvider(candidates),
        max_results=5,
        all_systems=True,
    )
    assert [group.system for group in all_regions.groups] == ["snes", "c64", "psx"]
    assert [len(group.candidates) for group in all_regions.groups] == [2, 2, 1]
    assert all_regions.truncated is True
    assert all_regions.total_found == 6


def test_all_systems_uses_dat_index_for_each_candidate_system(
    systems: dict[str, SystemInfo],
) -> None:
    candidates = [
        _candidate("snes-1", "snes", "Game (USA)", "game.sfc", "sfc", md5="a" * 32),
        _candidate("c64-1", "c64", "Game (USA)", "game.d64", "d64", md5="b" * 32),
    ]

    @dataclass
    class Game:
        name: str

    class Index:
        def __init__(self, game: str) -> None:
            self.game = game

        def lookup_hashes(self, md5=None, sha1=None, crc32=None):
            return Game(self.game)

        def canonical_rom_name(self, game, ext):
            return None

    store = FakeDatStore({"snes": Index("Game SNES"), "c64": Index("Game C64")})
    result = search_roms(
        "game",
        None,
        None,
        _app_cfg(max_results=8),
        systems,
        provider=StaticProvider(candidates),
        max_results=8,
        all_systems=True,
        dat_store=store,
    )
    by_identifier = {c.identifier: c for c in result.candidates}
    assert by_identifier["snes-1"].dat_verified is True
    assert by_identifier["snes-1"].dat_name == "Game SNES"
    assert by_identifier["c64-1"].dat_verified is True
    assert by_identifier["c64-1"].dat_name == "Game C64"
    assert store.calls == ["snes", "c64"]


def test_search_roms_tool_schema_accepts_all_systems_flag() -> None:
    schemas = {item["name"]: item for item in tool_schemas()}
    props = schemas["search_roms"]["input_schema"]["properties"]
    assert props["all_systems"]["type"] == "boolean"
    normalized, error = validate_tool_arguments(
        "search_roms", {"query": "commando", "system": None, "all_systems": True}
    )
    assert error is None
    assert normalized == {"query": "commando", "system": None, "all_systems": True}
    _, error = validate_tool_arguments(
        "search_roms", {"query": "commando", "all_systems": "yes"}
    )
    assert error is not None


def _candidate(
    identifier: str,
    system: str,
    title: str,
    filename: str,
    fmt: str,
    *,
    downloads: int = 10,
    region: str = "USA",
    md5: str | None = None,
) -> RomCandidate:
    return RomCandidate(
        identifier=identifier,
        system=system,
        title=title,
        filename=filename,
        url=f"https://archive.org/download/{identifier}/{filename}",
        size_bytes=1024,
        region=region,
        regions=[region],
        revision=None,
        disc=None,
        provider="archive_org",
        ia_source="original",
        md5=md5,
        sha1=None,
        downloads=downloads,
        is_archive=filename.lower().endswith((".zip", ".7z")),
        is_bundle=False,
        format=fmt,
        score=0.0,
    )


class StaticProvider:
    def __init__(self, candidates: list[RomCandidate]) -> None:
        self.candidates = list(candidates)
        self.calls: list[tuple[Any, ...]] = []
        self.last_warnings: list[str] = []
        self.last_truncated = False
        self.last_total_found: int | None = None
        self.last_cancelled = False

    def search(
        self,
        query: str,
        system: str | None,
        region: str | None,
        max_results: int,
        cfg: Any,
        **kwargs: Any,
    ) -> list[RomCandidate]:
        self.calls.append((query, system, region, max_results, kwargs))
        return copy.deepcopy(self.candidates)


class FakeDatStore:
    def __init__(self, indexes: dict[str, Any]) -> None:
        self.indexes = indexes
        self.calls: list[str] = []

    def get_index(self, system: str) -> Any:
        self.calls.append(system)
        return self.indexes.get(system)
