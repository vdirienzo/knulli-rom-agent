"""Network-free search filter matrix for the ten main KNULLI consoles."""

from __future__ import annotations

from types import SimpleNamespace
from urllib.parse import unquote

import pytest

from core.systems import allowed_system_extensions, load_systems
from tools.search import (
    ARCHIVE_METADATA_URL,
    ARCHIVE_SEARCH_URL,
    ArchiveOrgProvider,
)

SEARCH_CONFIG = SimpleNamespace(
    max_items=8,
    max_files_per_item=200,
    max_candidates=50,
    page_size=50,
    max_pages=2,
    query_max_chars=256,
    metadata_delay_ms=0,
    cache_max_entries=64,
    cache_ttl_s=3600,
    timeout_s=20,
    retries=0,
    metadata_workers=1,
)


def _doc(
    identifier: str,
    title: str,
    *,
    downloads: int = 10,
    subject: object = None,
    collection: object = None,
) -> dict[str, object]:
    doc: dict[str, object] = {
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


def _metadata(name: str) -> dict[str, object]:
    return {
        "files": [
            {
                "name": name,
                "source": "original",
                "format": "Unknown",
                "size": 1024,
                "md5": "a" * 32,
                "sha1": "a" * 40,
            }
        ]
    }


CASES = (
    (
        "snes",
        "super mario world",
        _doc(
            "super-mario-world-usa",
            "Super Mario World",
            collection=["softwarelibrary_snes_games", "softwarelibrary"],
        ),
        "Super Mario World (USA).zip",
    ),
    (
        "nes",
        "super mario bros",
        _doc(
            "super-mario-bros-usa",
            "Super Mario Bros",
            collection=["softwarelibrary_nes_games", "softwarelibrary"],
        ),
        "Super Mario Bros. (World).zip",
    ),
    (
        "gb",
        "tetris",
        _doc(
            "tetris-gb",
            "Tetris (Gameboy)",
            subject=["Tetris", "Gameboy"],
            collection=["miscconsoles", "emulation"],
        ),
        "Tetris (World).zip",
    ),
    (
        "gbc",
        "pokemon crystal",
        _doc(
            "pokemon-crystal-usa",
            "Pokemon Crystal",
            collection=["softwarelibrary_gbc_games", "softwarelibrary"],
        ),
        "Pokemon Crystal (USA).zip",
    ),
    (
        "gba",
        "metroid fusion",
        _doc(
            "metroid-fusion-usa",
            "Metroid Fusion",
            collection=["softwarelibrary_gba_games", "softwarelibrary"],
        ),
        "Metroid Fusion (USA).zip",
    ),
    (
        "n64",
        "super mario 64",
        _doc(
            "super-mario-64-usa",
            "Super Mario 64",
            collection=["softwarelibrary_n64_games", "softwarelibrary"],
        ),
        "Super Mario 64 (USA).zip",
    ),
    (
        "megadrive",
        "sonic the hedgehog",
        _doc(
            "sonic-megadrive",
            "Sonic the Hedgehog",
            collection=["softwarelibrary_megadrive_games", "softwarelibrary"],
        ),
        "Sonic the Hedgehog (USA).bin",
    ),
    (
        "mastersystem",
        "alex kidd in miracle world",
        _doc(
            "alex-kidd-mastersystem",
            "Alex Kidd in Miracle World",
            collection=["softwarelibrary_mastersystem_games", "softwarelibrary"],
        ),
        "Alex Kidd in Miracle World (USA).zip",
    ),
    (
        "psx",
        "metal gear solid",
        _doc(
            "metal-gear-solid-psx",
            "Metal Gear Solid",
            collection=["softwarelibrary_psx_games", "softwarelibrary"],
        ),
        "Metal Gear Solid (USA).cue",
    ),
    (
        "psp",
        "crisis core final fantasy vii",
        _doc(
            "crisis-core-psp",
            "Crisis Core Final Fantasy VII",
            collection=["softwarelibrary_psp_games", "softwarelibrary"],
        ),
        "Crisis Core - Final Fantasy VII (USA).iso",
    ),
)


@pytest.mark.parametrize(
    ("system", "query", "valid_doc", "valid_name"),
    CASES,
    ids=[case[0] for case in CASES],
)
def test_console_matrix_keeps_valid_candidate_and_rejects_windows_copy(
    system: str,
    query: str,
    valid_doc: dict[str, object],
    valid_name: str,
) -> None:
    systems = load_systems()
    extension = valid_name.rsplit(".", 1)[-1]
    assert extension in allowed_system_extensions(systems[system])
    wrong_doc = _doc(
        f"wrong-{system}",
        str(valid_doc["title"]),
        downloads=99999,
        subject=["Windows games", "Action games"],
        collection=["classicpcgames"],
    )
    docs = [wrong_doc, valid_doc]
    metadata = {
        str(wrong_doc["identifier"]): _metadata(f"Wrong Game.{extension}"),
        str(valid_doc["identifier"]): _metadata(valid_name),
    }

    def http_get_json(url: str, params: object = None, **kwargs: object) -> object:
        if url == ARCHIVE_SEARCH_URL:
            return {"response": {"docs": docs, "rows": 50, "numFound": len(docs)}}
        if url.startswith("https://archive.org/metadata/") and url.endswith("/files"):
            identifier = unquote(url[len("https://archive.org/metadata/") : -len("/files")])
            return metadata[identifier]
        raise AssertionError(f"unexpected url: {url}")

    provider = ArchiveOrgProvider(http_get_json=http_get_json, sleep=lambda _: None)
    candidates = provider.search(query, system, None, 8, SEARCH_CONFIG)
    assert [(candidate.identifier, candidate.filename) for candidate in candidates] == [
        (str(valid_doc["identifier"]), valid_name)
    ]
    assert candidates[0].system == system
    assert candidates[0].format == extension
