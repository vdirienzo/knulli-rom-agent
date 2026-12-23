"""Fullscreen SDL2 canvas interface driven by the handheld gamepad.

The class implements the same duck-typed UI surface that ``core.app`` and the
tools use with ``TerminalUI``: transcript output, prompt input, candidate
selection, confirmation, busy progress and read-only command panels.
"""

from __future__ import annotations

import math
import os
import threading
import time
import unicodedata
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Callable, Iterable

import i18n
from core.settings import SettingsError, SettingsReadOnlyError
from i18n.format import format_duration, format_percent, format_speed
from ui import input_log
from ui.canvas import Canvas
from ui.sdl import SdlBackend
from ui.settings_view import SETTINGS_VISIBLE_ROWS
from ui.theme import DEFAULT_THEME, get_theme
from ui.sdl_views import (
    HEIGHT,
    HISTORY_VISIBLE_ROWS,
    WIDTH,
    _battery_values,
    _progress_values,
    draw_startup_animation,
    home_actions,
    render_ui,
    system_label,
    system_short_name,
)
from ui.options import Option, make_option, normalize_confirmation
from utils.text import format_mb_for, format_size_for, sanitize_untrusted

MAX_BUFFER_LENGTH = 500
MAX_TRANSCRIPT_ENTRIES = 80
VISIBLE_CARDS = 5
ANIMATION_INTERVAL_S = 0.10
POLL_TIMEOUT_MS = 50
FRAME_DUMP_ENV = "KNULLI_ROM_AGENT_FRAME_DIR"
HOME_FOCUS_ORDER = ("query", "system", "search", "history", "exit")
COMMON_ARCADE_SYSTEMS = ("fbneo", "mame")
COMMON_CONSOLE_SYSTEMS = (
    "nes",
    "snes",
    "gb",
    "gba",
    "n64",
    "megadrive",
    "segacd",
    "dreamcast",
    "psx",
    "psp",
    "neogeo",
)
SYSTEM_DROPDOWN_VISIBLE_ROWS = 7


