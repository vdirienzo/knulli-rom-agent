"""Tests for the settings vocabulary and the settings.json store."""

from __future__ import annotations

import errno
import json
import os
from dataclasses import fields
from pathlib import Path

import pytest

import i18n
from core.config import AppConfig, ConfigOverrides, InputConfig, SearchConfig, UIConfig
from core.settings import (
    DEFAULT_IDLE_TIMEOUT,
    DEFAULT_THEME,
    IDLE_TIMEOUTS,
    LANGUAGES,
    LANGUAGE_NAMES,
    LARGE_FILE_CHOICES,
    MAX_RESULTS_RANGE,
    SETTINGS_ENV_VAR,
    SETTINGS_FILENAME,
    SETTINGS_SCHEMA_VERSION,
    THEME_NAMES,
    Settings,
    SettingsBundle,
    SettingsError,
    SettingsReadOnlyError,
    apply_settings,
    clear_settings,
    default_settings_path,
    load_settings,
    save_settings,
)


def _base_config() -> AppConfig:
    return AppConfig(
        ui=UIConfig(
            language="auto",
            max_results=8,
            preferred_regions=("USA", "World", "Europe"),
            large_file_mb=512,
            color="always",
        ),
        input=InputConfig(predictor=True, max_suggestions=4),
        search=SearchConfig(dats_enabled=True),
    )


def test_load_missing_file_returns_defaults_without_creating_anything(
    tmp_path: Path,
) -> None:
    path = tmp_path / "settings.json"
    settings, warnings = load_settings(path)
    assert settings == Settings()
    assert all(getattr(settings, field.name) is None for field in fields(Settings))
    assert warnings == []
    assert list(tmp_path.iterdir()) == []


