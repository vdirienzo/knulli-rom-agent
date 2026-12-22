"""Tests for Internet Archive search, No-Intro parsing and candidate scoring."""

from __future__ import annotations

import copy
import dataclasses
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import pytest

from core.config import (
    AppConfig,
    DownloadConfig,
    ExtractConfig,
    SearchConfig,
    UIConfig,
)
from core.models import RomCandidate, SearchResult
from core.systems import SystemInfo, load_systems
from core.worker import OperationCancelled
from tools import archive as archive_tools
from tools import search as search_module
from tools.search import (
    ARCHIVE_SEARCH_URL,
    USER_AGENT,
    ArchiveOrgProvider,
    build_query,
    escape_lucene,
    extract_disc,
    extract_region,
    is_bundle_candidate,
    normalize_region,
    score_candidate,
    search_roms,
    sort_candidates,
)
from utils.http import HttpError


FIXTURES = Path(__file__).parent / "fixtures"


def _fixture(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


SEARCH_FIXTURE = _fixture("archive_search.json")
METADATA_FIXTURES: dict[str, Any] = {
    "mgs-psx-usa": _fixture("archive_metadata_mgs-psx-usa.json"),
    "mgs-psx-europe": _fixture("archive_metadata_mgs-psx-europe.json"),
    "mgs-psx-japan": _fixture("archive_metadata_mgs-psx-japan.json"),
    "mgs-psx-bundle": _fixture("archive_metadata_mgs-psx-bundle.json"),
    "mgs-psx-bios": _fixture("archive_metadata_mgs-psx-bios.json"),
    "snes-chrono-7z": _fixture("archive_metadata_snes-chrono-7z.json"),
    "missing-item": _fixture("archive_metadata_missing.json"),
}

PSX_EXTENSIONS = {"cue", "img", "mdf", "pbp", "toc", "cbn", "m3u", "ccd", "chd", "iso"}
SNES_EXTENSIONS = {"smc", "fig", "sfc", "gd3", "gd7", "dx2", "bsx", "swc", "zip", "7z"}
MINIMAL_METADATA = {
    "files": [
        {
            "name": "Game (USA).chd",
            "size": "10",
            "format": "CHD",
            "source": "original",
        }
    ]
}


class FakeClock:
    def __init__(self, start: float = 0.0) -> None:
        self.value = float(start)
        self.sleeps: list[float] = []

    def time(self) -> float:
        return self.value

    def __call__(self) -> float:
        return self.value

    def sleep(self, seconds: float) -> None:
        amount = float(seconds)
        self.sleeps.append(amount)
        self.value += amount

    def advance(self, seconds: float) -> None:
        self.value += float(seconds)


def _metadata_identifier(url: str) -> str:
    middle = url.split("/metadata/", 1)[1]
    quoted = middle.rsplit("/files", 1)[0]
    return unquote(quoted)


class ArchiveFake:
    """Offline fake for utils.http.http_get_json with call recording."""

    def __init__(
        self,
        search_responses: Any = None,
        metadata: Any = None,
        *,
        on_search: Any = None,
        on_metadata: Any = None,
    ) -> None:
        self.search_responses = search_responses
        self.metadata = METADATA_FIXTURES if metadata is None else metadata
        self.on_search = on_search
        self.on_metadata = on_metadata
        self.calls: list[dict[str, Any]] = []
        self.search_calls: list[dict[str, Any]] = []
        self.metadata_calls: list[dict[str, Any]] = []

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
        call = {
            "url": url,
            "params": dict(params) if isinstance(params, dict) else params,
            "timeout": timeout,
            "retries": retries,
            "headers": dict(headers) if isinstance(headers, dict) else headers,
            "cancel": cancel,
            "kwargs": kwargs,
        }
        self.calls.append(call)
        if url == ARCHIVE_SEARCH_URL:
            self.search_calls.append(call)
            result = self._dispatch_search(call)
        elif "/metadata/" in url and url.endswith("/files"):
            self.metadata_calls.append(call)
            result = self._dispatch_metadata(call)
        else:
            result = {}
        if isinstance(result, BaseException):
            raise result
        return copy.deepcopy(result)

    def _dispatch_search(self, call: dict[str, Any]) -> Any:
        if self.on_search is not None:
            return self.on_search(call)
        responses = self.search_responses
        if callable(responses):
            return responses(call)
        if isinstance(responses, dict):
            page = (call.get("params") or {}).get("page", 1)
            if page in responses:
                value = responses[page]
            else:
                value = responses.get("default", {"response": {"docs": []}})
            return value(call) if callable(value) else value
        if isinstance(responses, list):
            index = len(self.search_calls) - 1
            value = responses[min(index, len(responses) - 1)]
            return value(call) if callable(value) else value
        return responses

    def _dispatch_metadata(self, call: dict[str, Any]) -> Any:
        if self.on_metadata is not None:
            return self.on_metadata(call)
        identifier = _metadata_identifier(call["url"])
        if callable(self.metadata):
            return self.metadata(identifier, call)
        if isinstance(self.metadata, dict):
            value = self.metadata.get(identifier, {})
            if isinstance(value, BaseException):
                return value
            return value
        return self.metadata


def _search_response(ids: list[str] | None = None) -> dict[str, Any]:
    response = copy.deepcopy(SEARCH_FIXTURE)
    if ids is not None:
        docs = [doc for doc in response["response"]["docs"] if doc["identifier"] in ids]
        response["response"]["docs"] = docs
        response["response"]["numFound"] = len(docs)
    return response


def _search_cfg(**overrides: Any) -> SearchConfig:
    return dataclasses.replace(SearchConfig(), **overrides)


def _app_cfg(
    search: SearchConfig | None = None,
    *,
    max_results: int = 3,
    preferred: tuple[str, ...] = ("USA", "World", "Europe"),
    max_7z_mb: int = 128,
) -> AppConfig:
    return AppConfig(
        ui=UIConfig(max_results=max_results, preferred_regions=preferred),
        search=search if search is not None else SearchConfig(),
        download=DownloadConfig(extract=ExtractConfig(max_7z_mb=max_7z_mb)),
    )


def _provider(
    fake: Any,
    *,
    clock: FakeClock | None = None,
    cache: Any = None,
) -> tuple[ArchiveOrgProvider, FakeClock]:
    active_clock = clock if clock is not None else FakeClock()
    provider = ArchiveOrgProvider(
        http_get_json=fake, cache=cache, sleep=active_clock.sleep, clock=active_clock.time
    )
    return provider, active_clock


def _candidate(**overrides: Any) -> RomCandidate:
    values: dict[str, Any] = {
        "identifier": "mgs-psx",
        "system": "psx",
        "title": "Metal Gear Solid (USA)",
        "filename": "Metal Gear Solid (USA).chd",
        "url": "https://archive.org/download/mgs-psx/Metal%20Gear%20Solid%20%28USA%29.chd",
        "size_bytes": 100,
        "region": "USA",
        "regions": ["USA"],
        "revision": None,
        "disc": None,
        "provider": "archive_org",
        "ia_source": "original",
        "md5": None,
        "sha1": None,
        "downloads": None,
        "is_archive": False,
        "is_bundle": False,
        "format": "chd",
        "score": 0.0,
    }
    values.update(overrides)
    return RomCandidate(**values)


class StaticProvider:
    """Minimal provider double used to test search_roms orchestration."""

    def __init__(
        self,
        candidates: list[RomCandidate] | None = None,
        *,
        warnings: list[str] | None = None,
        truncated: bool = False,
        total_found: int | None = None,
        error: BaseException | None = None,
    ) -> None:
        self.candidates = candidates or []
        self.last_warnings = list(warnings or [])
        self.last_truncated = truncated
        self.last_total_found = total_found
        self.last_cancelled = False
        self.error = error
        self.calls: list[dict[str, Any]] = []

    def search(
        self,
        query: str,
        system: str | None,
        region: str | None,
        max_results: int,
        cfg: Any,
        cancel: Any = None,
    ) -> list[RomCandidate]:
        self.calls.append(
            {
                "query": query,
                "system": system,
                "region": region,
                "max_results": max_results,
                "cfg": cfg,
                "cancel": cancel,
            }
        )
        if self.error is not None:
            raise self.error
        return copy.deepcopy(self.candidates[:max_results])


@pytest.fixture(scope="module")
def systems() -> dict[str, SystemInfo]:
    return load_systems()


# ---------------------------------------------------------------------------
# No-Intro tag extraction
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("Super Mario World (USA).sfc", ("USA", ["USA"], None)),
        ("Game (USA, Europe).zip", ("USA", ["USA", "Europe"], None)),
        ("Game (Japan, USA).zip", ("Japan", ["Japan", "USA"], None)),
        ("Game (USA, Australia).zip", ("USA", ["USA", "Australia"], None)),
        ("Game (France).zip", ("France", ["France"], None)),
        ("Game (Germany).zip", ("Germany", ["Germany"], None)),
        ("Game (Korea).zip", ("Korea", ["Korea"], None)),
        ("Game (Spain).zip", ("Spain", ["Spain"], None)),
        ("Game (Italy).zip", ("Italy", ["Italy"], None)),
        ("Game (Brazil).zip", ("Brazil", ["Brazil"], None)),
        ("Game (Australia).zip", ("Australia", ["Australia"], None)),
        ("Game (World).zip", ("World", ["World"], None)),
        ("Game (Europe).zip", ("Europe", ["Europe"], None)),
        ("Game (Japan).zip", ("Japan", ["Japan"], None)),
        ("Game (Canada).zip", ("Canada", ["Canada"], None)),
        ("Game (Netherlands).zip", ("Netherlands", ["Netherlands"], None)),
        ("Game (Sweden).zip", ("Sweden", ["Sweden"], None)),
        ("Game (China).zip", ("China", ["China"], None)),
        ("Game (Taiwan).zip", ("Taiwan", ["Taiwan"], None)),
        ("Game (Russia).zip", ("Russia", ["Russia"], None)),
        ("Game (Asia).zip", ("Asia", ["Asia"], None)),
        ("Game (United Kingdom).zip", ("United Kingdom", ["United Kingdom"], None)),
        ("Game (Mexico).zip", ("Mexico", ["Mexico"], None)),
        ("Game (Portugal).zip", ("Portugal", ["Portugal"], None)),
        ("Game.rom", (None, [], None)),
        ("Game (USA) (USA).zip", ("USA", ["USA"], None)),
    ],
)
def test_extract_region_canonical_regions(filename: str, expected: Any) -> None:
    assert extract_region(filename) == expected


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("Game (En,Fr,De,Es,It).zip", (None, [], None)),
        ("Game (En,Es).zip", (None, [], None)),
        ("Game (USA) (En,Fr,De,Es,It).zip", ("USA", ["USA"], None)),
        ("Game (Europe) (En,Fr,De,Es,It) (Rev 1).zip", ("Europe", ["Europe"], "Rev 1")),
    ],
)
def test_extract_region_language_tags_are_not_regions(filename: str, expected: Any) -> None:
    assert extract_region(filename) == expected


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("Game (USA) (Rev 1).zip", ("USA", ["USA"], "Rev 1")),
        ("Game (USA) (Rev A).zip", ("USA", ["USA"], "Rev A")),
        ("Game (USA) (Rev T).zip", ("USA", ["USA"], "Rev T")),
        ("Game (Japan) (v1.1).zip", ("Japan", ["Japan"], "v1.1")),
        ("Game (Europe) (v2.0).zip", ("Europe", ["Europe"], "v2.0")),
        ("Game (USA) (rev a).zip", ("USA", ["USA"], "Rev A")),
        ("Game (USA) (V1.2).zip", ("USA", ["USA"], "v1.2")),
    ],
)
def test_extract_region_revisions(filename: str, expected: Any) -> None:
    assert extract_region(filename) == expected


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("Game (USA) (Beta).zip", ("USA", ["USA"], None)),
        ("Game (USA) (Proto).zip", ("USA", ["USA"], None)),
        ("Game (USA) (Sample).zip", ("USA", ["USA"], None)),
        ("Game (USA) (Demo).zip", ("USA", ["USA"], None)),
        ("Game (USA) (Unl).zip", ("USA", ["USA"], None)),
        ("Game (USA) (Hack).zip", ("USA", ["USA"], None)),
        ("Game (USA) (Alt).zip", ("USA", ["USA"], None)),
        ("Game (Japan) (Beta) [T+Eng].zip", ("Japan", ["Japan"], None)),
        ("Game (USA) [T+Spa].zip", ("USA", ["USA"], None)),
        ("Game [T+Eng].zip", (None, [], None)),
        ("Game (Disc 1).chd", (None, [], None)),
        ("Game (Disc 1 of 2) (USA).chd", ("USA", ["USA"], None)),
        ("Game (CD 2) (Japan).cue", ("Japan", ["Japan"], None)),
    ],
)
def test_extract_region_states_translations_and_discs(filename: str, expected: Any) -> None:
    assert extract_region(filename) == expected


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("Game (north america).zip", ("USA", ["USA"], None)),
        ("Game (PAL).zip", ("Europe", ["Europe"], None)),
        ("Game (uk).zip", ("United Kingdom", ["United Kingdom"], None)),
        ("Game (usa, europe).zip", ("USA", ["USA", "Europe"], None)),
        ("Game (Switzerland).zip", ("Switzerland", ["Switzerland"], None)),
        ("Game (South Africa).zip", ("South Africa", ["South Africa"], None)),
        ("Game (denmark).zip", ("Denmark", ["Denmark"], None)),
    ],
)
def test_extract_region_aliases_and_fallback(filename: str, expected: Any) -> None:
    assert extract_region(filename) == expected


