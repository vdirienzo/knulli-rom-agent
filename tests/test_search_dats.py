"""Tests for DAT integration in search_roms using duck-typed fakes."""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any

import pytest

from core.config import AppConfig, DownloadConfig, ExtractConfig, SearchConfig, UIConfig
from core.models import RomCandidate, SearchResult
from core.systems import SystemInfo, load_systems
from tools.search import search_roms


@dataclass(frozen=True)
class FakeGame:
    name: str


class FakeDatIndex:
    def __init__(
        self,
        *,
        suggestions: list[str] | None = None,
        hash_games: dict[str, FakeGame] | None = None,
        canonical_map: dict[tuple[str, str], str | None] | None = None,
        suggestion_error: BaseException | None = None,
        lookup_error: BaseException | None = None,
        canonical_error: BaseException | None = None,
    ) -> None:
        self.suggestions = list(suggestions or [])
        self.hash_games = dict(hash_games or {})
        self.canonical_map = dict(canonical_map or {})
        self.suggestion_error = suggestion_error
        self.lookup_error = lookup_error
        self.canonical_error = canonical_error
        self.suggestion_calls: list[tuple[str, int]] = []
        self.lookup_calls: list[tuple[Any, Any, Any]] = []
        self.canonical_calls: list[tuple[FakeGame, str]] = []

    def title_suggestions(self, query: str, limit: int = 3) -> list[str]:
        self.suggestion_calls.append((query, limit))
        if self.suggestion_error is not None:
            raise self.suggestion_error
        return self.suggestions[:limit]

    def lookup_hashes(
        self,
        md5: str | None = None,
        sha1: str | None = None,
        crc32: str | None = None,
    ) -> FakeGame | None:
        self.lookup_calls.append((md5, sha1, crc32))
        if self.lookup_error is not None:
            raise self.lookup_error
        md5_game = self.hash_games.get(md5) if md5 else None
        sha1_game = self.hash_games.get(sha1) if sha1 else None
        if md5_game is not None and sha1_game is not None and md5_game is not sha1_game:
            return None
        return md5_game or sha1_game

    def canonical_rom_name(self, game: FakeGame, extension: str) -> str | None:
        self.canonical_calls.append((game, extension))
        if self.canonical_error is not None:
            raise self.canonical_error
        return self.canonical_map.get((game.name, extension))


class FakeDatStore:
    def __init__(
        self,
        index: FakeDatIndex | None = None,
        *,
        error: BaseException | None = None,
    ) -> None:
        self.index = index
        self.error = error
        self.calls: list[str] = []

    def get_index(self, system: str) -> FakeDatIndex | None:
        self.calls.append(system)
        if self.error is not None:
            raise self.error
        return self.index


class RecordingProvider:
    def __init__(self, candidates: list[RomCandidate]) -> None:
        self.candidates = candidates
        self.calls: list[dict[str, Any]] = []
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
        cancel: Any = None,
        *,
        dat_titles: Any = None,
        progress: Any = None,
    ) -> list[RomCandidate]:
        self.calls.append(
            {
                "query": query,
                "system": system,
                "region": region,
                "max_results": max_results,
                "cfg": cfg,
                "cancel": cancel,
                "dat_titles": dat_titles,
                "progress": progress,
            }
        )
        if callable(progress):
            progress(1, 1)
        return copy.deepcopy(self.candidates[:max_results])


class MinimalProvider:
    def __init__(self, candidates: list[RomCandidate]) -> None:
        self.candidates = candidates
        self.calls: list[dict[str, Any]] = []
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
    ) -> list[RomCandidate]:
        self.calls.append(
            {
                "query": query,
                "system": system,
                "region": region,
                "max_results": max_results,
                "cfg": cfg,
            }
        )
        return copy.deepcopy(self.candidates[:max_results])


class VarKeywordProvider(MinimalProvider):
    def search(self, *args: Any, **kwargs: Any) -> list[RomCandidate]:
        self.calls.append({"args": args, "kwargs": kwargs})
        max_results = int(args[3]) if len(args) > 3 else 0
        return copy.deepcopy(self.candidates[:max_results])


def _candidate(**overrides: Any) -> RomCandidate:
    values: dict[str, Any] = {
        "identifier": "chrono-snes",
        "system": "snes",
        "title": "Chrono Trigger (USA)",
        "filename": "Chrono Trigger (USA).sfc",
        "url": "https://archive.org/download/chrono-snes/Chrono%20Trigger%20%28USA%29.sfc",
        "size_bytes": 1024,
        "region": "USA",
        "regions": ["USA"],
        "revision": None,
        "disc": None,
        "provider": "archive_org",
        "ia_source": "original",
        "md5": None,
        "sha1": None,
        "downloads": 10,
        "is_archive": False,
        "is_bundle": False,
        "format": "sfc",
        "score": 0.0,
    }
    values.update(overrides)
    return RomCandidate(**values)


