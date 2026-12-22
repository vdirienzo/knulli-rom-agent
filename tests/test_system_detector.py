"""Tests for the local system detector."""

from __future__ import annotations

import sys
from pathlib import Path

from core.models import Detection
from core.systems import load_systems
from tools.system_detector import detect_system


def _systems():
    return load_systems()


def test_super_mario_world_is_snes() -> None:
    result = detect_system("Super Mario World", _systems())
    assert isinstance(result, Detection)
    assert result.system == "snes"
    assert result.confidence > 0.5


def test_sonic_cd_is_segacd() -> None:
    assert detect_system("Sonic CD", _systems()).system == "segacd"


def test_sonic_the_hedgehog_is_megadrive() -> None:
    assert detect_system("Sonic the Hedgehog", _systems()).system == "megadrive"


def test_metal_gear_solid_is_psx() -> None:
    assert detect_system("Metal Gear Solid", _systems()).system == "psx"


def test_known_brand_aliases() -> None:
    systems = _systems()
    assert detect_system("Mega Drive", systems).system == "megadrive"
    assert detect_system("Sega CD", systems).system == "segacd"
    assert detect_system("Super Nintendo", systems).system == "snes"


def test_accents_and_case_are_irrelevant() -> None:
    systems = _systems()
    assert detect_system("POKÉMON EMERALD", systems).system == "gba"
    assert detect_system("pokemon emerald", systems).system == "gba"


def test_multi_platform_title_has_low_confidence_and_sorted_alternatives() -> None:
    result = detect_system("Street Fighter II", _systems())
    assert result.system is not None
    assert result.confidence < 0.6
    assert result.alternatives
    assert all(item["confidence"] <= result.confidence + 0.5 for item in result.alternatives)
    confidences = [item["confidence"] for item in result.alternatives]
    assert confidences == sorted(confidences, reverse=True)


def test_hint_breaks_tie() -> None:
    systems = _systems()
    result = detect_system("Tetris", systems, hint="Game Boy")
    assert result.system == "gb"


def test_unknown_title_returns_empty_detection() -> None:
    result = detect_system("Zzqxv Qwertyuiop Unknown", _systems())
    assert result.system is None
    assert result.confidence == 0.0
    assert result.alternatives == []


def test_empty_title_returns_empty_detection() -> None:
    result = detect_system("   ", _systems())
    assert result.system is None
    assert result.confidence == 0.0
    assert result.alternatives == []


def test_detector_does_not_import_ui_or_rich() -> None:
    import tools.system_detector as module

    source = Path(module.__file__).read_text(encoding="utf-8")
    assert "rich" not in source
    assert "ui." not in source
    assert "sys.modules" in globals() or sys.version_info >= (3, 10)


def test_crisis_core_final_fantasy_vii_is_psp() -> None:
    result = detect_system("Crisis Core Final Fantasy VII", _systems())
    assert result.system == "psp"
    assert result.confidence >= 0.8
    assert all(
        item["confidence"] <= result.confidence for item in result.alternatives
    )


def test_alex_kidd_in_miracle_world_is_mastersystem() -> None:
    result = detect_system("Alex Kidd in Miracle World", _systems())
    assert result.system == "mastersystem"
    assert result.confidence >= 0.8