def test_normalize_region_uses_keyword_aliases() -> None:
    assert normalize_region("USA") == "USA"
    assert normalize_region("us") == "USA"
    assert normalize_region("north america") == "USA"
    assert normalize_region("eu") == "Europe"
    assert normalize_region("jp") == "Japan"
    assert normalize_region("Atlantis") is None
    assert normalize_region("") is None


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("Game (Disc 1).chd", 1),
        ("Game (Disc 2 of 3).chd", 2),
        ("Game (Disk 1).chd", 1),
        ("Game (Disk 4 of 4).chd", 4),
        ("Game (CD 5).bin", 5),
        ("Game (CD2).cue", 2),
        ("Game (Disc 10).chd", 10),
        ("Game (disc 3).chd", 3),
        ("Game [Disc 3].chd", 3),
        ("Amiga CD32 (USA).zip", None),
        ("Game (CD-i).zip", None),
        ("Game (USA).zip", None),
        ("Game (v1.1).zip", None),
        ("", None),
    ],
)
def test_extract_disc(filename: str, expected: int | None) -> None:
    assert extract_disc(filename) == expected


# ---------------------------------------------------------------------------
# Bundle detection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "title",
    [
        "Metal Gear Solid Collection",
        "Mega Collection Pack",
        "Game Pack",
        "Nintendo Set",
        "Game ROMs",
        "Retro Bundle",
        "Anthology of Games",
        "Classic Compilation",
        "Retro Game Bundle",
    ],
)
def test_is_bundle_candidate_keywords(title: str) -> None:
    assert is_bundle_candidate(title, title + ".zip") is True


@pytest.mark.parametrize(
    "title",
    [
        "Sunset Riders",
        "The Settlers",
        "Pac-Man",
        "Setup",
        "Settlers of Catan",
        "Super Mario World",
        "Metal Gear Solid (USA)",
    ],
)
def test_is_bundle_candidate_token_boundaries(title: str) -> None:
    assert is_bundle_candidate(title, "file.zip") is False


def test_is_bundle_candidate_heuristics() -> None:
    assert is_bundle_candidate("NES Emulator with Games", "x.zip") is True
    assert is_bundle_candidate("RetroArch NES Emulator", "x.zip") is False
    assert is_bundle_candidate("100 Games", "x.zip") is True
    assert is_bundle_candidate("2 in 1", "x.zip") is True
    assert is_bundle_candidate("10 in 1", "x.zip") is True
    assert is_bundle_candidate("4 in 1", "x.zip") is True
    assert is_bundle_candidate("Game A + Game B", "x.zip") is True
    assert is_bundle_candidate("Super Mario Bros. + Duck Hunt", "x.zip") is True
    assert is_bundle_candidate("Game (Japan) (Beta) [T+Eng].iso", "x.zip") is False
    assert is_bundle_candidate("Multi Game", "x.zip") is True
    assert is_bundle_candidate("Sonic & Knuckles", "x.zip") is False
    assert is_bundle_candidate("Super Mario World", "Super Mario World Collection.zip") is True
    assert is_bundle_candidate("", "Game Collection.zip") is True


# ---------------------------------------------------------------------------
# Scoring and sorting
# ---------------------------------------------------------------------------


def test_score_candidate_exact_formula_uses_candidate_downloads() -> None:
    candidate = _candidate(downloads=999)
    score = score_candidate(
        candidate, "Metal Gear Solid", ["USA", "World", "Europe"]
    )
    assert score == pytest.approx(6.5)


def test_score_candidate_downloads_none_and_zero() -> None:
    candidate = _candidate(downloads=None)
    assert score_candidate(candidate, "Metal Gear Solid", ["USA"]) == pytest.approx(6.0)
    candidate_with_downloads = _candidate(downloads=999)
    explicit_zero = score_candidate(
        candidate_with_downloads, "Metal Gear Solid", ["USA"], downloads=0
    )
    assert explicit_zero == pytest.approx(6.0)


def test_score_candidate_downloads_log_cap_and_negative() -> None:
    candidate = _candidate(downloads=None)
    capped = score_candidate(candidate, "Metal Gear Solid", [], downloads=10**12)
    assert capped == pytest.approx(6.0)
    huge = score_candidate(candidate, "Metal Gear Solid", [], downloads=1_000_000)
    assert huge == pytest.approx(6.0)
    negative = score_candidate(candidate, "Metal Gear Solid", [], downloads=-50)
    assert negative == pytest.approx(5.0)
    small = score_candidate(candidate, "Metal Gear Solid", [], downloads=9)
    assert small == pytest.approx(5.0 + 1.0 / 6.0)


def test_score_candidate_partial_token_match_and_exact_tokens() -> None:
    candidate = _candidate(
        title="Metal Gear",
        filename="x.chd",
        identifier="x",
        regions=[],
        downloads=None,
    )
    assert score_candidate(candidate, "Metal Gear Solid", []) == pytest.approx(
        round(5.0 * 2 / 3, 6)
    )
    substring = _candidate(title="Gearbox (USA)", filename="x.chd", regions=[])
    assert score_candidate(substring, "gear", []) == pytest.approx(0.0)
    exact = _candidate(title="Gear Works", filename="x.chd", regions=[])
    assert score_candidate(exact, "gear", []) == pytest.approx(5.0)


def test_score_candidate_excludes_stopwords_and_system_aliases() -> None:
    candidate = _candidate(
        system="gb",
        title="Super Mario Land",
        filename="Super Mario Land (USA).gb",
        identifier="gb-smland",
        regions=["USA"],
        downloads=None,
    )
    score = score_candidate(
        candidate, "the game boy super mario land", ["USA"]
    )
    assert score == pytest.approx(6.0)
    psx_candidate = _candidate(
        system="psx",
        title="Metal Gear Solid (USA)",
        filename="Metal Gear Solid (USA).chd",
        identifier="mgs",
        regions=[],
        downloads=None,
    )
    psx_score = score_candidate(
        psx_candidate, "Metal Gear Solid Sony PlayStation PSX", []
    )
    assert psx_score == pytest.approx(5.0)


def test_score_candidate_total_tokens_override() -> None:
    candidate = _candidate(
        title="Mario (USA)", filename="mario.chd", identifier="m", regions=[], downloads=None
    )
    assert score_candidate(candidate, "mario", [], total_tokens=5) == pytest.approx(1.0)
    assert score_candidate(candidate, "mario", [], total_tokens=0) == pytest.approx(0.0)
    assert score_candidate(candidate, "mario mario", [], total_tokens=2) == pytest.approx(
        5.0
    )


def test_score_candidate_region_bonus_and_bundle_penalty() -> None:
    preferred = ["USA", "World", "Europe"]
    base = _candidate(title="Nothing", filename="x.chd", regions=["USA"], downloads=None)
    assert score_candidate(
        _candidate(title="Nothing", filename="x.chd", regions=["USA"], downloads=None),
        "zzz",
        preferred,
    ) == pytest.approx(1.0)
    assert score_candidate(
        _candidate(title="Nothing", filename="x.chd", regions=["World"], downloads=None),
        "zzz",
        preferred,
    ) == pytest.approx(0.6)
    assert score_candidate(
        _candidate(title="Nothing", filename="x.chd", regions=["Europe"], downloads=None),
        "zzz",
        preferred,
    ) == pytest.approx(0.3)
    assert score_candidate(
        _candidate(title="Nothing", filename="x.chd", regions=["Japan"], downloads=None),
        "zzz",
        preferred,
    ) == pytest.approx(0.0)
    assert score_candidate(
        _candidate(
            title="Nothing",
            filename="x.chd",
            regions=["Japan", "World"],
            downloads=None,
        ),
        "zzz",
        preferred,
    ) == pytest.approx(0.6)
    assert score_candidate(
        _candidate(
            title="Nothing",
            filename="x.chd",
            regions=["Europe", "USA"],
            downloads=None,
        ),
        "zzz",
        preferred,
    ) == pytest.approx(1.0)
    assert score_candidate(
        _candidate(title="Nothing", filename="x.chd", regions=["usa"], downloads=None),
        "zzz",
        ["USA"],
    ) == pytest.approx(1.0)
    assert score_candidate(
        _candidate(title="Nothing", filename="x.chd", regions=["France"], downloads=None),
        "zzz",
        ["Japan", "USA", "Europe", "France"],
    ) == pytest.approx(0.0)
    bundle = _candidate(
        title="Nothing",
        filename="x.chd",
        regions=[],
        downloads=None,
        is_bundle=True,
    )
    assert score_candidate(bundle, "zzz", []) == pytest.approx(-2.0)
    bundled_match = _candidate(downloads=999, is_bundle=True)
    assert score_candidate(bundled_match, "Metal Gear Solid", preferred) == pytest.approx(
        4.5
    )
    assert base.score == 0.0


def test_sort_candidates_tie_break_and_score_order() -> None:
    tied = [
        _candidate(identifier="b", title="Zelda (USA)", filename="z.chd", regions=[]),
        _candidate(identifier="z", title="Alpha (USA)", filename="a.chd", regions=[]),
        _candidate(identifier="a", title="Alpha (USA)", filename="z.chd", regions=[]),
        _candidate(identifier="a", title="Alpha (USA)", filename="a.chd", regions=[]),
    ]
    ordered = sort_candidates(tied, "none", [])
    assert [c.filename for c in ordered] == ["a.chd", "z.chd", "a.chd", "z.chd"]
    assert [(c.title, c.identifier, c.filename) for c in ordered] == [
        ("Alpha (USA)", "a", "a.chd"),
        ("Alpha (USA)", "a", "z.chd"),
        ("Alpha (USA)", "z", "a.chd"),
        ("Zelda (USA)", "b", "z.chd"),
    ]
    assert all(c.score == pytest.approx(0.0) for c in ordered)

    scored = sort_candidates(
        [
            _candidate(title="Metal (USA)", filename="m.chd", downloads=None),
            _candidate(title="Metal Gear (USA)", filename="mg.chd", downloads=None),
            _candidate(title="Metal Gear Solid (USA)", filename="mgs.chd", downloads=None),
        ],
        "Metal Gear Solid",
        ["USA"],
    )
    assert [c.title for c in scored] == [
        "Metal Gear Solid (USA)",
        "Metal Gear (USA)",
        "Metal (USA)",
    ]
    assert scored[0].score > scored[1].score > scored[2].score


# ---------------------------------------------------------------------------
# Query construction
# ---------------------------------------------------------------------------


def _assert_balanced_query(query: str) -> None:
    depth = 0
    in_quote = False
    escaped = False
    for char in query:
        if in_quote:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_quote = False
            continue
        if char == '"':
            in_quote = True
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            assert depth >= 0
    assert depth == 0
    assert not in_quote
    assert not escaped


def _assert_no_operator_escapes(query: str) -> None:
    for escaped in (
        r"\(",
        r"\)",
        r"\:",
        r"\+",
        r"\-",
        r"\&",
        r"\|",
        r"\!",
        r"\{",
        r"\}",
        r"\[",
        r"\]",
        r"\^",
        r"\~",
        r"\*",
        r"\?",
        r"\/",
    ):
        assert escaped not in query, escaped


def test_build_query_escapes_lucene_specials_and_limits_length(systems: dict[str, SystemInfo]) -> None:
    raw = 'Sonic (USA): "Dash" + - && || ! { } [ ] ^ ~ * ? \\ /'
    escaped_raw = escape_lucene(raw)
    for escaped in (
        r"\(USA\)",
        r"\:",
        r"\"",
        r"\+",
        r"\-",
        r"\&",
        r"\|",
        r"\!",
        r"\{",
        r"\}",
        r"\[",
        r"\]",
        r"\^",
        r"\~",
        r"\*",
        r"\?",
        r"\\",
        r"\/",
    ):
        assert escaped in escaped_raw, escaped
    query = build_query(raw, "snes", 512, systems=systems)
    expected_inner = raw.replace("\\", "\\\\").replace('"', '\\"')
    assert f'title:("{expected_inner}")' in query
    assert "Sonic" in query
    assert "mediatype:software" in query
    assert "description:" not in query
    assert "text:" not in query
    assert len(query) <= 512
    assert "\n" not in query
    _assert_no_operator_escapes(query)
    _assert_balanced_query(query)
    assert query.endswith("AND mediatype:software)")

    short_query = build_query('Sonic (USA): "Dash"', "snes", 256, systems=systems)
    for field_name in ("title:", "identifier:", "subject:"):
        assert field_name in short_query
    assert "description:" not in short_query
    assert "text:" not in short_query
    assert 'title:("Sonic (USA): \\"Dash\\"")' in short_query
    _assert_no_operator_escapes(short_query)
    _assert_balanced_query(short_query)


def test_build_query_drops_system_hints_and_uses_mediatype(
    systems: dict[str, SystemInfo],
) -> None:
    query = build_query("Chrono Trigger", "snes", 256, systems=systems)
    assert query == (
        '((title:("Chrono Trigger") OR identifier:("Chrono Trigger") '
        'OR subject:("Chrono Trigger")) AND mediatype:software)'
    )
    assert "snes" not in query.casefold()
    assert "Super Nintendo" not in query
    _assert_balanced_query(query)

    no_system = build_query("Chrono Trigger", None, 256, systems=systems)
    assert no_system == query


def test_build_query_uses_subject_for_numeric_titles_without_arcade_hint(
    systems: dict[str, SystemInfo],
) -> None:
    query = build_query("1943", "fbneo", 256, systems=systems)
    assert 'title:("1943")' in query
    assert 'identifier:("1943")' in query
    assert 'subject:("1943")' in query
    assert "mediatype:software" in query
    assert "arcade" not in query.casefold()
    assert "text:" not in query
    assert len(query) <= 256
    _assert_balanced_query(query)

    mame_query = build_query("1943", "mame", 256, systems=systems)
    assert mame_query == query

    no_system = build_query("1943", None, 256, systems=systems)
    assert no_system == query