def _app_cfg(search: SearchConfig | None = None, *, max_results: int = 50) -> AppConfig:
    return AppConfig(
        ui=UIConfig(max_results=max_results),
        search=search if search is not None else SearchConfig(),
        download=DownloadConfig(extract=ExtractConfig()),
    )


@pytest.fixture(scope="module")
def systems() -> dict[str, SystemInfo]:
    return load_systems()


def test_rom_candidate_dat_fields_default_to_unverified() -> None:
    candidate = _candidate()
    assert candidate.dat_verified is False
    assert candidate.dat_name is None


def test_search_roms_passes_canonical_aliases_and_progress(
    systems: dict[str, SystemInfo],
) -> None:
    index = FakeDatIndex(
        suggestions=[
            "Chrono Trigger",
            "Chrono Trigger (USA)",
            "Chrono Trigger (Japan)",
            "Fourth Alias",
        ]
    )
    store = FakeDatStore(index)
    provider = RecordingProvider([_candidate()])
    progress_events: list[tuple[int, int]] = []

    def progress(done: int, total: int) -> None:
        progress_events.append((done, total))

    result = search_roms(
        "Chrono Trigger",
        "snes",
        None,
        _app_cfg(),
        systems,
        provider=provider,
        dat_store=store,
        progress=progress,
    )
    assert isinstance(result, SearchResult)
    assert store.calls == ["snes"]
    assert index.suggestion_calls == [("Chrono Trigger", 3)]
    assert provider.calls[0]["dat_titles"] == [
        "Chrono Trigger",
        "Chrono Trigger (USA)",
        "Chrono Trigger (Japan)",
    ]
    assert provider.calls[0]["progress"] is progress
    assert progress_events == [(1, 1)]
    assert len(result.candidates) == 1
    assert result.candidates[0].dat_verified is False
    assert result.candidates[0].dat_name is None
    assert result.candidates[0].filename == "Chrono Trigger (USA).sfc"


def test_search_roms_verifies_and_renames_direct_candidates(
    systems: dict[str, SystemInfo],
) -> None:
    usa_game = FakeGame("Chrono Trigger (USA)")
    japan_game = FakeGame("Chrono Trigger (Japan)")
    index = FakeDatIndex(
        hash_games={"md5-usa": usa_game, "sha1-japan": japan_game},
        canonical_map={
            ("Chrono Trigger (USA)", "sfc"): "Chrono Trigger (USA).sfc",
            ("Chrono Trigger (Japan)", "sfc"): "Chrono Trigger (Japan).sfc",
        },
    )
    store = FakeDatStore(index)
    usa_url = "https://archive.org/download/usa/Chrono%20Trigger%20%28USA%29%20%28Rev%20A%29.sfc"
    japan_url = "https://archive.org/download/japan/CT%20%28Japan%29.sfc"
    candidates = [
        _candidate(
            identifier="usa",
            title="Chrono Trigger (USA)",
            filename="Chrono Trigger (USA) (Rev A).sfc",
            url=usa_url,
            md5="md5-usa",
            region="USA",
            regions=["USA"],
        ),
        _candidate(
            identifier="japan",
            title="Chrono Trigger (Japan)",
            filename="CT (Japan).sfc",
            url=japan_url,
            sha1="sha1-japan",
            region="Japan",
            regions=["Japan"],
        ),
    ]
    provider = RecordingProvider(candidates)
    result = search_roms(
        "Chrono Trigger",
        "snes",
        None,
        _app_cfg(),
        systems,
        provider=provider,
        dat_store=store,
    )
    by_id = {candidate.identifier: candidate for candidate in result.candidates}
    usa = by_id["usa"]
    assert usa.dat_verified is True
    assert usa.dat_name == "Chrono Trigger (USA)"
    assert usa.filename == "Chrono Trigger (USA).sfc"
    assert usa.title == "Chrono Trigger (USA)"
    assert usa.region == "USA"
    assert usa.regions == ["USA"]
    assert usa.disc is None
    assert usa.url == usa_url
    assert usa.format == "sfc"

    japan = by_id["japan"]
    assert japan.dat_verified is True
    assert japan.dat_name == "Chrono Trigger (Japan)"
    assert japan.filename == "Chrono Trigger (Japan).sfc"
    assert japan.title == "Chrono Trigger (Japan)"
    assert japan.region == "Japan"
    assert japan.regions == ["Japan"]
    assert japan.url == japan_url
    assert index.lookup_calls == [
        ("md5-usa", None, None),
        (None, "sha1-japan", None),
    ]
    assert index.canonical_calls == [
        (usa_game, "sfc"),
        (japan_game, "sfc"),
    ]


