"""Live application and persistence of the changes made in the settings menu.

The controller owns the in-memory ``Settings`` of one run.  Every menu change
is validated, applied to the running application and then persisted in
``settings.json``.  The effective configuration is
``apply_overrides(apply_settings(file_cfg, settings), cli_overrides)`` where a
row the menu changed in this session wins over the command-line flag that
fixes it; the next run with the same flag shows the flag value again.

Nothing is written in read-only mode: the value stays applied in memory and
``restore_defaults`` is refused.  ``config.yaml`` is never written.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import fields, replace
from pathlib import Path
from typing import Any, Callable

import i18n
from core.config import AppConfig, ConfigOverrides, apply_overrides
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
    clear_settings,
    save_settings,
    validate_region,
)
from tools.download import discard_partial_downloads
from ui.theme import THEME_LABELS
from utils.text import format_mb_for

LOGGER = logging.getLogger(__name__)

_KEYWORDS_PATH = Path(__file__).resolve().parent.parent / "data" / "keywords.json"
# The regions the menu offers first, in this order.
_HEAD_REGIONS = ("USA", "World", "Europe")
# The range config.yaml and the store accept for ui.large_file_mb; the menu
# offers the smaller set of LARGE_FILE_CHOICES.
_LARGE_FILE_RANGE = (1, 65536)
# Menu rows whose Settings field has another name.
_FIELD_BY_KEY = {"region": "preferred_region", "dats": "dats_enabled"}


def _canonical_regions() -> tuple[str, ...]:
    """Return the canonical region names of data/keywords.json."""
    try:
        data = json.loads(_KEYWORDS_PATH.read_text(encoding="utf-8"))
        regions = data["regions"]["en"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        LOGGER.warning("Could not read the canonical regions: %s", exc)
        return _HEAD_REGIONS
    if not isinstance(regions, dict):
        LOGGER.warning("The canonical regions of data/keywords.json are not a map")
        return _HEAD_REGIONS
    names = tuple(name for name in regions if isinstance(name, str) and name)
    return names or _HEAD_REGIONS


class SettingsController:
    """Apply and persist the changes made in the settings menu."""

    ROW_KEYS = (
        "language",
        "theme",
        "max_results",
        "region",
        "predictor",
        "dats",
        "large_file_mb",
        "show_battery",
        "show_clock",
        "idle_timeout",
    )
    ACTION_KEYS = (
        "diagnostics",
        "export_report",
        "clear_history",
        "clear_lexicon",
        "discard_partials",
        "restore_defaults",
    )

    # A build offers only the rows whose effects exist.
    _ROW_KINDS: dict[str, str] = {
        "language": "choice",
        "theme": "choice",
        "max_results": "stepper",
        "region": "choice",
        "predictor": "toggle",
        "dats": "toggle",
        "large_file_mb": "choice",
        "show_battery": "toggle",
        "show_clock": "toggle",
        "idle_timeout": "choice",
    }
    _VALUE_ROWS = (
        "language",
        "theme",
        "max_results",
        "region",
        "predictor",
        "dats",
        "large_file_mb",
        "show_battery",
        "show_clock",
        "idle_timeout",
    )
    _ACTIONS = (
        "diagnostics",
        "export_report",
        "clear_history",
        "clear_lexicon",
        "discard_partials",
        "restore_defaults",
    )

    def __init__(
        self,
        *,
        file_cfg: AppConfig,
        cli_overrides: ConfigOverrides | None = None,
        settings: Settings | None = None,
        settings_path: str | Path,
        read_only: bool = False,
        translator: Any,
        ui: Any,
        cfg_sink: Callable[[AppConfig], None],
        predictor_factory: Callable[[], Any] | None = None,
        predictor_sink: Callable[[Any], None] | None = None,
        dat_store: Any = None,
        state_store: Any = None,
        diagnostics_runner: Any = None,
        report_writer: Callable[[threading.Event], Path | None] | None = None,
        temp_dir: Path | None = None,
        theme_override: str | None = None,
    ) -> None:
        self._file_cfg = file_cfg
        self._cli_overrides = (
            ConfigOverrides() if cli_overrides is None else cli_overrides
        )
        self._settings = Settings() if settings is None else settings
        self._settings_path = Path(settings_path)
        self._read_only = bool(read_only)
        self._translator = translator
        self._ui = ui
        self._cfg_sink = cfg_sink
        self._predictor_factory = predictor_factory
        self._predictor_sink = predictor_sink
        self._dat_store = dat_store
        self._state_store = state_store
        self._diagnostics_runner = diagnostics_runner
        self._report_writer = report_writer
        self._theme_override = theme_override
        self._regions = _canonical_regions()
        self._menu_changed: set[str] = set()
        self._predictor: Any = None
        self._pending_save = False
        self._theme = self._start_theme()
        self._cfg = self._compute_cfg()
        self._temp_dir = (
            Path(temp_dir)
            if temp_dir is not None
            else Path(self._cfg.paths.effective_temp_dir)
        )
        self.last_action_key = ""
        self.last_action_params: dict[str, Any] = {}

    # ------------------------------------------------------------------
    # Read-only views
    # ------------------------------------------------------------------

    @property
    def cfg(self) -> AppConfig:
        """Return the effective configuration of this session."""
        return self._cfg

    @property
    def settings(self) -> Settings:
        """Return the in-memory settings; the given instance is updated in place."""
        return self._settings

    @property
    def read_only(self) -> bool:
        """Return whether the store refuses to write."""
        return self._read_only

    @property
    def diagnostics_runner(self) -> Any:
        """Return the injected diagnostics runner, if any."""
        return self._diagnostics_runner

    @property
    def report_writer(self) -> Callable[[threading.Event], Path | None] | None:
        """Return the injected report writer, if any."""
        return self._report_writer

    def apply_initial(self) -> None:
        """Apply the startup theme, chip flags and idle timeout to the UI."""
        self._apply_effect("theme", self.get("theme"))
        self._apply_effect("show_battery", self.get("show_battery"))
        self._apply_effect("show_clock", self.get("show_clock"))
        self._apply_effect("idle_timeout", self.get("idle_timeout"))

    def rows(self) -> list[tuple[str, str]]:
        """Return the (key, kind) pairs of the rows this build offers."""
        rows = [(key, self._ROW_KINDS[key]) for key in self._VALUE_ROWS]
        rows.extend((action, "action") for action in self._ACTIONS)
        return rows

    def get(self, key: str) -> Any:
        """Return the effective value of one row; an action row has none."""
        if key in self._ACTIONS:
            return None
        if key not in self._ROW_KINDS:
            raise KeyError(key)
        if key == "theme":
            return self._theme
        cfg = self._cfg
        if key == "language":
            return cfg.ui.language
        if key == "max_results":
            return cfg.ui.max_results
        if key == "region":
            regions = cfg.ui.preferred_regions
            return regions[0] if regions else None
        if key == "predictor":
            return cfg.input.predictor
        if key == "dats":
            return cfg.search.dats_enabled
        if key == "show_battery":
            value = self._settings.show_battery
            return False if value is None else value
        if key == "show_clock":
            value = self._settings.show_clock
            return False if value is None else value
        if key == "idle_timeout":
            value = self._settings.idle_timeout
            return DEFAULT_IDLE_TIMEOUT if value is None else value
        return cfg.ui.large_file_mb

    def choices(self, key: str) -> list[tuple[Any, str]]:
        """Return the (value, label) pairs one row can take."""
        if key in self._ACTIONS:
            return []
        if key not in self._ROW_KINDS:
            raise KeyError(key)
        current = self.get(key)
        if key == "language":
            pairs = [("auto", self._translator.t("settings.language_auto"))]
            pairs.extend(
                (tag, LANGUAGE_NAMES.get(tag, tag)) for tag in i18n.SUPPORTED_LANGUAGES
            )
            return self._offer_current_first(
                pairs, current, lambda value: LANGUAGE_NAMES.get(value, str(value))
            )
        if key == "theme":
            pairs = [(name, THEME_LABELS.get(name, name)) for name in THEME_NAMES]
            return self._offer_current_first(
                pairs, current, lambda value: THEME_LABELS.get(value, str(value))
            )
        if key == "max_results":
            low, high = MAX_RESULTS_RANGE
            pairs = [(value, str(value)) for value in range(low, high + 1)]
            return self._offer_current_first(pairs, current, str)
        if key == "region":
            others = sorted(
                name for name in self._regions if name not in _HEAD_REGIONS
            )
            pairs = [(name, name) for name in (*_HEAD_REGIONS, *others)]
            return self._offer_current_first(pairs, current, str)
        if key in ("predictor", "dats", "show_battery", "show_clock"):
            pairs = [
                (True, self._translator.t("settings.on")),
                (False, self._translator.t("settings.off")),
            ]
            return self._offer_current_first(
                pairs,
                current,
                lambda value: self._translator.t(
                    "settings.on" if value else "settings.off"
                ),
            )
        if key == "idle_timeout":
            pairs = []
            for value in IDLE_TIMEOUTS:
                if value == 0:
                    label = self._translator.t("settings.idle_never")
                else:
                    label = self._translator.t(
                        "settings.idle_minutes", minutes=value // 60
                    )
                pairs.append((value, label))
            return pairs
        pairs = [
            (value, format_mb_for(self._translator, value))
            for value in LARGE_FILE_CHOICES
        ]
        return self._offer_current_first(
            pairs,
            current,
            lambda value: format_mb_for(self._translator, value),
        )

    # ------------------------------------------------------------------
    # Changes
    # ------------------------------------------------------------------

    def set(self, key: str, value: Any) -> None:
        """Apply one change live and persist it.

        A failed save leaves the value applied in memory and raises
        ``SettingsError``; the next successful change retries the save.
        """
        if key not in self._ROW_KINDS:
            raise ValueError(f"unknown settings row: {key!r}")
        validated = self._validate(key, value)
        if key == "predictor" and validated is True and self._predictor_factory is None:
            raise ValueError("cannot enable autocomplete without a predictor factory")
        setattr(self._settings, _FIELD_BY_KEY.get(key, key), validated)
        self._menu_changed.add(key)
        if key == "theme":
            self._theme = validated
        self._cfg = self._compute_cfg()
        self._cfg_sink(self._cfg)
        self._apply_effect(key, validated)
        self._save()

    def perform(self, action: str) -> None:
        """Run one action of the rows this build offers."""
        if action not in self._ACTIONS:
            raise ValueError(f"unknown settings action: {action!r}")
        self.last_action_key = ""
        self.last_action_params = {}
        if self._read_only:
            raise SettingsReadOnlyError(
                f"{action} is not available in read-only mode"
            )
        if action == "restore_defaults":
            self._restore_defaults()
        elif action == "clear_history":
            self._clear_state("clear_history", "settings.done_clear_history")
        elif action == "clear_lexicon":
            self._clear_state("clear_lexicon", "settings.done_clear_lexicon")
        elif action == "discard_partials":
            self._discard_partials()
        elif action == "export_report":
            self._export_report()
        elif action == "diagnostics":
            self._run_diagnostics()

    def flush(self) -> None:
        """Retry a save that failed earlier; a no-op when nothing is pending."""
        if self._read_only or not self._pending_save:
            return
        self._save()

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    @staticmethod
    def _known_theme(name: Any) -> str | None:
        if isinstance(name, str) and name in THEME_NAMES:
            return name
        return None

    def _start_theme(self) -> str:
        return (
            self._known_theme(self._theme_override)
            or self._known_theme(self._settings.theme)
            or DEFAULT_THEME
        )

    def _overrides(self) -> ConfigOverrides:
        """Return the command-line overrides the menu has not overridden."""
        overrides = self._cli_overrides
        if "language" in self._menu_changed:
            overrides = replace(overrides, lang=None)
        if "predictor" in self._menu_changed:
            overrides = replace(overrides, no_predictor=False)
        return overrides

    def _compute_cfg(self) -> AppConfig:
        return apply_overrides(
            apply_settings(self._file_cfg, self._settings), self._overrides()
        )

    @staticmethod
    def _offer_current_first(
        pairs: list[tuple[Any, str]],
        current: Any,
        label: Callable[[Any], str],
    ) -> list[tuple[Any, str]]:
        """Return the pairs, with a current value outside them offered first."""
        if current is None:
            return list(pairs)
        for value, _text in pairs:
            if value == current and type(value) is type(current):
                return list(pairs)
        return [(current, label(current))] + list(pairs)

    @staticmethod
    def _int_in_range(key: str, value: Any, low: int, high: int) -> int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{key} must be an integer")
        if not low <= value <= high:
            raise ValueError(f"{key} must be between {low} and {high}")
        return value

    def _validate(self, key: str, value: Any) -> Any:
        """Return the accepted value of one row or raise ``ValueError``."""
        if key == "language":
            if isinstance(value, str) and (
                value == "auto" or value in i18n.SUPPORTED_LANGUAGES
            ):
                return value
            raise ValueError(f"unsupported language: {value!r}")
        if key == "theme":
            if isinstance(value, str) and value in THEME_NAMES:
                return value
            raise ValueError(f"unknown theme: {value!r}")
        if key == "max_results":
            return self._int_in_range(key, value, *MAX_RESULTS_RANGE)
        if key == "region":
            return validate_region(value)
        if key in ("predictor", "dats", "show_battery", "show_clock"):
            if isinstance(value, bool):
                return value
            raise ValueError(f"{key} must be a boolean")
        if key == "idle_timeout":
            if (
                isinstance(value, bool)
                or not isinstance(value, int)
                or value not in IDLE_TIMEOUTS
            ):
                raise ValueError(f"idle_timeout must be one of {IDLE_TIMEOUTS}")
            return value
        return self._int_in_range(key, value, *_LARGE_FILE_RANGE)

    def _apply_effect(self, key: str, value: Any) -> None:
        if key == "language":
            self._apply_language(value)
        elif key == "theme":
            self._ui_call("set_theme", value)
        elif key == "predictor":
            self._apply_predictor(value)
        elif key == "dats" and self._dat_store is not None:
            self._dat_store.set_enabled(value)
        elif key == "show_battery":
            self._ui_call("set_show_battery", value)
        elif key == "show_clock":
            self._ui_call("set_show_clock", value)
        elif key == "idle_timeout":
            self._ui_call("set_idle_timeout", value)

    def _ui_call(self, method_name: str, *args: Any) -> None:
        method = getattr(self._ui, method_name, None)
        if callable(method):
            method(*args)

    def _clear_state(self, method_name: str, done_key: str) -> None:
        method = getattr(self._state_store, method_name, None)
        if not callable(method):
            self.last_action_key = "settings.status_error"
            return
        try:
            method()
        except Exception as exc:  # the menu must stay usable
            LOGGER.warning(
                "Settings action %s failed: %s", method_name, exc.__class__.__name__
            )
            self.last_action_key = "settings.status_error"
            return
        self.last_action_key = done_key

    def _discard_partials(self) -> None:
        try:
            discard_partial_downloads(self._temp_dir)
        except Exception as exc:  # the menu must stay usable
            LOGGER.warning(
                "Could not discard partial downloads: %s", exc.__class__.__name__
            )
            self.last_action_key = "settings.status_error"
            return
        self.last_action_key = "settings.done_discard"

    def _settings_source(self) -> str:
        return "file" if self._settings_path.exists() else "defaults"

    def _export_report(self) -> None:
        writer = self._report_writer
        if callable(writer):
            try:
                target = Path(writer(threading.Event()))
            except Exception as exc:  # the menu must stay usable
                LOGGER.warning(
                    "Could not export the diagnostics report: %s",
                    exc.__class__.__name__,
                )
                self.last_action_key = "settings.error_report"
                return
            self.last_action_key = "settings.done_report"
            self.last_action_params = {"file": target.name}
            return
        try:
            from core import diagnostics as diagnostics_module

            cancel = threading.Event()
            rows = diagnostics_module.run_diagnostics(
                self._cfg,
                self._translator,
                settings_path=self._settings_path,
                settings_source=self._settings_source(),
                state_dir=self._cfg.paths.state_dir,
                temp_dir=self._temp_dir,
                cancel=cancel,
            )
            stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
            report = diagnostics_module.write_report(
                self._cfg.paths.state_dir / f"diagnostics-{stamp}.txt",
                self._cfg,
                self._translator,
                rows,
                log_path=self._cfg.paths.log_file,
            )
            target = Path(report)
        except Exception as exc:  # the menu must stay usable
            LOGGER.warning(
                "Could not export the diagnostics report: %s",
                exc.__class__.__name__,
            )
            self.last_action_key = "settings.error_report"
            return
        self.last_action_key = "settings.done_report"
        self.last_action_params = {"file": target.name}

    def _run_diagnostics(self) -> None:
        try:
            cancel = threading.Event()
            runner = self._diagnostics_runner
            if callable(runner):
                rows = runner(cancel)
            else:
                from core import diagnostics as diagnostics_module

                rows = diagnostics_module.run_diagnostics(
                    self._cfg,
                    self._translator,
                    settings_path=self._settings_path,
                    settings_source=self._settings_source(),
                    state_dir=self._cfg.paths.state_dir,
                    temp_dir=self._temp_dir,
                    cancel=cancel,
                )
            shower = getattr(self._ui, "show_diagnostics", None)
            if callable(shower):
                shower(rows)
        except Exception as exc:  # the menu must stay usable
            LOGGER.warning("Could not run diagnostics: %s", exc.__class__.__name__)
            self.last_action_key = "settings.status_error"
            return
        self.last_action_key = ""

    def _apply_language(self, value: str) -> None:
        self._ui.apply_language(value)
        ui_translator = getattr(self._ui, "translator", None)
        language = getattr(ui_translator, "language", None)
        if not isinstance(language, str) or language not in i18n.SUPPORTED_LANGUAGES:
            language = self._resolve_language(value)
        if self._translator is not ui_translator:
            translator_setter = getattr(self._translator, "set_language", None)
            if callable(translator_setter):
                translator_setter(language)
        setter = getattr(self._current_predictor(), "set_language", None)
        if callable(setter):
            setter(language)

    @staticmethod
    def _resolve_language(value: str) -> str:
        """Return the tag a language value resolves to; ``auto`` uses the env."""
        if value == "auto":
            language, _fixed = i18n.resolve_initial_language("auto")
            return language
        normalized = i18n.normalize_language_tag(value)
        return normalized or value

    def _current_language(self) -> str:
        ui_translator = getattr(self._ui, "translator", None)
        for translator in (ui_translator, self._translator):
            language = getattr(translator, "language", None)
            if isinstance(language, str) and language in i18n.SUPPORTED_LANGUAGES:
                return language
        value = self._settings.language or "auto"
        return self._resolve_language(value)

    def _current_predictor(self) -> Any:
        if self._predictor is not None:
            return self._predictor
        return getattr(self._ui, "predictor", None)

    def _publish_predictor(self, predictor: Any) -> None:
        self._predictor = predictor
        if self._predictor_sink is not None:
            self._predictor_sink(predictor)
            return
        setter = getattr(self._ui, "set_predictor", None)
        if callable(setter):
            setter(predictor)

    def _apply_predictor(self, enabled: bool) -> None:
        predictor: Any = None
        if enabled and self._predictor_factory is not None:
            try:
                predictor = self._predictor_factory()
            except Exception as exc:  # the menu must stay usable
                LOGGER.warning(
                    "Could not build the predictor: %s", exc.__class__.__name__
                )
                predictor = None
            if predictor is not None:
                setter = getattr(predictor, "set_language", None)
                if callable(setter):
                    setter(self._current_language())
        self._publish_predictor(predictor)

    def _save(self) -> None:
        if self._read_only:
            return
        try:
            save_settings(self._settings_path, self._settings)
        except SettingsError:
            self._pending_save = True
            raise
        self._pending_save = False

    def _restore_defaults(self) -> None:
        clear_settings(self._settings_path)
        for field in fields(Settings):
            setattr(self._settings, field.name, None)
        self._menu_changed.clear()
        self._pending_save = False
        self._theme = self._start_theme()
        self._cfg = self._compute_cfg()
        self._cfg_sink(self._cfg)
        self._apply_effect("language", self._cfg.ui.language)
        self._apply_effect("theme", self._theme)
        self._apply_effect("predictor", self._cfg.input.predictor)
        self._apply_effect("dats", self._cfg.search.dats_enabled)
        self._apply_effect("show_battery", self.get("show_battery"))
        self._apply_effect("show_clock", self.get("show_clock"))
        self._apply_effect("idle_timeout", self.get("idle_timeout"))


__all__ = ["SettingsController"]