def test_build_query_aliases_expand_dedupe_and_fit_budget(
    systems: dict[str, SystemInfo],
) -> None:
    base = build_query("Metal Gear Solid", "psx", 256, systems=systems)
    expanded = build_query(
        "Metal Gear Solid",
        "psx",
        512,
        systems=systems,
        aliases=[
            "Metal Gear Solid",
            "metal gear solid",
            "Canonical Title",
            "Canonical Title",
            "Second Alias",
        ],
    )
    assert len(expanded) <= 512
    assert expanded.count('title:("Metal Gear Solid")') == 1
    assert expanded.count('title:("Canonical Title")') == 1
    assert expanded.count('title:("Second Alias")') == 1
    assert 'identifier:("Canonical Title")' in expanded
    assert 'subject:("Canonical Title")' in expanded
    assert "mediatype:software" in expanded
    assert "description:" not in expanded
    assert "text:" not in expanded
    assert len(base) < len(expanded)
    _assert_balanced_query(expanded)
    assert expanded.endswith("AND mediatype:software)")

    limited = build_query(
        "Metal Gear Solid",
        "psx",
        256,
        systems=systems,
        aliases=["Canonical Title", "Second Alias"],
    )
    assert len(limited) <= 256
    assert 'title:("Canonical Title")' in limited
    assert "Second Alias" not in limited
    _assert_balanced_query(limited)

    bounded = build_query(
        "A",
        "psx",
        160,
        systems=systems,
        aliases=["X" * 400, "Short"],
    )
    assert len(bounded) <= 160
    assert "X" * 20 not in bounded
    assert 'title:("Short")' in bounded
    _assert_balanced_query(bounded)

    tiny = build_query(
        "Metal Gear Solid",
        "psx",
        64,
        systems=systems,
        aliases=["Canonical Title"],
    )
    assert 0 < len(tiny) <= 64
    assert "mediatype:software" in tiny
    assert not tiny.endswith("\\")
    _assert_balanced_query(tiny)
    assert tiny.endswith("AND mediatype:software)")


def test_build_query_quotes_hyphenated_titles_and_aliases(
    systems: dict[str, SystemInfo],
) -> None:
    query = build_query(
        "Metal Gear Solid",
        "psx",
        256,
        systems=systems,
        aliases=[
            "Metal Gear Solid",
            "metal gear solid",
            "Metal Gear Solid - Integral",
        ],
    )
    assert len(query) <= 256
    assert query.count('title:("Metal Gear Solid")') == 1
    assert query.count('title:("Metal Gear Solid - Integral")') == 1
    assert 'identifier:("Metal Gear Solid - Integral")' in query
    assert 'subject:("Metal Gear Solid - Integral")' in query
    assert r"\-" not in query
    _assert_no_operator_escapes(query)
    _assert_balanced_query(query)
    assert query.endswith("AND mediatype:software)")

    spider = build_query("Spider-Man", "psx", 256, systems=systems)
    assert 'title:("Spider-Man")' in spider
    assert r"\-" not in spider
    _assert_balanced_query(spider)


def test_build_query_quotes_special_titles_safely_at_all_limits(
    systems: dict[str, SystemInfo],
) -> None:
    cases = [
        ("Spider-Man", 'title:("Spider-Man")'),
        (
            "Metal Gear Solid - Integral",
            'title:("Metal Gear Solid - Integral")',
        ),
        ("Assassin's Creed", 'title:("Assassin\'s Creed")'),
        (
            "Game: Special + Edition (USA)",
            'title:("Game: Special + Edition (USA)")',
        ),
        (
            'Quote "Test" \\ Path',
            'title:("Quote \\"Test\\" \\\\ Path")',
        ),
    ]
    for raw, expected_clause in cases:
        query = build_query(raw, "psx", 256, systems=systems)
        assert expected_clause in query
        assert query.startswith("((title:(")
        assert query.endswith("AND mediatype:software)")
        assert len(query) <= 256
        _assert_no_operator_escapes(query)
        _assert_balanced_query(query)
        for limit in (32, 64, 256):
            bounded = build_query(raw, "psx", limit, systems=systems)
            assert 0 < len(bounded) <= limit
            assert bounded.endswith("AND mediatype:software)")
            _assert_no_operator_escapes(bounded)
            _assert_balanced_query(bounded)


def test_build_query_truncation_and_safe_ends(systems: dict[str, SystemInfo]) -> None:
    long_query = build_query("a" * 500, "psx", 256, systems=systems)
    assert 0 < len(long_query) <= 256
    assert not long_query.endswith("\\")
    assert "mediatype:software" in long_query
    assert long_query.endswith("AND mediatype:software)")
    _assert_balanced_query(long_query)
    short_query = build_query("Game (USA) " * 30, "psx", 64, systems=systems)
    assert 0 < len(short_query) <= 64
    assert not short_query.endswith("\\")
    assert "mediatype:software" in short_query
    assert short_query.endswith("AND mediatype:software)")
    _assert_balanced_query(short_query)
    tiny = build_query("Game (USA) Test", None, 32, systems=systems)
    assert 0 < len(tiny) <= 32
    assert not tiny.endswith("\\")
    assert "mediatype:software" in tiny
    assert tiny.endswith("AND mediatype:software)")
    _assert_balanced_query(tiny)
    assert build_query("", "psx", 256, systems=systems) == ""
    assert build_query("   ", None, 256, systems=systems) == ""


def test_build_query_cleans_controls_and_escape_function() -> None:
    query = build_query("Metal\x1b[31m Gear\nSolid\t", None, 256)
    assert "\x1b" not in query
    assert "\n" not in query
    assert "\t" not in query
    assert 'title:("Metal Gear Solid")' in query
    _assert_balanced_query(query)
    assert escape_lucene("+") == "\\+"
    assert escape_lucene("a\\b") == "a\\\\b"
    assert escape_lucene(None) == ""  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Provider: parameters, metadata parsing, caching, delays
# ---------------------------------------------------------------------------


def test_provider_search_parameters_headers_timeout_and_metadata_params(
    systems: dict[str, SystemInfo],
) -> None:
    fake = ArchiveFake(
        search_responses={1: _search_response(["mgs-psx-usa"])},
        metadata=METADATA_FIXTURES,
    )
    provider, clock = _provider(fake)
    cfg = _search_cfg(
        metadata_delay_ms=0, page_size=50, max_pages=2, timeout_s=17, retries=2
    )
    candidates = provider.search("Metal Gear Solid", "psx", None, 5, cfg)
    assert len(candidates) == 5
    assert len(fake.search_calls) == 1
    call = fake.search_calls[0]
    params = call["params"]
    assert call["url"] == ARCHIVE_SEARCH_URL
    assert params["q"] == build_query("Metal Gear Solid", "psx", 256, systems=systems)
    assert "mediatype:software" in params["q"]
    assert "description:" not in params["q"]
    assert "text:" not in params["q"]
    assert params["fl[]"] == [
        "identifier",
        "title",
        "item_size",
        "downloads",
        "mediatype",
        "subject",
        "format",
        "collection",
        "emulator",
        "emulator_ext",
    ]
    assert params["sort[]"] == "downloads desc"
    assert params["rows"] == 50
    assert params["page"] == 1
    assert params["output"] == "json"
    assert set(params) == {"q", "fl[]", "sort[]", "rows", "page", "output"}
    assert call["timeout"] == 17
    assert call["retries"] == 2
    assert call["headers"]["User-Agent"] == USER_AGENT
    assert "KNULLI" in USER_AGENT
    assert "Anbernic RG40XX H" in USER_AGENT
    assert call["headers"]["Accept-Encoding"] == "identity"
    assert call["headers"]["Connection"] == "close"

    assert len(fake.metadata_calls) == 1
    meta_call = fake.metadata_calls[0]
    assert meta_call["url"] == "https://archive.org/metadata/mgs-psx-usa/files"
    assert meta_call["params"] == {"start": 0, "count": 200}
    assert meta_call["timeout"] == 17
    assert meta_call["headers"]["User-Agent"] == USER_AGENT
    assert clock.sleeps == []
    assert provider.last_truncated is True
    assert provider.last_total_found == 9


def test_list_item_files_parses_fields_and_filters_junk(
    systems: dict[str, SystemInfo],
) -> None:
    fake = ArchiveFake(metadata=METADATA_FIXTURES)
    provider, _ = _provider(fake)
    allowed = set(systems["psx"].extensions) | {"rar", "xml", "sqlite", "jpg", "png"}
    cfg = _search_cfg(metadata_delay_ms=0)
    records = provider.list_item_files("mgs-psx-usa", allowed, cfg)
    names = [record["name"] for record in records]
    assert names == [
        "Metal Gear Solid (USA) (Disc 1).chd",
        "Metal Gear Solid (USA, Europe) (Rev 1).cue",
        "Metal Gear Solid (USA) (v1.1).pbp",
        "Metal Gear Solid (Japan) (Beta) [T+Eng].iso",
        "Metal Gear Solid (USA) (Disc 2 of 2).chd",
        "Metal Gear Solid (USA) (Sample).iso",
        "Metal Gear Solid (USA) (Disc 1) [!].iso",
        "Metal Gear Solid (USA) (Disc 1).cue",
        "Metal Gear Solid (USA)/nested (USA).iso",
    ]
    assert set(records[0]) == {"name", "size", "format", "md5", "sha1", "source"}
    first = records[0]
    assert first["size"] == 734003200
    assert isinstance(first["size"], int)
    assert first["md5"] == "d41d8cd98f00b204e9800998ecf8427e"
    assert first["sha1"] == "da39a3ee5e6b4b0d3255bfef95601890afd80709"
    assert first["format"] == "CHD"
    assert first["source"] == "original"

    no_size = records[2]
    assert no_size["size"] is None
    assert no_size["md5"] is None
    assert no_size["sha1"] is None
    invalid_size = records[7]
    assert invalid_size["size"] is None
    assert invalid_size["md5"] is None
    assert invalid_size["sha1"] is None

    joined = "\n".join(names).casefold()
    for forbidden in (
        "[bios]",
        ".rar",
        "derivative",
        "__ia_thumb",
        "item tile",
        "scan",
        "_meta.xml",
        "_files.xml",
        "_meta.sqlite",
        "box art",
        "_thumb.iso",
    ):
        assert forbidden not in joined
    assert "Metal Gear Solid (USA) (Disc 1)" not in names

    assert len(fake.metadata_calls) == 1
    assert fake.metadata_calls[0]["params"] == {"start": 0, "count": 200}


def test_list_item_files_supports_all_response_shapes_and_missing_item() -> None:
    fake = ArchiveFake(metadata=METADATA_FIXTURES)
    provider, _ = _provider(fake)
    cfg = _search_cfg(metadata_delay_ms=0)
    europe = provider.list_item_files("mgs-psx-europe", PSX_EXTENSIONS, cfg)
    assert [record["name"] for record in europe] == [
        "Metal Gear Solid (Europe) (Disc 1).chd",
        "Metal Gear Solid (En,Fr,De,Es,It).cue",
    ]
    assert europe[0]["md5"] == "b1946ac92492d2347c6235b4d2611184"
    assert europe[0]["sha1"] is None
    japan = provider.list_item_files("mgs-psx-japan", PSX_EXTENSIONS, cfg)
    assert [record["name"] for record in japan] == [
        "Metal Gear Solid (Japan) (Disc 1).chd",
        "Metal Gear Solid (Japan) (Rev A).cue",
    ]
    snes = provider.list_item_files("snes-chrono-7z", SNES_EXTENSIONS, cfg)
    assert [record["name"] for record in snes] == [
        "Chrono Trigger (USA).7z",
        "Chrono Trigger (USA) (Alt).7z",
        "Chrono Trigger (USA).zip",
        "Chrono Trigger (USA) (Rev A).sfc",
    ]
    assert snes[1]["size"] is None
    assert snes[0]["size"] == 52428800
    missing = provider.list_item_files("missing-item", PSX_EXTENSIONS, cfg)
    assert missing == []
    assert len(fake.metadata_calls) == 4


def test_list_item_files_truncation_count_and_identifier_encoding() -> None:
    minimal = {"files": [{"name": "Game (USA).chd", "size": "10", "format": "CHD", "source": "original"}]}
    fake = ArchiveFake(metadata={**METADATA_FIXTURES, "my item": minimal})
    provider, _ = _provider(fake)

    cfg_two = _search_cfg(metadata_delay_ms=0, max_files_per_item=2)
    first_two = provider.list_item_files("mgs-psx-usa", PSX_EXTENSIONS, cfg_two)
    assert [record["name"] for record in first_two] == [
        "Metal Gear Solid (USA) (Disc 1).chd",
        "Metal Gear Solid (USA, Europe) (Rev 1).cue",
    ]
    assert provider.last_truncated is True
    assert fake.metadata_calls[-1]["params"] == {"start": 0, "count": 2}
    assert len(fake.metadata_calls) == 1

    full_fake = ArchiveFake(metadata={**METADATA_FIXTURES, "my item": minimal})
    full_provider, _ = _provider(full_fake)
    cfg_big = _search_cfg(metadata_delay_ms=0, max_files_per_item=200)
    many = full_provider.list_item_files("mgs-psx-usa", PSX_EXTENSIONS, cfg_big)
    assert len(many) == 9
    assert full_provider.last_truncated is False
    assert full_fake.metadata_calls[-1]["params"] == {"start": 0, "count": 200}
    cached = full_provider.list_item_files("mgs-psx-usa", PSX_EXTENSIONS, cfg_big)
    assert [record["name"] for record in cached] == [record["name"] for record in many]
    assert len(full_fake.metadata_calls) == 1

    no_trunc_fake = ArchiveFake(metadata={"small": minimal})
    no_trunc_provider, _ = _provider(no_trunc_fake)
    fewer = no_trunc_provider.list_item_files("small", PSX_EXTENSIONS, cfg_big)
    assert len(fewer) == 1
    assert no_trunc_provider.last_truncated is False

    encoded = full_provider.list_item_files("my item", PSX_EXTENSIONS, cfg_big)
    assert len(encoded) == 1
    assert full_fake.metadata_calls[-1]["url"] == "https://archive.org/metadata/my%20item/files"
    assert full_provider.list_item_files("", PSX_EXTENSIONS, cfg_big) == []
    assert full_provider.list_item_files("bad/id", PSX_EXTENSIONS, cfg_big) == []