def test_search_roms_leaves_unverified_and_missing_hash_candidates_unchanged(
    systems: dict[str, SystemInfo],
) -> None:
    game = FakeGame("Known Game (USA)")
    index = FakeDatIndex(
        hash_games={"known": game},
        canonical_map={("Known Game (USA)", "sfc"): "Known Game (USA).sfc"},
    )
    store = FakeDatStore(index)
    candidates = [
        _candidate(
            identifier="no-hash",
            filename="Unknown (USA).sfc",
            md5=None,
            sha1=None,
        ),
        _candidate(
            identifier="mismatch",
            filename="Other (USA).sfc",
            md5="not-in-dat",
            sha1=None,
        ),
    ]
    provider = RecordingProvider(candidates)
    result = search_roms(
        "Chrono Trigger",
        "snes",
        None,
        _app_cfg(),
        systems,
        provider=provider,
        dat_store=store,
    )
    by_id = {candidate.identifier: candidate for candidate in result.candidates}
    assert by_id["no-hash"].dat_verified is False
    assert by_id["no-hash"].dat_name is None
    assert by_id["no-hash"].filename == "Unknown (USA).sfc"
    assert by_id["mismatch"].dat_verified is False
    assert by_id["mismatch"].dat_name is None
    assert by_id["mismatch"].filename == "Other (USA).sfc"
    assert index.lookup_calls == [("not-in-dat", None, None)]


def test_search_roms_never_renames_archive_candidates(
    systems: dict[str, SystemInfo],
) -> None:
    game = FakeGame("Chrono Trigger (USA)")
    index = FakeDatIndex(
        hash_games={"zip-hash": game},
        canonical_map={("Chrono Trigger (USA)", "zip"): "Canonical (USA).zip"},
    )
    store = FakeDatStore(index)
    candidate = _candidate(
        identifier="archive",
        filename="Chrono Trigger (USA).zip",
        format="zip",
        is_archive=True,
        md5="zip-hash",
    )
    provider = RecordingProvider([candidate])
    result = search_roms(
        "Chrono Trigger",
        "snes",
        None,
        _app_cfg(),
        systems,
        provider=provider,
        dat_store=store,
    )
    assert len(result.candidates) == 1
    verified = result.candidates[0]
    assert verified.dat_verified is True
    assert verified.dat_name == "Chrono Trigger (USA)"
    assert verified.filename == "Chrono Trigger (USA).zip"
    assert index.canonical_calls == []


def test_search_roms_conflicting_hashes_stay_unverified(
    systems: dict[str, SystemInfo],
) -> None:
    md5_game = FakeGame("Game A (USA)")
    sha1_game = FakeGame("Game B (USA)")
    index = FakeDatIndex(
        hash_games={"md5-a": md5_game, "sha1-b": sha1_game},
        canonical_map={
            ("Game A (USA)", "sfc"): "Game A (USA).sfc",
            ("Game B (USA)", "sfc"): "Game B (USA).sfc",
        },
    )
    store = FakeDatStore(index)
    candidate = _candidate(
        identifier="conflict",
        filename="Conflict (USA).sfc",
        md5="md5-a",
        sha1="sha1-b",
    )
    provider = RecordingProvider([candidate])
    result = search_roms(
        "Chrono Trigger",
        "snes",
        None,
        _app_cfg(),
        systems,
        provider=provider,
        dat_store=store,
    )
    assert len(result.candidates) == 1
    untouched = result.candidates[0]
    assert untouched.dat_verified is False
    assert untouched.dat_name is None
    assert untouched.filename == "Conflict (USA).sfc"
    assert index.lookup_calls == [("md5-a", "sha1-b", None)]
    assert index.canonical_calls == []


def test_search_roms_does_not_rename_on_extension_mismatch(
    systems: dict[str, SystemInfo],
) -> None:
    game = FakeGame("Chrono Trigger (USA)")
    index = FakeDatIndex(
        hash_games={"md5-match": game},
        canonical_map={("Chrono Trigger (USA)", "sfc"): "Chrono Trigger (USA).bin"},
    )
    store = FakeDatStore(index)
    candidate = _candidate(
        identifier="mismatch-ext",
        filename="Original (USA).sfc",
        md5="md5-match",
    )
    provider = RecordingProvider([candidate])
    result = search_roms(
        "Chrono Trigger",
        "snes",
        None,
        _app_cfg(),
        systems,
        provider=provider,
        dat_store=store,
    )
    assert len(result.candidates) == 1
    verified = result.candidates[0]
    assert verified.dat_verified is True
    assert verified.dat_name == "Chrono Trigger (USA)"
    assert verified.filename == "Original (USA).sfc"


