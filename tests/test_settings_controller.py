"""Tests for the settings controller that applies and persists menu changes."""

from __future__ import annotations

import errno
import json
import re
import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import core.settings as settings_module
import core.settings_controller as settings_controller_module
import i18n
from core.config import (
    AppConfig,
    ConfigOverrides,
    InputConfig,
    SearchConfig,
    UIConfig,
    apply_overrides,
)
from core.settings import (
    DEFAULT_IDLE_TIMEOUT,
    DEFAULT_THEME,
    IDLE_TIMEOUTS,
    LANGUAGE_NAMES,
    LARGE_FILE_CHOICES,
    MAX_RESULTS_RANGE,
    THEME_NAMES,
    Settings,
    SettingsError,
    SettingsReadOnlyError,
    apply_settings,
    load_settings,
)
from core.settings_controller import SettingsController
from ui.theme import THEME_LABELS

PROJECT_ROOT = Path(__file__).resolve().parent.parent
KEYWORDS_PATH = PROJECT_ROOT / "data" / "keywords.json"
HEAD_REGIONS = ("USA", "World", "Europe")


class FakePredictor:
    """Records the language the controller applies to the predictor."""

    def __init__(self) -> None:
        self.languages: list[str] = []

    def set_language(self, lang: str) -> None:
        self.languages.append(lang)


class FakeUI:
    """Records the live effects the controller applies to the interface."""

    def __init__(self) -> None:
        self.themes: list[str] = []
        self.predictors: list[Any] = []
        self.languages: list[str] = []
        self.show_battery_calls: list[bool] = []
        self.show_clock_calls: list[bool] = []
        self.idle_timeout_calls: list[Any] = []
        self.diagnostics_calls: list[Any] = []
        self.predictor: Any = None
        self.translator = i18n.Translator("en")

    def set_theme(self, name: str) -> None:
        self.themes.append(name)

    def set_show_battery(self, enabled: bool) -> None:
        self.show_battery_calls.append(bool(enabled))

    def set_show_clock(self, enabled: bool) -> None:
        self.show_clock_calls.append(bool(enabled))

    def set_idle_timeout(self, seconds: Any) -> None:
        self.idle_timeout_calls.append(seconds)

    def show_diagnostics(self, rows: Any) -> None:
        self.diagnostics_calls.append(rows)

    def set_predictor(self, predictor: Any) -> None:
        self.predictors.append(predictor)
        self.predictor = predictor

    def apply_language(self, value: str) -> None:
        self.languages.append(value)
        tag = value
        if value == "auto":
            tag, _fixed = i18n.resolve_initial_language("auto")
        self.translator.set_language(tag)


class FakeDatStore:
    """Records the DAT verification flag the controller applies."""

    def __init__(self) -> None:
        self.calls: list[bool] = []

    def set_enabled(self, enabled: bool) -> None:
        self.calls.append(bool(enabled))