def test_list_item_files_metadata_error_and_invalid_shape() -> None:
    fake = ArchiveFake(metadata=METADATA_FIXTURES)
    provider, _ = _provider(fake)
    cfg = _search_cfg(metadata_delay_ms=0)
    error_provider = ArchiveOrgProvider(
        http_get_json=lambda *a, **k: {"error": "bad metadata"}, sleep=lambda _: None
    )
    assert error_provider.list_item_files("mgs-psx-usa", PSX_EXTENSIONS, cfg) == []
    assert any("provider_error" in warning for warning in error_provider.last_warnings)

    invalid_provider = ArchiveOrgProvider(
        http_get_json=lambda *a, **k: "not an object", sleep=lambda _: None
    )
    assert invalid_provider.list_item_files("mgs-psx-usa", PSX_EXTENSIONS, cfg) == []
    assert "invalid_metadata_response" in invalid_provider.last_warnings

    raising_provider = ArchiveOrgProvider(
        http_get_json=lambda *a, **k: (_ for _ in ()).throw(
            HttpError(503, "https://archive.org/metadata/x/files", "unavailable")
        ),
        sleep=lambda _: None,
    )
    assert raising_provider.list_item_files("mgs-psx-usa", PSX_EXTENSIONS, cfg) == []
    assert any(
        "metadata_error" in warning and "unavailable" in warning
        for warning in raising_provider.last_warnings
    )


def test_metadata_cache_ttl_and_external_cache_mapping() -> None:
    fake = ArchiveFake(metadata=METADATA_FIXTURES)
    shared: dict[str, Any] = {}
    clock = FakeClock()
    provider, _ = _provider(fake, clock=clock, cache=shared)
    cfg = _search_cfg(metadata_delay_ms=0, cache_ttl_s=10)
    first = provider.list_item_files("mgs-psx-usa", PSX_EXTENSIONS, cfg)
    assert "mgs-psx-usa" in shared
    second = provider.list_item_files("mgs-psx-usa", PSX_EXTENSIONS, cfg)
    assert first == second
    assert len(fake.metadata_calls) == 1
    clock.advance(9)
    provider.list_item_files("mgs-psx-usa", PSX_EXTENSIONS, cfg)
    assert len(fake.metadata_calls) == 1
    clock.advance(2)
    provider.list_item_files("mgs-psx-usa", PSX_EXTENSIONS, cfg)
    assert len(fake.metadata_calls) == 2


def test_metadata_cache_lru_evicts_oldest_entry() -> None:
    metadata = {
        "item-1": MINIMAL_METADATA,
        "item-2": MINIMAL_METADATA,
        "item-3": MINIMAL_METADATA,
    }
    fake = ArchiveFake(metadata=metadata)
    clock = FakeClock()
    provider, _ = _provider(fake, clock=clock)
    cfg = _search_cfg(metadata_delay_ms=0, cache_max_entries=2, cache_ttl_s=3600)
    provider.list_item_files("item-1", PSX_EXTENSIONS, cfg)
    provider.list_item_files("item-2", PSX_EXTENSIONS, cfg)
    provider.list_item_files("item-1", PSX_EXTENSIONS, cfg)
    assert len(fake.metadata_calls) == 2
    provider.list_item_files("item-3", PSX_EXTENSIONS, cfg)
    assert len(fake.metadata_calls) == 3
    provider.list_item_files("item-1", PSX_EXTENSIONS, cfg)
    assert len(fake.metadata_calls) == 3
    provider.list_item_files("item-3", PSX_EXTENSIONS, cfg)
    assert len(fake.metadata_calls) == 3
    provider.list_item_files("item-2", PSX_EXTENSIONS, cfg)
    assert len(fake.metadata_calls) == 4
    called = [_metadata_identifier(call["url"]) for call in fake.metadata_calls]
    assert called == ["item-1", "item-2", "item-3", "item-2"]


def test_metadata_cache_once_per_identifier_during_search(systems: dict[str, SystemInfo]) -> None:
    fake = ArchiveFake(
        search_responses={1: _search_response(["mgs-psx-usa", "mgs-psx-europe"])},
        metadata=METADATA_FIXTURES,
    )
    provider, clock = _provider(fake)
    cfg = _search_cfg(metadata_delay_ms=0, metadata_workers=1)
    provider.search("Metal Gear Solid", "psx", None, 20, cfg)
    assert [  # both items probed once
        _metadata_identifier(call["url"]) for call in fake.metadata_calls
    ] == ["mgs-psx-usa", "mgs-psx-europe"]
    provider.search("Metal Gear Solid", "psx", None, 20, cfg)
    assert len(fake.metadata_calls) == 2
    assert len(fake.search_calls) == 2
    assert clock.sleeps == []


def test_metadata_delay_sleeps_between_network_calls_not_cache_hits(
    systems: dict[str, SystemInfo],
) -> None:
    fake = ArchiveFake(
        search_responses={
            1: _search_response(["mgs-psx-usa", "mgs-psx-europe", "mgs-psx-japan"])
        },
        metadata=METADATA_FIXTURES,
    )
    provider, clock = _provider(fake)
    cfg = _search_cfg(metadata_delay_ms=250, metadata_workers=1)
    provider.search("Metal Gear Solid", "psx", None, 20, cfg)
    assert len(fake.metadata_calls) == 3
    assert clock.sleeps == [0.25, 0.25]
    provider.search("Metal Gear Solid", "psx", None, 20, cfg)
    assert len(fake.metadata_calls) == 3
    assert clock.sleeps == [0.25, 0.25]

    single_fake = ArchiveFake(
        search_responses={1: _search_response(["mgs-psx-usa"])},
        metadata=METADATA_FIXTURES,
    )
    single_provider, single_clock = _provider(single_fake)
    single_provider.search("Metal Gear Solid", "psx", None, 5, cfg)
    assert single_clock.sleeps == []


def test_search_probes_metadata_only_for_preselected_max_items(
    systems: dict[str, SystemInfo],
) -> None:
    docs = [
        {"identifier": "d-low", "title": "Other Game", "downloads": 999},
        {"identifier": "d-mid", "title": "Metal Game", "downloads": 100},
        {"identifier": "d-two", "title": "Metal Gear", "downloads": 1000},
        {"identifier": "d-high-lower", "title": "Metal Gear Solid", "downloads": 5},
        {"identifier": "d-high-top", "title": "Metal Gear Solid", "downloads": 50},
        {"identifier": "d-extra", "title": "Metal Gear Solid", "downloads": 1},
    ]
    metadata = {doc["identifier"]: MINIMAL_METADATA for doc in docs}
    fake = ArchiveFake(
        search_responses={1: {"response": {"numFound": len(docs), "docs": docs}}},
        metadata=metadata,
    )
    provider, _ = _provider(fake)
    cfg = _search_cfg(metadata_delay_ms=0, max_items=2, metadata_workers=1)
    candidates = provider.search("Metal Gear Solid", "psx", None, 10, cfg)
    probed = [_metadata_identifier(call["url"]) for call in fake.metadata_calls]
    assert probed == ["d-high-top", "d-high-lower"]
    assert len(candidates) == 2
    assert all(candidate.identifier in {"d-high-top", "d-high-lower"} for candidate in candidates)


def test_pagination_stops_on_short_page_and_respects_max_pages(
    systems: dict[str, SystemInfo],
) -> None:
    page_one = {
        "response": {
            "docs": [
                {"identifier": "p1-a", "title": "Metal Gear Solid A", "downloads": 1},
                {"identifier": "p1-b", "title": "Metal Gear Solid B", "downloads": 1},
            ]
        }
    }
    page_two = {
        "response": {
            "docs": [
                {"identifier": "p2-a", "title": "Metal Gear Solid C", "downloads": 1}
            ]
        }
    }
    metadata = {
        "p1-a": MINIMAL_METADATA,
        "p1-b": MINIMAL_METADATA,
        "p2-a": MINIMAL_METADATA,
    }
    fake = ArchiveFake(search_responses={1: page_one, 2: page_two}, metadata=metadata)
    provider, _ = _provider(fake)
    cfg = _search_cfg(metadata_delay_ms=0, page_size=2, max_pages=3)
    candidates = provider.search("Metal Gear Solid", "psx", None, 10, cfg)
    assert [call["params"]["page"] for call in fake.search_calls] == [1, 2]
    assert [call["params"]["rows"] for call in fake.search_calls] == [2, 2]
    assert len(candidates) == 3

    full_page_one = {
        "response": {
            "docs": [
                {"identifier": "f1-a", "title": "Metal Gear Solid A", "downloads": 1},
                {"identifier": "f1-b", "title": "Metal Gear Solid B", "downloads": 1},
            ]
        }
    }
    full_page_two = {
        "response": {
            "docs": [
                {"identifier": "f2-a", "title": "Metal Gear Solid C", "downloads": 1},
                {"identifier": "f2-b", "title": "Metal Gear Solid D", "downloads": 1},
            ]
        }
    }
    full_fake = ArchiveFake(
        search_responses={1: full_page_one, 2: full_page_two},
        metadata={key: MINIMAL_METADATA for key in ("f1-a", "f1-b", "f2-a", "f2-b")},
    )
    full_provider, _ = _provider(full_fake)
    full_cfg = _search_cfg(metadata_delay_ms=0, page_size=2, max_pages=2)
    full_provider.search("Metal Gear Solid", "psx", None, 10, full_cfg)
    assert [call["params"]["page"] for call in full_fake.search_calls] == [1, 2]


def test_pagination_never_requests_page_times_rows_above_10000(
    systems: dict[str, SystemInfo],
) -> None:
    base_doc = {"identifier": "bulk", "title": "Bulk Game", "downloads": 1}

    def full_page(rows: int) -> dict[str, Any]:
        return {
            "response": {
                "numFound": rows,
                "docs": [dict(base_doc) for _ in range(rows)],
            }
        }

    fake_limit = ArchiveFake(
        search_responses={1: full_page(6000), 2: full_page(6000)},
        metadata={"bulk": MINIMAL_METADATA},
    )
    provider_limit, _ = _provider(fake_limit)
    cfg_limit = _search_cfg(metadata_delay_ms=0, page_size=6000, max_pages=2, max_items=1)
    provider_limit.search("Bulk Game", "psx", None, 5, cfg_limit)
    assert [call["params"]["page"] for call in fake_limit.search_calls] == [1]

    fake_boundary = ArchiveFake(
        search_responses={1: full_page(5000), 2: full_page(5000)},
        metadata={"bulk": MINIMAL_METADATA},
    )
    provider_boundary, _ = _provider(fake_boundary)
    cfg_boundary = _search_cfg(
        metadata_delay_ms=0, page_size=5000, max_pages=2, max_items=1
    )
    provider_boundary.search("Bulk Game", "psx", None, 5, cfg_boundary)
    assert [call["params"]["page"] for call in fake_boundary.search_calls] == [1, 2]


# ---------------------------------------------------------------------------
# Provider search candidate construction
# ---------------------------------------------------------------------------


def test_provider_search_builds_candidates_for_single_item(
    systems: dict[str, SystemInfo],
) -> None:
    fake = ArchiveFake(
        search_responses={1: _search_response(["mgs-psx-usa"])},
        metadata=METADATA_FIXTURES,
    )
    provider, _ = _provider(fake)
    cfg = _search_cfg(metadata_delay_ms=0)
    candidates = provider.search("Metal Gear Solid", "psx", None, 50, cfg)
    assert len(candidates) == 9
    by_name = {candidate.filename: candidate for candidate in candidates}
    spec = by_name["Metal Gear Solid (USA) (Disc 1).chd"]
    assert spec.identifier == "mgs-psx-usa"
    assert spec.system == "psx"
    assert spec.title == "Metal Gear Solid (USA)"
    assert spec.size_bytes == 734003200
    assert spec.region == "USA"
    assert spec.regions == ["USA"]
    assert spec.revision is None
    assert spec.disc == 1
    assert spec.provider == "archive_org"
    assert spec.ia_source == "original"
    assert spec.md5 == "d41d8cd98f00b204e9800998ecf8427e"
    assert spec.sha1 == "da39a3ee5e6b4b0d3255bfef95601890afd80709"
    assert spec.downloads == 5000
    assert spec.is_archive is False
    assert spec.is_bundle is False
    assert spec.format == "chd"
    assert spec.url == (
        "https://archive.org/download/mgs-psx-usa/"
        "Metal%20Gear%20Solid%20%28USA%29%20%28Disc%201%29.chd"
    )
    assert spec.score > 0

    rev = by_name["Metal Gear Solid (USA, Europe) (Rev 1).cue"]
    assert rev.region == "USA"
    assert rev.regions == ["USA", "Europe"]
    assert rev.revision == "Rev 1"
    assert rev.disc is None
    assert rev.size_bytes == 12345
    assert rev.md5 is None
    assert rev.sha1 is None

    version = by_name["Metal Gear Solid (USA) (v1.1).pbp"]
    assert version.revision == "v1.1"
    assert version.size_bytes is None

    translation = by_name["Metal Gear Solid (Japan) (Beta) [T+Eng].iso"]
    assert translation.region == "Japan"
    assert translation.regions == ["Japan"]
    assert translation.revision is None
    assert translation.disc is None
    assert translation.size_bytes == 456789

    disc_two = by_name["Metal Gear Solid (USA) (Disc 2 of 2).chd"]
    assert disc_two.disc == 2

    bracket = by_name["Metal Gear Solid (USA) (Disc 1) [!].iso"]
    assert bracket.url == (
        "https://archive.org/download/mgs-psx-usa/"
        "Metal%20Gear%20Solid%20%28USA%29%20%28Disc%201%29%20%5B%21%5D.iso"
    )
    nested = by_name["Metal Gear Solid (USA)/nested (USA).iso"]
    assert nested.url == (
        "https://archive.org/download/mgs-psx-usa/"
        "Metal%20Gear%20Solid%20%28USA%29/nested%20%28USA%29.iso"
    )


