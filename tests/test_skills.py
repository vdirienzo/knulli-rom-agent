"""Tests for the bundled agent skill loader."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from core.skills import MAX_SKILL_CHARS, load_skill, skill_path


def test_load_skill_reads_bundled_rom_search_skill() -> None:
    text = load_skill("rom-search")
    assert text.startswith("# ROM Search Skill")
    assert "detect_system" in text
    assert "search_roms" in text
    assert "get_pending_candidates" in text
    assert ".exe" in text
    assert "network_error" in text
    assert "is_bundle" in text


def test_load_skill_is_independent_of_working_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    assert "ROM Search Skill" in load_skill("rom-search")


@pytest.mark.parametrize(
    "name",
    ["", "../escape", "Rom-Search", "a/b", "x" * 65, None, 1],
)
def test_skill_path_rejects_invalid_names(name: Any) -> None:
    assert skill_path(name) is None
    assert load_skill(name) == ""


def test_load_skill_handles_missing_empty_binary_and_oversized_files(
    tmp_path: Path,
) -> None:
    root = tmp_path / "skills"
    assert load_skill("missing", root=root) == ""

    empty = root / "empty"
    empty.mkdir(parents=True)
    (empty / "SKILL.md").write_text(" \n\t", encoding="utf-8")
    assert load_skill("empty", root=root) == ""

    binary = root / "binary"
    binary.mkdir(parents=True)
    (binary / "SKILL.md").write_bytes(b"\xff\xfe\x00")
    assert load_skill("binary", root=root) == ""

    nul = root / "nul"
    nul.mkdir(parents=True)
    (nul / "SKILL.md").write_text("a\x00b", encoding="utf-8")
    assert load_skill("nul", root=root) == ""

    oversized = root / "oversized"
    oversized.mkdir(parents=True)
    (oversized / "SKILL.md").write_text("a" * (MAX_SKILL_CHARS + 1), encoding="utf-8")
    assert load_skill("oversized", root=root) == ""


def test_load_skill_reads_custom_root_and_trims(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    folder = root / "rom-search"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text("  Custom skill text.\n", encoding="utf-8")
    assert load_skill("rom-search", root=root) == "Custom skill text."