def _get_field(obj: Any, *names: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        for name in names:
            if name in obj and obj[name] is not None:
                return obj[name]
        return default
    for name in names:
        value = getattr(obj, name, None)
        if value is not None:
            return value
    return default


def _to_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _to_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _extract_percent(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, Mapping):
        for key in ("percent", "usage_percent", "disk_usage_percent", "used_percent"):
            if key in value:
                return _extract_percent(value[key])
        total = value.get("total_bytes", value.get("total"))
        free = value.get("free_bytes", value.get("free"))
        used = value.get("used_bytes", value.get("used"))
        try:
            if total and float(total) > 0:
                if used is not None:
                    return float(used) * 100.0 / float(total)
                if free is not None:
                    return (float(total) - float(free)) * 100.0 / float(total)
        except (TypeError, ValueError):
            return None
        return None
    for name in ("percent", "usage_percent", "used_percent"):
        candidate = getattr(value, name, None)
        if candidate is not None:
            return _extract_percent(candidate)
    return None


def _is_safe_char(char: str) -> bool:
    if not isinstance(char, str) or not char:
        return False
    if char == " ":
        return True
    if not char.isprintable():
        return False
    category = unicodedata.category(char)
    return category not in ("Cc", "Cf", "Cs", "Zl", "Zp")


class SdlKeyReader:
    """Bridge between the worker loop's key polling and SDL2 events."""

    def __init__(self, ui: "SdlUI") -> None:
        self.ui = ui
        self.eof = False

    def poll_key(self, timeout_s: float = 0.0) -> Any:
        timeout_ms = max(0, int(float(timeout_s or 0.0) * 1000))
        actions = self.ui._poll_backend(timeout_ms)
        if not actions:
            return None
        from ui.input import EOF, Key

        for action in actions:
            if action == "quit":
                self.eof = True
                self.ui._quit_requested = True
                return EOF
            if action in ("east", "south", "enter", "north", "select"):
                return Key("backspace")
            if action in ("start", "west"):
                return Key("tab")
            if action == "ctrl_c":
                return Key("ctrl_c")
        return None


class SdlUI:
    """Gamepad-first canvas UI rendered with SDL2."""

    _DESTRUCTIVE_ACTIONS = frozenset(
        {"clear_history", "clear_lexicon", "discard_partials", "restore_defaults"}
    )

    _ACTION_QUESTION_KEYS = {
        "clear_history": "settings.confirm_clear_history",
        "clear_lexicon": "settings.confirm_clear_lexicon",
        "discard_partials": "settings.confirm_discard",
        "restore_defaults": "settings.confirm_restore",
    }

    _ACTION_DONE_KEYS = {
        "clear_history": "settings.done_clear_history",
        "clear_lexicon": "settings.done_clear_lexicon",
        "discard_partials": "settings.done_discard",
        "restore_defaults": "settings.done_restore",
    }

    _ERROR_STATUS_KEYS = frozenset(
        {
            "settings.error_report",
            "settings.status_error",
            "settings.status_save_error",
            "settings.status_read_only_action",
        }
    )

    def __init__(
        self,
        translator: Any,
        cfg: Any,
        *,
        keywords: Mapping[str, Any] | None = None,
        commands: Sequence[Mapping[str, Any]] | None = None,
        recent_titles_fn: Callable[[], Iterable[str]] | None = None,
        history_records_fn: Callable[[], Any] | None = None,
        systems: Mapping[str, Any] | None = None,
        input_enabled: bool = True,
        predictor: Any = None,
        clock: Callable[[], float] = time.monotonic,
        backend: Any = None,
        width: int = WIDTH,
        height: int = HEIGHT,
        fullscreen: bool = True,
        startup: bool = False,
        settings_controller: Any = None,
    ) -> None:
        self.translator = translator
        self.cfg = cfg
        self.keywords = dict(keywords or {})
        self.commands = [dict(item) for item in (commands or [])]
        self.recent_titles_fn = recent_titles_fn
        self.history_records_fn = history_records_fn
        self._systems_override = systems if isinstance(systems, Mapping) else None
        self._systems_cache: Mapping[str, Any] | None = None
        self.direct_search = True
        self.input_enabled = bool(input_enabled)
        self.predictor = predictor
        self._clock = clock
        self.width = int(width)
        self.height = int(height)
        self.canvas = Canvas(self.width, self.height)
        self._frame_cache: Canvas | None = None
        self._startup_cache: Canvas | None = None
        if backend is None:
            backend = SdlBackend(
                self.width,
                self.height,
                fullscreen=fullscreen,
                title="KnulliROM-Agent",
            )
        self.backend = backend
        self._closed = False
        self._quit_requested = False
        self._dirty = True
        self._last_render_at: float | None = None
        self._submitted_text: str | None = None

        self.home_focus = "query"
        self.selected_system: str | None = None
        self.search_all_systems = True
        self.system_dropdown_open = False
        self.system_dropdown_mode = "common"
        self.system_dropdown_title = ""
        self.system_dropdown_items: list[dict[str, Any]] = []
        self.system_dropdown_index = 0
        self.system_dropdown_window_start = 0
        self._system_dropdown_done = False
        self._system_dropdown_chosen = False
        self._system_dropdown_result: str | None = None
        self._system_dropdown_suggestions: list[str] = []
        self._system_dropdown_modal = False
        self._system_dropdown_parent_mode: str | None = None

        self.transcript: list[tuple[str, str]] = []
        self.transcript_scroll = 0
        self.buffer = ""
        self.keyboard_open = False
        self.picker: Any = None
        if not startup:
            from ui.keyboard import KeyboardPicker

            self.picker = KeyboardPicker(
                translator, commands=self.commands, recent_titles=[]
            )

        self.selection_active = False
        self.selection_options: list[Option] = []
        self.selection_title = ""
        self.selection_index = 0
        self.selection_window_start = 0
        self._selection_result: int | None = None
        self._selection_done = False

        self.confirm_active = False
        self.confirmation: Any = None
        self._confirm_result: bool | None = None
        self._confirm_done = False
        self._rendered_warnings: list[str] = []

        self.busy = False
        self.busy_activity: Any = None
        self.busy_progress: Any = None
        self.cancel_requested = False
        self.cancel_callback: Callable[[], Any] | None = None

        self.disk_usage_percent: float | None = None
        self.show_battery = False
        self.show_clock = False
        self.battery: Any = None
        self.clock_text = ""
        self.idle_timeout = 300.0
        self.last_input_at: float | None = None
        self.idle_remaining: int | None = None
        self._tick_callback: Callable[[float], None] | None = None
        self.info_panel: dict[str, Any] | None = None
        self.startup_stage: str | None = "startup.stage.ui" if startup else None
        self.key_reader = SdlKeyReader(self)

        self.theme_name = DEFAULT_THEME
        self.settings_controller = settings_controller
        self.settings_open = False
        self.settings_rows: list[tuple[str, str]] = []
        self.settings_index = 0
        self.settings_scroll = 0
        self.settings_dropdown: dict[str, Any] | None = None
        self.settings_confirm: dict[str, Any] | None = None
        self.settings_status = ""
        self.settings_status_key = ""
        self.settings_status_kind = ""
        self.settings_status_params: dict[str, Any] = {}

        self.history_active = False
        self.history_records: list[Any] = []
        self.history_index = 0
        self.history_scroll = 0
        self.history_menu: dict[str, Any] | None = None
        self.history_confirm = False
        self.history_confirm_index = 0
        self.history_status = ""
        self.history_delete_fn: Callable[[int], Any] | None = None
        self._pending_history_redownload: Any = None

    # ------------------------------------------------------------------
    # Properties and small helpers
    # ------------------------------------------------------------------

    @property
    def modal_active(self) -> bool:
        return bool(
            self.keyboard_open
            or self.confirm_active
            or self.selection_active
            or self.system_dropdown_open
            or self.info_panel
            or self.settings_open
            or self.history_active
        )

    @property
    def resized(self) -> bool:
        return False

    @property
    def selected_option(self) -> Option | None:
        if 0 <= self.selection_index < len(self.selection_options):
            return self.selection_options[self.selection_index]
        return None

    @property
    def confirm_result(self) -> bool | None:
        return self._confirm_result

    @property
    def selection_result(self) -> int | None:
        return self._selection_result

    @property
    def refresh_min_interval(self) -> float:
        return 0.08

    @property
    def clock(self) -> Callable[[], float]:
        return self._clock

    def _animation_due(self) -> bool:
        if self._last_render_at is None:
            return True
        try:
            return (self._clock() - self._last_render_at) >= ANIMATION_INTERVAL_S
        except Exception:
            return False

    def _t(self, key: str, **kwargs: Any) -> str:
        try:
            return str(self.translator.t(key, **kwargs))
        except Exception:
            return key

    def _command_label(self, command: Mapping[str, Any]) -> str:
        name = str(command.get("name", ""))
        key = str(command.get("i18n_key", ""))
        if key:
            label = self._t(key)
            if label != key:
                return label
        return name

    def _large_file_mb(self) -> int:
        ui_cfg = getattr(self.cfg, "ui", None)
        try:
            value = int(getattr(ui_cfg, "large_file_mb", 512))
        except (TypeError, ValueError):
            value = 512
        return max(1, value)

    def _recent_titles(self) -> list[str]:
        if not callable(self.recent_titles_fn):
            return []
        try:
            titles = self.recent_titles_fn() or []
            return [str(title) for title in titles]
        except Exception:
            return []

    def _history_records(self) -> Any:
        if not callable(self.history_records_fn):
            return []
        try:
            return self.history_records_fn() or []
        except Exception:
            return []

    def _systems_catalog(self) -> Mapping[str, Any]:
        if self._systems_override is not None:
            return self._systems_override
        if self._systems_cache is None:
            try:
                from core.systems import load_systems

                self._systems_cache = load_systems()
            except Exception:
                self._systems_cache = {}
        return self._systems_cache

    def _resolve_known_system(self, name: Any) -> str | None:
        if not isinstance(name, str) or not name.strip():
            return None
        catalog = self._systems_catalog()
        if not catalog:
            return None
        from core.systems import normalize_system_name

        canonical = normalize_system_name(name, catalog)
        if canonical is None:
            return None
        info = catalog.get(canonical)
        if info is None or not bool(getattr(info, "downloadable", True)):
            return None
        return canonical

    def system_scope(self) -> str:
        if self.selected_system is not None:
            return "manual"
        return "all" if self.search_all_systems else "auto"

    def set_system_scope(self, scope: str, system: str | None = None) -> bool:
        if scope == "manual":
            canonical = self._resolve_known_system(system)
            if canonical is None:
                return False
            self.selected_system = canonical
            self.search_all_systems = False
        elif scope == "all":
            self.selected_system = None
            self.search_all_systems = True
        else:
            self.selected_system = None
            self.search_all_systems = False
        self._dirty = True
        return True

    def system_choice_label(self) -> str:
        scope = self.system_scope()
        if scope == "all":
            return self._t("canvas.home.system_all_consoles")
        if scope == "auto":
            return self._t("canvas.home.system_auto")
        return system_short_name(self.selected_system)

    def _build_system_dropdown_items(self, mode: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        if mode == "common":
            if not self._system_dropdown_modal:
                items.append(
                    {
                        "kind": "search_all",
                        "value": None,
                        "label": self._t("canvas.home.system_all_consoles"),
                        "group": "",
                    }
                )
                items.append(
                    {
                        "kind": "auto",
                        "value": None,
                        "label": self._t("canvas.home.system_auto_hint"),
                        "group": "",
                    }
                )
            arcade_group = self._t("canvas.home.system_group_arcade")
            console_group = self._t("canvas.home.system_group_consoles")
            for name in COMMON_ARCADE_SYSTEMS:
                canonical = self._resolve_known_system(name)
                if canonical is None:
                    continue
                items.append(
                    {
                        "kind": "system",
                        "value": canonical,
                        "label": system_short_name(canonical),
                        "group": arcade_group,
                    }
                )
            for name in COMMON_CONSOLE_SYSTEMS:
                canonical = self._resolve_known_system(name)
                if canonical is None:
                    continue
                items.append(
                    {
                        "kind": "system",
                        "value": canonical,
                        "label": system_short_name(canonical),
                        "group": console_group,
                    }
                )
            items.append(
                {
                    "kind": "catalog",
                    "value": None,
                    "label": self._t("canvas.home.system_all"),
                    "group": "",
                }
            )
            return items
        if mode == "suggestions":
            seen: set[str] = set()
            for name in self._system_dropdown_suggestions:
                canonical = self._resolve_known_system(name)
                if canonical is None or canonical in seen:
                    continue
                seen.add(canonical)
                items.append(
                    {
                        "kind": "system",
                        "value": canonical,
                        "label": system_short_name(canonical),
                        "group": "",
                    }
                )
            items.append(
                {
                    "kind": "catalog",
                    "value": None,
                    "label": self._t("canvas.home.system_all"),
                    "group": "",
                }
            )
            return items
        if mode != "catalog":
            return items
        for name, info in self._systems_catalog().items():
            if not isinstance(name, str) or not name:
                continue
            if not bool(getattr(info, "downloadable", True)):
                continue
            items.append(
                {
                    "kind": "system",
                    "value": name,
                    "label": system_label(name),
                    "group": "",
                }
            )
        return items

    def _set_system_dropdown_mode(self, mode: str) -> None:
        self.system_dropdown_mode = mode
        items = self._build_system_dropdown_items(mode)
        self.system_dropdown_items = items
        index = 0
        if mode == "common":
            scope = self.system_scope()
            for position, item in enumerate(items):
                kind = item.get("kind")
                if scope == "manual" and kind == "system" and item.get("value") == self.selected_system:
                    index = position
                    break
                if scope == "all" and kind == "search_all":
                    index = position
                    break
                if scope == "auto" and kind == "auto":
                    index = position
                    break
        if items:
            index = max(0, min(index, len(items) - 1))
        else:
            index = 0
        self.system_dropdown_index = index
        if index < self.system_dropdown_window_start:
            self.system_dropdown_window_start = index
        elif index >= self.system_dropdown_window_start + SYSTEM_DROPDOWN_VISIBLE_ROWS:
            self.system_dropdown_window_start = max(
                0, index - SYSTEM_DROPDOWN_VISIBLE_ROWS + 1
            )
        self._dirty = True

    def _open_system_dropdown(
        self,
        *,
        mode: str = "common",
        title: str | None = None,
        modal: bool = False,
    ) -> bool:
        if self.busy:
            return False
        if not modal and (self.selection_active or self.confirm_active or self.keyboard_open):
            return False
        if modal and (self.selection_active or self.confirm_active or self.keyboard_open):
            return False
        if not modal and self.system_dropdown_open:
            return False
        self._system_dropdown_modal = bool(modal)
        self._system_dropdown_parent_mode = None
        self._system_dropdown_done = False
        self._system_dropdown_chosen = False
        self._system_dropdown_result = None
        self.system_dropdown_title = str(
            title or self._t("canvas.home.system_title")
        )
        self.system_dropdown_window_start = 0
        self._set_system_dropdown_mode(mode)
        self.system_dropdown_open = True
        self._dirty = True
        return True

    def close_system_dropdown(self, *, cancel: bool = True) -> None:
        if cancel:
            self._system_dropdown_chosen = False
            self._system_dropdown_result = None
        self.system_dropdown_open = False
        self.system_dropdown_items = []
        self.system_dropdown_index = 0
        self.system_dropdown_window_start = 0
        self._system_dropdown_parent_mode = None
        self._system_dropdown_done = True
        self._dirty = True

    def choose_system(
        self,
        suggestions: Sequence[str] | None = None,
        *,
        title: str = "",
    ) -> str | None:
        if self.busy or self.selection_active or self.confirm_active or self.keyboard_open:
            return None
        valid: list[str] = []
        for raw in suggestions or []:
            canonical = self._resolve_known_system(raw)
            if canonical is not None and canonical not in valid:
                valid.append(canonical)
        if not valid:
            for raw in COMMON_ARCADE_SYSTEMS + COMMON_CONSOLE_SYSTEMS:
                canonical = self._resolve_known_system(raw)
                if canonical is not None and canonical not in valid:
                    valid.append(canonical)
        if not valid:
            valid = [
                name
                for name, info in self._systems_catalog().items()
                if isinstance(name, str)
                and bool(getattr(info, "downloadable", True))
            ][:12]
        self._system_dropdown_suggestions = valid
        self._open_system_dropdown(
            mode="suggestions" if valid else "common",
            title=title or self._t("canvas.home.system_title"),
            modal=True,
        )
        if not self.system_dropdown_open:
            return None
        self._run_modal_loop(lambda: self._system_dropdown_done)
        result = self._system_dropdown_result if self._system_dropdown_chosen else None
        self._system_dropdown_modal = False
        self._system_dropdown_suggestions = []
        self._system_dropdown_parent_mode = None
        self.system_dropdown_open = False
        self.system_dropdown_items = []
        self.system_dropdown_index = 0
        self.system_dropdown_window_start = 0
        self._dirty = True
        return result

    def _activate_system_dropdown_item(self) -> None:
        items = self.system_dropdown_items
        if not items:
            self.close_system_dropdown(cancel=True)
            return
        index = max(0, min(len(items) - 1, self.system_dropdown_index))
        item = items[index]
        kind = str(item.get("kind", ""))
        if kind == "catalog":
            self._system_dropdown_parent_mode = self.system_dropdown_mode
            self._set_system_dropdown_mode("catalog")
            return
        if kind == "search_all":
            self.selected_system = None
            self.search_all_systems = True
            self._system_dropdown_result = None
            self._system_dropdown_chosen = True
            self.close_system_dropdown(cancel=False)
            return
        if kind == "auto":
            self.selected_system = None
            self.search_all_systems = False
            self._system_dropdown_result = None
            self._system_dropdown_chosen = True
            self.close_system_dropdown(cancel=False)
            return
        if kind == "system":
            canonical = self._resolve_known_system(item.get("value"))
            if canonical is None:
                return
            if not self._system_dropdown_modal:
                self.selected_system = canonical
                self.search_all_systems = False
            self._system_dropdown_result = canonical
            self._system_dropdown_chosen = True
            self.close_system_dropdown(cancel=False)
            return
        self.close_system_dropdown(cancel=True)

    def _handle_system_dropdown_action(self, action: str) -> None:
        items = self.system_dropdown_items
        if not items:
            self.close_system_dropdown(cancel=True)
            return
        index = max(0, min(len(items) - 1, self.system_dropdown_index))
        if action == "up":
            index = max(0, index - 1)
        elif action == "down":
            index = min(len(items) - 1, index + 1)
        elif action == "prev_view":
            index = max(0, index - SYSTEM_DROPDOWN_VISIBLE_ROWS)
        elif action == "next_view":
            index = min(
                len(items) - 1, index + SYSTEM_DROPDOWN_VISIBLE_ROWS
            )
        elif action in ("east", "enter", "start"):
            self._activate_system_dropdown_item()
            return
        elif action in ("south", "ctrl_c"):
            if self.system_dropdown_mode == "catalog" and self._system_dropdown_parent_mode:
                parent = self._system_dropdown_parent_mode
                self._system_dropdown_parent_mode = None
                self._set_system_dropdown_mode(parent)
            else:
                self.close_system_dropdown(cancel=True)
            return
        else:
            return
        if index != self.system_dropdown_index:
            self.system_dropdown_index = index
            self._dirty = True

    def _move_home_focus(self, direction: str) -> None:
        old = self.home_focus
        action_focus = tuple(key for key, _label in home_actions(self))
        if direction in ("left", "right"):
            if self.home_focus in action_focus:
                position = action_focus.index(self.home_focus)
                if direction == "left":
                    position = max(0, position - 1)
                else:
                    position = min(len(action_focus) - 1, position + 1)
                self.home_focus = action_focus[position]
        elif direction == "up":
            if self.home_focus in action_focus:
                self.home_focus = "system"
            elif self.home_focus == "system":
                self.home_focus = "query"
        elif direction == "down":
            if self.home_focus == "query":
                self.home_focus = "system"
            elif self.home_focus == "system":
                self.home_focus = "search"
        if self.home_focus != old:
            self._dirty = True

    def _poll_backend(self, timeout_ms: int = 0) -> list[str]:
        if self._closed:
            return []
        return list(self.backend.poll_events(int(timeout_ms)))

    # ------------------------------------------------------------------
    # Lifecycle, rendering and refresh
    # ------------------------------------------------------------------

    def start(self) -> "SdlUI":
        self._render_if_needed(force=True)
        start_input = getattr(self.backend, "start_input", None)
        if callable(start_input):
            try:
                start_input()
            except Exception:
                pass
        return self

    def set_startup_stage(self, stage_key: str) -> None:
        """Update and immediately render the animated startup screen."""
        self.startup_stage = str(stage_key or "")
        self._dirty = True
        if not self._closed:
            try:
                self.refresh(force=True)
            except Exception:
                pass

    def finish_startup(
        self,
        *,
        keywords: Mapping[str, Any] | None = None,
        commands: Sequence[Mapping[str, Any]] | None = None,
        recent_titles_fn: Callable[[], Iterable[str]] | None = None,
        history_records_fn: Callable[[], Any] | None = None,
        systems: Mapping[str, Any] | None = None,
        predictor: Any = None,
    ) -> None:
        """Attach runtime dependencies once background initialization ends."""
        if keywords is not None:
            self.keywords = dict(keywords)
        if commands is not None:
            self.commands = [dict(item) for item in commands]
        if commands is not None or self.picker is None:
            from ui.keyboard import KeyboardPicker

            self.picker = KeyboardPicker(
                self.translator, commands=self.commands, recent_titles=[]
            )
        if recent_titles_fn is not None:
            self.recent_titles_fn = recent_titles_fn
        if history_records_fn is not None:
            self.history_records_fn = history_records_fn
        if isinstance(systems, Mapping):
            self._systems_override = systems
            self._systems_cache = None
        if predictor is not None:
            self.predictor = predictor
        self.startup_stage = None
        self.last_input_at = None
        self.idle_remaining = None
        self._dirty = True

    def stop(self) -> None:
        return None

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.key_reader.eof = True
        try:
            self.backend.close()
        except Exception:
            pass

    def __enter__(self) -> "SdlUI":
        self.start()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> bool:
        self.close()
        return False

    def _render(self, now: float | None = None) -> None:
        current = self._clock() if now is None else float(now)
        self._dirty = False
        self._last_render_at = current
        render_ui(self.canvas, self, now=current)
        if self.startup_stage is not None:
            if self._startup_cache is None:
                self._startup_cache = Canvas(self.width, self.height)
            self._startup_cache.copy_from(self.canvas)
        elif not self.busy:
            if self._frame_cache is None:
                self._frame_cache = Canvas(self.width, self.height)
            self._frame_cache.copy_from(self.canvas)
        self.backend.present(self.canvas)
        self._dump_frame()

    def refresh_startup_animation(self, now: float | None = None) -> bool:
        if self._closed:
            return False
        if self.startup_stage is None or self._startup_cache is None:
            return self.refresh(force=True, now=now)
        current = self._clock() if now is None else float(now)
        self._last_render_at = current
        self._dirty = False
        self.canvas.copy_from(self._startup_cache)
        draw_startup_animation(self.canvas, get_theme(self.theme_name), current)
        self.backend.present(self.canvas)
        self._dump_frame()
        return True

    def _render_animation_tick(self) -> bool:
        if self._closed:
            return False
        if self.startup_stage is not None or self.busy:
            self._render()
            return True
        return False

    def _dump_frame(self) -> None:
        directory = os.environ.get(FRAME_DUMP_ENV)
        if not directory:
            return
        index = getattr(self, "_frame_dump_index", 0) + 1
        self._frame_dump_index = index
        try:
            target = Path(directory)
            target.mkdir(parents=True, exist_ok=True)
            self.canvas.save_ppm(str(target / f"frame-{index:04d}.ppm"))
        except OSError:
            pass

    def _render_if_needed(self, force: bool = False, now: float | None = None) -> bool:
        if self._closed:
            return False
        if not force and not self._dirty:
            return False
        self._render(now=now)
        return True

    def refresh(self, *, force: bool = False, now: float | None = None) -> bool:
        if self._closed:
            return False
        if not force and not self._dirty:
            return False
        self._render(now=now)
        return True

    def on_resize(self) -> None:
        self._dirty = True

    def set_predictor(self, predictor: Any) -> None:
        self.predictor = predictor

    def set_theme(self, name: str) -> None:
        """Switch the palette and drop every cached frame built with the old one."""
        theme = get_theme(name)
        self.theme_name = theme.name or DEFAULT_THEME
        self._frame_cache = None
        self._startup_cache = None
        self.canvas.clear_text_blend_cache()
        self._dirty = True

    def set_language(self, lang: str) -> None:
        setter = getattr(self.translator, "set_language", None)
        if callable(setter):
            setter(lang)
        resolved = getattr(self.translator, "language", lang)
        if self.predictor is not None:
            predictor_setter = getattr(self.predictor, "set_language", None)
            if callable(predictor_setter):
                predictor_setter(resolved)
        if self.keyboard_open:
            self.picker.set_layer(self.picker.layer)
        self._dirty = True

    def apply_language(self, value: str) -> None:
        """Apply a settings language value: ``auto`` or an explicit tag."""
        if value == "auto":
            tag, _fixed = i18n.resolve_initial_language("auto")
        else:
            tag = str(value)
        self.set_language(tag)

    def set_disk_usage(self, percent: float | None) -> None:
        if percent is None:
            self.disk_usage_percent = None
        else:
            try:
                self.disk_usage_percent = float(percent)
            except (TypeError, ValueError):
                return
        self._dirty = True

    def set_show_battery(self, enabled: bool) -> None:
        value = bool(enabled)
        if value != self.show_battery:
            self.show_battery = value
            self._dirty = True

    def set_show_clock(self, enabled: bool) -> None:
        value = bool(enabled)
        if value != self.show_clock:
            self.show_clock = value
            self._dirty = True

    def set_battery(self, status: Any) -> None:
        old = _battery_values(self.battery)
        new = _battery_values(status)
        if new == old:
            self.battery = status
            return
        self.battery = status
        if self.show_battery:
            self._dirty = True

    def set_clock_text(self, text: str) -> None:
        value = str(text or "")
        if value == self.clock_text:
            return
        self.clock_text = value
        if self.show_clock:
            self._dirty = True

    def set_idle_timeout(self, seconds: Any) -> None:
        value = _to_float(seconds)
        if value is None or value < 0:
            return
        if value == self.idle_timeout:
            return
        self.idle_timeout = value
        self.last_input_at = None
        if self.idle_remaining is not None:
            self.idle_remaining = None
            self._dirty = True

    def reset_idle(self, now: float | None = None) -> None:
        if now is None:
            try:
                current = float(self._clock())
            except Exception:
                return
        else:
            try:
                current = float(now)
            except (TypeError, ValueError):
                return
        self.last_input_at = current
        if self.idle_remaining is not None:
            self.idle_remaining = None
            self._dirty = True

    def _tick_idle(self, now: Any) -> None:
        if self._quit_requested:
            return
        if self.busy or self.startup_stage or self.idle_timeout <= 0:
            return
        try:
            current = float(now)
        except (TypeError, ValueError):
            return
        if self.last_input_at is None:
            self.last_input_at = current
            return
        remaining = self.idle_timeout - (current - self.last_input_at)
        if remaining > 20.0:
            if self.idle_remaining is not None:
                self.idle_remaining = None
                self._dirty = True
            return
        if remaining <= 0.0:
            self.idle_remaining = 0
            self._request_quit()
            return
        value = int(math.ceil(remaining))
        if value != self.idle_remaining:
            self.idle_remaining = value
            self._dirty = True

    def set_tick_callback(
        self, callback: Callable[[float], None] | None
    ) -> None:
        self._tick_callback = callback if callable(callback) else None

    def _call_tick_callback(self, now: float) -> None:
        callback = self._tick_callback
        if callback is None:
            return
        try:
            callback(float(now))
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Transcript and input buffer
    # ------------------------------------------------------------------

    def print_transcript(self, text: Any) -> None:
        if text is None:
            return
        raw = str(text)
        if not raw.strip():
            return
        self.transcript.append(("agent", raw))
        if len(self.transcript) > MAX_TRANSCRIPT_ENTRIES:
            self.transcript = self.transcript[-MAX_TRANSCRIPT_ENTRIES:]
        self.transcript_scroll = 0
        self._dirty = True

    def _echo_sent(self, text: str) -> None:
        self.transcript.append(("user", text))
        if len(self.transcript) > MAX_TRANSCRIPT_ENTRIES:
            self.transcript = self.transcript[-MAX_TRANSCRIPT_ENTRIES:]
        self.transcript_scroll = 0
        self._dirty = True

    def _append_text(self, text: Any) -> bool:
        if not isinstance(text, str) or not text:
            return False
        cleaned = "".join(ch for ch in text if _is_safe_char(ch))
        if not cleaned:
            return False
        available = MAX_BUFFER_LENGTH - len(self.buffer)
        if available <= 0:
            return False
        self.buffer += cleaned[:available]
        self._dirty = True
        return True

    def _delete_last(self) -> bool:
        if not self.buffer:
            return False
        self.buffer = self.buffer[:-1]
        self._dirty = True
        return True

    def clear_input(self) -> None:
        if self.buffer:
            self.buffer = ""
        self._dirty = True

    def _submit_buffer(self) -> bool:
        text = self.buffer
        if not text.strip():
            return False
        self._echo_sent(text)
        self.buffer = ""
        self.close_keyboard()
        self._submitted_text = text
        self._dirty = True
        return True

    # ------------------------------------------------------------------
    # Settings screen
    # ------------------------------------------------------------------

    def _set_settings_status(self, key: str, kind: str, **params: Any) -> None:
        self.settings_status = str(key or "")
        self.settings_status_key = self.settings_status
        self.settings_status_kind = str(kind or "")
        self.settings_status_params = dict(params)
        self._dirty = True

    def _refresh_settings_rows(self) -> None:
        rows: list[tuple[str, str]] = []
        getter = getattr(self.settings_controller, "rows", None)
        if callable(getter):
            try:
                raw = getter() or []
            except Exception:
                raw = []
            for item in raw:
                try:
                    key, kind = item
                except (TypeError, ValueError):
                    continue
                rows.append((str(key), str(kind)))
        self.settings_rows = rows

    def open_settings(self) -> bool:
        """Open the settings screen; refuse while busy or inside another modal."""
        if self.settings_controller is None:
            return False
        if (
            self.busy
            or self.keyboard_open
            or self.selection_active
            or self.confirm_active
            or self.system_dropdown_open
            or self.history_active
        ):
            return False
        self._refresh_settings_rows()
        self.settings_index = 0
        self.settings_scroll = 0
        self.settings_dropdown = None
        self.settings_confirm = None
        self._set_settings_status("", "")
        self.info_panel = None
        self.settings_open = True
        if getattr(self.settings_controller, "read_only", False):
            self._set_settings_status("settings.status_read_only", "ok")
        self._dirty = True
        return True

    def close_settings(self) -> None:
        self.settings_open = False
        self.settings_rows = []
        self.settings_index = 0
        self.settings_scroll = 0
        self.settings_dropdown = None
        self.settings_confirm = None
        self._set_settings_status("", "")
        self._dirty = True
        flush = getattr(self.settings_controller, "flush", None)
        if callable(flush):
            try:
                flush()
            except Exception:
                self.print_transcript(self._t("settings.status_save_error"))

    def _settings_choices(self, key: str) -> list[tuple[Any, str]]:
        getter = getattr(self.settings_controller, "choices", None)
        if not callable(getter):
            return []
        try:
            raw = getter(key) or []
        except Exception:
            return []
        result: list[tuple[Any, str]] = []
        for item in raw:
            try:
                value, label = item
            except (TypeError, ValueError):
                continue
            result.append((value, str(label)))
        return result

    def _settings_current(self, key: str) -> Any:
        getter = getattr(self.settings_controller, "get", None)
        if not callable(getter):
            return None
        try:
            return getter(key)
        except Exception:
            return None

    def _settings_apply(self, key: str, value: Any) -> None:
        setter = getattr(self.settings_controller, "set", None)
        if not callable(setter):
            return
        try:
            setter(key, value)
        except SettingsReadOnlyError:
            self._set_settings_status("settings.status_read_only_action", "error")
        except SettingsError:
            self._set_settings_status("settings.status_save_error", "error")
        except Exception:
            self._set_settings_status("settings.status_error", "error")
        else:
            if getattr(self.settings_controller, "read_only", False):
                self._set_settings_status("settings.status_read_only", "ok")
            else:
                self._set_settings_status("settings.status_saved", "ok")

    def _restore_settings_after_job(
        self, was_open: bool, index: int, scroll: int
    ) -> None:
        if not was_open or self._quit_requested:
            return
        self._refresh_settings_rows()
        self.settings_open = True
        self.settings_dropdown = None
        self.settings_confirm = None
        self.info_panel = None
        if self.settings_rows:
            index = max(0, min(index, len(self.settings_rows) - 1))
            scroll = max(
                0,
                min(scroll, max(0, len(self.settings_rows) - SETTINGS_VISIBLE_ROWS)),
            )
            if index < scroll:
                scroll = index
            elif index >= scroll + SETTINGS_VISIBLE_ROWS:
                scroll = index - SETTINGS_VISIBLE_ROWS + 1
            scroll = max(
                0,
                min(scroll, max(0, len(self.settings_rows) - SETTINGS_VISIBLE_ROWS)),
            )
            self.settings_index = index
            self.settings_scroll = scroll
        else:
            self.settings_index = 0
            self.settings_scroll = 0
        self._dirty = True

    def _run_cancel_job(
        self, callback: Callable[[threading.Event], Any]
    ) -> tuple[threading.Event, Any, BaseException | None]:
        cancel = threading.Event()
        outcome: dict[str, Any] = {}

        def worker() -> None:
            try:
                outcome["value"] = callback(cancel)
            except BaseException as exc:
                outcome["error"] = exc

        thread = threading.Thread(
            target=worker, name="knulli-settings-job", daemon=True
        )
        self.set_busy("settings.diagnostics_running", None, cancel.set)
        try:
            thread.start()
            while thread.is_alive() and not self._quit_requested:
                thread.join(timeout=0.001)
                if not thread.is_alive() or self._quit_requested:
                    break
                try:
                    actions = self._poll_backend(POLL_TIMEOUT_MS)
                except Exception:
                    actions = []
                for action in actions:
                    self.handle_action(action)
                    if action == "quit":
                        cancel.set()
                        break
                    if action in ("east", "south", "select", "start", "ctrl_c"):
                        self._request_cancel()
                if self._quit_requested:
                    cancel.set()
                    break
                if self._dirty:
                    self._render_if_needed(force=True)
                elif self._animation_due():
                    self._render_animation_tick()
            thread.join(timeout=0.05)
        finally:
            self.clear_busy()
        return cancel, outcome.get("value"), outcome.get("error")

    def _settings_perform(self, action: str) -> None:
        controller = self.settings_controller
        if action == "diagnostics":
            runner = getattr(controller, "diagnostics_runner", None)
            if callable(runner):
                if getattr(controller, "read_only", False):
                    self._set_settings_status(
                        "settings.status_read_only_action", "error"
                    )
                    return
                was_open = self.settings_open
                index = self.settings_index
                scroll = self.settings_scroll
                cancel, result, error = self._run_cancel_job(runner)
                self._restore_settings_after_job(was_open, index, scroll)
                if self._quit_requested:
                    return
                if cancel.is_set():
                    self._set_settings_status("diagnostics.cancelled", "ok")
                elif error is not None or result is None:
                    self._set_settings_status("settings.status_error", "error")
                else:
                    self.show_diagnostics(result)
                return
        if action == "export_report":
            writer = getattr(controller, "report_writer", None)
            if callable(writer):
                if getattr(controller, "read_only", False):
                    self._set_settings_status(
                        "settings.status_read_only_action", "error"
                    )
                    return
                was_open = self.settings_open
                index = self.settings_index
                scroll = self.settings_scroll
                cancel, result, error = self._run_cancel_job(writer)
                self._restore_settings_after_job(was_open, index, scroll)
                if self._quit_requested:
                    return
                if cancel.is_set():
                    self._set_settings_status("settings.report_cancelled", "ok")
                elif error is not None:
                    self._set_settings_status("settings.error_report", "error")
                elif result is None:
                    self._set_settings_status("settings.report_cancelled", "ok")
                else:
                    name = getattr(result, "name", None)
                    if not isinstance(name, str) or not name:
                        try:
                            name = Path(str(result)).name
                        except Exception:
                            name = ""
                    if not name:
                        self._set_settings_status(
                            "settings.error_report", "error"
                        )
                    else:
                        self._set_settings_status(
                            "settings.done_report", "ok", file=name
                        )
                return
        runner = getattr(controller, "perform", None)
        if not callable(runner):
            return
        try:
            runner(action)
        except SettingsReadOnlyError:
            self._set_settings_status("settings.status_read_only_action", "error")
            return
        except SettingsError:
            self._set_settings_status("settings.status_error", "error")
            return
        except Exception:
            self._set_settings_status("settings.status_error", "error")
            return
        last_key = getattr(controller, "last_action_key", None)
        key_text = str(last_key) if isinstance(last_key, str) else ""
        if key_text:
            last_params = getattr(controller, "last_action_params", None)
            params = (
                dict(last_params) if isinstance(last_params, Mapping) else {}
            )
            kind = "error" if key_text in self._ERROR_STATUS_KEYS else "ok"
            self._set_settings_status(key_text, kind, **params)
        else:
            done_key = self._ACTION_DONE_KEYS.get(action)
            if done_key:
                self._set_settings_status(done_key, "ok")
            else:
                self._set_settings_status("", "")
        self._refresh_settings_rows()
        self.settings_index = max(
            0, min(self.settings_index, max(0, len(self.settings_rows) - 1))
        )

    def _settings_move(self, index: int, page: str = "") -> None:
        rows = self.settings_rows
        if not rows:
            return
        index = max(0, min(len(rows) - 1, index))
        scroll = self.settings_scroll
        if page == "next":
            scroll = min(index, max(0, len(rows) - SETTINGS_VISIBLE_ROWS))
        elif page == "prev":
            scroll = max(0, index - SETTINGS_VISIBLE_ROWS + 1)
        elif index < scroll:
            scroll = index
        elif index >= scroll + SETTINGS_VISIBLE_ROWS:
            scroll = index - SETTINGS_VISIBLE_ROWS + 1
        scroll = max(0, min(scroll, max(0, len(rows) - SETTINGS_VISIBLE_ROWS)))
        if index == self.settings_index and scroll == self.settings_scroll:
            return
        self.settings_index = index
        self.settings_scroll = scroll
        self._dirty = True

    @staticmethod
    def _settings_position(values: Sequence[Any], current: Any) -> int:
        for offset, value in enumerate(values):
            if isinstance(value, bool) == isinstance(current, bool) and value == current:
                return offset
        return -1

    def _settings_change(self, key: str, kind: str, direction: str) -> None:
        if kind == "toggle":
            self._settings_apply(key, not bool(self._settings_current(key)))
            return
        if kind not in ("choice", "stepper"):
            return
        choices = self._settings_choices(key)
        if not choices:
            return
        values = [value for value, _label in choices]
        position = self._settings_position(values, self._settings_current(key))
        step = 1 if direction == "right" else -1
        if position < 0:
            target = values[0]
        elif kind == "choice":
            target = values[(position + step) % len(values)]
        else:
            target = values[max(0, min(len(values) - 1, position + step))]
        self._settings_apply(key, target)

    def _settings_activate(self, key: str, kind: str) -> None:
        if kind == "toggle":
            self._settings_apply(key, not bool(self._settings_current(key)))
            return
        if kind == "choice":
            choices = self._settings_choices(key)
            if not choices:
                return
            values = [value for value, _label in choices]
            position = self._settings_position(values, self._settings_current(key))
            self.settings_dropdown = {
                "key": key,
                "choices": choices,
                "index": max(0, position),
                "scroll": 0,
            }
            self._dirty = True
            return
        if kind != "action":
            return
        if key in self._DESTRUCTIVE_ACTIONS:
            self.settings_confirm = {
                "action": key,
                "question": self._ACTION_QUESTION_KEYS.get(
                    key, "settings.confirm_restore"
                ),
                "index": 0,
            }
            self._dirty = True
            return
        self._settings_perform(key)

    def _handle_settings_dropdown_action(self, action: str) -> None:
        dropdown = self.settings_dropdown
        if not isinstance(dropdown, dict):
            return
        choices = list(dropdown.get("choices") or [])
        if not choices:
            self.settings_dropdown = None
            self._dirty = True
            return
        count = len(choices)
        index = max(0, min(count - 1, int(dropdown.get("index", 0) or 0)))
        if action in ("up", "left"):
            index = (index - 1) % count
        elif action in ("down", "right"):
            index = (index + 1) % count
        elif action == "prev_view":
            index = max(0, index - SETTINGS_VISIBLE_ROWS)
        elif action == "next_view":
            index = min(count - 1, index + SETTINGS_VISIBLE_ROWS)
        elif action in ("east", "enter", "start"):
            key = str(dropdown.get("key", ""))
            value = choices[index][0]
            self.settings_dropdown = None
            self._settings_apply(key, value)
            return
        elif action in ("south", "ctrl_c", "escape"):
            self.settings_dropdown = None
            self._dirty = True
            return
        else:
            return
        visible = min(SETTINGS_VISIBLE_ROWS, count)
        scroll = int(dropdown.get("scroll", 0) or 0)
        if index < scroll:
            scroll = index
        elif index >= scroll + visible:
            scroll = index - visible + 1
        dropdown["index"] = index
        dropdown["scroll"] = max(0, min(scroll, max(0, count - visible)))
        self._dirty = True

    def _handle_settings_confirm_action(self, action: str) -> None:
        confirm = self.settings_confirm
        if not isinstance(confirm, dict):
            return
        index = int(confirm.get("index", 0) or 0)
        if action in ("left", "up"):
            index = 0
        elif action in ("right", "down"):
            index = 1
        elif action in ("east", "enter", "start"):
            name = str(confirm.get("action", ""))
            self.settings_confirm = None
            self._dirty = True
            if index == 1:
                self._settings_perform(name)
            return
        elif action in ("south", "ctrl_c", "escape"):
            self.settings_confirm = None
            self._dirty = True
            return
        else:
            return
        confirm["index"] = index
        self._dirty = True

    def _handle_settings_action(self, action: str) -> None:
        if self.settings_confirm is not None:
            self._handle_settings_confirm_action(action)
            return
        if self.settings_dropdown is not None:
            self._handle_settings_dropdown_action(action)
            return
        rows = self.settings_rows
        if not rows:
            if action in ("south", "ctrl_c", "escape"):
                self.close_settings()
            return
        index = max(0, min(len(rows) - 1, int(self.settings_index)))
        if action == "up":
            self._settings_move(index - 1)
        elif action == "down":
            self._settings_move(index + 1)
        elif action == "prev_view":
            self._settings_move(index - SETTINGS_VISIBLE_ROWS, page="prev")
        elif action == "next_view":
            self._settings_move(index + SETTINGS_VISIBLE_ROWS, page="next")
        elif action in ("left", "right"):
            key, kind = rows[index]
            self._settings_change(key, kind, action)
        elif action in ("east", "enter", "start"):
            key, kind = rows[index]
            self._settings_activate(key, kind)
        elif action in ("south", "ctrl_c", "escape"):
            self.close_settings()

    # ------------------------------------------------------------------
    # Selectable history panel
    # ------------------------------------------------------------------

    def close_history(self) -> None:
        self.history_active = False
        self.history_records = []
        self.history_index = 0
        self.history_scroll = 0
        self.history_menu = None
        self.history_confirm = False
        self.history_confirm_index = 0
        self.history_status = ""
        self._pending_history_redownload = None
        self._dirty = True

    def take_history_redownload(self) -> Any | None:
        record = self._pending_history_redownload
        self._pending_history_redownload = None
        return record

    def _history_move(self, index: int, page: str = "") -> None:
        count = len(self.history_records)
        if count == 0:
            return
        index = max(0, min(count - 1, index))
        scroll = self.history_scroll
        if page == "next":
            scroll = min(index, max(0, count - HISTORY_VISIBLE_ROWS))
        elif page == "prev":
            scroll = max(0, index - HISTORY_VISIBLE_ROWS + 1)
        elif index < scroll:
            scroll = index
        elif index >= scroll + HISTORY_VISIBLE_ROWS:
            scroll = index - HISTORY_VISIBLE_ROWS + 1
        scroll = max(0, min(scroll, max(0, count - HISTORY_VISIBLE_ROWS)))
        if index == self.history_index and scroll == self.history_scroll:
            return
        self.history_index = index
        self.history_scroll = scroll
        self._dirty = True

    def _history_delete_selected(self) -> None:
        count = len(self.history_records)
        raw_index = _to_int(self.history_index)
        index = 0 if raw_index is None else max(0, raw_index)
        if count:
            index = min(index, count - 1)
        self.history_index = index
        callback = self.history_delete_fn
        ok = True
        if callable(callback):
            try:
                ok = bool(callback(index))
            except Exception:
                ok = False
        if not ok:
            self.history_status = "settings.status_error"
            self.history_confirm = False
            self.history_confirm_index = 0
            self._dirty = True
            return
        if 0 <= index < len(self.history_records):
            del self.history_records[index]
        count = len(self.history_records)
        if count:
            self.history_index = max(0, min(index, count - 1))
            max_scroll = max(0, count - HISTORY_VISIBLE_ROWS)
            if self.history_index < self.history_scroll:
                self.history_scroll = self.history_index
            elif self.history_index >= self.history_scroll + HISTORY_VISIBLE_ROWS:
                self.history_scroll = self.history_index - HISTORY_VISIBLE_ROWS + 1
            self.history_scroll = max(0, min(self.history_scroll, max_scroll))
        else:
            self.history_index = 0
            self.history_scroll = 0
        self.history_status = "history.done_delete"
        self.history_confirm = False
        self.history_confirm_index = 0
        self.history_menu = None
        self._dirty = True

    def _handle_history_confirm_action(self, action: str) -> None:
        if action in ("left", "up"):
            self.history_confirm_index = 0
            self._dirty = True
        elif action in ("right", "down"):
            self.history_confirm_index = 1
            self._dirty = True
        elif action in ("east", "enter", "start"):
            confirm_index = _to_int(self.history_confirm_index)
            if confirm_index == 1:
                self._history_delete_selected()
            else:
                self.history_confirm = False
                self.history_confirm_index = 0
                self._dirty = True
        elif action in ("south", "ctrl_c", "escape"):
            self.history_confirm = False
            self.history_confirm_index = 0
            self._dirty = True

    def _handle_history_menu_action(self, action: str) -> None:
        menu = self.history_menu
        if not isinstance(menu, dict):
            self.history_menu = None
            return
        index = _to_int(menu.get("index", 0))
        index = 0 if index is None else max(0, min(2, index))
        if action == "up":
            menu["index"] = max(0, index - 1)
            self._dirty = True
            return
        if action == "down":
            menu["index"] = min(2, index + 1)
            self._dirty = True
            return
        if action in ("south", "ctrl_c", "escape"):
            self.history_menu = None
            self._dirty = True
            return
        if action not in ("east", "enter", "start"):
            return
        if index == 0:
            if not (0 <= self.history_index < len(self.history_records)):
                self.history_menu = None
                self._dirty = True
                return
            record = self.history_records[self.history_index]
            self.close_history()
            self._pending_history_redownload = record
            self._submitted_text = ""
            self._dirty = True
            return
        if index == 1:
            self.history_menu = None
            self.history_confirm = True
            self.history_confirm_index = 0
            self._dirty = True
            return
        self.history_menu = None
        self._dirty = True

    def _handle_history_action(self, action: str) -> None:
        if self.history_confirm:
            self._handle_history_confirm_action(action)
            return
        if self.history_menu is not None:
            self._handle_history_menu_action(action)
            return
        if action in ("south", "ctrl_c", "escape"):
            self.close_history()
            return
        records = self.history_records
        if not records:
            return
        index = _to_int(self.history_index)
        index = 0 if index is None else max(0, min(len(records) - 1, index))
        if action == "up":
            self._history_move(index - 1)
        elif action == "down":
            self._history_move(index + 1)
        elif action == "prev_view":
            self._history_move(index - HISTORY_VISIBLE_ROWS, page="prev")
        elif action == "next_view":
            self._history_move(index + HISTORY_VISIBLE_ROWS, page="next")
        elif action in ("east", "enter", "start"):
            self.history_menu = {"index": 0}
            self._dirty = True

    # ------------------------------------------------------------------
    # Keyboard modal
    # ------------------------------------------------------------------

    def open_keyboard(self, layer: str | None = None) -> bool:
        if self.busy or not self.input_enabled:
            return False
        if (
            self.selection_active
            or self.confirm_active
            or self.system_dropdown_open
            or self.settings_open
            or self.history_active
        ):
            return False
        if not self.keyboard_open:
            self.picker.open(self._recent_titles())
            self.keyboard_open = True
        if layer:
            self.picker.set_layer(layer)
        self.info_panel = None
        self._dirty = True
        return True

    def close_keyboard(self) -> None:
        if self.picker is not None and self.picker.is_open:
            self.picker.close()
        self.keyboard_open = False
        self._dirty = True

    def _request_quit(self) -> None:
        self._quit_requested = True
        self.key_reader.eof = True
        self.idle_remaining = None
        if self.keyboard_open:
            self.close_keyboard()
        if self.system_dropdown_open:
            self.close_system_dropdown(cancel=True)
        if self.selection_active:
            self._cancel_selection()
        if self.confirm_active:
            self._finish_confirm(False)
        if self.settings_open:
            self.close_settings()
        if self.history_active:
            self.close_history()
        self.info_panel = None
        self._dirty = True

    def _handle_keyboard_action(self, action: str) -> None:
        from ui.input import Key

        if action.startswith("char:"):
            self._append_text(action[5:])
            return
        if action == "ctrl_c":
            self.buffer = ""
            self.close_keyboard()
            return
        if action == "east":
            outcome = self.picker.handle_key(Key("enter"), rows=5)
            outcome_action = getattr(outcome, "action", "noop")
            item = getattr(outcome, "item", None)
            if outcome_action == "insert":
                value = getattr(outcome, "text", "") or ""
                if item is not None and getattr(item, "kind", "") in ("command", "recent"):
                    self.buffer = value[:MAX_BUFFER_LENGTH]
                    self.close_keyboard()
                else:
                    self._append_text(value)
            elif outcome_action == "space":
                self._append_text(" ")
            elif outcome_action == "delete":
                self._delete_last()
            elif outcome_action == "submit":
                self._submit_buffer()
            elif outcome_action == "close":
                self.close_keyboard()
            elif outcome_action == "quit":
                self._request_quit()
            elif outcome_action == "cancel":
                self.buffer = ""
                self.close_keyboard()
            self._dirty = True
            return
        if action in ("prev_view", "next_view"):
            self.picker.next_layer(-1 if action == "prev_view" else 1)
            self._dirty = True
            return
        if action in ("up", "down", "left", "right"):
            self.picker.handle_key(Key(action), rows=5)
            self._dirty = True
            return
        if action == "south":
            if self.buffer:
                self._delete_last()
            else:
                self.close_keyboard()
            return
        if action == "north":
            self._append_text(" ")
            return
        if action == "west":
            self.picker.next_layer(1)
            self._dirty = True
            return
        if action == "select":
            self.picker.set_layer("commands")
            self._dirty = True
            return
        if action in ("start", "enter"):
            if self.buffer.strip():
                self._submit_buffer()
            return
        if action == "escape":
            self.close_keyboard()
            return

    # ------------------------------------------------------------------
    # Selection modal
    # ------------------------------------------------------------------

    def _normalize_options(self, options: Iterable[Any]) -> list[Option]:
        result: list[Option] = []
        for position, item in enumerate(options or [], start=1):
            if isinstance(item, Option):
                option = item
            else:
                option = make_option(item, index=position)
            if not option.title:
                option.title = option.filename or f"#{option.index}"
            result.append(option)
        return result

    def open_selection(
        self,
        options: Iterable[Any],
        title: str = "",
        *,
        resolve_text: Callable[[str], int | None] | None = None,
        initial_index: int = 0,
    ) -> list[Option]:
        if self._quit_requested:
            self.selection_active = False
            self.selection_options = []
            self._selection_result = None
            self._selection_done = True
            self._dirty = True
            return []
        self.buffer = ""
        self.close_keyboard()
        if self.system_dropdown_open:
            self.close_system_dropdown(cancel=True)
        if self.settings_open:
            self.close_settings()
        if self.history_active:
            self.close_history()
        self.info_panel = None
        self.selection_options = self._normalize_options(options)
        self.selection_title = str(title or self._t("selection.title"))
        try:
            position = int(initial_index)
        except (TypeError, ValueError):
            position = 0
        if self.selection_options:
            position = max(0, min(len(self.selection_options) - 1, position))
        else:
            position = 0
        self.selection_index = position
        self.selection_window_start = 0
        self._selection_result = None
        self._selection_done = False
        self.selection_active = bool(self.selection_options)
        if not self.selection_active:
            self.print_transcript(self._t("selection.empty"))
        self._dirty = True
        return list(self.selection_options)

    def _choose_selection_position(self, position: int) -> None:
        if not (0 <= position < len(self.selection_options)):
            return
        option = self.selection_options[position]
        self.selection_index = position
        self._selection_result = int(option.index)
        self._finish_selection()

    def _finish_selection(self) -> None:
        self.selection_active = False
        self._selection_done = True
        self._dirty = True

    def _cancel_selection(self) -> None:
        self.selection_active = False
        self._selection_result = None
        self._selection_done = True
        self._dirty = True

    def _handle_selection_action(self, action: str) -> None:
        options = self.selection_options
        if not options:
            self._cancel_selection()
            return
        index = max(0, min(len(options) - 1, self.selection_index))
        if action == "up":
            index = max(0, index - 1)
        elif action == "down":
            index = min(len(options) - 1, index + 1)
        elif action == "prev_view":
            index = max(0, index - VISIBLE_CARDS)
        elif action == "next_view":
            index = min(len(options) - 1, index + VISIBLE_CARDS)
        elif action in ("east", "enter"):
            self._choose_selection_position(index)
            return
        elif action in ("south", "ctrl_c"):
            self._cancel_selection()
            return
        else:
            return
        if index != self.selection_index:
            self.selection_index = index
            self._dirty = True

    def select(
        self,
        options: Iterable[Any],
        title: str = "",
        *,
        resolve_text: Callable[[str], int | None] | None = None,
        initial_index: int = 0,
    ) -> int | None:
        if self._quit_requested:
            return None
        self.open_selection(
            options,
            title,
            resolve_text=resolve_text,
            initial_index=initial_index,
        )
        if self._quit_requested or not self.selection_active:
            return None
        self._run_modal_loop(lambda: self._selection_done)
        if self._quit_requested:
            return None
        return self._selection_result

    def show_candidates(self, result: Any) -> list[Option]:
        items: Any = result
        if items is None:
            items = []
        elif hasattr(result, "candidates"):
            items = getattr(result, "candidates") or []
        elif isinstance(result, Mapping) and "candidates" in result:
            items = result.get("candidates") or []
        if isinstance(items, (str, bytes)):
            items = []
        elif not isinstance(items, (list, tuple, Sequence)) or isinstance(items, Mapping):
            items = [items]
        options = self._normalize_options(list(items))
        if not options:
            self.print_transcript(self._t("selection.empty"))
            self.selection_active = False
            self.selection_options = []
            self._dirty = True
            return []
        return self.open_selection(options, self._t("selection.title"))

    # ------------------------------------------------------------------
    # Confirmation modal
    # ------------------------------------------------------------------

    def _confirmation_warnings(self, details: Any) -> list[str]:
        warnings: list[str] = []
        seen: set[str] = set()
        covered: set[str] = set()

        def add(text: str) -> None:
            cleaned = sanitize_untrusted(text, max_len=400)
            if not cleaned:
                return
            key = cleaned.casefold()
            if key in seen:
                return
            seen.add(key)
            warnings.append(cleaned)

        size_bytes = _to_int(getattr(details, "size_bytes", None))
        limit_mb = self._large_file_mb()
        if size_bytes is not None and size_bytes > limit_mb * 1024 * 1024:
            size_mb = size_bytes / (1024.0 * 1024.0)
            add(
                self._t(
                    "warnings.large_file",
                    size=format_mb_for(self.translator, size_mb),
                    limit=format_mb_for(self.translator, limit_mb),
                )
            )
            covered.add("large_file")
        bios = getattr(details, "bios", None)
        bios_missing: list[str] = []
        bios_required = True
        bios_ok: bool | None = None
        bios_system = getattr(details, "system", None)
        if bios is not None:
            if isinstance(bios, Mapping):
                missing = bios.get("missing") or []
                if isinstance(missing, (list, tuple, set)):
                    bios_missing = [str(item) for item in missing if str(item)]
                elif missing:
                    bios_missing = [str(missing)]
                bios_required = bool(bios.get("bios_required", True))
                bios_ok = bios.get("ok")
                bios_system = bios.get("system") or bios_system
            elif isinstance(bios, (list, tuple, set)):
                bios_missing = [str(item) for item in bios if str(item)]
            else:
                missing = getattr(bios, "missing", None) or []
                if isinstance(missing, (list, tuple, set)):
                    bios_missing = [str(item) for item in missing if str(item)]
                bios_required = bool(getattr(bios, "bios_required", True))
                bios_ok = getattr(bios, "ok", None)
                bios_system = getattr(bios, "system", None) or bios_system
        if bios_required and (bios_missing or (bios_ok is False and bios is not None)):
            files = ", ".join(
                sanitize_untrusted(item, max_len=80) for item in bios_missing
            ) or "?"
            add(
                self._t(
                    "warnings.bios_missing",
                    system=sanitize_untrusted(str(bios_system or ""), max_len=80),
                    files=files,
                )
            )
            covered.add("bios_missing")
        if getattr(details, "bundle", False):
            add(self._t("warnings.bundle"))
            covered.add("bundle")
        unknown_extension = getattr(details, "unknown_extension", None)
        if unknown_extension:
            extension = ""
            if isinstance(unknown_extension, str):
                extension = unknown_extension
            elif getattr(details, "filename", "") and "." in details.filename:
                extension = details.filename.rsplit(".", 1)[-1]
            if extension:
                add(
                    self._t(
                        "warnings.unknown_extension",
                        extension=sanitize_untrusted(extension, max_len=30),
                    )
                )
            else:
                add(
                    self._t(
                        "warnings.unknown_extension_confirm",
                        filename=sanitize_untrusted(
                            getattr(details, "filename", "") or getattr(details, "title", "") or "?",
                            max_len=120,
                        ),
                    )
                )
            covered.add("unknown_extension")
        collision = getattr(details, "collision", None)
        if collision:
            path = getattr(details, "dest_dir", "") or "?"
            filename = getattr(details, "filename", "") or "?"
            if isinstance(collision, Mapping):
                path = collision.get("path") or path
                filename = collision.get("filename") or filename
            elif isinstance(collision, str):
                path = getattr(details, "dest_dir", "") or collision
            add(
                self._t(
                    "warnings.collision",
                    filename=sanitize_untrusted(str(filename), max_len=120),
                    path=sanitize_untrusted(str(path), max_len=200),
                )
            )
            covered.add("collision")
        m3u = getattr(details, "m3u", None)
        if m3u:
            path = m3u
            if isinstance(m3u, Mapping):
                path = m3u.get("path") or getattr(details, "dest_dir", "") or "?"
            elif m3u is True:
                path = getattr(details, "dest_dir", "") or "?"
            add(
                self._t(
                    "warnings.m3u_collision",
                    path=sanitize_untrusted(str(path), max_len=200),
                )
            )
            covered.add("m3u_collision")
        percent = _extract_percent(getattr(details, "disk_usage", None))
        if percent is None:
            percent = _extract_percent(getattr(details, "space", None))
        if percent is None and self.disk_usage_percent is not None:
            percent = self.disk_usage_percent
        elif (
            percent is not None
            and self.disk_usage_percent is not None
            and self.disk_usage_percent > percent
        ):
            percent = self.disk_usage_percent
        if percent is not None and percent > 90.0:
            percent_number = float(percent)
            digits = 0 if percent_number.is_integer() else 1
            text = format_percent(
                percent_number,
                self.translator.language,
                digits=digits,
            )
            add(self._t("warnings.disk_usage", percent=text))
            covered.add("disk_usage")
        for raw in getattr(details, "warnings", []) or []:
            token = str(raw)
            code, _sep, rest = token.partition(":")
            if code in covered:
                continue
            if code == "large_file":
                parts = rest.split(":")
                size_raw = parts[0] if parts else "?"
                limit_raw = parts[1] if len(parts) > 1 else limit_mb
                size_value = _to_float(size_raw)
                limit_value = _to_float(limit_raw)
                size_text = (
                    format_mb_for(self.translator, size_value)
                    if size_value is not None
                    else sanitize_untrusted(size_raw, max_len=40)
                )
                limit_text = (
                    format_mb_for(self.translator, limit_value)
                    if limit_value is not None
                    else sanitize_untrusted(str(limit_raw), max_len=40)
                )
                add(
                    self._t(
                        "warnings.large_file",
                        size=size_text,
                        limit=limit_text,
                    )
                )
                covered.add(code)
            elif code == "disk_usage":
                raw_percent = rest or "90"
                percent_value = _to_float(raw_percent)
                if percent_value is not None:
                    digits = 0 if percent_value.is_integer() else 1
                    percent_text = format_percent(
                        percent_value,
                        self.translator.language,
                        digits=digits,
                    )
                else:
                    percent_text = sanitize_untrusted(raw_percent, max_len=20)
                add(self._t("warnings.disk_usage", percent=percent_text))
                covered.add(code)
            elif code == "bundle":
                add(self._t("warnings.bundle"))
                covered.add(code)
            elif code == "unknown_extension":
                extension = rest or "?"
                add(
                    self._t(
                        "warnings.unknown_extension",
                        extension=sanitize_untrusted(extension, max_len=30),
                    )
                )
                covered.add(code)
            elif code == "collision":
                filename, _sep2, path = rest.partition(":")
                add(
                    self._t(
                        "warnings.collision",
                        filename=sanitize_untrusted(filename or "?", max_len=120),
                        path=sanitize_untrusted(
                            path or getattr(details, "dest_dir", "") or "?", max_len=200
                        ),
                    )
                )
                covered.add(code)
            elif code == "m3u_collision":
                add(
                    self._t(
                        "warnings.m3u_collision",
                        path=sanitize_untrusted(
                            rest or getattr(details, "dest_dir", "") or "?", max_len=200
                        ),
                    )
                )
                covered.add(code)
            elif code == "bios_missing":
                files = ", ".join(
                    part for part in sanitize_untrusted(rest, max_len=200).split(",") if part
                ) or "?"
                add(
                    self._t(
                        "warnings.bios_missing",
                        system=sanitize_untrusted(
                            str(getattr(details, "system", "") or ""), max_len=80
                        ),
                        files=files,
                    )
                )
                covered.add(code)
            elif code == "resume":
                percent_value = _to_int(rest)
                if percent_value is not None:
                    percent_text = format_percent(
                        percent_value,
                        self.translator.language,
                    )
                else:
                    percent_text = sanitize_untrusted(rest or "?", max_len=20)
                add(self._t("resume.available", percent=percent_text))
                covered.add(code)
            elif code == "installed":
                filename = sanitize_untrusted(
                    rest or str(getattr(details, "filename", "") or "") or "?",
                    max_len=120,
                )
                add(self._t("warnings.installed", filename=filename))
            else:
                add(token)
        return warnings

    def _open_confirmation(self, details: Any) -> Any:
        normalized = normalize_confirmation(details)
        self.confirmation = normalized
        if self._quit_requested:
            self.confirm_active = False
            self._confirm_result = False
            self._confirm_done = True
            self.info_panel = None
            self._dirty = True
            return normalized
        self.confirm_active = True
        self._confirm_result = None
        self._confirm_done = False
        self._rendered_warnings = self._confirmation_warnings(normalized)
        percent = _extract_percent(getattr(normalized, "disk_usage", None))
        if percent is None:
            percent = _extract_percent(getattr(normalized, "space", None))
        if percent is not None:
            if self.disk_usage_percent is None or percent > self.disk_usage_percent:
                self.disk_usage_percent = percent
        self.buffer = ""
        self.close_keyboard()
        if self.system_dropdown_open:
            self.close_system_dropdown(cancel=True)
        if self.settings_open:
            self.close_settings()
        if self.history_active:
            self.close_history()
        self.info_panel = None
        self._dirty = True
        return normalized

    def open_confirmation(self, details: Any) -> Any:
        return self._open_confirmation(details)

    def _finish_confirm(self, result: bool) -> None:
        self.confirm_active = False
        self._confirm_result = bool(result)
        self._confirm_done = True
        self._dirty = True

    def _handle_confirm_action(self, action: str) -> None:
        if action in ("east", "enter"):
            self._finish_confirm(True)
        elif action in ("south", "ctrl_c"):
            self._finish_confirm(False)

    def confirm(self, details: Any) -> bool:
        if self._quit_requested:
            return False
        self._open_confirmation(details)
        if self._quit_requested or not self.confirm_active:
            return False
        self._run_modal_loop(lambda: self._confirm_done)
        if self._quit_requested:
            return False
        return bool(self._confirm_result)

    # ------------------------------------------------------------------
    # Busy mode and progress
    # ------------------------------------------------------------------

    def set_busy(
        self,
        activity: Any = None,
        progress: Any = None,
        cancel_callback: Callable[[], Any] | None = None,
    ) -> None:
        self.busy = True
        self.busy_activity = activity
        self.busy_progress = progress
        self.cancel_callback = cancel_callback
        self.cancel_requested = False
        self.idle_remaining = None
        if self.keyboard_open:
            self.picker.close()
            self.keyboard_open = False
        if self.system_dropdown_open:
            self.close_system_dropdown(cancel=True)
        if self.settings_open:
            self.close_settings()
        if self.history_active:
            self.close_history()
        self.info_panel = None
        self._dirty = True
        if not self._closed:
            try:
                self.refresh(force=True)
            except Exception:
                pass

    def clear_busy(self) -> None:
        was_busy = self.busy
        self.busy = False
        self.busy_activity = None
        self.busy_progress = None
        self.cancel_callback = None
        self.cancel_requested = False
        if was_busy:
            self.idle_remaining = None
            try:
                self.last_input_at = float(self._clock())
            except Exception:
                self.last_input_at = None
            self._dirty = True

    def set_cancel_callback(self, callback: Callable[[], Any] | None) -> None:
        self.cancel_callback = callback

    def _request_cancel(self) -> None:
        if self.cancel_requested:
            return
        self.cancel_requested = True
        callback = self.cancel_callback
        if callable(callback):
            try:
                callback()
            except Exception:
                pass
        self._dirty = True

    def _format_idle_progress(self, progress: Any) -> str:
        values = _progress_values(None, progress)
        if values["total"]:
            percent = values["percent"] or 0
            if values["eta"] is not None:
                eta = str(
                    self._t(
                        "progress.eta_seconds",
                        eta=format_duration(
                            int(max(0.0, values["eta"])),
                            self.translator.language,
                        ),
                    )
                )
            else:
                eta = str(self._t("progress.eta_unknown"))
            return self._t(
                "progress.download",
                percent=format_percent(percent, self.translator.language),
                downloaded=format_size_for(self.translator, values["downloaded"]),
                total=format_size_for(self.translator, values["total"]),
                speed=format_speed(
                    int(values["speed"]),
                    self.translator.language,
                    units=self.translator.units(),
                ),
                eta=eta,
            )
        parts = [str(self._t("progress.indeterminate", activity=self._t("busy.working")))]
        if values["downloaded"]:
            parts.append(format_size_for(self.translator, values["downloaded"]))
        if values["speed"]:
            parts.append(
                str(
                    self._t(
                        "progress.speed",
                        speed=format_speed(
                            int(values["speed"]),
                            self.translator.language,
                            units=self.translator.units(),
                        ),
                    )
                )
            )
        return "  ".join(parts)

    def show_progress(self, progress_or_text: Any) -> None:
        if self.busy:
            self.busy_progress = progress_or_text
            self._dirty = True
            return
        if isinstance(progress_or_text, str):
            self.print_transcript(progress_or_text)
            return
        self.print_transcript(self._format_idle_progress(progress_or_text))

    # ------------------------------------------------------------------
    # Modal loop, actions and key dispatch
    # ------------------------------------------------------------------

    def _run_modal_loop(self, is_done: Callable[[], bool]) -> None:
        if self._quit_requested:
            return
        self._render_if_needed(force=True)
        while not is_done() and not self._quit_requested:
            actions = self._poll_backend(POLL_TIMEOUT_MS)
            for action in actions:
                self.handle_action(action)
                if is_done() or self._quit_requested:
                    break
            if not is_done() and not self._quit_requested:
                now = self._clock()
                self._tick_idle(now)
                self._call_tick_callback(now)
                if is_done() or self._quit_requested:
                    break
                if actions or self._dirty:
                    self._render_if_needed(force=True)
                elif self._animation_due():
                    self._render_animation_tick()

    def run_prompt(self) -> str | None:
        if self._closed:
            return None
        self._submitted_text = None
        self._dirty = True
        self._render_if_needed(force=True)
        while True:
            if self._submitted_text is not None:
                text = self._submitted_text
                self._submitted_text = None
                return text
            if self._quit_requested:
                return None
            actions = self._poll_backend(POLL_TIMEOUT_MS)
            if actions:
                for action in actions:
                    self.handle_action(action)
                    if self._submitted_text is not None or self._quit_requested:
                        break
            now = self._clock()
            self._tick_idle(now)
            self._call_tick_callback(now)
            if self._dirty:
                self._render_if_needed()
            elif self._animation_due():
                self._render_animation_tick()

    def _handle_info_action(self, action: str) -> None:
        if not self.info_panel:
            return
        if action == "up":
            self.info_panel["scroll"] = max(0, int(self.info_panel.get("scroll", 0)) - 24)
            self._dirty = True
        elif action == "down":
            self.info_panel["scroll"] = int(self.info_panel.get("scroll", 0)) + 24
            self._dirty = True
        elif action == "prev_view":
            self.info_panel["scroll"] = max(0, int(self.info_panel.get("scroll", 0)) - 160)
            self._dirty = True
        elif action == "next_view":
            self.info_panel["scroll"] = int(self.info_panel.get("scroll", 0)) + 160
            self._dirty = True
        elif action in ("south", "east", "ctrl_c"):
            self.info_panel = None
            self._dirty = True

    def _handle_home_action(self, action: str) -> None:
        if action.startswith("char:"):
            self.home_focus = "query"
            self._append_text(action[5:])
            return
        if action in ("up", "down", "left", "right"):
            self._move_home_focus(action)
            return
        if action == "select":
            self._open_system_dropdown(mode="common")
            return
        if action == "east":
            focus = self.home_focus
            if focus == "query":
                self.open_keyboard()
                return
            if focus == "system":
                self._open_system_dropdown(mode="common")
                return
            if focus == "search":
                if self.buffer.strip():
                    self._submit_buffer()
                else:
                    self.home_focus = "query"
                    self.open_keyboard()
                return
            if focus == "history":
                self.show_history(self._history_records())
                return
            if focus == "exit":
                self._request_quit()
                return
            if focus == "settings":
                self.open_settings()
                return
            return
        if action in ("start", "enter"):
            if self.buffer.strip():
                self._submit_buffer()
            else:
                self.home_focus = "query"
                self.open_keyboard()
            return
        if action in ("south", "ctrl_c"):
            if self.buffer:
                self.buffer = ""
                self._dirty = True
            return
        if action == "prev_view":
            self.transcript_scroll = max(0, self.transcript_scroll + 200)
            self._dirty = True
        elif action == "next_view":
            self.transcript_scroll = max(0, self.transcript_scroll - 200)
            self._dirty = True

    def handle_action(self, action: str) -> None:
        if not isinstance(action, str) or not action:
            return
        logged_action = "char" if action.startswith("char:") else action
        input_log.log(f"action={logged_action}")
        self.reset_idle()
        if action == "quit":
            self._request_quit()
            return
        if self.busy:
            if action in ("south", "east", "select", "start", "enter", "ctrl_c"):
                self._request_cancel()
            return
        if self.history_active:
            self._handle_history_action(action)
            return
        if self.info_panel:
            self._handle_info_action(action)
            return
        if self.settings_open:
            self._handle_settings_action(action)
            return
        if self.system_dropdown_open:
            self._handle_system_dropdown_action(action)
            return
        if self.selection_active:
            self._handle_selection_action(action)
            return
        if self.confirm_active:
            self._handle_confirm_action(action)
            return
        if self.keyboard_open:
            self._handle_keyboard_action(action)
            return
        self._handle_home_action(action)

    def handle_key(self, key: Any) -> None:
        self.reset_idle()
        if isinstance(key, str):
            from ui.input import Key

            key = Key("char", key) if len(key) == 1 else Key(key)
        name = getattr(key, "name", None)
        if self.busy:
            if name in ("backspace", "tab", "esc", "ctrl_c"):
                self._request_cancel()
            return
        mapping = {
            "up": "up",
            "down": "down",
            "left": "left",
            "right": "right",
            "enter": "enter",
            "backspace": "south",
            "esc": "south",
            "tab": "west",
            "shift_tab": "west",
            "ctrl_c": "ctrl_c",
            "page_up": "prev_view",
            "page_down": "next_view",
        }
        if name == "char":
            char = getattr(key, "char", None) or ""
            if char:
                self.handle_action("char:" + char)
            return
        action = mapping.get(str(name))
        if action:
            self.handle_action(action)

    # ------------------------------------------------------------------
    # Read-only command panels and transcript views
    # ------------------------------------------------------------------

    def _resolve_message(self, text_or_key: Any, **kwargs: Any) -> str:
        if isinstance(text_or_key, str):
            if kwargs or ("." in text_or_key and " " not in text_or_key):
                translated = self._t(text_or_key, **kwargs)
                if translated == text_or_key and kwargs and "{" in text_or_key:
                    try:
                        return text_or_key.format(**kwargs)
                    except (KeyError, ValueError):
                        pass
                return translated
            return text_or_key
        return str(text_or_key)

    def show_message(self, text_or_key: Any, **kwargs: Any) -> None:
        self.print_transcript(self._resolve_message(text_or_key, **kwargs))

    def _open_info(self, title: str, rows: list[tuple[str, str]]) -> None:
        if self.history_active:
            self.close_history()
        self.info_panel = {
            "title": sanitize_untrusted(str(title), max_len=120),
            "rows": list(rows),
            "scroll": 0,
        }
        self.close_keyboard()
        self._dirty = True

    def show_diagnostics(self, rows: Any) -> None:
        """Open the diagnostics panel from ``(status, title, detail)`` rows."""
        items: Any = rows
        if isinstance(items, (str, bytes, Mapping)):
            items = []
        else:
            try:
                items = list(items or [])
            except TypeError:
                items = []
        output: list[tuple[str, str]] = []
        for item in items:
            try:
                status, title, detail = item
            except (TypeError, ValueError):
                continue
            status_key = str(status or "").strip().lower()
            style = status_key if status_key in ("ok", "warn", "fail") else "body"
            if style != "body":
                status_text = self._t(f"diagnostics.status.{status_key}")
            else:
                status_text = sanitize_untrusted(str(status or ""), max_len=40)
            title_text = sanitize_untrusted(str(title or ""), max_len=160)
            detail_text = sanitize_untrusted(str(detail or ""), max_len=500)
            status_clean = sanitize_untrusted(str(status_text), max_len=40)
            line = f"{title_text} — {status_clean}: {detail_text}"
            output.append((style, line))
        self._open_info(self._t("diagnostics.title"), output)

    def show_help(self) -> None:
        rows: list[tuple[str, str]] = [
            ("body", self._t("canvas.help.overview")),
            ("heading", self._t("help.header_commands")),
        ]
        for command in self.commands:
            name = str(command.get("name", ""))
            aliases = [str(alias) for alias in (command.get("aliases") or []) if alias]
            label = self._command_label(command)
            usage_key = str(command.get("usage_key", ""))
            usage = self._t(usage_key) if usage_key else name
            if usage == usage_key:
                usage = name
            alias_text = ", ".join(aliases) if aliases else "-"
            rows.append(
                (
                    "command",
                    self._t(
                        "help.command_line",
                        name=name,
                        aliases=alias_text,
                        label=label,
                        usage=usage,
                    ),
                )
            )
        rows.append(("heading", self._t("canvas.help.controls_title")))
        for key in (
            "line_prompt",
            "line_keyboard",
            "line_selection",
            "line_confirm",
            "line_busy",
        ):
            rows.append(("body", self._t(f"canvas.help.{key}")))
        rows.append(("heading", self._t("help.header_notes")))
        for key in (
            "confirm",
            "download",
            "storage",
            "language",
            "clear",
            "exit",
            "maintenance",
        ):
            rows.append(("muted", "- " + self._t(f"help.notes.{key}")))
        language_code = str(getattr(self.translator, "language", "en"))
        language_name = self._t(f"languages.{language_code}")
        rows.append(("muted", self._t("language.current", language=language_name)))
        self._open_info(self._t("help.title"), rows)

    def show_systems(self, systems_or_data: Any) -> None:
        items: Any = systems_or_data
        if items is None:
            items = []
        elif isinstance(items, Mapping):
            if "systems" in items:
                items = items.get("systems") or []
            else:
                items = [items]
        if isinstance(items, (str, bytes)):
            items = []
        else:
            try:
                items = list(items)
            except TypeError:
                items = [items]
        rows: list[tuple[str, str]] = []
        if not items:
            rows.append(("muted", self._t("systems.empty")))
        else:
            header = " · ".join(
                [
                    self._t("systems.header_name"),
                    self._t("systems.header_folder"),
                    self._t("systems.header_bios"),
                ]
            )
            rows.append(("heading", header))
            for item in items:
                if isinstance(item, str):
                    name = item
                    folder = item
                    bios_text = self._t("systems.bios_no")
                else:
                    name = _get_field(
                        item, "display_name", "label", "name", "id", default=""
                    )
                    folder = _get_field(item, "folder", "id", "name", default="")
                    bios_value = _get_field(item, "bios_required", "bios", default=False)
                    if isinstance(bios_value, str):
                        bios_text = sanitize_untrusted(bios_value, max_len=60)
                    else:
                        bios_text = self._t(
                            "systems.bios_yes" if bool(bios_value) else "systems.bios_no"
                        )
                line = " · ".join(
                    [
                        sanitize_untrusted(str(name or ""), max_len=120),
                        sanitize_untrusted(str(folder or ""), max_len=120),
                        bios_text,
                    ]
                )
                rows.append(("body", line))
        self._open_info(self._t("systems.title"), rows)

    def show_history(self, records: Any) -> None:
        items: Any = records
        if items is None:
            items = []
        elif isinstance(items, Mapping) and "records" in items:
            items = items.get("records") or []
        if isinstance(items, (str, bytes)):
            items = []
        else:
            try:
                items = list(items)
            except TypeError:
                items = []
        self.history_records = list(reversed(items))[:20]
        self.history_index = 0
        self.history_scroll = 0
        self.history_menu = None
        self.history_confirm = False
        self.history_confirm_index = 0
        self.history_status = ""
        self.info_panel = None
        if self.keyboard_open:
            self.close_keyboard()
        if self.system_dropdown_open:
            self.close_system_dropdown(cancel=True)
        if self.settings_open:
            self.close_settings()
        if self.selection_active:
            self._cancel_selection()
        if self.confirm_active:
            self._finish_confirm(False)
        self.history_active = True
        self._dirty = True

    def _paths_info_rows(self, paths_info: Any) -> list[tuple[str, str]]:
        rows: list[tuple[str, str]] = []
        if not paths_info:
            return rows
        percent = _extract_percent(paths_info)
        if percent is not None:
            self.set_disk_usage(percent)

        def emit(entry: Any) -> None:
            if isinstance(entry, str):
                rows.append(
                    (
                        "muted",
                        self._t(
                            "space.configured_path",
                            path=sanitize_untrusted(entry, max_len=240),
                        ),
                    )
                )
                return
            if isinstance(entry, Mapping):
                for key, shape in (
                    ("temp_dir", "configured_path"),
                    ("roms_root", "configured_path"),
                    ("state_dir", "configured_path"),
                ):
                    value = entry.get(key)
                    if value:
                        rows.append(
                            (
                                "muted",
                                self._t(
                                    f"space.{shape}",
                                    path=sanitize_untrusted(str(value), max_len=240),
                                ),
                            )
                        )
                return
            rows.append(
                (
                    "muted",
                    self._t(
                        "space.configured_path",
                        path=sanitize_untrusted(str(entry), max_len=240),
                    ),
                )
            )

        if isinstance(paths_info, (list, tuple)):
            for entry in paths_info:
                emit(entry)
        elif isinstance(paths_info, Mapping) and (
            "temp_dir" in paths_info or "roms_root" in paths_info
        ):
            emit(paths_info)
        else:
            emit(paths_info)
        return rows

    def show_space(self, space_check: Any, paths_info: Any = None) -> None:
        rows: list[tuple[str, str]] = []
        if space_check is None:
            rows.append(("muted", self._t("space.empty")))
            rows.extend(self._paths_info_rows(paths_info))
            self._open_info(self._t("space.title"), rows)
            return
        percent = _extract_percent(space_check)
        if percent is not None:
            self.set_disk_usage(percent)
        paths: list[Any] = []
        summary = space_check
        if isinstance(space_check, (list, tuple)):
            paths = list(space_check)
            summary = {}
        elif isinstance(space_check, Mapping):
            raw_paths = space_check.get("paths")
            if raw_paths:
                paths = list(raw_paths)
            elif "label" in space_check and "path" in space_check:
                paths = [space_check]
        else:
            raw_paths = getattr(space_check, "paths", None)
            if raw_paths:
                paths = list(raw_paths)
            elif getattr(space_check, "label", None) is not None:
                paths = [space_check]
        free = _to_int(_get_field(summary, "free_bytes", default=None))
        required = _to_int(_get_field(summary, "required_bytes", default=None))
        reserve = _to_int(_get_field(summary, "reserve_bytes", default=None))
        missing = _to_int(_get_field(summary, "missing_bytes", default=None))
        ok = _get_field(summary, "ok", default=None)
        if free is not None and required is not None and reserve is not None:
            rows.append(
                (
                    "body",
                    self._t(
                        "space.summary",
                        free=format_size_for(self.translator, free),
                        required=format_size_for(self.translator, required),
                        reserve=format_size_for(self.translator, reserve),
                    ),
                )
            )
        if ok is True:
            rows.append(("ok", self._t("space.ok")))
        elif ok is False:
            rows.append(
                (
                    "warn",
                    self._t(
                        "space.insufficient",
                        missing=format_size_for(
                            self.translator,
                            missing if missing is not None else 0,
                        ),
                    ),
                )
            )
        if not paths and not any(
            value is not None for value in (free, required, reserve, ok)
        ):
            rows.append(("muted", self._t("space.empty")))
        for entry in paths:
            label = _get_field(entry, "label", default="")
            path = _get_field(entry, "path", default="")
            entry_free = _to_int(_get_field(entry, "free_bytes", default=None))
            entry_required = _to_int(_get_field(entry, "required_bytes", default=None))
            entry_missing = _to_int(_get_field(entry, "missing_bytes", default=None))
            entry_ok = _get_field(entry, "ok", default=False)
            status = self._t("space.status_ok" if entry_ok else "space.status_insufficient")
            line = self._t(
                "space.row",
                label=sanitize_untrusted(str(label or ""), max_len=60),
                path=sanitize_untrusted(str(path or ""), max_len=240),
                free=format_size_for(self.translator, entry_free),
                required=format_size_for(self.translator, entry_required),
                missing=format_size_for(self.translator, entry_missing),
                status=status,
            )
            rows.append(("ok" if entry_ok else "warn", line))
        rows.extend(self._paths_info_rows(paths_info))
        self._open_info(self._t("space.title"), rows)

    def clear_view(self) -> None:
        self.transcript = []
        self.transcript_scroll = 0
        self.info_panel = None
        if self.history_active:
            self.close_history()
        self._dirty = True

    def reset_session(self) -> None:
        self.clear_view()
        self.buffer = ""
        self.close_keyboard()
        if self.system_dropdown_open:
            self.close_system_dropdown(cancel=True)
        self.home_focus = "query"
        self.selected_system = None
        self.search_all_systems = True
        self.selection_active = False
        self.selection_options = []
        self._selection_result = None
        self._selection_done = False
        self.confirm_active = False
        self._confirm_result = None
        self._confirm_done = False
        self._rendered_warnings = []
        self._submitted_text = None
        self.transcript_scroll = 0
        if self.history_active:
            self.close_history()
        self._pending_history_redownload = None
        self._dirty = True


__all__ = ["SdlKeyReader", "SdlUI"]