def test_provider_search_bundle_flag_and_identifier_encoding(
    systems: dict[str, SystemInfo],
) -> None:
    minimal = {
        "files": [
            {"name": "Game (USA).chd", "size": "10", "format": "CHD", "source": "original"}
        ]
    }
    fake = ArchiveFake(
        search_responses={
            1: {
                "response": {
                    "docs": [
                        {
                            "identifier": "my item",
                            "title": "Metal Gear Solid Collection Pack (USA)",
                            "downloads": 10,
                        }
                    ]
                }
            }
        },
        metadata={"my item": minimal},
    )
    provider, _ = _provider(fake)
    cfg = _search_cfg(metadata_delay_ms=0)
    candidates = provider.search("Metal Gear Solid", "psx", None, 5, cfg)
    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.is_bundle is True
    assert candidate.url == "https://archive.org/download/my%20item/Game%20%28USA%29.chd"
    assert candidate.identifier == "my item"


def test_provider_skips_bios_items_before_metadata(systems: dict[str, SystemInfo]) -> None:
    fake = ArchiveFake(
        search_responses={1: _search_response(["mgs-psx-bios", "mgs-psx-usa"])},
        metadata=METADATA_FIXTURES,
    )
    provider, _ = _provider(fake)
    cfg = _search_cfg(metadata_delay_ms=0)
    candidates = provider.search("Metal Gear Solid", "psx", None, 50, cfg)
    probed = [_metadata_identifier(call["url"]) for call in fake.metadata_calls]
    assert probed == ["mgs-psx-usa"]
    assert candidates
    assert all("[bios]" not in candidate.filename.casefold() for candidate in candidates)


# ---------------------------------------------------------------------------
# search_roms end-to-end with fixtures
# ---------------------------------------------------------------------------


def test_search_roms_end_to_end_fixture(systems: dict[str, SystemInfo]) -> None:
    fake = ArchiveFake(
        search_responses={1: copy.deepcopy(SEARCH_FIXTURE)},
        metadata=METADATA_FIXTURES,
    )
    provider, clock = _provider(fake)
    cfg = _app_cfg(
        search=_search_cfg(metadata_delay_ms=0, metadata_workers=1), max_results=3
    )
    result = search_roms(
        "Metal Gear Solid", "psx", None, cfg, systems, provider=provider
    )
    assert isinstance(result, SearchResult)
    assert result.query == "Metal Gear Solid"
    assert result.system == "psx"
    assert result.region is None
    assert result.provider == "archive_org"
    assert result.created_at
    assert len(result.candidates) == 3
    assert result.total_found is not None and result.total_found == 15
    assert result.truncated is True
    assert result.warnings == []
    assert clock.sleeps == []
    assert len(fake.search_calls) == 1

    probed = [_metadata_identifier(call["url"]) for call in fake.metadata_calls]
    assert probed == [
        "mgs-psx-usa",
        "mgs-psx-japan",
        "mgs-psx-europe",
        "mgs-psx-bundle",
        "snes-chrono-7z",
    ]
    assert "mgs-psx-bios" not in probed

    scores = [candidate.score for candidate in result.candidates]
    assert scores == sorted(scores, reverse=True)
    for candidate in result.candidates:
        assert candidate.provider == "archive_org"
        assert candidate.ia_source == "original"
        assert candidate.url.startswith("https://archive.org/download/")
        assert "mediatype" not in candidate.url
        assert candidate.format in PSX_EXTENSIONS
        assert candidate.is_archive is False
        assert candidate.score == pytest.approx(
            score_candidate(
                candidate,
                "Metal Gear Solid",
                cfg.ui.preferred_regions,
            )
        )


def test_search_roms_candidate_details_regions_revisions_discs_and_urls(
    systems: dict[str, SystemInfo],
) -> None:
    fake = ArchiveFake(
        search_responses={1: copy.deepcopy(SEARCH_FIXTURE)},
        metadata=METADATA_FIXTURES,
    )
    provider, _ = _provider(fake)
    cfg = _app_cfg(search=_search_cfg(metadata_delay_ms=0), max_results=3)
    result = search_roms(
        "Metal Gear Solid",
        "psx",
        None,
        cfg,
        systems,
        provider=provider,
        max_results=50,
    )
    assert len(result.candidates) == 15
    assert result.truncated is False
    names = {candidate.filename for candidate in result.candidates}
    for forbidden in (
        "[BIOS] Metal Gear Solid (USA).iso",
        "Metal Gear Solid (USA).rar",
        "Metal Gear Solid (USA) (Derivative).iso",
        "__ia_thumb.jpg",
        "Item Tile.jpg",
        "Metal Gear Solid (USA) (Scan).iso",
        "Metal Gear Solid (USA) (Box Art).iso",
        "Metal Gear Solid (USA) _thumb.iso",
        "Metal Gear Solid (USA) (Disc 1)_meta.xml",
        "Metal Gear Solid (USA) (Disc 1)_files.xml",
        "Metal Gear Solid (USA)_meta.sqlite",
        "Metal Gear Solid (USA) (Disc 1)",
        "Metal Gear Solid (USA).7z",
        "Chrono Trigger (USA).zip",
    ):
        assert forbidden not in names
    assert all("[bios]" not in name.casefold() for name in names)

    by_name = {candidate.filename: candidate for candidate in result.candidates}
    language_tag = by_name["Metal Gear Solid (En,Fr,De,Es,It).cue"]
    assert language_tag.region is None
    assert language_tag.regions == []
    assert language_tag.revision is None

    japan_rev = by_name["Metal Gear Solid (Japan) (Rev A).cue"]
    assert japan_rev.region == "Japan"
    assert japan_rev.revision == "Rev A"
    assert japan_rev.md5 == "c4ca4238a0b923820dcc509a6f75849b"
    assert japan_rev.region == "Japan"

    invalid_size = by_name["Metal Gear Solid (USA) (Disc 1).cue"]
    assert invalid_size.size_bytes is None
    assert invalid_size.md5 is None
    assert invalid_size.sha1 is None
    assert invalid_size.region == "USA"

    nested = by_name["Metal Gear Solid (USA)/nested (USA).iso"]
    assert nested.url == (
        "https://archive.org/download/mgs-psx-usa/"
        "Metal%20Gear%20Solid%20%28USA%29/nested%20%28USA%29.iso"
    )
    bracket = by_name["Metal Gear Solid (USA) (Disc 1) [!].iso"]
    assert bracket.url.endswith(
        "/Metal%20Gear%20Solid%20%28USA%29%20%28Disc%201%29%20%5B%21%5D.iso"
    )
    bundle_candidates = [
        candidate
        for candidate in result.candidates
        if candidate.identifier == "mgs-psx-bundle"
    ]
    assert len(bundle_candidates) == 2
    assert all(candidate.is_bundle is True for candidate in bundle_candidates)
    assert all(
        candidate.is_bundle is False
        for candidate in result.candidates
        if candidate.identifier != "mgs-psx-bundle"
    )
    for candidate in result.candidates:
        assert "\x1b" not in candidate.title
        assert "\n" not in candidate.title
        assert candidate.title
        assert candidate.filename


def test_search_roms_region_filter_aliases_and_fallback(
    systems: dict[str, SystemInfo],
) -> None:
    def run(region_input: str | None, max_results: int = 50) -> SearchResult:
        fake = ArchiveFake(
            search_responses={1: copy.deepcopy(SEARCH_FIXTURE)},
            metadata=METADATA_FIXTURES,
        )
        provider, _ = _provider(fake)
        cfg = _app_cfg(search=_search_cfg(metadata_delay_ms=0), max_results=3)
        return search_roms(
            "Metal Gear Solid",
            "psx",
            region_input,
            cfg,
            systems,
            provider=provider,
            max_results=max_results,
        )

    baseline = run(None)
    europe = run("Europe")
    assert europe.warnings == []
    assert {c.filename for c in europe.candidates} == {
        "Metal Gear Solid (Europe) (Disc 1).chd",
        "Metal Gear Solid (USA, Europe) (Rev 1).cue",
    }
    assert all("Europe" in c.regions for c in europe.candidates)

    europe_alias = run("eu")
    assert {c.filename for c in europe_alias.candidates} == {
        c.filename for c in europe.candidates
    }

    japan = run("jp")
    assert japan.warnings == []
    assert {c.filename for c in japan.candidates} == {
        "Metal Gear Solid (Japan) (Beta) [T+Eng].iso",
        "Metal Gear Solid (Japan) (Disc 1).chd",
        "Metal Gear Solid (Japan) (Rev A).cue",
    }
    assert all("Japan" in c.regions for c in japan.candidates)

    fallback = run("Brazil")
    assert "region_not_found" in fallback.warnings
    assert {c.filename for c in fallback.candidates} == {
        c.filename for c in baseline.candidates
    }
    baseline_scores = {
        (c.identifier, c.filename): c.score for c in baseline.candidates
    }
    for candidate in fallback.candidates:
        assert candidate.score == pytest.approx(
            baseline_scores[(candidate.identifier, candidate.filename)]
        )

    capped_fallback = run("Brazil", max_results=3)
    assert "region_not_found" in capped_fallback.warnings
    assert len(capped_fallback.candidates) == 3

    empty_fake = ArchiveFake(
        search_responses={1: _search_response(["mgs-psx-europe"])},
        metadata=METADATA_FIXTURES,
    )
    empty_provider, _ = _provider(empty_fake)
    empty_result = search_roms(
        "Metal Gear Solid",
        "psx",
        "Japan",
        _app_cfg(search=_search_cfg(metadata_delay_ms=0)),
        systems,
        provider=empty_provider,
        max_results=50,
    )
    assert "region_not_found" in empty_result.warnings
    assert len(empty_result.candidates) == 2


def test_search_roms_7z_extractor_and_size_limits(
    monkeypatch: pytest.MonkeyPatch, systems: dict[str, SystemInfo]
) -> None:
    def run(max_7z_mb: int) -> SearchResult:
        fake = ArchiveFake(
            search_responses={1: _search_response(["snes-chrono-7z"])},
            metadata=METADATA_FIXTURES,
        )
        provider, _ = _provider(fake)
        cfg = _app_cfg(
            search=_search_cfg(metadata_delay_ms=0),
            max_results=50,
            max_7z_mb=max_7z_mb,
        )
        return search_roms(
            "Chrono Trigger",
            "snes",
            None,
            cfg,
            systems,
            provider=provider,
            max_results=50,
        )

    monkeypatch.setattr(search_module, "find_seven_zip", lambda: None)
    no_extractor = run(128)
    assert {c.filename for c in no_extractor.candidates} == {
        "Chrono Trigger (USA).zip",
        "Chrono Trigger (USA) (Rev A).sfc",
    }
    assert no_extractor.truncated is False

    monkeypatch.setattr(search_module, "find_seven_zip", lambda: "/usr/bin/7zr")
    with_extractor = run(128)
    assert {c.filename for c in with_extractor.candidates} == {
        "Chrono Trigger (USA).7z",
        "Chrono Trigger (USA).zip",
        "Chrono Trigger (USA) (Rev A).sfc",
    }
    by_name = {c.filename: c for c in with_extractor.candidates}
    seven = by_name["Chrono Trigger (USA).7z"]
    assert seven.size_bytes == 52428800
    assert seven.format == "7z"
    assert seven.is_archive is True
    assert by_name["Chrono Trigger (USA).zip"].is_archive is True
    assert by_name["Chrono Trigger (USA) (Rev A).sfc"].is_archive is False
    assert "Chrono Trigger (USA) (Alt).7z" not in by_name

    too_large = run(10)
    assert {c.filename for c in too_large.candidates} == {
        "Chrono Trigger (USA).zip",
        "Chrono Trigger (USA) (Rev A).sfc",
    }

    boundary = run(50)
    assert "Chrono Trigger (USA).7z" in {c.filename for c in boundary.candidates}

    monkeypatch.setattr(archive_tools, "find_seven_zip", lambda: "/usr/bin/7z")
    archive_patch = run(128)
    assert "Chrono Trigger (USA).7z" in {c.filename for c in archive_patch.candidates}


def test_search_roms_max_results_override_and_max_candidates(
    systems: dict[str, SystemInfo],
) -> None:
    def run(
        *,
        max_results: int | None = None,
        ui_max: int = 2,
        max_candidates: int = 5,
    ) -> tuple[SearchResult, ArchiveFake]:
        fake = ArchiveFake(
            search_responses={1: copy.deepcopy(SEARCH_FIXTURE)},
            metadata=METADATA_FIXTURES,
        )
        provider, _ = _provider(fake)
        cfg = _app_cfg(
            search=_search_cfg(
                metadata_delay_ms=0, max_candidates=max_candidates
            ),
            max_results=ui_max,
        )
        result = search_roms(
            "Metal Gear Solid",
            "psx",
            None,
            cfg,
            systems,
            provider=provider,
            max_results=max_results,
        )
        return result, fake

    default_result, default_fake = run()
    assert len(default_result.candidates) == 2
    assert default_result.truncated is True
    assert default_result.total_found == 15
    assert len(default_fake.search_calls) == 1
    assert len(default_fake.metadata_calls) == 5

    override, _ = run(max_results=4)
    assert len(override.candidates) == 4
    assert override.truncated is True

    capped, _ = run(max_results=50)
    assert len(capped.candidates) == 5
    assert capped.truncated is True

    generous, _ = run(max_results=50, max_candidates=50)
    assert len(generous.candidates) == 15
    assert generous.truncated is False
    assert generous.total_found == 15

    zero, zero_fake = run(max_results=0)
    assert zero.candidates == []
    assert zero_fake.calls == []