def test_search_roms_custom_provider_without_new_keywords_still_works(
    systems: dict[str, SystemInfo],
) -> None:
    game = FakeGame("Chrono Trigger (USA)")
    index = FakeDatIndex(
        suggestions=["Chrono Trigger"],
        hash_games={"md5-match": game},
        canonical_map={("Chrono Trigger (USA)", "sfc"): "Chrono Trigger (USA).sfc"},
    )
    store = FakeDatStore(index)
    provider = MinimalProvider(
        [
            _candidate(
                identifier="minimal",
                filename="Chrono Trigger (USA) (Rev A).sfc",
                md5="md5-match",
            )
        ]
    )

    def progress(done: int, total: int) -> None:
        return None

    result = search_roms(
        "Chrono Trigger",
        "snes",
        None,
        _app_cfg(),
        systems,
        provider=provider,
        dat_store=store,
        progress=progress,
    )
    assert len(provider.calls) == 1
    assert set(provider.calls[0]) == {
        "query",
        "system",
        "region",
        "max_results",
        "cfg",
    }
    assert store.calls == ["snes"]
    assert len(result.candidates) == 1
    assert result.candidates[0].dat_verified is True
    assert result.candidates[0].filename == "Chrono Trigger (USA).sfc"


def test_search_roms_var_keyword_provider_receives_optional_keywords(
    systems: dict[str, SystemInfo],
) -> None:
    index = FakeDatIndex(suggestions=["Chrono Trigger"])
    store = FakeDatStore(index)
    provider = VarKeywordProvider([_candidate()])
    progress = lambda done, total: None

    search_roms(
        "Chrono Trigger",
        "snes",
        None,
        _app_cfg(),
        systems,
        provider=provider,
        dat_store=store,
        progress=progress,
    )
    kwargs = provider.calls[0]["kwargs"]
    assert kwargs["dat_titles"] == ["Chrono Trigger"]
    assert kwargs["progress"] is progress
    assert kwargs["cancel"] is None


def test_search_roms_swallows_dat_store_and_index_errors(
    systems: dict[str, SystemInfo],
) -> None:
    failing_store = FakeDatStore(error=RuntimeError("store unavailable"))
    provider = RecordingProvider([_candidate(md5="hash")])
    result = search_roms(
        "Chrono Trigger",
        "snes",
        None,
        _app_cfg(),
        systems,
        provider=provider,
        dat_store=failing_store,
    )
    assert failing_store.calls == ["snes"]
    assert len(result.candidates) == 1
    assert result.warnings == []
    assert provider.calls[0]["dat_titles"] == []

    broken_index = FakeDatIndex(
        suggestions=["Ignored"],
        suggestion_error=RuntimeError("suggestions failed"),
        lookup_error=RuntimeError("lookup failed"),
    )
    provider_broken = RecordingProvider([_candidate(md5="hash")])
    result_broken = search_roms(
        "Chrono Trigger",
        "snes",
        None,
        _app_cfg(),
        systems,
        provider=provider_broken,
        dat_store=FakeDatStore(broken_index),
    )
    assert provider_broken.calls[0]["dat_titles"] == []
    assert len(result_broken.candidates) == 1
    assert result_broken.candidates[0].dat_verified is False
    assert result_broken.candidates[0].filename == "Chrono Trigger (USA).sfc"

    game = FakeGame("Chrono Trigger (USA)")
    canonical_error_index = FakeDatIndex(
        hash_games={"hash": game},
        canonical_error=RuntimeError("canonical failed"),
    )
    provider_canonical = RecordingProvider([_candidate(md5="hash")])
    result_canonical = search_roms(
        "Chrono Trigger",
        "snes",
        None,
        _app_cfg(),
        systems,
        provider=provider_canonical,
        dat_store=FakeDatStore(canonical_error_index),
    )
    assert len(result_canonical.candidates) == 1
    assert result_canonical.candidates[0].dat_verified is True
    assert result_canonical.candidates[0].dat_name == "Chrono Trigger (USA)"
    assert result_canonical.candidates[0].filename == "Chrono Trigger (USA).sfc"


def test_search_roms_skips_dat_store_when_system_is_none(
    systems: dict[str, SystemInfo],
) -> None:
    index = FakeDatIndex(suggestions=["Chrono Trigger"])
    store = FakeDatStore(index)
    provider = RecordingProvider([_candidate(md5="hash")])
    result = search_roms(
        "Chrono Trigger",
        None,
        None,
        _app_cfg(),
        systems,
        provider=provider,
        dat_store=store,
    )
    assert store.calls == []
    assert index.suggestion_calls == []
    assert index.lookup_calls == []
    assert provider.calls[0]["dat_titles"] == []
    assert len(result.candidates) == 1