class FakeStateStore:
    """Records the maintenance actions the controller runs on the state store."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def clear_history(self) -> None:
        self.calls.append("history")

    def clear_lexicon(self) -> None:
        self.calls.append("lexicon")


def _base_config() -> AppConfig:
    return AppConfig(
        ui=UIConfig(
            language="auto",
            max_results=5,
            preferred_regions=("Japan", "USA"),
            large_file_mb=1024,
            color="always",
        ),
        input=InputConfig(predictor=True, max_suggestions=3),
        search=SearchConfig(dats_enabled=True),
    )


def _canonical_regions() -> list[str]:
    data = json.loads(KEYWORDS_PATH.read_text(encoding="utf-8"))
    return list(data["regions"]["en"])


def _make_controller(
    tmp_path: Path,
    *,
    file_cfg: AppConfig | None = None,
    overrides: ConfigOverrides | None = None,
    settings: Settings | None = None,
    read_only: bool = False,
    theme_override: str | None = None,
    predictor_factory: Any = None,
    predictor_sink: Any = None,
    dat_store: Any = None,
    state_store: Any = None,
    diagnostics_runner: Any = None,
    report_writer: Any = None,
    temp_dir: Path | None = None,
) -> tuple[SettingsController, FakeUI, list[AppConfig], Path]:
    ui = FakeUI()
    sink: list[AppConfig] = []
    path = tmp_path / "settings.json"
    controller = SettingsController(
        file_cfg=_base_config() if file_cfg is None else file_cfg,
        cli_overrides=ConfigOverrides() if overrides is None else overrides,
        settings=Settings() if settings is None else settings,
        settings_path=path,
        read_only=read_only,
        translator=i18n.Translator("en"),
        ui=ui,
        cfg_sink=sink.append,
        predictor_factory=predictor_factory,
        predictor_sink=predictor_sink,
        dat_store=dat_store,
        state_store=state_store,
        diagnostics_runner=diagnostics_runner,
        report_writer=report_writer,
        temp_dir=temp_dir,
        theme_override=theme_override,
    )
    return controller, ui, sink, path


def _payload(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def test_rows_offer_the_ten_value_rows_and_six_actions(
    tmp_path: Path,
) -> None:
    controller, _ui, _sink, _path = _make_controller(tmp_path)
    rows = controller.rows()
    assert rows == [
        ("language", "choice"),
        ("theme", "choice"),
        ("max_results", "stepper"),
        ("region", "choice"),
        ("predictor", "toggle"),
        ("dats", "toggle"),
        ("large_file_mb", "choice"),
        ("show_battery", "toggle"),
        ("show_clock", "toggle"),
        ("idle_timeout", "choice"),
        ("diagnostics", "action"),
        ("export_report", "action"),
        ("clear_history", "action"),
        ("clear_lexicon", "action"),
        ("discard_partials", "action"),
        ("restore_defaults", "action"),
    ]
    assert [key for key, _kind in rows[:10]] == list(SettingsController.ROW_KEYS)
    assert [key for key, _kind in rows[10:]] == list(SettingsController.ACTION_KEYS)
    assert SettingsController._ACTIONS == SettingsController.ACTION_KEYS
    assert ("restore_defaults", "action") in rows


def test_get_returns_effective_values_from_the_configuration(
    tmp_path: Path,
) -> None:
    controller, _ui, _sink, _path = _make_controller(tmp_path)
    assert controller.get("language") == "auto"
    assert controller.get("theme") == DEFAULT_THEME
    assert controller.get("max_results") == 5
    assert controller.get("region") == "Japan"
    assert controller.get("predictor") is True
    assert controller.get("dats") is True
    assert controller.get("large_file_mb") == 1024
    assert controller.get("show_battery") is False
    assert controller.get("show_clock") is False
    assert controller.get("idle_timeout") == DEFAULT_IDLE_TIMEOUT

    stored = Settings(
        language="es",
        theme="matrix",
        max_results=2,
        preferred_region="Brazil",
        predictor=False,
        dats_enabled=False,
        large_file_mb=2048,
        show_battery=True,
        show_clock=True,
        idle_timeout=600,
    )
    other, _ui2, _sink2, _path2 = _make_controller(tmp_path, settings=stored)
    assert other.get("language") == "es"
    assert other.get("theme") == "matrix"
    assert other.get("max_results") == 2
    assert other.get("region") == "Brazil"
    assert other.get("predictor") is False
    assert other.get("dats") is False
    assert other.get("large_file_mb") == 2048
    assert other.get("show_battery") is True
    assert other.get("show_clock") is True
    assert other.get("idle_timeout") == 600

    disabled = Settings(show_battery=False, show_clock=False, idle_timeout=0)
    explicit, _ui3, _sink3, _path3 = _make_controller(tmp_path, settings=disabled)
    assert explicit.get("show_battery") is False
    assert explicit.get("show_clock") is False
    assert explicit.get("idle_timeout") == 0


def test_choices_cover_language_theme_results_region_and_large_file(
    tmp_path: Path,
) -> None:
    controller, _ui, _sink, _path = _make_controller(tmp_path)
    translator = i18n.Translator("en")

    languages = controller.choices("language")
    assert [value for value, _label in languages] == [
        "auto",
        *i18n.SUPPORTED_LANGUAGES,
    ]
    labels = dict(languages)
    assert labels["auto"] == translator.t("settings.language_auto")
    for tag in i18n.SUPPORTED_LANGUAGES:
        assert labels[tag] == LANGUAGE_NAMES[tag]

    assert controller.choices("theme") == [
        (name, THEME_LABELS[name]) for name in THEME_NAMES
    ]

    results = controller.choices("max_results")
    assert [value for value, _label in results] == list(
        range(MAX_RESULTS_RANGE[0], MAX_RESULTS_RANGE[1] + 1)
    )
    assert dict(results)[1] == "1"

    canonical = _canonical_regions()
    regions = [value for value, _label in controller.choices("region")]
    assert regions[:3] == list(HEAD_REGIONS)
    assert regions[3:] == sorted(
        name for name in canonical if name not in HEAD_REGIONS
    )
    assert set(regions) == set(canonical)

    large = controller.choices("large_file_mb")
    assert [value for value, _label in large] == list(LARGE_FILE_CHOICES)
    assert dict(large)[512] == translator.t("settings.large_file_value", size=512)

    base = _base_config()
    odd_cfg = replace(
        base,
        ui=replace(
            base.ui,
            preferred_regions=("Atlantis", "USA"),
            large_file_mb=300,
        ),
    )
    odd, _ui3, _sink3, _path3 = _make_controller(tmp_path, file_cfg=odd_cfg)
    odd_regions = [value for value, _label in odd.choices("region")]
    assert odd_regions[0] == "Atlantis"
    assert odd_regions.count("Atlantis") == 1
    odd_large = odd.choices("large_file_mb")
    assert odd_large[0] == (
        300,
        translator.t("settings.large_file_value", size=300),
    )
    assert [value for value, _label in odd_large[1:]] == list(LARGE_FILE_CHOICES)


def test_choices_cover_toggles_and_idle_timeout(tmp_path: Path) -> None:
    controller, _ui, _sink, _path = _make_controller(tmp_path)
    translator = i18n.Translator("en")
    for key in ("predictor", "dats", "show_battery", "show_clock"):
        assert controller.choices(key) == [
            (True, translator.t("settings.on")),
            (False, translator.t("settings.off")),
        ]

    idle = controller.choices("idle_timeout")
    assert [value for value, _label in idle] == list(IDLE_TIMEOUTS)
    labels = dict(idle)
    assert labels[0] == translator.t("settings.idle_never")
    for seconds in IDLE_TIMEOUTS:
        if seconds:
            assert labels[seconds] == translator.t(
                "settings.idle_minutes", minutes=seconds // 60
            )


def test_set_applies_live_and_persists(tmp_path: Path) -> None:
    controller, ui, sink, path = _make_controller(tmp_path)
    controller.set("theme", "matrix")
    assert _payload(path)["theme"] == "matrix"
    assert ui.themes == ["matrix"]
    assert controller.get("theme") == "matrix"
    assert len(sink) == 1
    expected = apply_overrides(
        apply_settings(_base_config(), Settings(theme="matrix")),
        ConfigOverrides(),
    )
    assert sink[-1] == expected


def test_set_language_auto_and_tag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller, ui, _sink, path = _make_controller(tmp_path)
    predictor = FakePredictor()
    ui.predictor = predictor
    monkeypatch.delenv("LANGUAGE", raising=False)
    monkeypatch.delenv("LC_ALL", raising=False)
    monkeypatch.delenv("LC_MESSAGES", raising=False)
    monkeypatch.setenv("LANG", "es_ES.UTF-8")

    controller.set("language", "auto")
    assert ui.languages == ["auto"]
    assert predictor.languages == ["es"]
    assert ui.translator.language == predictor.languages[-1]
    assert controller.get("language") == "auto"
    assert _payload(path)["language"] == "auto"

    controller.set("language", "en")
    assert ui.languages == ["auto", "en"]
    assert predictor.languages == ["es", "en"]
    assert ui.translator.language == predictor.languages[-1]
    assert controller.get("language") == "en"
    assert _payload(path)["language"] == "en"


def test_set_max_results_region_and_large_file_replace_the_configuration(
    tmp_path: Path,
) -> None:
    controller, _ui, sink, path = _make_controller(tmp_path)
    controller.set("max_results", 3)
    assert controller.get("max_results") == 3
    assert sink[-1].ui.max_results == 3

    controller.set("region", "Europe")
    assert controller.get("region") == "Europe"
    assert sink[-1].ui.preferred_regions == ("Europe", "Japan", "USA")

    controller.set("large_file_mb", 2048)
    assert controller.get("large_file_mb") == 2048
    assert sink[-1].ui.large_file_mb == 2048

    payload = _payload(path)
    assert payload["max_results"] == 3
    assert payload["preferred_region"] == "Europe"
    assert payload["large_file_mb"] == 2048


def test_set_predictor_builds_through_the_factory_and_clears_on_off(
    tmp_path: Path,
) -> None:
    built: list[FakePredictor] = []

    def factory() -> FakePredictor:
        predictor = FakePredictor()
        built.append(predictor)
        return predictor

    controller, ui, sink, path = _make_controller(
        tmp_path, predictor_factory=factory
    )
    controller.set("predictor", False)
    assert ui.predictors == [None]
    assert built == []
    assert controller.get("predictor") is False
    assert sink[-1].input.predictor is False

    controller.set("predictor", True)
    assert len(built) == 1
    assert ui.predictors[-1] is built[0]
    assert controller.get("predictor") is True
    assert _payload(path)["predictor"] is True


def test_set_language_auto_keeps_ui_translator_and_predictor_languages_equal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("LANGUAGE", raising=False)
    monkeypatch.delenv("LC_ALL", raising=False)
    monkeypatch.delenv("LC_MESSAGES", raising=False)
    monkeypatch.setenv("LANG", "fr_FR.UTF-8")
    ui = FakeUI()
    ui.translator.set_language("en")
    controller = SettingsController(
        file_cfg=_base_config(),
        cli_overrides=ConfigOverrides(),
        settings=Settings(),
        settings_path=tmp_path / "settings.json",
        translator=ui.translator,
        ui=ui,
        cfg_sink=lambda _cfg: None,
    )
    predictor = FakePredictor()
    ui.predictor = predictor
    controller.set("language", "auto")
    assert ui.translator.language == "fr"
    assert predictor.languages
    assert predictor.languages[-1] == ui.translator.language


def test_predictor_toggle_uses_sink_refreshes_language_and_clears_target(
    tmp_path: Path,
) -> None:
    initial = FakePredictor()
    ui = FakeUI()
    ui.predictor = initial
    state: dict[str, Any] = {"predictor": initial}
    ctx = SimpleNamespace(predictor=initial)
    built: list[FakePredictor] = []

    def factory() -> FakePredictor:
        existing = state["predictor"]
        if existing is not None:
            return existing
        predictor = FakePredictor()
        built.append(predictor)
        state["predictor"] = predictor
        return predictor

    def sink(predictor: Any) -> None:
        state["predictor"] = predictor
        ctx.predictor = predictor
        ui.set_predictor(predictor)

    controller = SettingsController(
        file_cfg=_base_config(),
        cli_overrides=ConfigOverrides(),
        settings=Settings(),
        settings_path=tmp_path / "settings.json",
        translator=ui.translator,
        ui=ui,
        cfg_sink=lambda _cfg: None,
        predictor_factory=factory,
        predictor_sink=sink,
    )
    controller.set("predictor", False)
    assert state["predictor"] is None
    assert ctx.predictor is None
    assert ui.predictor is None
    assert controller.get("predictor") is False

    controller.set("language", "es")
    controller.set("predictor", True)
    assert len(built) == 1
    predictor = built[0]
    assert predictor is not initial
    assert state["predictor"] is predictor
    assert ctx.predictor is predictor
    assert ui.predictor is predictor
    assert predictor.languages[-1] == "es"
    assert controller.get("predictor") is True


def test_enabling_predictor_without_factory_raises_without_mutating(
    tmp_path: Path,
) -> None:
    controller, ui, sink, path = _make_controller(tmp_path)
    controller.set("predictor", False)
    before = path.read_bytes()
    ui.predictors.clear()
    sink.clear()
    with pytest.raises(ValueError):
        controller.set("predictor", True)
    assert controller.get("predictor") is False
    assert _payload(path)["predictor"] is False
    assert path.read_bytes() == before
    assert ui.predictors == []
    assert sink == []


def test_set_dats_calls_dat_store_set_enabled(tmp_path: Path) -> None:
    store = FakeDatStore()
    controller, _ui, sink, path = _make_controller(tmp_path, dat_store=store)
    controller.set("dats", False)
    assert store.calls == [False]
    assert controller.get("dats") is False
    assert sink[-1].search.dats_enabled is False
    assert _payload(path)["dats_enabled"] is False

    controller.set("dats", True)
    assert store.calls == [False, True]
    assert controller.get("dats") is True


def test_set_show_battery_show_clock_and_idle_timeout_apply_live_and_persist(
    tmp_path: Path,
) -> None:
    controller, ui, sink, path = _make_controller(tmp_path)
    controller.set("show_battery", True)
    controller.set("show_clock", True)
    controller.set("idle_timeout", 600)
    assert ui.show_battery_calls == [True]
    assert ui.show_clock_calls == [True]
    assert ui.idle_timeout_calls == [600]
    assert controller.get("show_battery") is True
    assert controller.get("show_clock") is True
    assert controller.get("idle_timeout") == 600
    payload = _payload(path)
    assert payload["show_battery"] is True
    assert payload["show_clock"] is True
    assert payload["idle_timeout"] == 600
    assert sink

    controller.set("show_battery", False)
    controller.set("show_clock", False)
    controller.set("idle_timeout", 0)
    assert ui.show_battery_calls == [True, False]
    assert ui.show_clock_calls == [True, False]
    assert ui.idle_timeout_calls == [600, 0]
    payload = _payload(path)
    assert payload["show_battery"] is False
    assert payload["show_clock"] is False
    assert payload["idle_timeout"] == 0


def test_apply_initial_sets_theme_chips_and_idle_timeout(tmp_path: Path) -> None:
    stored = Settings(
        theme="matrix",
        show_battery=True,
        show_clock=True,
        idle_timeout=60,
    )
    controller, ui, _sink, _path = _make_controller(tmp_path, settings=stored)
    controller.apply_initial()
    assert ui.themes == ["matrix"]
    assert ui.show_battery_calls == [True]
    assert ui.show_clock_calls == [True]
    assert ui.idle_timeout_calls == [60]

    default, ui2, _sink2, _path2 = _make_controller(tmp_path)
    default.apply_initial()
    assert ui2.themes == [DEFAULT_THEME]
    assert ui2.show_battery_calls == [False]
    assert ui2.show_clock_calls == [False]
    assert ui2.idle_timeout_calls == [DEFAULT_IDLE_TIMEOUT]


def test_new_effects_tolerate_a_ui_without_the_methods(tmp_path: Path) -> None:
    class MinimalUI:
        def __init__(self) -> None:
            self.translator = i18n.Translator("en")

    ui = MinimalUI()
    controller = SettingsController(
        file_cfg=_base_config(),
        cli_overrides=ConfigOverrides(),
        settings=Settings(),
        settings_path=tmp_path / "settings.json",
        translator=ui.translator,
        ui=ui,
        cfg_sink=lambda _cfg: None,
    )
    controller.set("theme", "matrix")
    controller.set("show_battery", True)
    controller.set("show_clock", True)
    controller.set("idle_timeout", 60)
    controller.apply_initial()
    assert controller.get("theme") == "matrix"
    assert controller.get("show_battery") is True
    assert controller.get("idle_timeout") == 60


def test_set_rejects_invalid_values(tmp_path: Path) -> None:
    controller, ui, sink, path = _make_controller(tmp_path)
    for key, value in (
        ("theme", "unknown_theme"),
        ("language", "xx"),
        ("max_results", 0),
        ("max_results", 9),
        ("max_results", True),
        ("predictor", "maybe"),
        ("dats", 1),
        ("large_file_mb", 0),
        ("region", "US\ud800"),
        ("show_battery", 1),
        ("show_battery", "true"),
        ("show_clock", "yes"),
        ("idle_timeout", True),
        ("idle_timeout", 30),
        ("idle_timeout", "300"),
        ("idle_timeout", 450),
    ):
        with pytest.raises(ValueError):
            controller.set(key, value)
    assert ui.themes == []
    assert ui.languages == []
    assert ui.predictors == []
    assert ui.show_battery_calls == []
    assert ui.show_clock_calls == []
    assert ui.idle_timeout_calls == []
    assert sink == []
    assert not path.exists()
    assert list(tmp_path.iterdir()) == []


def test_read_only_never_writes_and_refuses_restore_defaults(
    tmp_path: Path,
) -> None:
    controller, ui, sink, path = _make_controller(tmp_path, read_only=True)
    controller.set("theme", "matrix")
    controller.set("max_results", 3)
    assert ui.themes == ["matrix"]
    assert controller.get("theme") == "matrix"
    assert controller.get("max_results") == 3
    assert len(sink) == 2
    assert not path.exists()
    assert list(tmp_path.iterdir()) == []

    with pytest.raises(SettingsReadOnlyError):
        controller.perform("restore_defaults")
    assert controller.get("theme") == "matrix"
    assert controller.get("max_results") == 3
    assert not path.exists()


def test_save_failure_keeps_the_value_in_memory_and_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller, ui, _sink, path = _make_controller(tmp_path)
    controller.set("max_results", 4)
    before = path.read_text(encoding="utf-8")

    def boom(source: Any, target: Any) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(settings_module.os, "replace", boom)
        with pytest.raises(SettingsError):
            controller.set("theme", "matrix")

    assert ui.themes == ["matrix"]
    assert controller.get("theme") == "matrix"
    assert path.read_text(encoding="utf-8") == before
    assert sorted(item.name for item in tmp_path.iterdir()) == ["settings.json"]

    controller.set("theme", "knulli")
    assert _payload(path)["theme"] == "knulli"


def test_flag_override_shows_first_and_a_menu_change_wins_for_the_session(
    tmp_path: Path,
) -> None:
    overrides = ConfigOverrides(lang="fr", no_predictor=True)
    controller, ui, _sink, path = _make_controller(
        tmp_path,
        overrides=overrides,
        theme_override="matrix",
        predictor_factory=FakePredictor,
    )
    assert controller.get("language") == "fr"
    assert controller.get("predictor") is False
    assert controller.get("theme") == "matrix"
    assert not path.exists()

    controller.set("language", "en")
    assert controller.get("language") == "en"
    assert ui.languages == ["en"]
    assert _payload(path)["language"] == "en"

    controller.set("predictor", True)
    assert controller.get("predictor") is True

    controller.set("theme", "knulli")
    assert controller.get("theme") == "knulli"

    controller.perform("restore_defaults")
    assert controller.get("language") == "fr"
    assert controller.get("predictor") is False
    assert controller.get("theme") == "matrix"
    assert not path.exists()


def test_restore_defaults_clears_the_file_and_reapplies_every_effect(
    tmp_path: Path,
) -> None:
    store = FakeDatStore()
    built: list[FakePredictor] = []

    def factory() -> FakePredictor:
        predictor = FakePredictor()
        built.append(predictor)
        return predictor

    controller, ui, sink, path = _make_controller(
        tmp_path, dat_store=store, predictor_factory=factory
    )
    controller.set("theme", "matrix")
    controller.set("language", "es")
    controller.set("max_results", 2)
    controller.set("region", "Brazil")
    controller.set("predictor", False)
    controller.set("dats", False)
    controller.set("large_file_mb", 2048)
    controller.set("show_battery", True)
    controller.set("show_clock", True)
    controller.set("idle_timeout", 600)
    assert path.exists()

    ui.themes.clear()
    ui.languages.clear()
    ui.predictors.clear()
    ui.show_battery_calls.clear()
    ui.show_clock_calls.clear()
    ui.idle_timeout_calls.clear()
    store.calls.clear()
    sink.clear()

    controller.perform("restore_defaults")

    assert not path.exists()
    assert controller.get("theme") == DEFAULT_THEME
    assert controller.get("language") == "auto"
    assert controller.get("max_results") == 5
    assert controller.get("region") == "Japan"
    assert controller.get("predictor") is True
    assert controller.get("dats") is True
    assert controller.get("large_file_mb") == 1024
    assert controller.get("show_battery") is False
    assert controller.get("show_clock") is False
    assert controller.get("idle_timeout") == DEFAULT_IDLE_TIMEOUT
    assert ui.themes == [DEFAULT_THEME]
    assert ui.languages == ["auto"]
    assert len(built) == 1
    assert ui.predictors == [built[0]]
    assert ui.show_battery_calls == [False]
    assert ui.show_clock_calls == [False]
    assert ui.idle_timeout_calls == [DEFAULT_IDLE_TIMEOUT]
    assert store.calls == [True]
    assert sink == [
        apply_overrides(apply_settings(_base_config(), Settings()), ConfigOverrides())
    ]


def test_unknown_keys_and_actions_are_rejected(tmp_path: Path) -> None:
    controller, _ui, sink, path = _make_controller(tmp_path)
    for action in SettingsController.ACTION_KEYS:
        assert controller.get(action) is None
        assert controller.choices(action) == []
    with pytest.raises(KeyError):
        controller.get("unknown_row")
    with pytest.raises(KeyError):
        controller.choices("unknown_row")
    with pytest.raises(ValueError):
        controller.set("unknown_row", True)
    with pytest.raises(ValueError):
        controller.set("restore_defaults", True)
    with pytest.raises(ValueError):
        controller.perform("unknown_action")
    assert sink == []
    assert not path.exists()


def test_accepted_values_survive_the_store_round_trip(tmp_path: Path) -> None:
    controller, _ui, _sink, path = _make_controller(
        tmp_path, predictor_factory=FakePredictor
    )
    accepted: dict[str, list[Any]] = {
        "language": ["auto", *i18n.SUPPORTED_LANGUAGES],
        "theme": list(THEME_NAMES),
        "max_results": list(range(MAX_RESULTS_RANGE[0], MAX_RESULTS_RANGE[1] + 1)),
        "region": _canonical_regions(),
        "predictor": [True, False],
        "dats": [True, False],
        "large_file_mb": [1, 300, *LARGE_FILE_CHOICES],
        "show_battery": [True, False],
        "show_clock": [True, False],
        "idle_timeout": list(IDLE_TIMEOUTS),
    }
    fields_by_key = {"region": "preferred_region", "dats": "dats_enabled"}
    for key, values in accepted.items():
        for value in values:
            controller.set(key, value)
            loaded, warnings = load_settings(path)
            assert warnings == []
            assert getattr(loaded, fields_by_key.get(key, key)) == value


def test_clear_actions_call_the_state_store_and_report_done(tmp_path: Path) -> None:
    store = FakeStateStore()
    controller, _ui, _sink, _path = _make_controller(tmp_path, state_store=store)
    controller.perform("clear_history")
    assert store.calls == ["history"]
    assert controller.last_action_key == "settings.done_clear_history"
    assert controller.last_action_params == {}

    controller.perform("clear_lexicon")
    assert store.calls == ["history", "lexicon"]
    assert controller.last_action_key == "settings.done_clear_lexicon"
    assert controller.last_action_params == {}


def test_clear_actions_without_state_store_report_status_error(tmp_path: Path) -> None:
    controller, _ui, _sink, _path = _make_controller(tmp_path)
    controller.perform("clear_history")
    assert controller.last_action_key == "settings.status_error"
    assert controller.last_action_params == {}
    controller.perform("clear_lexicon")
    assert controller.last_action_key == "settings.status_error"

    class BrokenStore:
        def clear_history(self) -> None:
            raise OSError("disk full")

    broken, _ui2, _sink2, _path2 = _make_controller(
        tmp_path, state_store=BrokenStore()
    )
    broken.perform("clear_history")
    assert broken.last_action_key == "settings.status_error"

    empty, _ui3, _sink3, _path3 = _make_controller(
        tmp_path, state_store=object()
    )
    empty.perform("clear_lexicon")
    assert empty.last_action_key == "settings.status_error"


def test_discard_partials_action_uses_the_configured_temp_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[Path] = []

    def fake_discard(temp_dir: Any) -> int:
        seen.append(Path(temp_dir))
        return 2

    monkeypatch.setattr(
        settings_controller_module, "discard_partial_downloads", fake_discard
    )
    custom = tmp_path / "custom-tmp"
    controller, _ui, _sink, _path = _make_controller(tmp_path, temp_dir=custom)
    controller.perform("discard_partials")
    assert seen == [custom]
    assert controller.last_action_key == "settings.done_discard"
    assert controller.last_action_params == {}

    default, _ui2, _sink2, _path2 = _make_controller(tmp_path)
    default.perform("discard_partials")
    assert seen[-1] == _base_config().paths.effective_temp_dir

    def boom(temp_dir: Any) -> int:
        raise OSError("cannot remove")

    monkeypatch.setattr(
        settings_controller_module, "discard_partial_downloads", boom
    )
    default.perform("discard_partials")
    assert default.last_action_key == "settings.status_error"
    assert default.last_action_params == {}


def test_discard_partials_removes_partial_files(tmp_path: Path) -> None:
    temp_dir = tmp_path / "tmp"
    temp_dir.mkdir()
    (temp_dir / "a.part").write_bytes(b"partial")
    (temp_dir / "a.meta").write_text("meta", encoding="utf-8")
    (temp_dir / "keep.txt").write_text("keep", encoding="utf-8")
    controller, _ui, _sink, _path = _make_controller(tmp_path, temp_dir=temp_dir)
    controller.perform("discard_partials")
    assert sorted(item.name for item in temp_dir.iterdir()) == ["keep.txt"]
    assert controller.last_action_key == "settings.done_discard"


def test_export_report_uses_report_writer_and_reports_the_file(tmp_path: Path) -> None:
    report = tmp_path / "diagnostics-20261222T000000Z.txt"
    events: list[Any] = []

    def writer(cancel: Any) -> Path:
        events.append(cancel)
        return report

    controller, _ui, _sink, _path = _make_controller(
        tmp_path, report_writer=writer
    )
    assert controller.report_writer is writer
    assert controller.diagnostics_runner is None
    controller.perform("export_report")
    assert len(events) == 1
    assert isinstance(events[0], threading.Event)
    assert controller.last_action_key == "settings.done_report"
    assert controller.last_action_params == {"file": report.name}
    with pytest.raises(AttributeError):
        controller.report_writer = None


def test_export_report_failure_sets_error_report_without_raising(
    tmp_path: Path,
) -> None:
    def writer(cancel: Any) -> Path:
        raise OSError(errno.ENOSPC, "No space left on device")

    controller, _ui, _sink, _path = _make_controller(
        tmp_path, report_writer=writer
    )
    controller.perform("export_report")
    assert controller.last_action_key == "settings.error_report"
    assert controller.last_action_params == {}

    def broken_writer(cancel: Any) -> Path:
        raise RuntimeError("boom")

    other, _ui2, _sink2, _path2 = _make_controller(
        tmp_path, report_writer=broken_writer
    )
    other.perform("export_report")
    assert other.last_action_key == "settings.error_report"
    assert other.last_action_params == {}


def test_export_report_without_writer_runs_diagnostics_and_writes_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import core.diagnostics as diagnostics_module

    state_dir = tmp_path / "state"
    base = _base_config()
    file_cfg = replace(base, paths=replace(base.paths, state_dir=state_dir))
    rows = [("ok", "Python version", "3.12.1")]
    captured: dict[str, Any] = {}

    def fake_run(
        cfg: Any, translator: Any, **kwargs: Any
    ) -> list[tuple[str, str, str]]:
        captured["run"] = (cfg, kwargs)
        return rows

    def fake_write(
        path: Any, cfg: Any, translator: Any, passed_rows: Any, **kwargs: Any
    ) -> Path:
        target = Path(path)
        captured["write"] = (target, passed_rows, kwargs)
        return target

    monkeypatch.setattr(diagnostics_module, "run_diagnostics", fake_run)
    monkeypatch.setattr(diagnostics_module, "write_report", fake_write)
    controller, _ui, _sink, settings_path = _make_controller(
        tmp_path, file_cfg=file_cfg
    )
    assert settings_path.parent != state_dir
    controller.perform("export_report")
    target, passed_rows, write_kwargs = captured["write"]
    assert target.parent == state_dir
    assert re.fullmatch(r"diagnostics-\d{8}T\d{6}Z\.txt", target.name)
    assert passed_rows == rows
    assert write_kwargs.get("log_path") == state_dir / "agent.log"
    assert controller.cfg.paths.state_dir == state_dir
    assert captured["run"][0] == controller.cfg
    assert isinstance(captured["run"][1].get("cancel"), threading.Event)
    assert Path(captured["run"][1]["state_dir"]) == state_dir
    assert controller.last_action_key == "settings.done_report"
    assert controller.last_action_params == {"file": target.name}


def test_export_report_without_writer_reports_io_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import core.diagnostics as diagnostics_module

    def fake_run(
        cfg: Any, translator: Any, **kwargs: Any
    ) -> list[tuple[str, str, str]]:
        return []

    def fake_write(
        path: Any, cfg: Any, translator: Any, passed_rows: Any, **kwargs: Any
    ) -> Path:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(diagnostics_module, "run_diagnostics", fake_run)
    monkeypatch.setattr(diagnostics_module, "write_report", fake_write)
    controller, _ui, _sink, _path = _make_controller(tmp_path)
    controller.perform("export_report")
    assert controller.last_action_key == "settings.error_report"
    assert controller.last_action_params == {}


def test_diagnostics_action_runs_runner_and_shows_rows(tmp_path: Path) -> None:
    rows = [("warn", "Battery", "not available")]
    events: list[Any] = []

    def runner(cancel: Any) -> list[tuple[str, str, str]]:
        events.append(cancel)
        return rows

    controller, ui, _sink, _path = _make_controller(
        tmp_path, diagnostics_runner=runner
    )
    assert controller.diagnostics_runner is runner
    controller.perform("diagnostics")
    assert len(events) == 1
    assert isinstance(events[0], threading.Event)
    assert ui.diagnostics_calls == [rows]
    assert controller.last_action_key == ""
    assert controller.last_action_params == {}
    with pytest.raises(AttributeError):
        controller.diagnostics_runner = None


def test_diagnostics_action_falls_back_to_core_runner_and_reports_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import core.diagnostics as diagnostics_module

    rows = [("ok", "Python version", "3.12.1")]
    calls: list[dict[str, Any]] = []

    def fake_run(
        cfg: Any, translator: Any, **kwargs: Any
    ) -> list[tuple[str, str, str]]:
        calls.append(kwargs)
        return rows

    monkeypatch.setattr(diagnostics_module, "run_diagnostics", fake_run)
    controller, ui, _sink, _path = _make_controller(tmp_path)
    controller.perform("diagnostics")
    assert ui.diagnostics_calls == [rows]
    assert controller.last_action_key == ""
    assert isinstance(calls[0].get("cancel"), threading.Event)

    def bad_runner(cancel: Any) -> list[tuple[str, str, str]]:
        raise RuntimeError("boom")

    other, ui2, _sink2, _path2 = _make_controller(
        tmp_path, diagnostics_runner=bad_runner
    )
    other.perform("diagnostics")
    assert other.last_action_key == "settings.status_error"
    assert other.last_action_params == {}
    assert ui2.diagnostics_calls == []


def test_diagnostics_action_tolerates_a_ui_without_show_diagnostics(
    tmp_path: Path,
) -> None:
    class MinimalUI:
        pass

    ui = MinimalUI()
    seen: list[Any] = []
    controller = SettingsController(
        file_cfg=_base_config(),
        cli_overrides=ConfigOverrides(),
        settings=Settings(),
        settings_path=tmp_path / "settings.json",
        translator=i18n.Translator("en"),
        ui=ui,
        cfg_sink=lambda _cfg: None,
        diagnostics_runner=lambda event: seen.append(event) or [],
    )
    controller.perform("diagnostics")
    assert len(seen) == 1
    assert controller.last_action_key == ""


def test_perform_resets_last_action_fields_at_start(tmp_path: Path) -> None:
    report = tmp_path / "diagnostics-test.txt"
    controller, _ui, _sink, _path = _make_controller(
        tmp_path,
        state_store=FakeStateStore(),
        report_writer=lambda event: report,
        diagnostics_runner=lambda event: [],
    )
    controller.perform("export_report")
    assert controller.last_action_params == {"file": report.name}
    controller.perform("clear_history")
    assert controller.last_action_key == "settings.done_clear_history"
    assert controller.last_action_params == {}
    controller.perform("diagnostics")
    assert controller.last_action_key == ""
    assert controller.last_action_params == {}


def test_read_only_refuses_every_action_without_running_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FakeStateStore()
    calls: list[str] = []

    def writer(cancel: Any) -> Path:
        calls.append("writer")
        return tmp_path / "report.txt"

    def runner(cancel: Any) -> list[Any]:
        calls.append("runner")
        return []

    discarded: list[Any] = []
    monkeypatch.setattr(
        settings_controller_module,
        "discard_partial_downloads",
        lambda temp_dir: discarded.append(temp_dir),
    )
    controller, _ui, _sink, path = _make_controller(
        tmp_path,
        read_only=True,
        state_store=store,
        report_writer=writer,
        diagnostics_runner=runner,
    )
    for action in SettingsController.ACTION_KEYS:
        with pytest.raises(SettingsReadOnlyError):
            controller.perform(action)
    assert store.calls == []
    assert calls == []
    assert discarded == []
    assert controller.last_action_key == ""
    assert controller.last_action_params == {}
    assert not path.exists()