def test_search_roms_filters_rar_bios_and_sanitizes_fake_provider(
    systems: dict[str, SystemInfo],
) -> None:
    good = _candidate(
        title="Good Game (USA)",
        filename="Good Game (USA).chd",
        identifier="good",
    )
    rar = _candidate(title="Rar Game", filename="Rar Game (USA).rar", identifier="rar")
    bios_file = _candidate(
        title="Bios Game", filename="[BIOS] Game (USA).bin", identifier="bios-file"
    )
    bios_title = _candidate(
        title="[BIOS] Game", filename="Game (USA).iso", identifier="bios-title"
    )
    strange = _candidate(
        title="\x1b[31mBad\x1b[0m\nTitle",
        filename="Game\nName (USA).chd",
        identifier="strange",
    )
    provider = StaticProvider(
        [good, rar, bios_file, bios_title, strange],
        warnings=["\x1b[31mbad\nwarning https://evil.example/path"],
    )
    cfg = _app_cfg(search=_search_cfg(metadata_delay_ms=0), max_results=3)
    result = search_roms(
        "Metal Gear Solid", "psx", None, cfg, systems, provider=provider, max_results=50
    )
    names = {candidate.filename for candidate in result.candidates}
    assert names == {"Good Game (USA).chd", "Game Name (USA).chd"}
    sanitized = next(c for c in result.candidates if c.identifier == "strange")
    assert sanitized.title == "Bad Title"
    assert sanitized.filename == "Game Name (USA).chd"
    assert result.warnings
    warning = result.warnings[0]
    assert "\x1b" not in warning
    assert "\n" not in warning
    assert "https://" not in warning
    assert "[url]" in warning


def test_search_roms_filters_incompatible_system_and_extension(
    systems: dict[str, SystemInfo],
) -> None:
    good = _candidate(
        title="Good Game",
        filename="Good Game.sfc",
        system="snes",
        identifier="good",
        format="sfc",
    )
    exe_for_snes = _candidate(
        title="Bad EXE",
        filename="Bad Game.exe",
        system="snes",
        identifier="exe-snes",
        format="exe",
    )
    exe_other_system = _candidate(
        title="Amiga Game",
        filename="Amiga Game.exe",
        system="amiga1200",
        identifier="exe-amiga",
        format="exe",
    )
    disc_system = _candidate(
        title="PSX Game",
        filename="PSX Game.chd",
        system="psx",
        identifier="chd-psx",
        format="chd",
    )
    no_extension = _candidate(
        title="No Suffix",
        filename="No Suffix",
        system="snes",
        identifier="no-suffix",
        format="sfc",
    )
    script = _candidate(
        title="Script",
        filename="run.sh",
        system="snes",
        identifier="sh",
        format="sh",
    )
    provider = StaticProvider(
        [good, exe_for_snes, exe_other_system, disc_system, no_extension, script],
        total_found=6,
    )
    cfg = _app_cfg(max_results=50)
    result = search_roms(
        "Good Game", "snes", None, cfg, systems, provider=provider, max_results=50
    )
    assert [candidate.identifier for candidate in result.candidates] == ["good"]


def test_search_roms_allows_exe_for_system_that_declares_it(
    systems: dict[str, SystemInfo],
) -> None:
    cave = _candidate(
        title="Cave Story",
        filename="CaveStory.exe",
        system="cavestory",
        identifier="cave",
        format="exe",
    )
    provider = StaticProvider([cave])
    cfg = _app_cfg(max_results=50)
    result = search_roms(
        "Cave Story", "cavestory", None, cfg, systems, provider=provider, max_results=50
    )
    assert [candidate.identifier for candidate in result.candidates] == ["cave"]


def test_search_roms_unknown_or_non_downloadable_system(
    systems: dict[str, SystemInfo],
) -> None:
    provider = StaticProvider([_candidate()])
    cfg = _app_cfg()
    unknown = search_roms(
        "Metal Gear Solid", "not_a_system", None, cfg, systems, provider=provider
    )
    assert unknown.candidates == []
    assert unknown.warnings == ["unknown_system"]
    assert unknown.system == "not_a_system"
    assert provider.calls == []

    ports = search_roms("Some Port", "ports", None, cfg, systems, provider=provider)
    assert ports.candidates == []
    assert ports.warnings == ["not_downloadable"]
    assert provider.calls == []

    empty_query = search_roms("   ", "psx", None, cfg, systems, provider=provider)
    assert empty_query.candidates == []
    assert empty_query.warnings == ["empty_query"]
    assert provider.calls == []


def test_search_roms_system_none_detects_system(
    monkeypatch: pytest.MonkeyPatch, systems: dict[str, SystemInfo]
) -> None:
    monkeypatch.setattr(search_module, "find_seven_zip", lambda: "/usr/bin/7zr")
    fake = ArchiveFake(
        search_responses={1: _search_response(["snes-chrono-7z"])},
        metadata=METADATA_FIXTURES,
    )
    provider, _ = _provider(fake)
    cfg = _app_cfg(search=_search_cfg(metadata_delay_ms=0), max_results=50)
    result = search_roms(
        "Chrono Trigger", None, None, cfg, systems, provider=provider, max_results=50
    )
    assert result.system is None
    assert result.candidates
    assert all(candidate.system == "snes" for candidate in result.candidates)
    assert {candidate.filename for candidate in result.candidates} == {
        "Chrono Trigger (USA).7z",
        "Chrono Trigger (USA).zip",
        "Chrono Trigger (USA) (Rev A).sfc",
    }


def test_provider_search_system_none_rejects_executable_mismatch(
    systems: dict[str, SystemInfo],
) -> None:
    metadata = {
        "chrono-mixed": {
            "files": [
                {
                    "name": "Chrono Trigger (USA).sfc",
                    "size": "1024",
                    "format": "SNES ROM",
                    "source": "original",
                },
                {
                    "name": "Chrono Trigger.exe",
                    "size": "2048",
                    "format": "EXE",
                    "source": "original",
                },
                {
                    "name": "Chrono Trigger.sh",
                    "size": "128",
                    "format": "SH",
                    "source": "original",
                },
            ]
        }
    }
    fake = ArchiveFake(
        search_responses={
            1: {
                "response": {
                    "docs": [
                        {
                            "identifier": "chrono-mixed",
                            "title": "Chrono Trigger",
                            "downloads": 10,
                        }
                    ]
                }
            }
        },
        metadata=metadata,
    )
    provider, _ = _provider(fake)
    cfg = _search_cfg(metadata_delay_ms=0)
    candidates = provider.search("Chrono Trigger", None, None, 50, cfg)
    assert [(candidate.system, candidate.filename) for candidate in candidates] == [
        ("snes", "Chrono Trigger (USA).sfc")
    ]


def test_provider_search_system_none_requires_unambiguous_extension_match(
    systems: dict[str, SystemInfo],
) -> None:
    metadata = {
        "mystery-item": {
            "files": [
                {
                    "name": "Mystery Game (USA).cbn",
                    "size": "100",
                    "format": "CBN",
                    "source": "original",
                },
                {
                    "name": "Mystery Game (USA).zip",
                    "size": "200",
                    "format": "ZIP",
                    "source": "original",
                },
                {
                    "name": "Mystery Game (USA).exe",
                    "size": "300",
                    "format": "EXE",
                    "source": "original",
                },
            ]
        }
    }
    fake = ArchiveFake(
        search_responses={
            1: {
                "response": {
                    "docs": [
                        {
                            "identifier": "mystery-item",
                            "title": "Mystery Game",
                            "downloads": 5,
                        }
                    ]
                }
            }
        },
        metadata=metadata,
    )
    provider, _ = _provider(fake)
    cfg = _search_cfg(metadata_delay_ms=0)
    candidates = provider.search("Mystery Game", None, None, 50, cfg)
    assert [(candidate.system, candidate.filename) for candidate in candidates] == [
        ("psx", "Mystery Game (USA).cbn")
    ]


# ---------------------------------------------------------------------------
# Provider errors, cancellation and sanitization
# ---------------------------------------------------------------------------


def test_search_roms_provider_error_200_becomes_warning(
    systems: dict[str, SystemInfo],
) -> None:
    def raise_provider_error(call: dict[str, Any]) -> Any:
        raise HttpError(200, ARCHIVE_SEARCH_URL, "provider returned an error", provider_error=True)

    fake = ArchiveFake(on_search=raise_provider_error)
    provider, _ = _provider(fake)
    cfg = _app_cfg()
    result = search_roms(
        "Metal Gear Solid", "psx", None, cfg, systems, provider=provider
    )
    assert result.candidates == []
    assert result.warnings
    assert any("provider_error" in warning for warning in result.warnings)
    assert all("archive.org" not in warning for warning in result.warnings)
    assert len(fake.metadata_calls) == 0


@pytest.mark.parametrize(
    "response",
    [
        {},
        {"foo": "bar"},
        {"response": {}},
        {"response": {"docs": "not a list"}},
        {"response": {"docs": 42}},
    ],
)
def test_search_roms_missing_or_invalid_docs_returns_empty_with_warning(
    systems: dict[str, SystemInfo], response: dict[str, Any]
) -> None:
    fake = ArchiveFake(search_responses={1: response})
    provider, _ = _provider(fake)
    result = search_roms(
        "Metal Gear Solid", "psx", None, _app_cfg(), systems, provider=provider
    )
    assert result.candidates == []
    assert result.warnings
    assert any("invalid_search_response" in warning for warning in result.warnings)


def test_search_roms_invalid_doc_rows_are_skipped_with_warning(
    systems: dict[str, SystemInfo],
) -> None:
    response = {
        "response": {
            "docs": [
                "invalid",
                {"title": "No identifier"},
                {
                    "identifier": "mgs-psx-usa",
                    "title": "Metal Gear Solid (USA)",
                    "downloads": 5,
                },
            ]
        }
    }
    fake = ArchiveFake(search_responses={1: response}, metadata=METADATA_FIXTURES)
    provider, _ = _provider(fake)
    cfg = _app_cfg(search=_search_cfg(metadata_delay_ms=0), max_results=50)
    result = search_roms(
        "Metal Gear Solid", "psx", None, cfg, systems, provider=provider, max_results=50
    )
    assert result.candidates
    assert any("invalid_search_response" in warning for warning in result.warnings)
    assert all(candidate.identifier == "mgs-psx-usa" for candidate in result.candidates)


def test_search_roms_top_level_error_dict_becomes_provider_warning(
    systems: dict[str, SystemInfo],
) -> None:
    fake = ArchiveFake(search_responses={1: {"error": "bad query syntax"}})
    provider, _ = _provider(fake)
    result = search_roms(
        "Metal Gear Solid", "psx", None, _app_cfg(), systems, provider=provider
    )
    assert result.candidates == []
    assert any(
        "provider_error" in warning and "bad query syntax" in warning
        for warning in result.warnings
    )


@pytest.mark.parametrize(
    ("kind", "expected_fragment"),
    [
        ("timeout", "timed out"),
        ("connection", "connection reset"),
        ("429", "rate limited"),
        ("503", "service unavailable"),
        ("oserror", "network down"),
    ],
)
def test_search_roms_network_timeout_and_http_errors_become_warnings(
    systems: dict[str, SystemInfo], kind: str, expected_fragment: str
) -> None:
    def raise_error(call: dict[str, Any]) -> Any:
        if kind == "timeout":
            raise TimeoutError("timed out")
        if kind == "connection":
            raise ConnectionError("connection reset")
        if kind == "oserror":
            raise OSError("network down")
        if kind == "429":
            raise HttpError(429, ARCHIVE_SEARCH_URL, "rate limited")
        raise HttpError(503, ARCHIVE_SEARCH_URL, "service unavailable")

    fake = ArchiveFake(on_search=raise_error)
    provider, _ = _provider(fake)
    result = search_roms(
        "Metal Gear Solid", "psx", None, _app_cfg(), systems, provider=provider
    )
    assert result.candidates == []
    assert result.warnings
    assert any(expected_fragment in warning for warning in result.warnings)
    for warning in result.warnings:
        assert "\n" not in warning
        assert "\x1b" not in warning


def test_search_roms_metadata_error_warns_and_keeps_other_items(
    systems: dict[str, SystemInfo],
) -> None:
    def metadata_handler(call: dict[str, Any]) -> Any:
        identifier = _metadata_identifier(call["url"])
        if identifier == "mgs-psx-usa":
            raise HttpError(429, call["url"], "metadata rate limited")
        return METADATA_FIXTURES.get(identifier, {})

    fake = ArchiveFake(
        search_responses={1: _search_response(["mgs-psx-usa", "mgs-psx-europe"])},
        on_metadata=metadata_handler,
    )
    provider, _ = _provider(fake)
    cfg = _app_cfg(search=_search_cfg(metadata_delay_ms=0), max_results=50)
    result = search_roms(
        "Metal Gear Solid", "psx", None, cfg, systems, provider=provider, max_results=50
    )
    assert result.candidates
    assert all(candidate.identifier == "mgs-psx-europe" for candidate in result.candidates)
    assert any(
        "metadata_error" in warning and "metadata rate limited" in warning
        for warning in result.warnings
    )