def test_save_and_load_round_trip_writes_only_set_keys(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    save_settings(
        path,
        Settings(
            language="es",
            theme="matrix",
            max_results=5,
            predictor=False,
            show_clock=True,
        ),
    )
    assert path.read_text(encoding="utf-8") == (
        "{\n"
        '  "language": "es",\n'
        '  "max_results": 5,\n'
        '  "predictor": false,\n'
        '  "show_clock": true,\n'
        '  "theme": "matrix",\n'
        '  "version": 1\n'
        "}\n"
    )
    loaded, warnings = load_settings(path)
    assert loaded == Settings(
        language="es",
        theme="matrix",
        max_results=5,
        predictor=False,
        show_clock=True,
    )
    assert warnings == []

    every_field = Settings(
        language="en",
        theme="knulli",
        max_results=1,
        preferred_region="Japan",
        predictor=True,
        dats_enabled=False,
        large_file_mb=2048,
        show_battery=False,
        show_clock=True,
        idle_timeout=600,
    )
    save_settings(path, every_field)
    text = path.read_text(encoding="utf-8")
    payload = json.loads(text)
    assert payload["version"] == SETTINGS_SCHEMA_VERSION == 1
    assert set(payload) == {field.name for field in fields(Settings)} | {"version"}
    assert all(value is not None for value in payload.values())
    assert ": null" not in text
    assert text == json.dumps(payload, sort_keys=True, indent=2) + "\n"
    assert text.endswith("}\n")
    loaded, warnings = load_settings(path)
    assert loaded == every_field
    assert warnings == []


def test_unknown_key_and_wrong_type_fall_back_per_field_with_warning(
    tmp_path: Path,
) -> None:
    path = tmp_path / "settings.json"
    raw = json.dumps(
        {
            "version": 1,
            "theme": 5,
            "max_results": "8",
            "predictor": "yes",
            "language": "es",
            "large_file_mb": 1024,
            "future_option": True,
        }
    )
    path.write_text(raw, encoding="utf-8")
    settings, warnings = load_settings(path)
    assert settings == Settings(language="es", large_file_mb=1024)
    assert len(warnings) == 4
    for key in ("theme", "max_results", "predictor", "future_option"):
        assert sum(1 for warning in warnings if key in warning) == 1, key
    assert path.read_text(encoding="utf-8") == raw


def test_region_with_a_lone_surrogate_is_ignored_with_a_warning(
    tmp_path: Path,
) -> None:
    path = tmp_path / "settings.json"
    raw = '{"version": 1, "preferred_region": "US\\ud800", "theme": "matrix"}\n'
    path.write_text(raw, encoding="utf-8")
    settings, warnings = load_settings(path)
    assert settings == Settings(theme="matrix")
    assert len(warnings) == 1
    assert "preferred_region" in warnings[0]
    assert all(
        not 0xD800 <= ord(ch) <= 0xDFFF for warning in warnings for ch in warning
    )
    assert path.read_text(encoding="utf-8") == raw


def test_save_settings_converts_a_lone_surrogate_to_settings_error(
    tmp_path: Path,
) -> None:
    path = tmp_path / "settings.json"
    with pytest.raises(SettingsError):
        save_settings(path, Settings(preferred_region="\ud800"))
    assert not path.exists()
    assert list(tmp_path.iterdir()) == []


def test_unknown_key_with_control_characters_is_sanitized_and_capped(
    tmp_path: Path,
) -> None:
    path = tmp_path / "settings.json"
    key = "bad\x1b[31m\x07" + "x" * 200
    path.write_text(json.dumps({"version": 1, key: True}), encoding="utf-8")
    settings, warnings = load_settings(path)
    assert settings == Settings()
    assert len(warnings) == 1
    warning = warnings[0]
    assert "\x1b" not in warning
    assert "\x07" not in warning
    assert "bad" in warning
    assert len(warning) < 200


def test_unknown_language_and_theme_fall_back_with_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The language is checked against the tags the app can display, not
    # against the six tags the settings menu will offer later.
    monkeypatch.setattr(i18n, "SUPPORTED_LANGUAGES", ("en", "es", "xx"))
    path = tmp_path / "settings.json"
    raw = json.dumps(
        {"version": 1, "language": "fr", "theme": "sepia", "max_results": 4}
    )
    path.write_text(raw, encoding="utf-8")
    settings, warnings = load_settings(path)
    assert settings == Settings(max_results=4)
    assert len(warnings) == 2
    assert sum(1 for warning in warnings if "language" in warning) == 1
    assert sum(1 for warning in warnings if "theme" in warning) == 1
    assert path.read_text(encoding="utf-8") == raw

    for language in ("xx", "auto"):
        path.write_text(
            json.dumps({"version": 1, "language": language, "theme": THEME_NAMES[1]}),
            encoding="utf-8",
        )
        settings, warnings = load_settings(path)
        assert settings == Settings(language=language, theme=THEME_NAMES[1])
        assert warnings == []


def test_newer_version_yields_defaults_and_leaves_file_untouched(
    tmp_path: Path,
) -> None:
    path = tmp_path / "settings.json"
    raw = json.dumps(
        {"version": SETTINGS_SCHEMA_VERSION + 1, "theme": "matrix", "max_results": 4}
    )
    path.write_text(raw, encoding="utf-8")
    settings, warnings = load_settings(path)
    assert settings == Settings()
    assert len(warnings) == 1
    assert "version" in warnings[0]
    assert path.read_text(encoding="utf-8") == raw
    assert [entry.name for entry in tmp_path.iterdir()] == ["settings.json"]


def test_corrupt_file_is_quarantined_and_defaults_are_used(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    # What a power cut in the middle of a write leaves behind.
    raw = '{"version": 1, "theme": "matr'
    path.write_text(raw, encoding="utf-8")
    settings, warnings = load_settings(path)
    assert settings == Settings()
    assert len(warnings) == 1
    assert not path.exists()
    quarantined = list(tmp_path.glob("settings.json.corrupt-*"))
    assert len(quarantined) == 1
    assert quarantined[0].read_text(encoding="utf-8") == raw
    assert list(tmp_path.iterdir()) == quarantined


def test_read_only_load_does_not_quarantine(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    raw = '{"version": 1, "theme": "matr'
    path.write_text(raw, encoding="utf-8")
    settings, warnings = load_settings(path, read_only=True)
    assert settings == Settings()
    assert len(warnings) == 1
    assert path.read_text(encoding="utf-8") == raw
    assert [entry.name for entry in tmp_path.iterdir()] == ["settings.json"]


def test_load_does_not_create_the_directory(tmp_path: Path) -> None:
    directory = tmp_path / "state"
    settings, warnings = load_settings(directory / "settings.json")
    assert settings == Settings()
    assert warnings == []
    assert not directory.exists()
    assert list(tmp_path.iterdir()) == []


def test_save_is_atomic_and_leaves_no_temporary_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "settings.json"
    save_settings(path, Settings(theme="matrix", max_results=4))
    before = path.read_bytes()
    assert load_settings(path) == (Settings(theme="matrix", max_results=4), [])

    def failing_replace(source, destination):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "replace", failing_replace)
    with pytest.raises(SettingsError):
        save_settings(path, Settings(theme="knulli"))
    assert path.read_bytes() == before
    assert [entry.name for entry in tmp_path.iterdir()] == ["settings.json"]


def test_save_all_none_removes_the_file(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    save_settings(path, Settings(theme="matrix"))
    assert path.is_file()
    save_settings(path, Settings())
    assert not path.exists()
    # Saving nothing again, and clearing a missing file, are both no-ops.
    save_settings(path, Settings())
    clear_settings(path)
    assert list(tmp_path.iterdir()) == []

    save_settings(path, Settings(max_results=3))
    clear_settings(path)
    assert not path.exists()


def test_apply_settings_replaces_fields_and_puts_region_first() -> None:
    cfg = _base_config()
    settings = Settings(
        language="en",
        max_results=4,
        preferred_region="Japan",
        predictor=False,
        dats_enabled=False,
        large_file_mb=1024,
        theme="matrix",
        show_battery=True,
        show_clock=False,
        idle_timeout=600,
    )
    new_cfg = apply_settings(cfg, settings)
    assert new_cfg.ui.language == "en"
    assert new_cfg.ui.max_results == 4
    assert new_cfg.ui.preferred_regions == ("Japan", "USA", "World", "Europe")
    assert new_cfg.ui.large_file_mb == 1024
    assert new_cfg.input.predictor is False
    assert new_cfg.search.dats_enabled is False
    # Fields without a configuration counterpart and untouched sections stay.
    assert new_cfg.ui.color == "always"
    assert new_cfg.input.max_suggestions == 4
    assert new_cfg.llm == cfg.llm
    assert new_cfg.paths == cfg.paths
    assert new_cfg.download == cfg.download
    assert new_cfg.state == cfg.state
    # The base configuration is frozen and unchanged.
    assert cfg.ui.preferred_regions == ("USA", "World", "Europe")
    assert cfg.ui.max_results == 8
    assert cfg.input.predictor is True
    assert cfg.search.dats_enabled is True
    # A region already in the list moves to the front without a duplicate.
    moved = apply_settings(cfg, Settings(preferred_region="World"))
    assert moved.ui.preferred_regions == ("World", "USA", "Europe")
    # No override at all leaves the configuration equal to the base one.
    assert apply_settings(cfg, Settings()) == cfg


def test_default_settings_path_uses_state_dir(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    assert default_settings_path(state_dir) == state_dir / "settings.json"
    assert default_settings_path(str(state_dir)) == state_dir / SETTINGS_FILENAME
    assert not state_dir.exists()


def test_vocabulary_and_types_match_the_design() -> None:
    assert LANGUAGES == ("en", "es", "fr", "de", "it", "pt-BR")
    assert set(LANGUAGE_NAMES) == set(LANGUAGES)
    assert len(set(LANGUAGE_NAMES.values())) == len(LANGUAGES)
    assert THEME_NAMES == (
        "cyberpunk",
        "matrix",
        "amber_crt",
        "synthwave",
        "game_boy",
        "knulli",
    )
    assert DEFAULT_THEME == "cyberpunk"
    assert DEFAULT_THEME in THEME_NAMES
    assert IDLE_TIMEOUTS == (0, 60, 300, 600, 1800)
    assert DEFAULT_IDLE_TIMEOUT == 300
    assert DEFAULT_IDLE_TIMEOUT in IDLE_TIMEOUTS
    assert LARGE_FILE_CHOICES == (128, 256, 512, 1024, 2048, 4096, 8192)
    assert MAX_RESULTS_RANGE == (1, 8)
    assert SETTINGS_FILENAME == "settings.json"
    assert SETTINGS_ENV_VAR == "KNULLI_ROM_AGENT_SETTINGS"
    assert issubclass(SettingsReadOnlyError, SettingsError)

    cfg = _base_config()
    overrides = ConfigOverrides(lang="es")
    settings = Settings(theme="matrix")
    path = Path("/state") / SETTINGS_FILENAME
    bundle = SettingsBundle(cfg, overrides, settings, path, True, "knulli")
    assert bundle.file_cfg is cfg
    assert bundle.overrides is overrides
    assert bundle.settings is settings
    assert bundle.path == path
    assert bundle.read_only is True
    assert bundle.theme_override == "knulli"