def test_search_roms_cancellation_before_and_during_metadata(
    systems: dict[str, SystemInfo],
) -> None:
    cancel = threading.Event()
    cancel.set()
    fake = ArchiveFake(
        search_responses={1: copy.deepcopy(SEARCH_FIXTURE)},
        metadata=METADATA_FIXTURES,
    )
    provider, _ = _provider(fake)
    result = search_roms(
        "Metal Gear Solid",
        "psx",
        None,
        _app_cfg(),
        systems,
        provider=provider,
        cancel=cancel,
    )
    assert result.candidates == []
    assert result.warnings == ["cancelled"]
    assert fake.calls == []

    cancel_during = threading.Event()

    def metadata_handler(call: dict[str, Any]) -> Any:
        identifier = _metadata_identifier(call["url"])
        cancel_during.set()
        return METADATA_FIXTURES.get(identifier, {})

    fake_during = ArchiveFake(
        search_responses={1: _search_response(["mgs-psx-usa", "mgs-psx-europe"])},
        on_metadata=metadata_handler,
    )
    provider_during, _ = _provider(fake_during)
    result_during = search_roms(
        "Metal Gear Solid",
        "psx",
        None,
        _app_cfg(search=_search_cfg(metadata_delay_ms=0, metadata_workers=1)),
        systems,
        provider=provider_during,
        cancel=cancel_during,
    )
    assert result_during.candidates == []
    assert result_during.warnings == ["cancelled"]
    assert len(fake_during.metadata_calls) == 1
    assert len(fake_during.search_calls) == 1


def test_provider_operation_cancelled_exception_is_handled(
    systems: dict[str, SystemInfo],
) -> None:
    def raise_cancelled(call: dict[str, Any]) -> Any:
        raise OperationCancelled("operation cancelled")

    fake = ArchiveFake(on_search=raise_cancelled)
    provider, _ = _provider(fake)
    result = search_roms(
        "Metal Gear Solid", "psx", None, _app_cfg(), systems, provider=provider
    )
    assert result.candidates == []
    assert result.warnings == ["cancelled"]

    class RaisingProvider:
        def __init__(self, error: BaseException) -> None:
            self.error = error
            self.last_warnings: list[str] = []
            self.last_truncated = False
            self.last_total_found = None
            self.last_cancelled = False

        def search(self, *args: Any, **kwargs: Any) -> Any:
            raise self.error

    for error, expected in (
        (OperationCancelled("cancelled"), "cancelled"),
        (HttpError(500, ARCHIVE_SEARCH_URL, "server error"), "server error"),
        (RuntimeError("boom"), "boom"),
    ):
        raising = RaisingProvider(error)
        outcome = search_roms(
            "Metal Gear Solid",
            "psx",
            None,
            _app_cfg(),
            systems,
            provider=raising,
        )
        assert outcome.candidates == []
        assert outcome.warnings
        assert any(expected in warning for warning in outcome.warnings)


def test_search_roms_sanitizes_provider_titles_and_filenames(
    systems: dict[str, SystemInfo],
) -> None:
    fake = ArchiveFake(
        search_responses={
            1: {
                "response": {
                    "docs": [
                        {
                            "identifier": "mgs-psx-usa",
                            "title": "\x1b[31mMetal\x1b[0m Gear\nSolid (USA)",
                            "downloads": 100,
                        }
                    ]
                }
            }
        },
        metadata=METADATA_FIXTURES,
    )
    provider, _ = _provider(fake)
    cfg = _app_cfg(search=_search_cfg(metadata_delay_ms=0), max_results=50)
    result = search_roms(
        "Metal Gear Solid", "psx", None, cfg, systems, provider=provider, max_results=50
    )
    assert result.candidates
    for candidate in result.candidates:
        assert candidate.title == "Metal Gear Solid (USA)"
        assert "\x1b" not in candidate.title
        assert "\n" not in candidate.title
        assert "\x1b" not in candidate.filename
        assert "\n" not in candidate.filename


def test_provider_fallback_title_from_filename_when_item_title_missing(
    systems: dict[str, SystemInfo],
) -> None:
    fake = ArchiveFake(
        search_responses={
            1: {"response": {"docs": [{"identifier": "no-title", "downloads": 1}]}}
        },
        metadata={
            "no-title": {
                "files": [
                    {
                        "name": "Metal Gear Solid (USA) (Disc 1).chd",
                        "size": "10",
                        "format": "CHD",
                        "source": "original",
                    }
                ]
            }
        },
    )
    provider, _ = _provider(fake)
    cfg = _search_cfg(metadata_delay_ms=0)
    candidates = provider.search("Metal Gear Solid", "psx", None, 5, cfg)
    assert len(candidates) == 1
    assert candidates[0].title == "Metal Gear Solid (USA) (Disc 1)"
    assert candidates[0].region == "USA"
    assert candidates[0].disc == 1


# ---------------------------------------------------------------------------
# Local preselection ranking
# ---------------------------------------------------------------------------


def test_preselect_ranks_exact_title_over_popular_unrelated(
    systems: dict[str, SystemInfo],
) -> None:
    docs = [
        {
            "identifier": "unrelated",
            "title": "Random Concert",
            "downloads": 100000,
            "mediatype": "software",
        },
        {
            "identifier": "exact",
            "title": "Metal Gear Solid",
            "downloads": 1,
            "mediatype": "software",
        },
    ]
    selected = search_module._preselect_docs(
        docs, "Metal Gear Solid", "psx", 2, systems=systems
    )
    assert [doc["identifier"] for doc in selected] == ["exact", "unrelated"]


def test_preselect_prefers_system_hint_matches(
    systems: dict[str, SystemInfo],
) -> None:
    docs = [
        {
            "identifier": "plain",
            "title": "Metal Gear Solid",
            "downloads": 500,
            "mediatype": "software",
        },
        {
            "identifier": "psx",
            "title": "Metal Gear Solid",
            "subject": ["Sony PlayStation"],
            "downloads": 1,
            "mediatype": "software",
        },
    ]
    selected = search_module._preselect_docs(
        docs, "Metal Gear Solid", "psx", 2, systems=systems
    )
    assert [doc["identifier"] for doc in selected] == ["psx", "plain"]


def test_preselect_penalizes_non_software_mediatype_and_bundles(
    systems: dict[str, SystemInfo],
) -> None:
    docs = [
        {
            "identifier": "data",
            "title": "Metal Gear Solid",
            "downloads": 100000,
            "mediatype": "data",
        },
        {
            "identifier": "software",
            "title": "Metal Gear Solid",
            "downloads": 1,
            "mediatype": "software",
        },
        {
            "identifier": "bundle",
            "title": "Metal Gear Solid Collection",
            "downloads": 100000,
            "mediatype": "software",
        },
    ]
    selected = search_module._preselect_docs(
        docs, "Metal Gear Solid", "psx", 3, systems=systems
    )
    assert [doc["identifier"] for doc in selected] == ["software", "data", "bundle"]


def test_preselect_uses_identifier_then_original_index_tie_break(
    systems: dict[str, SystemInfo],
) -> None:
    docs = [
        {
            "identifier": "b",
            "title": "Same Game",
            "downloads": 1,
            "mediatype": "software",
        },
        {
            "identifier": "a",
            "title": "Same Game",
            "downloads": 1,
            "mediatype": "software",
        },
    ]
    selected = search_module._preselect_docs(
        docs, "Same Game", "psx", 2, systems=systems
    )
    assert [doc["identifier"] for doc in selected] == ["a", "b"]

    duplicates = [
        {
            "identifier": "same",
            "title": "Same Game",
            "downloads": 1,
            "mediatype": "software",
            "marker": "first",
        },
        {
            "identifier": "same",
            "title": "Same Game",
            "downloads": 1,
            "mediatype": "software",
            "marker": "second",
        },
    ]
    ordered = search_module._preselect_docs(
        duplicates, "Same Game", "psx", 2, systems=systems
    )
    assert [doc["marker"] for doc in ordered] == ["first", "second"]


# ---------------------------------------------------------------------------
# Parallel metadata, cancellation, progress and thread safety
# ---------------------------------------------------------------------------


def test_provider_parallel_metadata_barrier_order_and_progress(
    systems: dict[str, SystemInfo],
) -> None:
    barrier = threading.Barrier(2, timeout=2)
    seen: list[str] = []

    def on_metadata(call: dict[str, Any]) -> Any:
        identifier = _metadata_identifier(call["url"])
        barrier.wait()
        seen.append(identifier)
        return METADATA_FIXTURES[identifier]

    fake = ArchiveFake(
        search_responses={1: _search_response(["mgs-psx-usa", "mgs-psx-europe"])},
        on_metadata=on_metadata,
    )
    provider, _ = _provider(fake)
    cfg = _search_cfg(metadata_delay_ms=0, metadata_workers=2)
    progress_calls: list[tuple[int, int]] = []

    candidates = provider.search(
        "Metal Gear Solid",
        "psx",
        None,
        20,
        cfg,
        progress=lambda done, total: progress_calls.append((done, total)),
    )
    assert len(fake.metadata_calls) == 2
    assert set(seen) == {"mgs-psx-usa", "mgs-psx-europe"}
    identifiers = [candidate.identifier for candidate in candidates]
    assert list(dict.fromkeys(identifiers)) == ["mgs-psx-usa", "mgs-psx-europe"]
    assert len(progress_calls) == 2
    assert progress_calls[-1] == (2, 2)
    assert all(0 < done <= total for done, total in progress_calls)


def test_provider_parallel_cancellation_returns_cancelled_without_candidates(
    systems: dict[str, SystemInfo],
) -> None:
    cancel = threading.Event()
    barrier = threading.Barrier(2, timeout=2)

    def on_metadata(call: dict[str, Any]) -> Any:
        identifier = _metadata_identifier(call["url"])
        barrier.wait()
        cancel.set()
        return METADATA_FIXTURES[identifier]

    fake = ArchiveFake(
        search_responses={1: _search_response(["mgs-psx-usa", "mgs-psx-europe"])},
        on_metadata=on_metadata,
    )
    provider, _ = _provider(fake)
    cfg = _app_cfg(
        search=_search_cfg(metadata_delay_ms=0, metadata_workers=2), max_results=50
    )
    result = search_roms(
        "Metal Gear Solid",
        "psx",
        None,
        cfg,
        systems,
        provider=provider,
        cancel=cancel,
    )
    assert result.candidates == []
    assert result.warnings == ["cancelled"]
    assert len(fake.metadata_calls) == 2


def test_provider_parallel_cancel_returns_without_waiting_for_blocked_worker(
    systems: dict[str, SystemInfo],
) -> None:
    cancel = threading.Event()
    started = threading.Event()
    release = threading.Event()
    calls = 0
    calls_lock = threading.Lock()

    def on_metadata(call: dict[str, Any]) -> Any:
        nonlocal calls
        identifier = _metadata_identifier(call["url"])
        with calls_lock:
            calls += 1
            first = calls == 1
        if first:
            started.set()
            release.wait(timeout=2.0)
        return METADATA_FIXTURES[identifier]

    fake = ArchiveFake(
        search_responses={1: _search_response(["mgs-psx-usa", "mgs-psx-europe"])},
        on_metadata=on_metadata,
    )
    provider, _ = _provider(fake)
    cfg = _app_cfg(
        search=_search_cfg(metadata_delay_ms=0, metadata_workers=2), max_results=50
    )
    result_holder: list[Any] = []

    def run() -> None:
        result_holder.append(
            search_roms(
                "Metal Gear Solid",
                "psx",
                None,
                cfg,
                systems,
                provider=provider,
                cancel=cancel,
            )
        )

    worker = threading.Thread(target=run)
    worker.start()
    try:
        assert started.wait(timeout=2.0)
        cancel.set()
        worker.join(timeout=1.0)
        assert not worker.is_alive()
        assert result_holder and result_holder[0].candidates == []
        assert result_holder[0].warnings == ["cancelled"]
    finally:
        release.set()
        worker.join(timeout=2.0)


def test_provider_progress_callback_errors_are_ignored(
    systems: dict[str, SystemInfo],
) -> None:
    fake = ArchiveFake(
        search_responses={1: _search_response(["mgs-psx-usa"])},
        metadata=METADATA_FIXTURES,
    )
    provider, _ = _provider(fake)
    cfg = _search_cfg(metadata_delay_ms=0, metadata_workers=1)

    def failing_progress(done: int, total: int) -> None:
        raise RuntimeError("progress failed")

    candidates = provider.search(
        "Metal Gear Solid", "psx", None, 20, cfg, progress=failing_progress
    )
    assert candidates
    assert all(candidate.identifier == "mgs-psx-usa" for candidate in candidates)


def test_provider_concurrent_cache_access_and_warning_dedup(
    systems: dict[str, SystemInfo],
) -> None:
    metadata = {f"item-{index}": MINIMAL_METADATA for index in range(6)}
    call_lock = threading.Lock()
    calls: list[str] = []

    def http(url: str, params: Any = None, **kwargs: Any) -> Any:
        identifier = _metadata_identifier(url)
        with call_lock:
            calls.append(identifier)
        return metadata[identifier]

    provider = ArchiveOrgProvider(http_get_json=http, sleep=lambda _: None)
    cfg = _search_cfg(
        metadata_delay_ms=0, cache_max_entries=2, cache_ttl_s=3600
    )

    def work(index: int) -> list[dict[str, Any]]:
        return provider.list_item_files(f"item-{index % 6}", PSX_EXTENSIONS, cfg)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(work, range(24)))
    assert all(results)
    assert len(provider._cache) <= 2
    assert provider.last_warnings == []

    cached_calls: list[str] = []

    def cached_http(url: str, params: Any = None, **kwargs: Any) -> Any:
        identifier = _metadata_identifier(url)
        with call_lock:
            cached_calls.append(identifier)
        return MINIMAL_METADATA

    cached_provider = ArchiveOrgProvider(
        http_get_json=cached_http, sleep=lambda _: None
    )
    cached_cfg = _search_cfg(
        metadata_delay_ms=0, cache_max_entries=4, cache_ttl_s=3600
    )
    cached_provider.list_item_files("shared-item", PSX_EXTENSIONS, cached_cfg)
    with ThreadPoolExecutor(max_workers=8) as pool:
        hits = list(
            pool.map(
                lambda _index: cached_provider.list_item_files(
                    "shared-item", PSX_EXTENSIONS, cached_cfg
                ),
                range(16),
            )
        )
    assert all(hits)
    assert len(cached_calls) == 1

    def failing_http(url: str, params: Any = None, **kwargs: Any) -> Any:
        raise HttpError(503, url, "service unavailable")

    failing_provider = ArchiveOrgProvider(
        http_get_json=failing_http, sleep=lambda _: None
    )
    failing_cfg = _search_cfg(metadata_delay_ms=0, cache_max_entries=4)
    with ThreadPoolExecutor(max_workers=8) as pool:
        failed = list(
            pool.map(
                lambda index: failing_provider.list_item_files(
                    f"fail-{index % 3}", PSX_EXTENSIONS, failing_cfg
                ),
                range(12),
            )
        )
    assert all(item == [] for item in failed)
    assert len(failing_provider.last_warnings) == 1
    assert "metadata_error" in failing_provider.last_warnings[0]


def _platform_doc(
    identifier: str,
    title: str,
    *,
    downloads: int = 100,
    subject: Any = None,
    collection: Any = None,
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
    return doc


def _platform_metadata(name: str, fmt: str = "ZIP", size: int = 1024) -> dict[str, Any]:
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


def _commando_platform_docs() -> list[dict[str, Any]]:
    return [
        _platform_doc(
            "arcade_commsega",
            "Commando",
            downloads=5000,
            collection=["internetarcade", "stream_only", "emulation"],
        ),
        _platform_doc(
            "Commando_2004",
            "Commando (2004)",
            downloads=9000,
            subject=["Windows games", "Vintage computer games", "Action games"],
            collection=["classicpcgames"],
        ),
        _platform_doc(
            "Commando4amCrack",
            "Commando (4am crack)",
            downloads=8000,
            subject=["apple2", "4am", "crack"],
            collection=["apple_ii_library_4am", "softwarelibrary_apple"],
        ),
        _platform_doc(
            "Commando_1985_Elite",
            "Commando",
            downloads=50,
            collection=["softwarelibrary_c64_games", "softwarelibrary_c64"],
        ),
        _platform_doc(
            "Commando_1989_Amiga",
            "Commando (1989)(Elite)",
            downloads=6000,
            collection=["softwarelibrary_amiga_games", "softwarelibrary_amiga"],
        ),
    ]


def test_preselect_uses_collection_platform_hint_for_c64(
    systems: dict[str, SystemInfo],
) -> None:
    docs = _commando_platform_docs()
    selected = search_module._preselect_docs(
        docs, "commando", "c64", 1, systems=systems
    )
    assert [doc["identifier"] for doc in selected] == ["Commando_1985_Elite"]


def test_provider_filters_cross_platform_zip_candidates(
    systems: dict[str, SystemInfo],
) -> None:
    docs = _commando_platform_docs()
    metadata = {
        "arcade_commsega": _platform_metadata("commsega.zip"),
        "Commando_2004": _platform_metadata("commando04.zip", size=9452201),
        "Commando4amCrack": _platform_metadata("Commando (4am crack).zip"),
        "Commando_1985_Elite": _platform_metadata("Commando.d64", "Commodore 64 Disk"),
        "Commando_1989_Amiga": _platform_metadata("Commando.adf", "Amiga Disk File"),
    }
    response = {"response": {"docs": docs, "rows": 50, "numFound": len(docs)}}
    fake = ArchiveFake(search_responses={1: response}, metadata=metadata)
    provider, _ = _provider(fake)
    cfg = _search_cfg(metadata_delay_ms=0, metadata_workers=1, max_items=8)

    fbneo = provider.search("commando", "fbneo", None, 10, cfg)
    assert [(item.identifier, item.filename) for item in fbneo] == [
        ("arcade_commsega", "commsega.zip")
    ]

    c64 = provider.search("commando", "c64", None, 10, cfg)
    assert [(item.identifier, item.filename) for item in c64] == [
        ("Commando_1985_Elite", "Commando.d64")
    ]
    assert all(item.system == "c64" for item in c64)


def test_provider_accepts_unmarked_ambiguous_item_when_no_platform_metadata(
    systems: dict[str, SystemInfo],
) -> None:
    docs = [_platform_doc("plain-commando", "Commando", downloads=10)]
    metadata = {"plain-commando": _platform_metadata("Commando.zip")}
    fake = ArchiveFake(
        search_responses={
            1: {"response": {"docs": docs, "rows": 50, "numFound": 1}}
        },
        metadata=metadata,
    )
    provider, _ = _provider(fake)
    cfg = _search_cfg(metadata_delay_ms=0, metadata_workers=1, max_items=4)
    candidates = provider.search("commando", "c64", None, 10, cfg)
    assert [(item.identifier, item.filename) for item in candidates] == [
        ("plain-commando", "Commando.zip")
    ]


def test_provider_rejects_playstation_2_iso_for_psx(
    systems: dict[str, SystemInfo],
) -> None:
    docs = [
        _platform_doc(
            "metal-gear-solid-2-sons-of-liberty-2xdvd",
            "Metal Gear Solid 2: Sons of Liberty",
            downloads=9999,
            subject=["Sony PlayStation 2", "vgpc"],
            collection=["clearancebin_unsorted"],
        ),
        _platform_doc(
            "metal-gear-solid-usa",
            "Metal Gear Solid",
            downloads=10,
            collection=["softwarelibrary_psx_games", "softwarelibrary", "emulation"],
        ),
    ]
    docs[0]["format"] = ["ISO Image"]
    metadata = {
        "metal-gear-solid-2-sons-of-liberty-2xdvd": _platform_metadata(
            "DiscImageCreator/MakingOfMgs2.iso", "ISO Image"
        ),
        "metal-gear-solid-usa": _platform_metadata(
            "Metal Gear Solid (USA).cue", "Cue Sheet"
        ),
    }
    fake = ArchiveFake(
        search_responses={
            1: {"response": {"docs": docs, "rows": 50, "numFound": len(docs)}}
        },
        metadata=metadata,
    )
    provider, _ = _provider(fake)
    cfg = _search_cfg(metadata_delay_ms=0, metadata_workers=1, max_items=8)
    candidates = provider.search("metal gear solid", "psx", None, 10, cfg)
    assert [(item.identifier, item.filename) for item in candidates] == [
        ("metal-gear-solid-usa", "Metal Gear Solid (USA).cue")
    ]


def test_provider_rejects_gbc_zip_hack_for_gb(
    systems: dict[str, SystemInfo],
) -> None:
    docs = [
        _platform_doc(
            "Tetris-Rosy-Retrospection-DX",
            "Tetris Rosy Retrospection DX (GBC Rom Hack",
            downloads=9999,
            subject=["Tetris", "Game Boy", "Game Boy Color", "Gameboy", "GBC"],
            collection=["open_source_software"],
        ),
        _platform_doc(
            "tetris_gb",
            "Tetris (Gameboy)",
            downloads=10,
            subject=["Tetris", "Gameboy"],
            collection=["miscconsoles", "consolelivingroom", "emulation"],
        ),
    ]
    metadata = {
        "Tetris-Rosy-Retrospection-DX": _platform_metadata(
            "Tetris Rosy Retrospection DX (World) [Colorization].zip"
        ),
        "tetris_gb": _platform_metadata("Tetris (World) (Rev 1).gb", "Game Boy ROM"),
    }
    fake = ArchiveFake(
        search_responses={
            1: {"response": {"docs": docs, "rows": 50, "numFound": len(docs)}}
        },
        metadata=metadata,
    )
    provider, _ = _provider(fake)
    cfg = _search_cfg(metadata_delay_ms=0, metadata_workers=1, max_items=8)
    candidates = provider.search("tetris", "gb", None, 10, cfg)
    assert [(item.identifier, item.filename) for item in candidates] == [
        ("tetris_gb", "Tetris (World) (Rev 1).gb")
    ]


def test_provider_rejects_pc_wiiu_7z_for_n64(
    systems: dict[str, SystemInfo],
) -> None:
    docs = [
        _platform_doc(
            "super-mario-64-hd.-7z",
            "Super Mario 64 PC port",
            downloads=9999,
            subject=["Super Mario 64", "Mario", "N64", "Game", "PC"],
            collection=["open_source_software"],
        ),
        _platform_doc(
            "sm64-usa",
            "Super Mario 64 (USA)",
            downloads=10,
            collection=["softwarelibrary_n64_games", "softwarelibrary_n64"],
        ),
    ]
    metadata = {
        "super-mario-64-hd.-7z": _platform_metadata("SM64 (Wii U).7z", "7z"),
        "sm64-usa": _platform_metadata("Super Mario 64 (USA).z64", "Unknown"),
    }
    fake = ArchiveFake(
        search_responses={
            1: {"response": {"docs": docs, "rows": 50, "numFound": len(docs)}}
        },
        metadata=metadata,
    )
    provider, _ = _provider(fake)
    cfg = _search_cfg(metadata_delay_ms=0, metadata_workers=1, max_items=8)
    candidates = provider.search("super mario 64", "n64", None, 10, cfg)
    assert [(item.identifier, item.filename) for item in candidates] == [
        ("sm64-usa", "Super Mario 64 (USA).z64")
    ]


def test_provider_filters_neogeo_bios_archive_candidate(
    systems: dict[str, SystemInfo],
) -> None:
    docs = [
        _platform_doc(
            "arcade_ncommand",
            "Ninja Commando",
            downloads=50,
            collection=["internetarcade", "stream_only"],
        )
    ]
    metadata = {
        "arcade_ncommand": {
            "files": [
                {
                    "name": "ncommand.zip",
                    "source": "original",
                    "format": "ZIP",
                    "size": 3353079,
                    "md5": "1" * 32,
                    "sha1": "1" * 40,
                },
                {
                    "name": "neogeo.zip",
                    "source": "original",
                    "format": "ZIP",
                    "size": 1592796,
                    "md5": "2" * 32,
                    "sha1": "2" * 40,
                },
            ]
        }
    }
    fake = ArchiveFake(
        search_responses={
            1: {"response": {"docs": docs, "rows": 50, "numFound": len(docs)}}
        },
        metadata=metadata,
    )
    provider, _ = _provider(fake)
    cfg = _search_cfg(metadata_delay_ms=0, metadata_workers=1, max_items=8)
    candidates = provider.search("commando", "fbneo", None, 10, cfg)
    assert [(item.identifier, item.filename) for item in candidates] == [
        ("arcade_ncommand", "ncommand.zip")
    ]


def test_provider_rejects_dreamcast_port_7z_for_n64(
    systems: dict[str, SystemInfo],
) -> None:
    docs = [
        _platform_doc(
            "sm-64-port.dc-cd-r-and-gdemu.-7z",
            "Super Mario 64 (Dreamcast port)",
            downloads=99999,
            subject=["#sm64"],
            collection=["open_source_software"],
        ),
        _platform_doc(
            "super-mario-64-usa",
            "Super Mario 64 (USA)",
            downloads=10,
            collection=["softwarelibrary_n64_games", "softwarelibrary_n64"],
        ),
    ]
    metadata = {
        "sm-64-port.dc-cd-r-and-gdemu.-7z": _platform_metadata(
            "sm64-port.dc(CD-R and GDemu).7z", "7z"
        ),
        "super-mario-64-usa": _platform_metadata("Super Mario 64 (USA).z64", "Unknown"),
    }
    fake = ArchiveFake(
        search_responses={
            1: {"response": {"docs": docs, "rows": 50, "numFound": len(docs)}}
        },
        metadata=metadata,
    )
    provider, _ = _provider(fake)
    cfg = _search_cfg(metadata_delay_ms=0, metadata_workers=1, max_items=8)
    candidates = provider.search("super mario 64", "n64", None, 10, cfg)
    assert [(item.identifier, item.filename) for item in candidates] == [
        ("super-mario-64-usa", "Super Mario 64 (USA).z64")
    ]


def test_provider_rejects_operating_system_zip_for_gb(
    systems: dict[str, SystemInfo],
) -> None:
    docs = [
        _platform_doc(
            "tetris_os_by_jdh",
            "Tetris OS (by jdh)",
            downloads=99999,
            subject=["Operating System"],
            collection=["cdromimages", "vintagesoftware"],
        ),
        _platform_doc(
            "tetris_gb",
            "Tetris (Gameboy)",
            downloads=10,
            subject=["Tetris", "Gameboy"],
            collection=["miscconsoles", "emulation"],
        ),
    ]
    metadata = {
        "tetris_os_by_jdh": _platform_metadata("tetris-os-master.zip", "ZIP"),
        "tetris_gb": _platform_metadata("Tetris (World) (Rev 1).gb", "Game Boy ROM"),
    }
    fake = ArchiveFake(
        search_responses={
            1: {"response": {"docs": docs, "rows": 50, "numFound": len(docs)}}
        },
        metadata=metadata,
    )
    provider, _ = _provider(fake)
    cfg = _search_cfg(metadata_delay_ms=0, metadata_workers=1, max_items=8)
    candidates = provider.search("tetris", "gb", None, 10, cfg)
    assert [(item.identifier, item.filename) for item in candidates] == [
        ("tetris_gb", "Tetris (World) (Rev 1).gb")
    ]
