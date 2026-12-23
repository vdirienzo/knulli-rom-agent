"""Rich terminal UI for KnulliROM-Agent.

The module owns all terminal rendering and modal state: prompt editing,
suggestions, candidate selection, confirmation, the on-screen keyboard, busy
progress and plain-mode output.  It never uses the alternate screen and never
calls ``input()``.  All dynamic text is sanitized and rendered with Rich
``Text(..., markup=False)`` or explicit ``Text`` objects.
"""

from __future__ import annotations

import time
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Iterable

from rich.cells import cell_len, set_cell_size
from rich.console import Console, Group
from rich.live import Live
from rich.text import Text

from i18n.format import format_date, format_duration, format_percent, format_speed
from ui.input import EOF, Key
from ui.keyboard import KeyboardPicker
from ui.options import (
    ConfirmationDetails,
    Option,
    _get_field,
    make_option,
    normalize_confirmation,
    option_from,
)
from utils.text import format_mb_for, format_size_for, sanitize_untrusted


MAX_BUFFER_LENGTH = 500
MAX_CONFIRM_BUFFER = 100
MAX_SESSION_HISTORY = 50
MIN_REFRESH_HZ = 4.0
MAX_REFRESH_HZ = 10.0
DEFAULT_WIDTH = 64
DEFAULT_HEIGHT = 28


class RenderMode(str, Enum):
    """Render mode selected from the injected console."""

    LIVE = "live"
    PLAIN = "plain"


def _fold(text: str) -> str:
    decomposed = unicodedata.normalize("NFD", text)
    stripped = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    return stripped.casefold()


_SYSTEM_GROUP_LABELS = {
    "fbneo": "FBNeo",
    "mame": "MAME",
    "nes": "NES",
    "snes": "SNES",
    "gb": "Game Boy",
    "gbc": "GBC",
    "gba": "GBA",
    "n64": "N64",
    "nds": "NDS",
    "megadrive": "Mega Drive",
    "mastersystem": "Master System",
    "gamegear": "Game Gear",
    "segacd": "Sega CD",
    "saturn": "Saturn",
    "dreamcast": "Dreamcast",
    "psx": "PlayStation",
    "psp": "PSP",
    "neogeo": "Neo Geo",
    "pcengine": "PC Engine",
    "c64": "C64",
    "amiga500": "Amiga 500",
    "amiga1200": "Amiga 1200",
    "dos": "DOS",
    "zxspectrum": "ZX Spectrum",
    "atari2600": "Atari 2600",
}


def _selection_group_key(option: Any) -> str:
    return str(getattr(option, "group", "") or getattr(option, "system", "") or "")


def _selection_group_label(system: str) -> str:
    key = str(system or "").strip().lower()
    return _SYSTEM_GROUP_LABELS.get(key, key.upper() or "—")


def _is_verified_option(option: Any) -> bool:
    value = getattr(option, "dat_verified", False)
    if isinstance(value, str):
        return value.strip().casefold() in ("1", "true", "yes", "on")
    return bool(value)


def _clusters(text: str) -> list[tuple[int, int, str, int]]:
    """Split text into base+combining clusters with cell widths."""
    result: list[tuple[int, int, str, int]] = []
    current = ""
    start = 0
    for index, char in enumerate(text):
        if current and (
            unicodedata.combining(char)
            or unicodedata.category(char) in ("Mn", "Me")
            or cell_len(char) == 0
        ):
            current += char
            continue
        if current:
            result.append((start, index, current, cell_len(current)))
        start = index
        current = char
    if current:
        result.append((start, len(text), current, cell_len(current)))
    return result


def truncate_cell(text: str, width: int, ellipsis: str = "…") -> str:
    """Truncate text to at most ``width`` terminal cells.

    Wide characters count as two cells, combining marks count as zero, and a
    base character is never separated from its combining marks.
    """
    if not isinstance(text, str):
        text = str(text)
    try:
        limit = int(width)
    except (TypeError, ValueError):
        limit = 0
    if limit <= 0:
        return ""
    if cell_len(text) <= limit:
        return text
    marker = ellipsis if isinstance(ellipsis, str) else "…"
    if cell_len(marker) > limit:
        marker = ""
    budget = limit - cell_len(marker)
    kept: list[str] = []
    used = 0
    for _start, _end, cluster, cluster_width in _clusters(text):
        if cluster_width <= 0:
            kept.append(cluster)
            continue
        if used + cluster_width > budget:
            break
        kept.append(cluster)
        used += cluster_width
    return "".join(kept) + marker


def fit_cell(text: str, width: int) -> str:
    """Truncate or pad text to exactly ``width`` terminal cells."""
    if not isinstance(text, str):
        text = str(text)
    try:
        limit = int(width)
    except (TypeError, ValueError):
        limit = 0
    if limit <= 0:
        return ""
    truncated = truncate_cell(text, limit)
    return set_cell_size(truncated, limit)


def _split_cells(text: str, width: int) -> list[str]:
    if width <= 0:
        return [""]
    chunks: list[str] = []
    current = ""
    used = 0
    for _start, _end, cluster, cluster_width in _clusters(text):
        if cluster_width > 0 and used + cluster_width > width:
            if current:
                chunks.append(current)
            current = cluster
            used = cluster_width
        else:
            current += cluster
            used += cluster_width
    if current or not chunks:
        chunks.append(current)
    return chunks


def wrap_cell(text: str, width: int) -> list[str]:
    """Wrap text to terminal cell width without splitting clusters."""
    if not isinstance(text, str):
        text = str(text)
    try:
        limit = int(width)
    except (TypeError, ValueError):
        limit = 0
    if limit <= 0:
        return [""]
    words = text.split()
    if not words:
        return [""]
    lines: list[str] = []
    current = ""
    current_width = 0
    for word in words:
        word_width = cell_len(word)
        if word_width <= limit:
            pieces = [word]
        else:
            pieces = _split_cells(word, limit)
        for piece_index, piece in enumerate(pieces):
            piece_width = cell_len(piece)
            separator = " " if current and piece_index == 0 else ""
            if current and current_width + len(separator) + piece_width > limit:
                lines.append(current)
                current = piece
                current_width = piece_width
            elif current and piece_index > 0:
                lines.append(current)
                current = piece
                current_width = piece_width
            else:
                if current and separator:
                    current += separator
                    current_width += 1
                current += piece
                current_width += piece_width
    if current:
        lines.append(current)
    return lines or [""]


def _extract_percent(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, Mapping):
        for key in (
            "percent",
            "usage_percent",
            "disk_usage_percent",
            "used_percent",
        ):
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


def _is_safe_char(char: str) -> bool:
    if not isinstance(char, str) or not char:
        return False
    if char == " ":
        return True
    if not char.isprintable():
        return False
    category = unicodedata.category(char)
    return category not in ("Cc", "Cf", "Cs", "Zl", "Zp")


@dataclass(frozen=True)
class _CommandSuggestion:
    text: str
    insert: str
    kind: str = "command"
    label: str = ""
    aliases: tuple[str, ...] = ()


class TerminalUI:
    """Own the Rich console, modal state and key handling."""

    def __init__(
        self,
        console: Console,
        translator: Any,
        cfg: Any,
        *,
        key_reader: Any = None,
        keywords: Mapping[str, Any],
        commands: Sequence[Mapping[str, Any]],
        recent_titles_fn: Callable[[], Iterable[str]] | None = None,
        input_enabled: bool = True,
        refresh_hz: float = 8,
        predictor: Any = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.console = console
        self.translator = translator
        self.cfg = cfg
        self.key_reader = key_reader
        self.keywords = dict(keywords or {})
        self.commands = [dict(item) for item in (commands or [])]
        self.recent_titles_fn = recent_titles_fn
        self.input_enabled = bool(input_enabled)
        self.predictor = predictor
        self._clock = clock
        try:
            hz = float(refresh_hz)
        except (TypeError, ValueError):
            hz = 8.0
        self.refresh_hz = max(MIN_REFRESH_HZ, min(MAX_REFRESH_HZ, hz))
        self.refresh_interval = max(0.1, 1.0 / self.refresh_hz)

        self.mode = (
            RenderMode.LIVE
            if bool(getattr(console, "is_terminal", False))
            else RenderMode.PLAIN
        )
        self._apply_color_setting()

        self.buffer = ""
        self.cursor = 0
        self.history: list[str] = []
        self._history_pos = 0
        self._history_draft = ""
        self.suggestions: list[Any] = []
        self.suggestion_index = 0
        self.command_matches: list[Mapping[str, Any]] = []
        self._suggestions_dismissed = False

        self.selection_active = False
        self.selection_options: list[Option] = []
        self.selection_title = ""
        self.selection_index = 0
        self.selection_window_start = 0
        self._resolve_text: Callable[[str], int | None] | None = None
        self._selection_result: int | None = None
        self._selection_done = False

        self.confirm_active = False
        self.confirmation: ConfirmationDetails | None = None
        self.confirm_buffer = ""
        self.confirm_focus = 0
        self._confirm_result: bool | None = None
        self._confirm_done = False

        self.busy = False
        self.busy_activity: Any = None
        self.busy_progress: Any = None
        self.cancel_requested = False
        self.cancel_callback: Callable[[], Any] | None = None

        self.disk_usage_percent: float | None = None
        self._submitted_text: str | None = None
        self._quit_requested = False
        self._dirty = True
        self._last_refresh_time: float | None = None
        self._live_started = False
        self.refresh_count = 0
        self.resize_count = 0
        self._resized = False

        self.picker = KeyboardPicker(
            translator,
            commands=self.commands,
            recent_titles=[],
        )

        self.live: Live | None = None
        if self.mode is RenderMode.LIVE:
            self.live = Live(
                self.render_snapshot(),
                console=self.console,
                auto_refresh=False,
                screen=False,
                redirect_stdout=False,
                redirect_stderr=False,
                transient=False,
            )

    # ------------------------------------------------------------------
    # Properties and small state helpers
    # ------------------------------------------------------------------

    @property
    def keyboard_open(self) -> bool:
        return bool(self.picker is not None and self.picker.is_open)

    @property
    def modal_active(self) -> bool:
        return bool(self.keyboard_open or self.confirm_active or self.selection_active)

    @property
    def resized(self) -> bool:
        return self._resized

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
        return self.refresh_interval

    def _apply_color_setting(self) -> None:
        ui_cfg = getattr(self.cfg, "ui", None)
        color = getattr(ui_cfg, "color", "auto")
        if color == "never":
            try:
                self.console.no_color = True
            except Exception:
                pass
        elif color == "always":
            try:
                if getattr(self.console, "color_system", None) is None:
                    self.console._force_terminal = True  # type: ignore[attr-defined]
                self.console.no_color = False
            except Exception:
                pass

    def _t(self, key: str, **kwargs: Any) -> str:
        try:
            return str(self.translator.t(key, **kwargs))
        except Exception:
            return key

    def _predictor_enabled(self) -> bool:
        input_cfg = getattr(self.cfg, "input", None)
        return bool(getattr(input_cfg, "predictor", True))

    def _max_suggestions(self) -> int:
        input_cfg = getattr(self.cfg, "input", None)
        try:
            value = int(getattr(input_cfg, "max_suggestions", 4))
        except (TypeError, ValueError):
            value = 4
        return max(1, min(6, value))

    def _max_results(self) -> int:
        ui_cfg = getattr(self.cfg, "ui", None)
        try:
            value = int(getattr(ui_cfg, "max_results", 8))
        except (TypeError, ValueError):
            value = 3
        return max(1, min(8, value))

    def _large_file_mb(self) -> int:
        ui_cfg = getattr(self.cfg, "ui", None)
        try:
            value = int(getattr(ui_cfg, "large_file_mb", 512))
        except (TypeError, ValueError):
            value = 512
        return max(1, value)

    def _geometry(self) -> tuple[int, int]:
        try:
            size = self.console.size
            width = int(getattr(size, "width", size[0]))
            height = int(getattr(size, "height", size[1]))
        except Exception:
            width, height = DEFAULT_WIDTH, DEFAULT_HEIGHT
        return max(1, width), max(1, height)

    def _mark_dirty(self) -> None:
        self._dirty = True

    def _notify_change(self, plain_snapshot: bool = False) -> None:
        self._mark_dirty()
        if plain_snapshot and self.mode is RenderMode.PLAIN:
            self._emit_plain_snapshot()

    def _emit_plain_snapshot(self) -> None:
        if self.mode is RenderMode.PLAIN:
            self.console.print(self.render_snapshot())

    def _wait_event(self) -> Any:
        if self.key_reader is None:
            return EOF
        timeout = self._wait_timeout()
        wait = getattr(self.key_reader, "wait", None)
        if callable(wait):
            return wait(timeout)
        poll = getattr(self.key_reader, "poll_key", None)
        if callable(poll):
            return poll(timeout)
        return EOF

    def _wait_timeout(self) -> float:
        if not self.busy:
            return 1.0
        now = self._clock()
        if self._last_refresh_time is None:
            return 0.0
        elapsed = now - self._last_refresh_time
        return max(0.0, self.refresh_interval - elapsed)

    def _ensure_live_started(self) -> bool:
        if self.mode is not RenderMode.LIVE or self.live is None:
            return False
        if self._live_started:
            return False
        self.live.start(refresh=True)
        self._live_started = True
        self._last_refresh_time = self._clock()
        self._dirty = False
        return True

    def start(self) -> "TerminalUI":
        self._ensure_live_started()
        return self

    def stop(self) -> None:
        if self.live is not None and self._live_started:
            try:
                self.live.stop()
            finally:
                self._live_started = False

    def close(self) -> None:
        self.stop()

    def __enter__(self) -> "TerminalUI":
        self.start()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> bool:
        self.stop()
        return False

    def refresh(self, *, force: bool = False, now: float | None = None) -> bool:
        """Explicitly refresh the live panel respecting the throttle."""
        if self.mode is not RenderMode.LIVE or self.live is None:
            return False
        current = self._clock() if now is None else float(now)
        if not force:
            if not (self._dirty or self.busy):
                return False
            if (
                self._last_refresh_time is not None
                and current - self._last_refresh_time < self.refresh_interval
            ):
                return False
        self.live.update(self.render_snapshot(), refresh=True)
        self._last_refresh_time = current
        self._dirty = False
        self.refresh_count += 1
        return True

    def on_resize(self) -> None:
        self._resized = True
        self.resize_count += 1
        self._mark_dirty()
        if self.mode is RenderMode.LIVE:
            self.refresh(force=True)
        elif self.modal_active:
            self._emit_plain_snapshot()

    def set_predictor(self, predictor: Any) -> None:
        self.predictor = predictor
        self._update_suggestions(reset_index=True)
        self._notify_change()

    def set_language(self, lang: str) -> None:
        setter = getattr(self.translator, "set_language", None)
        if callable(setter):
            setter(lang)
        if self.predictor is not None:
            predictor_setter = getattr(self.predictor, "set_language", None)
            if callable(predictor_setter):
                predictor_setter(lang)
        if self.keyboard_open and self.picker is not None:
            self.picker.set_layer(self.picker.layer)
        self._update_suggestions(reset_index=True)
        self._notify_change()

    def set_disk_usage(self, percent: float | None) -> None:
        if percent is None:
            self.disk_usage_percent = None
        else:
            try:
                self.disk_usage_percent = float(percent)
            except (TypeError, ValueError):
                return
        self._notify_change(plain_snapshot=self.modal_active)

    # ------------------------------------------------------------------
    # Input state helpers
    # ------------------------------------------------------------------

    def _reset_history_nav(self) -> None:
        self._history_pos = len(self.history)
        self._history_draft = ""

    def _clear_buffer(self) -> None:
        self.buffer = ""
        self.cursor = 0
        self.suggestions = []
        self.suggestion_index = 0
        self.command_matches = []
        self._suggestions_dismissed = False
        self._reset_history_nav()

    def clear_input(self) -> None:
        self._clear_buffer()
        self._notify_change()

    def _after_input_change(self) -> None:
        self._suggestions_dismissed = False
        self._update_suggestions(reset_index=True)
        self._mark_dirty()

    def _insert_text(self, text: str) -> bool:
        if not isinstance(text, str) or not text:
            return False
        cleaned = "".join(ch for ch in text if _is_safe_char(ch))
        if not cleaned:
            return False
        available = MAX_BUFFER_LENGTH - len(self.buffer)
        if available <= 0:
            return False
        piece = cleaned[:available]
        self.buffer = (
            self.buffer[: self.cursor] + piece + self.buffer[self.cursor :]
        )
        self.cursor += len(piece)
        self._reset_history_nav()
        self._after_input_change()
        return True

    def _insert_space(self) -> bool:
        return self._insert_text(" ")

    def _delete_before_cursor(self) -> bool:
        if self.cursor <= 0:
            return False
        self.buffer = self.buffer[: self.cursor - 1] + self.buffer[self.cursor :]
        self.cursor -= 1
        self._reset_history_nav()
        self._after_input_change()
        return True

    def _move_cursor(self, delta: int) -> None:
        new_cursor = max(0, min(len(self.buffer), self.cursor + delta))
        if new_cursor == self.cursor:
            return
        self.cursor = new_cursor
        self._reset_history_nav()
        self._suggestions_dismissed = False
        self._update_suggestions(reset_index=True)
        self._mark_dirty()

    def _slash_command_context(self, line: str) -> bool:
        stripped = line.strip()
        return stripped.startswith("/") and not any(ch.isspace() for ch in stripped)

    def _command_label(self, command: Mapping[str, Any]) -> str:
        name = str(command.get("name", ""))
        key = str(command.get("i18n_key", ""))
        if key:
            label = self._t(key)
            if label != key:
                return label
        return name

    def _local_command_suggestions(self, line: str) -> list[_CommandSuggestion]:
        prefix = _fold(line.strip())
        result: list[_CommandSuggestion] = []
        for command in self.commands:
            name = str(command.get("name", ""))
            if not name:
                continue
            aliases = [str(alias) for alias in (command.get("aliases") or []) if alias]
            names = [name] + aliases
            if not any(_fold(candidate).startswith(prefix) for candidate in names):
                continue
            label = self._command_label(command)
            result.append(
                _CommandSuggestion(
                    text=name,
                    insert=name,
                    kind="command",
                    label=label,
                    aliases=tuple(aliases),
                )
            )
        return result

    def _update_suggestions(self, reset_index: bool = False) -> None:
        self.command_matches = []
        if not self._predictor_enabled():
            self.suggestions = []
            self.suggestion_index = 0
            return
        if self._suggestions_dismissed:
            self.suggestions = []
            self.suggestion_index = 0
            return
        if self._slash_command_context(self.buffer):
            suggestions: list[Any] = list(self._local_command_suggestions(self.buffer))
            if not suggestions:
                self.command_matches = []
            else:
                prefix = _fold(self.buffer.strip())
                for command in self.commands:
                    name = str(command.get("name", ""))
                    aliases = [str(a) for a in (command.get("aliases") or []) if a]
                    if name and any(
                        _fold(candidate).startswith(prefix)
                        for candidate in [name] + aliases
                    ):
                        self.command_matches.append(command)
        elif self.predictor is not None:
            try:
                suggestions = list(
                    self.predictor.suggest(
                        self.buffer,
                        self.cursor,
                        limit=self._max_suggestions(),
                    )
                )
            except Exception:
                suggestions = []
            suggestions = suggestions[: self._max_suggestions()]
        else:
            suggestions = []
        self.suggestions = suggestions
        if reset_index or not self.suggestions:
            self.suggestion_index = 0
        else:
            self.suggestion_index = max(
                0, min(self.suggestion_index, len(self.suggestions) - 1)
            )

    def _accept_suggestion(self) -> bool:
        if not self.suggestions:
            return False
        index = max(0, min(self.suggestion_index, len(self.suggestions) - 1))
        suggestion = self.suggestions[index]
        kind = getattr(suggestion, "kind", "")
        insert = getattr(suggestion, "insert", "")
        if not isinstance(insert, str):
            insert = str(insert)
        if kind == "command":
            new_line = insert
            new_cursor = len(new_line)
        elif self.predictor is not None and callable(
            getattr(self.predictor, "accept", None)
        ):
            try:
                new_line, new_cursor = self.predictor.accept(
                    suggestion, self.buffer, self.cursor
                )
            except Exception:
                return False
        else:
            return False
        if not isinstance(new_line, str):
            new_line = str(new_line)
        if len(new_line) > MAX_BUFFER_LENGTH:
            new_line = new_line[:MAX_BUFFER_LENGTH]
        try:
            new_cursor = int(new_cursor)
        except (TypeError, ValueError):
            new_cursor = len(new_line)
        self.buffer = new_line
        self.cursor = max(0, min(len(self.buffer), new_cursor))
        self._reset_history_nav()
        self._after_input_change()
        return True

    def _visible_suggestions(self) -> list[Any]:
        if not self._predictor_enabled():
            return []
        if self._suggestions_dismissed:
            return []
        if not self.suggestions:
            return []
        if isinstance(self.suggestions[0], _CommandSuggestion):
            return list(self.suggestions)
        return self.suggestions[: self._max_suggestions()]

    def _move_suggestion(self, delta: int) -> bool:
        items = self._visible_suggestions()
        if not items:
            return False
        index = max(0, min(self.suggestion_index + delta, len(items) - 1))
        if index == self.suggestion_index:
            return False
        self.suggestion_index = index
        self._mark_dirty()
        return True

    def _navigate_history(self, direction: int) -> bool:
        if not self.history:
            return False
        if self._history_pos > len(self.history):
            self._history_pos = len(self.history)
        if direction < 0:
            if self._history_pos == len(self.history):
                self._history_draft = self.buffer
            new_pos = max(0, self._history_pos - 1)
        else:
            if self._history_pos >= len(self.history):
                return False
            new_pos = min(len(self.history), self._history_pos + 1)
        self._history_pos = new_pos
        if new_pos == len(self.history):
            self.buffer = self._history_draft
        else:
            self.buffer = self.history[new_pos]
        self.cursor = len(self.buffer)
        self._suggestions_dismissed = False
        self._update_suggestions(reset_index=True)
        self._mark_dirty()
        return True

    def _add_history(self, text: str) -> None:
        if not text:
            return
        self.history.append(text)
        if len(self.history) > MAX_SESSION_HISTORY:
            self.history = self.history[-MAX_SESSION_HISTORY:]
        self._reset_history_nav()

    def _echo_sent(self, text: str) -> None:
        prompt = self._t("app.prompt")
        self.print_transcript(f"{prompt}{text}")

    def _submit_buffer(self) -> None:
        text = self.buffer
        self._submitted_text = text
        self._echo_sent(text)
        self._add_history(text)
        self._clear_buffer()
        self._mark_dirty()

    # ------------------------------------------------------------------
    # Keyboard modal
    # ------------------------------------------------------------------

    def _recent_titles(self) -> list[str]:
        if not callable(self.recent_titles_fn):
            return []
        try:
            titles = self.recent_titles_fn() or []
            return [str(title) for title in titles]
        except Exception:
            return []

    def _keyboard_rows(self, width: int, height: int, help_count: int) -> int:
        max_grid = max(1, height - 1 - help_count)
        return max(1, min(5, max_grid))

    def open_keyboard(self) -> bool:
        if self.busy or not self.input_enabled:
            return False
        if self.keyboard_open:
            return True
        self.picker.open(self._recent_titles())
        self._mark_dirty()
        self._notify_change(plain_snapshot=True)
        return True

    def close_keyboard(self) -> None:
        if self.picker is not None and self.picker.is_open:
            self.picker.close()
        self._suggestions_dismissed = False
        self._update_suggestions(reset_index=True)
        self._notify_change(plain_snapshot=True)

    def _handle_keyboard_key(self, key: Any) -> None:
        name = getattr(key, "name", None)
        if name == "ctrl_c":
            # KeyboardPicker returns cancel for ctrl_c, but handle it here too.
            self.picker.close()
            self._clear_buffer()
            self._notify_change(plain_snapshot=True)
            return
        layer_before = self.picker.layer
        index_before = self.picker.index
        rows = self._keyboard_rows(*self._geometry(), len(self._help_lines_for_geometry()))
        outcome = self.picker.handle_key(key, self, rows=rows)
        action = getattr(outcome, "action", "noop")
        item = getattr(outcome, "item", None)
        if action == "insert":
            text = getattr(outcome, "text", "") or ""
            if item is not None and getattr(item, "kind", "") in ("command", "recent"):
                self.buffer = text[:MAX_BUFFER_LENGTH]
                self.cursor = len(self.buffer)
                self._reset_history_nav()
                self.picker.close()
                self._suggestions_dismissed = False
                self._update_suggestions(reset_index=True)
                self._notify_change(plain_snapshot=True)
                return
            self._insert_text(text)
        elif action == "space":
            self._insert_space()
        elif action == "delete":
            self._delete_before_cursor()
        elif action == "submit":
            if self.buffer.strip():
                self.picker.close()
                self._submit_buffer()
                self._notify_change(plain_snapshot=True)
                return
        elif action == "close":
            self.picker.close()
            self._suggestions_dismissed = False
            self._update_suggestions(reset_index=True)
            self._notify_change(plain_snapshot=True)
            return
        elif action == "quit":
            self._quit_requested = True
            self.picker.close()
            self._suggestions_dismissed = False
            self._update_suggestions(reset_index=True)
            self._notify_change(plain_snapshot=True)
            return
        elif action == "cancel":
            self.picker.close()
            self._clear_buffer()
            self._notify_change(plain_snapshot=True)
            return
        changed_layer = self.picker.layer != layer_before
        changed_index = self.picker.index != index_before
        if changed_layer or changed_index:
            self._notify_change(plain_snapshot=True)
        else:
            self._mark_dirty()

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
        self._clear_buffer()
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
        self._resolve_text = resolve_text
        self._selection_result = None
        self._selection_done = False
        self.selection_active = bool(self.selection_options)
        if not self.selection_active:
            self.print_transcript(self._t("selection.empty"))
        self._notify_change(plain_snapshot=True)
        return list(self.selection_options)

    def _finish_selection(self, result: int | None) -> None:
        self.selection_active = False
        self._selection_result = result
        self._selection_done = True
        self._clear_buffer()
        self._mark_dirty()
        self._notify_change(plain_snapshot=True)

    def _choose_selection_position(self, position: int) -> None:
        if not (0 <= position < len(self.selection_options)):
            return
        option = self.selection_options[position]
        self.selection_index = position
        title = sanitize_untrusted(option.title, max_len=300)
        self.print_transcript(
            self._t("selection.candidate_selected", title=title)
        )
        self._finish_selection(option.index)

    def _cancel_selection(self) -> None:
        self._finish_selection(None)

    def _local_resolve_selection(self, text: str) -> int | None:
        stripped = text.strip()
        if not stripped:
            return None
        options = self.selection_options
        if stripped.isdigit():
            value = int(stripped)
            if 1 <= value <= len(options):
                return options[value - 1].index
            return None
        folded = _fold(stripped)
        ordinals = self.keywords.get("ordinals") if self.keywords else None
        if isinstance(ordinals, Mapping):
            position_keys = {
                "first": 1,
                "second": 2,
                "third": 3,
                "fourth": 4,
                "fifth": 5,
                "last": len(options),
            }
            for lang_values in ordinals.values():
                if not isinstance(lang_values, Mapping):
                    continue
                for key, position in position_keys.items():
                    words = lang_values.get(key) or []
                    if not isinstance(words, (list, tuple)):
                        continue
                    if any(_fold(str(word)) == folded for word in words):
                        if 1 <= position <= len(options):
                            return options[position - 1].index
        for option in options:
            if _fold(option.title) == folded:
                return option.index
        regions = self.keywords.get("regions") if self.keywords else None
        if isinstance(regions, Mapping):
            for canonical, lang_values in regions.items():
                if not isinstance(lang_values, Mapping):
                    continue
                aliases: list[str] = [str(canonical)]
                for words in lang_values.values():
                    if isinstance(words, (list, tuple)):
                        aliases.extend(str(word) for word in words)
                if any(_fold(alias) == folded for alias in aliases):
                    matches = [
                        option
                        for option in options
                        if _fold(option.region) == _fold(str(canonical))
                        or _fold(option.region) == folded
                    ]
                    if len(matches) == 1:
                        return matches[0].index
                    return None
        size_words = self.keywords.get("size_words") if self.keywords else None
        if isinstance(size_words, Mapping):
            for group in ("smallest", "largest"):
                for lang_values in size_words.values():
                    if not isinstance(lang_values, Mapping):
                        continue
                    words = lang_values.get(group) or []
                    if isinstance(words, (list, tuple)) and any(
                        _fold(str(word)) == folded for word in words
                    ):
                        sized = [
                            option
                            for option in options
                            if option.size_bytes is not None
                        ]
                        if not sized:
                            return None
                        if group == "smallest":
                            chosen = min(sized, key=lambda item: item.size_bytes or 0)
                        else:
                            chosen = max(sized, key=lambda item: item.size_bytes or 0)
                        return chosen.index
        return None

    def _resolve_selection_text(self, text: str) -> int | None:
        options = self.selection_options
        resolved: int | None = None
        if callable(self._resolve_text):
            try:
                resolved = self._resolve_text(text)
            except Exception:
                resolved = None
            if resolved is None:
                return None
            try:
                value = int(resolved)
            except (TypeError, ValueError):
                return None
            if 1 <= value <= len(options):
                return options[value - 1].index
            for option in options:
                if option.index == value:
                    return option.index
            return None
        return self._local_resolve_selection(text)

    def _selection_enter(self) -> None:
        if not self.buffer:
            self._choose_selection_position(self.selection_index)
            return
        text = self.buffer
        resolved = self._resolve_selection_text(text)
        if resolved is None:
            self.print_transcript(self._t("selection.invalid"))
            self._clear_buffer()
            self._notify_change(plain_snapshot=True)
            return
        for position, option in enumerate(self.selection_options):
            if option.index == resolved:
                self._choose_selection_position(position)
                return
        self.print_transcript(self._t("selection.invalid"))
        self._clear_buffer()
        self._notify_change(plain_snapshot=True)

    def _handle_selection_key(self, key: Any) -> None:
        name = getattr(key, "name", None)
        char = getattr(key, "char", None)
        if name in ("esc", "ctrl_c"):
            self._cancel_selection()
            return
        if name == "tab":
            if not self.buffer:
                self.open_keyboard()
            elif self._visible_suggestions():
                self._accept_suggestion()
            return
        if name == "shift_tab":
            return
        if name == "backspace":
            if self.cursor > 0:
                self._delete_before_cursor()
            return
        if name == "enter":
            self._selection_enter()
            return
        if name == "left":
            if self.buffer:
                self._move_cursor(-1)
            return
        if name == "right":
            if self.buffer:
                self._move_cursor(1)
            return
        if name in ("up", "down"):
            direction = -1 if name == "up" else 1
            if self.buffer:
                if not self._move_suggestion(direction):
                    self._navigate_history(direction)
            else:
                if not self.selection_options:
                    return
                new_index = self.selection_index + direction
                new_index = max(0, min(len(self.selection_options) - 1, new_index))
                if new_index != self.selection_index:
                    self.selection_index = new_index
                    self._mark_dirty()
            return
        if name == "char" and isinstance(char, str) and char:
            if char == " ":
                self._insert_space()
            elif _is_safe_char(char):
                self._insert_text(char)

    # ------------------------------------------------------------------
    # Confirmation modal
    # ------------------------------------------------------------------

    def _confirmation_warnings(self, details: ConfirmationDetails) -> list[str]:
        warnings: list[str] = []
        seen: set[str] = set()
        covered: set[str] = set()

        def add(text: str) -> None:
            cleaned = sanitize_untrusted(text, max_len=400)
            if not cleaned:
                return
            key = _fold(cleaned)
            if key in seen:
                return
            seen.add(key)
            warnings.append(cleaned)

        size_bytes = _to_int(details.size_bytes)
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

        bios = details.bios
        bios_missing: list[str] = []
        bios_required = True
        bios_ok: bool | None = None
        bios_system = details.system
        if bios is not None:
            if isinstance(bios, Mapping):
                missing = bios.get("missing") or []
                if isinstance(missing, (list, tuple, set)):
                    bios_missing = [str(item) for item in missing if str(item)]
                elif missing:
                    bios_missing = [str(missing)]
                bios_required = bool(bios.get("bios_required", True))
                bios_ok = bios.get("ok")
                bios_system = bios.get("system") or details.system
            elif isinstance(bios, (list, tuple, set)):
                bios_missing = [str(item) for item in bios if str(item)]
            else:
                missing = getattr(bios, "missing", None) or []
                if isinstance(missing, (list, tuple, set)):
                    bios_missing = [str(item) for item in missing if str(item)]
                bios_required = bool(
                    getattr(bios, "bios_required", True)
                )
                bios_ok = getattr(bios, "ok", None)
                bios_system = getattr(bios, "system", None) or details.system
        if bios_required and (
            bios_missing or (bios_ok is False and bios is not None)
        ):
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

        if details.bundle:
            add(self._t("warnings.bundle"))
            covered.add("bundle")

        if details.unknown_extension:
            extension = ""
            if isinstance(details.unknown_extension, str):
                extension = details.unknown_extension
            elif details.filename and "." in details.filename:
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
                            details.filename or details.title or "?", max_len=120
                        ),
                    )
                )
            covered.add("unknown_extension")

        if details.collision:
            path = details.dest_dir or "?"
            filename = details.filename or "?"
            if isinstance(details.collision, Mapping):
                path = details.collision.get("path") or path
                filename = details.collision.get("filename") or filename
            elif isinstance(details.collision, str):
                path = details.dest_dir or details.collision
            add(
                self._t(
                    "warnings.collision",
                    filename=sanitize_untrusted(str(filename), max_len=120),
                    path=sanitize_untrusted(str(path), max_len=200),
                )
            )
            covered.add("collision")

        if details.m3u:
            path = details.m3u
            if isinstance(details.m3u, Mapping):
                path = details.m3u.get("path") or details.dest_dir or "?"
            elif details.m3u is True:
                path = details.dest_dir or "?"
            add(
                self._t(
                    "warnings.m3u_collision",
                    path=sanitize_untrusted(str(path), max_len=200),
                )
            )
            covered.add("m3u_collision")

        percent = _extract_percent(details.disk_usage)
        if percent is None:
            percent = _extract_percent(details.space)
        if percent is None and self.disk_usage_percent is not None:
            percent = self.disk_usage_percent
        elif (
            percent is not None
            and self.disk_usage_percent is not None
            and self.disk_usage_percent > percent
        ):
            percent = self.disk_usage_percent
        if percent is not None and percent > 90.0:
            add(
                self._t(
                    "warnings.disk_usage",
                    percent=self._format_percent(percent),
                )
            )
            covered.add("disk_usage")

        for raw in details.warnings:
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
                    percent_text = self._format_percent(percent_value)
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
                            path or details.dest_dir or "?", max_len=200
                        ),
                    )
                )
                covered.add(code)
            elif code == "m3u_collision":
                add(
                    self._t(
                        "warnings.m3u_collision",
                        path=sanitize_untrusted(
                            rest or details.dest_dir or "?", max_len=200
                        ),
                    )
                )
                covered.add(code)
            elif code == "bios_missing":
                files = ", ".join(
                    part
                    for part in sanitize_untrusted(rest, max_len=200).split(",")
                    if part
                ) or "?"
                add(
                    self._t(
                        "warnings.bios_missing",
                        system=sanitize_untrusted(
                            str(details.system or ""), max_len=80
                        ),
                        files=files,
                    )
                )
                covered.add(code)
            elif code == "resume":
                percent_value = _to_int(rest)
                if percent_value is not None:
                    percent_text = self._format_percent(percent_value)
                else:
                    percent_text = sanitize_untrusted(rest or "?", max_len=20)
                add(self._t("resume.available", percent=percent_text))
                covered.add(code)
            elif code == "installed":
                filename = sanitize_untrusted(
                    rest or details.filename or "?", max_len=120
                )
                add(self._t("warnings.installed", filename=filename))
            else:
                add(token)
        return warnings

    def _format_percent(self, value: float) -> str:
        number = float(value)
        digits = 0 if number.is_integer() else 1
        return format_percent(number, self.translator.language, digits=digits)

    def _open_confirmation(self, details: Any) -> ConfirmationDetails:
        normalized = normalize_confirmation(details)
        self.confirmation = normalized
        self.confirm_active = True
        self.confirm_buffer = ""
        self.confirm_focus = 0
        self._confirm_result = None
        self._confirm_done = False
        percent = _extract_percent(normalized.disk_usage)
        if percent is None:
            percent = _extract_percent(normalized.space)
        if percent is not None:
            if self.disk_usage_percent is None or percent > self.disk_usage_percent:
                self.disk_usage_percent = percent
        self._mark_dirty()
        self._notify_change(plain_snapshot=True)
        return normalized

    def open_confirmation(self, details: Any) -> ConfirmationDetails:
        return self._open_confirmation(details)

    def _finish_confirm(self, result: bool) -> None:
        self.confirm_active = False
        self._confirm_result = result
        self._confirm_done = True
        self.confirm_buffer = ""
        self._mark_dirty()
        self._notify_change(plain_snapshot=True)

    def _confirmation_decision(self, text: str) -> bool | None:
        folded = _fold(text.strip())
        if not folded:
            return None
        yes_words = self.keywords.get("confirm_yes") if self.keywords else None
        no_words = self.keywords.get("confirm_no") if self.keywords else None
        yes_set = (
            {_fold(str(word)) for word in yes_words if isinstance(word, str)}
            if isinstance(yes_words, (list, tuple, set))
            else set()
        )
        no_set = (
            {_fold(str(word)) for word in no_words if isinstance(word, str)}
            if isinstance(no_words, (list, tuple, set))
            else set()
        )
        if folded in yes_set:
            return True
        if folded in no_set:
            return False
        return None

    def _handle_confirm_key(self, key: Any) -> None:
        name = getattr(key, "name", None)
        char = getattr(key, "char", None)
        if name in ("esc", "tab", "ctrl_c"):
            self._finish_confirm(False)
            return
        if name == "backspace":
            return
        if name in ("left", "right", "up", "down"):
            if not self.confirm_buffer:
                self.confirm_focus = 1 - self.confirm_focus
                self._mark_dirty()
            return
        if name == "enter":
            if self.confirm_buffer:
                decision = self._confirmation_decision(self.confirm_buffer)
                if decision is None:
                    self.print_transcript(self._t("confirm.invalid"))
                    self.confirm_buffer = ""
                    self._notify_change(plain_snapshot=True)
                    return
                self._finish_confirm(decision)
                return
            self._finish_confirm(self.confirm_focus == 0)
            return
        if name == "char" and isinstance(char, str) and char:
            if char == " ":
                if len(self.confirm_buffer) < MAX_CONFIRM_BUFFER:
                    self.confirm_buffer += " "
                    self._mark_dirty()
            elif _is_safe_char(char):
                if len(self.confirm_buffer) < MAX_CONFIRM_BUFFER:
                    self.confirm_buffer += char
                    self._mark_dirty()

    # ------------------------------------------------------------------
    # Busy state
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
        if self.keyboard_open and self.picker is not None:
            self.picker.close()
        self._notify_change(plain_snapshot=True)

    def clear_busy(self) -> None:
        was_busy = self.busy
        self.busy = False
        self.busy_activity = None
        self.busy_progress = None
        self.cancel_callback = None
        self.cancel_requested = False
        if was_busy:
            self._notify_change(plain_snapshot=True)
        else:
            self._mark_dirty()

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
        self._mark_dirty()

    def _handle_busy_key(self, key: Any) -> None:
        if self.cancel_requested:
            return
        name = getattr(key, "name", None)
        if name in ("backspace", "tab", "esc", "ctrl_c"):
            self._request_cancel()

    def _format_progress_value(self, activity: Any, progress: Any) -> str:
        if isinstance(activity, str) and activity.startswith("busy."):
            activity = self._t(activity)
        activity_text = sanitize_untrusted(str(activity or ""), max_len=120)
        if not activity_text:
            activity_text = self._t("busy.working")
        if progress is None:
            return activity_text
        if isinstance(progress, str):
            return sanitize_untrusted(progress, max_len=300)
        stage = _get_field(progress, "stage", default=None)
        search_progress = isinstance(stage, str) and stage.strip().casefold() == "search"
        downloaded = _to_int(
            _get_field(progress, "downloaded_bytes", "downloaded", default=0)
        ) or 0
        total = _to_int(
            _get_field(progress, "total_bytes", "total", default=None)
        )
        if search_progress:
            # Search progress reports item counts (done/total), not byte totals.
            downloaded = 0
            total = None
        speed = _get_field(progress, "speed_bps", "speed", default=0)
        try:
            speed_value = float(speed or 0)
        except (TypeError, ValueError):
            speed_value = 0.0
        eta = _get_field(progress, "eta_s", "eta", default=None)
        percent = _get_field(progress, "percent", default=None)
        if percent is None and total and total > 0:
            percent = int(downloaded * 100 / total)
        if total and total > 0:
            eta_text = self._t("progress.eta_unknown")
            if eta is not None:
                try:
                    eta_text = self._t(
                        "progress.eta_seconds",
                        eta=format_duration(
                            int(max(0.0, float(eta))),
                            self.translator.language,
                        ),
                    )
                except (TypeError, ValueError):
                    pass
            try:
                percent_value = int(percent or 0)
            except (TypeError, ValueError):
                percent_value = 0
            return self._t(
                "progress.download",
                percent=format_percent(percent_value, self.translator.language),
                downloaded=format_size_for(self.translator, downloaded),
                total=format_size_for(self.translator, total),
                speed=format_speed(
                    int(speed_value),
                    self.translator.language,
                    units=self.translator.units(),
                ),
                eta=eta_text,
            )
        parts = [activity_text]
        if downloaded:
            parts.append(format_size_for(self.translator, downloaded))
        if speed_value:
            parts.append(
                self._t(
                    "progress.speed",
                    speed=format_speed(
                        int(speed_value),
                        self.translator.language,
                        units=self.translator.units(),
                    ),
                )
            )
        if percent is not None and not downloaded:
            try:
                percent_value = int(float(percent))
            except (TypeError, ValueError):
                percent_value = None
            if percent_value is not None:
                percent_value = max(0, min(100, percent_value))
                parts.append(
                    self._t(
                        "progress.percent",
                        percent=format_percent(
                            percent_value,
                            self.translator.language,
                        ),
                    )
                )
        return sanitize_untrusted("  ".join(parts), max_len=300)

    def show_progress(self, progress_or_text: Any) -> None:
        if self.busy:
            self.busy_progress = progress_or_text
            self._mark_dirty()
            if self.mode is RenderMode.LIVE:
                self.refresh()
            elif self.modal_active:
                self._emit_plain_snapshot()
            return
        if isinstance(progress_or_text, str):
            self.print_transcript(progress_or_text)
            return
        text = self._format_progress_value(None, progress_or_text)
        self.print_transcript(text)

    # ------------------------------------------------------------------
    # Public modal loops
    # ------------------------------------------------------------------

    def _run_modal_loop(
        self,
        is_done: Callable[[], bool],
        on_eof: Callable[[], None],
    ) -> None:
        started_here = self._ensure_live_started()
        try:
            while not is_done():
                event = self._wait_event()
                if isinstance(event, type(EOF)) or event is EOF:
                    on_eof()
                    break
                if event is None:
                    if self.mode is RenderMode.LIVE:
                        self.refresh()
                    continue
                name = getattr(event, "name", None)
                if name is None and type(event).__name__ == "Wakeup":
                    self.on_resize()
                    continue
                if name is None and event is not EOF:
                    # Wakeup sentinels expose no key name.
                    if type(event).__name__ in ("Wakeup", "_Wakeup"):
                        self.on_resize()
                        continue
                self.handle_key(event)
                if self.mode is RenderMode.LIVE:
                    self.refresh()
            if self.mode is RenderMode.LIVE:
                self.refresh(force=True)
        finally:
            if started_here:
                self.stop()

    def run_prompt(self) -> str | None:
        if self.key_reader is None:
            return None
        self._submitted_text = None
        self._quit_requested = False
        if self.mode is RenderMode.PLAIN:
            self._emit_plain_snapshot()
        started_here = self._ensure_live_started()
        try:
            while True:
                event = self._wait_event()
                if isinstance(event, type(EOF)) or event is EOF:
                    return None
                if event is None:
                    if self.mode is RenderMode.LIVE:
                        self.refresh()
                    continue
                if getattr(event, "name", None) is None:
                    if type(event).__name__ in ("Wakeup",):
                        self.on_resize()
                        continue
                    return None
                self.handle_key(event)
                if self.mode is RenderMode.LIVE:
                    self.refresh()
                if self._quit_requested:
                    return None
                if self._submitted_text is not None:
                    result = self._submitted_text
                    self._submitted_text = None
                    return result
        finally:
            if started_here:
                self.stop()

    def select(
        self,
        options: Iterable[Any],
        title: str = "",
        *,
        resolve_text: Callable[[str], int | None] | None = None,
        initial_index: int = 0,
    ) -> int | None:
        self.open_selection(
            options,
            title,
            resolve_text=resolve_text,
            initial_index=initial_index,
        )
        if not self.selection_active:
            return None
        if self.key_reader is None:
            return None
        self._run_modal_loop(
            lambda: self._selection_done,
            self._cancel_selection,
        )
        return self._selection_result

    def confirm(self, details: Any) -> bool:
        self._open_confirmation(details)
        if self.key_reader is None:
            return False
        self._run_modal_loop(
            lambda: self._confirm_done,
            lambda: self._finish_confirm(False),
        )
        return bool(self._confirm_result)

    # ------------------------------------------------------------------
    # Key dispatch
    # ------------------------------------------------------------------

    def _coerce_key(self, key: Any) -> Any:
        if isinstance(key, Key):
            return key
        if isinstance(key, str):
            if key in (
                "up",
                "down",
                "left",
                "right",
                "tab",
                "shift_tab",
                "enter",
                "backspace",
                "esc",
                "ctrl_c",
            ):
                return Key(key)
            if key == " ":
                return Key("char", " ")
            if len(key) == 1:
                return Key("char", key)
            return Key("char", key[0])
        return key

    def handle_key(self, key: Any) -> None:
        key = self._coerce_key(key)
        was_modal = self.modal_active
        if self.busy:
            self._handle_busy_key(key)
            self._notify_change(plain_snapshot=True)
            return
        if self.keyboard_open:
            self._handle_keyboard_key(key)
        elif self.confirm_active:
            self._handle_confirm_key(key)
        elif self.selection_active:
            self._handle_selection_key(key)
        else:
            self._handle_prompt_key(key)
        if self.mode is RenderMode.PLAIN and (was_modal or self.modal_active):
            self._emit_plain_snapshot()

    def _handle_prompt_key(self, key: Any) -> None:
        name = getattr(key, "name", None)
        char = getattr(key, "char", None)
        if name == "enter":
            if self.buffer:
                self._submit_buffer()
            elif self.input_enabled:
                self.open_keyboard()
            return
        if name == "tab":
            if not self.buffer:
                if self.input_enabled:
                    self.open_keyboard()
            elif self._visible_suggestions():
                self._accept_suggestion()
            return
        if name == "shift_tab":
            return
        if name in ("up", "down"):
            direction = -1 if name == "up" else 1
            if not self._move_suggestion(direction):
                self._navigate_history(direction)
            return
        if name == "left":
            self._move_cursor(-1)
            return
        if name == "right":
            self._move_cursor(1)
            return
        if name == "backspace":
            self._delete_before_cursor()
            return
        if name == "esc":
            if self._visible_suggestions():
                self._suggestions_dismissed = True
                self.suggestions = []
                self.suggestion_index = 0
                self.command_matches = []
                self._mark_dirty()
            elif self.buffer:
                self._clear_buffer()
                self._mark_dirty()
            return
        if name == "ctrl_c":
            if self.buffer:
                self._clear_buffer()
                self._mark_dirty()
            else:
                self.print_transcript(self._t("hints.use_exit"))
            return
        if name == "char" and isinstance(char, str) and char:
            if char == " ":
                self._insert_space()
            elif _is_safe_char(char):
                self._insert_text(char)

    # ------------------------------------------------------------------
    # Transcript and command output
    # ------------------------------------------------------------------

    def print_transcript(self, text: Any) -> None:
        if text is None:
            return
        raw = str(text)
        if not raw:
            return
        for line in raw.splitlines() or [""]:
            cleaned = sanitize_untrusted(line, max_len=4096)
            self.console.print(Text(cleaned), markup=False)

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
        elif not isinstance(items, (list, tuple, Sequence)) or isinstance(
            items, Mapping
        ):
            items = [items]
        options = self._normalize_options(list(items))
        if not options:
            self.print_transcript(self._t("selection.empty"))
            self.selection_active = False
            self.selection_options = []
            self._mark_dirty()
            return []
        self._clear_buffer()
        self.selection_options = options
        self.selection_title = self._t("selection.title")
        self.selection_index = 0
        self.selection_window_start = 0
        self._resolve_text = None
        self._selection_result = None
        self._selection_done = False
        self.selection_active = True
        self._notify_change(plain_snapshot=True)
        return list(options)

    def show_help(self) -> None:
        lines: list[str] = [
            self._t("help.title"),
            self._t("help.open_keyboard"),
            self._t("help.keys_note"),
        ]
        state_keys = (
            ("normal", "hints.normal"),
            ("editing", "hints.editing"),
            ("selection", "hints.selection"),
            ("confirmation", "hints.confirmation"),
            ("keyboard", "hints.keyboard"),
            ("busy", "hints.busy"),
        )
        for state, hint_key in state_keys:
            lines.append(
                self._t(
                    "help.state_line",
                    state=self._t(f"help.states.{state}"),
                    keys=self._t(hint_key),
                )
            )
        lines.append(self._t("help.header_commands"))
        for command in self.commands:
            name = str(command.get("name", ""))
            aliases = [str(alias) for alias in (command.get("aliases") or []) if alias]
            label = self._command_label(command)
            usage_key = str(command.get("usage_key", ""))
            usage = self._t(usage_key) if usage_key else name
            if usage == usage_key:
                usage = name
            alias_text = ", ".join(aliases) if aliases else "-"
            lines.append(
                self._t(
                    "help.command_line",
                    name=name,
                    aliases=alias_text,
                    label=label,
                    usage=usage,
                )
            )
        language_code = str(getattr(self.translator, "language", "en"))
        language_name = self._t(f"languages.{language_code}")
        lines.append(
            self._t("language.current", language=language_name)
        )
        lines.append(self._t("help.notes.response"))
        lines.append(self._t("help.notes.commands"))
        lines.append(self._t("help.notes.confirm"))
        for line in lines:
            self.print_transcript(line)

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
        if not items:
            self.print_transcript(self._t("systems.empty"))
            return
        width, _height = self._geometry()
        self.print_transcript(self._t("systems.title"))
        header = " | ".join(
            [
                self._t("systems.header_name"),
                self._t("systems.header_folder"),
                self._t("systems.header_bios"),
            ]
        )
        self.print_transcript(truncate_cell(header, width))
        for item in items:
            if isinstance(item, str):
                name = item
                folder = item
                bios_text = self._t("systems.bios_no")
            else:
                name = _get_field(
                    item,
                    "display_name",
                    "label",
                    "name",
                    "id",
                    default="",
                )
                folder = _get_field(item, "folder", "id", "name", default="")
                bios_value = _get_field(
                    item,
                    "bios_required",
                    "bios",
                    default=False,
                )
                if isinstance(bios_value, str):
                    bios_text = sanitize_untrusted(bios_value, max_len=60)
                else:
                    bios_text = self._t(
                        "systems.bios_yes" if bool(bios_value) else "systems.bios_no"
                    )
            line = self._t(
                "systems.row",
                name=sanitize_untrusted(str(name or ""), max_len=120),
                folder=sanitize_untrusted(str(folder or ""), max_len=120),
                bios=bios_text,
            )
            self.print_transcript(truncate_cell(line, width))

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
        if not items:
            self.print_transcript(self._t("history.empty"))
            return
        width, _height = self._geometry()
        self.print_transcript(self._t("history.title"))
        recent = list(reversed(items))[:10]
        for record in recent:
            title = _get_field(record, "title", "name", default="")
            system = _get_field(record, "system", default="")
            size_bytes = _to_int(_get_field(record, "size_bytes", "size", default=None))
            size_text = (
                format_size_for(self.translator, size_bytes)
                if size_bytes is not None
                else self._t("history.size_unknown")
            )
            date = _get_field(
                record, "timestamp", "date", "created_at", default=""
            )
            date_text = (
                format_date(date, self.translator.language) if date else ""
            )
            path = _get_field(record, "path", "dest_dir", default="")
            line = self._t(
                "history.entry",
                title=sanitize_untrusted(str(title or ""), max_len=160),
                system=sanitize_untrusted(str(system or ""), max_len=60),
                size=size_text,
                date=sanitize_untrusted(str(date_text or ""), max_len=60),
                path=sanitize_untrusted(str(path or ""), max_len=240),
            )
            self.print_transcript(truncate_cell(line, width))

    def _print_paths_info(self, paths_info: Any, width: int) -> None:
        if not paths_info:
            return
        percent = _extract_percent(paths_info)
        if percent is not None:
            self.set_disk_usage(percent)

        def emit(entry: Any) -> None:
            if isinstance(entry, str):
                self.print_transcript(
                    truncate_cell(
                        self._t(
                            "space.configured_path",
                            path=sanitize_untrusted(entry, max_len=240),
                        ),
                        width,
                    )
                )
                return
            if not isinstance(entry, Mapping):
                configured = getattr(entry, "configured", None) or getattr(
                    entry, "configured_path", None
                )
                resolved = getattr(entry, "resolved", None) or getattr(
                    entry, "resolved_ancestor", None
                )
                if configured:
                    self.print_transcript(
                        truncate_cell(
                            self._t(
                                "space.configured_path",
                                path=sanitize_untrusted(str(configured), max_len=240),
                            ),
                            width,
                        )
                    )
                if resolved:
                    self.print_transcript(
                        truncate_cell(
                            self._t(
                                "space.resolved_ancestor",
                                path=sanitize_untrusted(str(resolved), max_len=240),
                            ),
                            width,
                        )
                    )
                return
            configured = (
                entry.get("configured")
                or entry.get("configured_path")
                or entry.get("path")
            )
            resolved = (
                entry.get("resolved")
                or entry.get("resolved_ancestor")
                or entry.get("ancestor")
            )
            if configured:
                self.print_transcript(
                    truncate_cell(
                        self._t(
                            "space.configured_path",
                            path=sanitize_untrusted(str(configured), max_len=240),
                        ),
                        width,
                    )
                )
            if resolved:
                self.print_transcript(
                    truncate_cell(
                        self._t(
                            "space.resolved_ancestor",
                            path=sanitize_untrusted(str(resolved), max_len=240),
                        ),
                        width,
                    )
                )

        if isinstance(paths_info, Mapping):
            for key in ("temp_dir", "roms_root"):
                if key in paths_info:
                    emit(paths_info[key])
            if "paths" in paths_info:
                for entry in paths_info.get("paths") or []:
                    emit(entry)
            for key in ("configured_path", "resolved_ancestor", "configured", "resolved"):
                if key in paths_info and not any(
                    k in paths_info for k in ("temp_dir", "roms_root", "paths")
                ):
                    if key in ("configured_path", "configured"):
                        emit({"configured": paths_info[key]})
                    else:
                        emit({"resolved": paths_info[key]})
        elif isinstance(paths_info, (list, tuple)):
            for entry in paths_info:
                emit(entry)
        else:
            emit(paths_info)

    def show_space(self, space_check: Any, paths_info: Any = None) -> None:
        width, _height = self._geometry()
        if space_check is None:
            self.print_transcript(self._t("space.empty"))
            if paths_info:
                self._print_paths_info(paths_info, width)
            return
        percent = _extract_percent(space_check)
        if percent is not None:
            self.set_disk_usage(percent)
        self.print_transcript(self._t("space.title"))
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
            self.print_transcript(
                self._t(
                    "space.summary",
                    free=format_size_for(self.translator, free),
                    required=format_size_for(self.translator, required),
                    reserve=format_size_for(self.translator, reserve),
                )
            )
        if ok is True:
            self.print_transcript(self._t("space.ok"))
        elif ok is False:
            self.print_transcript(
                self._t(
                    "space.insufficient",
                    missing=format_size_for(
                        self.translator,
                        missing if missing is not None else 0,
                    ),
                )
            )
        if not paths and not any(
            value is not None for value in (free, required, reserve, ok)
        ):
            self.print_transcript(self._t("space.empty"))
        for entry in paths:
            label = _get_field(entry, "label", default="")
            path = _get_field(entry, "path", default="")
            entry_free = _to_int(_get_field(entry, "free_bytes", default=None))
            entry_required = _to_int(
                _get_field(entry, "required_bytes", default=None)
            )
            entry_missing = _to_int(_get_field(entry, "missing_bytes", default=None))
            entry_ok = _get_field(entry, "ok", default=False)
            status = self._t(
                "space.status_ok" if entry_ok else "space.status_insufficient"
            )
            line = self._t(
                "space.row",
                label=sanitize_untrusted(str(label or ""), max_len=60),
                path=sanitize_untrusted(str(path or ""), max_len=240),
                free=format_size_for(self.translator, entry_free),
                required=format_size_for(self.translator, entry_required),
                missing=format_size_for(self.translator, entry_missing),
                status=status,
            )
            self.print_transcript(truncate_cell(line, width))
        if paths_info:
            self._print_paths_info(paths_info, width)

    def clear_view(self) -> None:
        if self.mode is RenderMode.LIVE:
            stream = getattr(self.console, "file", None)
            if stream is not None and hasattr(stream, "write"):
                try:
                    stream.write("\x1b[2J\x1b[H\x1b[3J")
                    flush = getattr(stream, "flush", None)
                    if callable(flush):
                        flush()
                except Exception:
                    pass
            self._mark_dirty()
            return
        width, _height = self._geometry()
        separator = "-" * max(1, min(width, 40))
        self.console.print(Text(separator), markup=False)

    def reset_session(self) -> None:
        if self.picker is not None:
            self.picker.close()
        self.confirm_active = False
        self.confirmation = None
        self.confirm_buffer = ""
        self.confirm_focus = 0
        self._confirm_result = None
        self._confirm_done = False
        self.selection_active = False
        self.selection_options = []
        self.selection_title = ""
        self.selection_index = 0
        self.selection_window_start = 0
        self._resolve_text = None
        self._selection_result = None
        self._selection_done = False
        self._clear_buffer()
        self.history = []
        self._reset_history_nav()
        self._notify_change(plain_snapshot=True)

    # ------------------------------------------------------------------
    # Rendering
    # ------------------------------------------------------------------

    def _make_line(
        self,
        parts: Iterable[tuple[str, str]],
        width: int,
    ) -> Text:
        line = Text(no_wrap=True, overflow="crop")
        used = 0
        limit = max(0, int(width))
        for raw_text, style in parts:
            if used >= limit:
                break
            text = str(raw_text).replace("\n", " ").replace("\r", " ")
            if not text:
                continue
            available = limit - used
            text_width = cell_len(text)
            if text_width <= available:
                piece = text
            else:
                piece = truncate_cell(text, available)
            if piece:
                line.append(piece, style=style or "")
                used += cell_len(piece)
            if text_width > available:
                break
        return line

    def _render_input_line(
        self,
        width: int,
        text: str,
        cursor: int,
        *,
        show_cursor: bool = True,
        style: str = "",
    ) -> Text:
        prefix = self._t("app.prompt")
        prefix = prefix.replace("\n", " ").replace("\r", " ")
        prefix_width = cell_len(prefix)
        if prefix_width >= width:
            prefix = truncate_cell(prefix, max(0, width - 1))
            prefix_width = cell_len(prefix)
        available = max(1, width - prefix_width)
        safe_text = "".join(ch for ch in str(text) if _is_safe_char(ch))
        try:
            cursor_index = int(cursor)
        except (TypeError, ValueError):
            cursor_index = len(safe_text)
        cursor_index = max(0, min(len(safe_text), cursor_index))
        clusters = _clusters(safe_text)
        cursor_cluster = len(clusters)
        for index, (start, end, _cluster_text, _cluster_width) in enumerate(clusters):
            if start <= cursor_index < end:
                cursor_cluster = index if cursor_index == start else index + 1
                break
        positions: list[tuple[int, int]] = []
        offset = 0
        for _start, _end, _cluster_text, cluster_width in clusters:
            positions.append((offset, offset + cluster_width))
            offset += cluster_width
        total_width = offset
        cursor_position = (
            positions[cursor_cluster][0]
            if cursor_cluster < len(clusters)
            else total_width
        )
        cursor_width = (
            clusters[cursor_cluster][3] if cursor_cluster < len(clusters) else 1
        )
        margin = 1 if available >= 4 else 0
        if (
            cursor_position + cursor_width <= available
            and (cursor_cluster < len(clusters) or total_width + 1 <= available)
        ):
            start_cell = 0
        else:
            start_cell = max(
                0, cursor_position + cursor_width + margin - available
            )
            if cursor_position < start_cell + margin:
                start_cell = max(0, cursor_position - margin)
        start_index = len(clusters)
        for index, (position_start, position_end) in enumerate(positions):
            if position_end <= start_cell:
                continue
            if position_start < start_cell < position_end:
                start_index = index + 1
            else:
                start_index = index
            break
        parts: list[tuple[str, str]] = [(prefix, "bold" if show_cursor else style)]
        used = 0
        for index in range(start_index, len(clusters)):
            _start, _end, cluster_text, cluster_width = clusters[index]
            if used + cluster_width > available:
                break
            cluster_style = style
            if show_cursor and index == cursor_cluster:
                cluster_style = "reverse"
            parts.append((cluster_text, cluster_style))
            used += cluster_width
        if (
            show_cursor
            and cursor_cluster == len(clusters)
            and used + 1 <= available
        ):
            parts.append((" ", "reverse"))
        return self._make_line(parts, width)

    def _render_suggestions_line(self, width: int) -> Text | None:
        items = self._visible_suggestions()
        if not items:
            return None
        displays: list[str] = []
        for item in items:
            insert = getattr(item, "insert", "")
            text = getattr(item, "text", insert)
            label = getattr(item, "label", "")
            if label and label != insert:
                display = f"{insert} ({label})"
            else:
                display = str(text or insert or "")
            displays.append(sanitize_untrusted(display, max_len=120))
        selected = max(0, min(self.suggestion_index, len(items) - 1))
        separator = "  "
        total = sum(cell_len(display) for display in displays) + len(separator) * (
            len(displays) - 1
        )
        if total <= width:
            parts: list[tuple[str, str]] = []
            for index, display in enumerate(displays):
                if index:
                    parts.append((separator, ""))
                parts.append(
                    (display, "reverse" if index == selected else "")
                )
            return self._make_line(parts, width)
        start = selected
        end = selected
        def window_width(left: int, right: int) -> int:
            total_width = 0
            for index in range(left, right + 1):
                total_width += cell_len(displays[index])
                if index < right:
                    total_width += len(separator)
            return total_width
        while start > 0:
            candidate = displays[start - 1]
            needed = cell_len(candidate) + len(separator)
            if window_width(start, end) + needed > width:
                break
            start -= 1
        while end + 1 < len(displays):
            candidate = displays[end + 1]
            needed = cell_len(candidate) + len(separator)
            if window_width(start, end) + needed > width:
                break
            end += 1
        parts = []
        for index in range(start, end + 1):
            if index > start:
                parts.append((separator, ""))
            display = displays[index]
            if cell_len(display) > width:
                display = truncate_cell(display, width)
            parts.append(
                (display, "reverse" if index == selected else "")
            )
        return self._make_line(parts, width)

    def _render_selection(
        self,
        width: int,
        max_lines: int,
        compact: bool,
    ) -> list[Text]:
        options = self.selection_options
        if not options:
            return [self._make_line([(self._t("selection.empty"), "")], width)]
        max_lines = max(1, max_lines)
        groups = {
            _selection_group_key(option)
            for option in options
            if _selection_group_key(option)
        }
        if len(groups) > 1:
            return self._render_grouped_selection(
                width, max_lines, compact, options
            )
        max_results = self._max_results()
        show_source = (not compact) and width >= 60
        show_region = width >= 48
        lines: list[Text] = []
        title = sanitize_untrusted(self.selection_title, max_len=200)
        show_title = max_lines >= 4
        header_needed = max_lines >= 2
        fixed = (1 if show_title else 0) + (1 if header_needed else 0)
        remaining = max(1, max_lines - fixed)
        if len(options) > 1:
            tentative_rows = max(1, min(max_results, max(1, remaining - 1)))
            if len(options) > tentative_rows and remaining >= 2:
                indicator_needed = True
                max_rows = max(1, min(max_results, max(1, remaining - 1)))
            else:
                indicator_needed = False
                max_rows = max(1, min(max_results, remaining))
        else:
            indicator_needed = False
            max_rows = max(1, min(max_results, remaining))
        max_rows = max(1, min(max_rows, len(options)))
        window_start = self.selection_window_start
        if self.selection_index < window_start:
            window_start = self.selection_index
        elif self.selection_index >= window_start + max_rows:
            window_start = self.selection_index - max_rows + 1
        window_start = max(0, min(window_start, max(0, len(options) - max_rows)))
        self.selection_window_start = window_start

        max_index = max(option.index for option in options)
        index_width = max(2, len(str(max_index)))
        size_width = 10
        region_width = 6 if show_region else 0
        source_width = min(14, max(8, width // 5)) if show_source else 0
        separators = 1 + (1 if show_region else 0) + 1 + (1 if show_source else 0)
        fixed_width = (
            index_width
            + size_width
            + region_width
            + source_width
            + separators
        )
        title_width = max(4, width - fixed_width)

        def build_row(
            index_text: str,
            title_text: str,
            region_text: str,
            size_text: str,
            source_text: str,
        ) -> str:
            cells = [fit_cell(index_text, index_width)]
            cells.append(fit_cell(title_text, title_width))
            if show_region:
                cells.append(fit_cell(region_text, region_width))
            cells.append(fit_cell(size_text, size_width))
            if show_source:
                cells.append(fit_cell(source_text, source_width))
            return " ".join(cells)

        if show_title:
            lines.append(
                self._make_line(
                    [(truncate_cell(title, width), "bold")],
                    width,
                )
            )
        if header_needed:
            header = build_row(
                self._t("selection.headers.index"),
                self._t("selection.headers.title"),
                self._t("selection.headers.region"),
                self._t("selection.headers.size"),
                self._t("selection.headers.source"),
            )
            lines.append(self._make_line([(header, "bold")], width))
        visible = options[window_start : window_start + max_rows]
        for offset, option in enumerate(visible):
            position = window_start + offset
            size_text = (
                format_size_for(self.translator, option.size_bytes)
                if option.size_bytes is not None
                else self._t("history.size_unknown")
            )
            title_text = sanitize_untrusted(option.title, max_len=200)
            if _is_verified_option(option):
                badge = sanitize_untrusted(
                    self._t("canvas.dat.badge"), max_len=60
                )
                if badge:
                    title_text = f"{badge} · {title_text}" if title_text else badge
            row = build_row(
                str(option.index),
                title_text,
                sanitize_untrusted(option.region, max_len=40),
                size_text,
                sanitize_untrusted(option.source, max_len=160),
            )
            style = "reverse" if position == self.selection_index else ""
            lines.append(self._make_line([(row, style)], width))
        if indicator_needed and len(lines) < max_lines:
            indicator = self._t(
                "selection.page_indicator",
                pos=self.selection_index + 1,
                total=len(options),
            )
            lines.append(self._make_line([(indicator, "dim")], width))
        return lines[:max_lines]

    def _render_grouped_selection(
        self,
        width: int,
        max_lines: int,
        compact: bool,
        options: list[Option],
    ) -> list[Text]:
        counts: dict[str, int] = {}
        for option in options:
            key = _selection_group_key(option)
            if key:
                counts[key] = counts.get(key, 0) + 1
        entries: list[tuple[str, Any, Any]] = []
        last_group: str | None = None
        for position, option in enumerate(options):
            key = _selection_group_key(option)
            if key and key != last_group:
                entries.append(("header", key, counts.get(key, 0)))
                last_group = key
            entries.append(("option", position, option))
        selected_index = max(
            0, min(len(options) - 1, int(self.selection_index))
        )
        selected_entry = next(
            (
                entry_index
                for entry_index, entry in enumerate(entries)
                if entry[0] == "option" and entry[1] == selected_index
            ),
            0,
        )
        lines: list[Text] = []
        title = sanitize_untrusted(self.selection_title, max_len=200)
        if max_lines >= 3 and title:
            lines.append(
                self._make_line(
                    [(truncate_cell(title, width), "bold")],
                    width,
                )
            )
        budget = max(1, max_lines - len(lines))
        indicator_needed = len(entries) > budget
        capacity = budget - (1 if indicator_needed and budget >= 2 else 0)
        capacity = max(1, capacity)
        start = 0
        if selected_entry >= capacity:
            start = selected_entry - capacity + 1
        start = max(0, min(start, max(0, len(entries) - capacity)))
        visible_entries = entries[start : start + capacity]
        first_visible_option = next(
            (entry[1] for entry in visible_entries if entry[0] == "option"),
            selected_index,
        )
        self.selection_window_start = int(first_visible_option)

        show_source = (not compact) and width >= 60
        show_region = width >= 48
        max_index = max(option.index for option in options)
        index_width = max(2, len(str(max_index)))
        size_width = 10
        region_width = 6 if show_region else 0
        source_width = min(14, max(8, width // 5)) if show_source else 0
        separators = 1 + (1 if show_region else 0) + 1 + (1 if show_source else 0)
        fixed_width = (
            index_width
            + size_width
            + region_width
            + source_width
            + separators
        )
        title_width = max(4, width - fixed_width)

        def build_row(option: Option) -> str:
            size_text = (
                format_size_for(self.translator, option.size_bytes)
                if option.size_bytes is not None
                else self._t("history.size_unknown")
            )
            title_text = sanitize_untrusted(option.title, max_len=200)
            if _is_verified_option(option):
                badge = sanitize_untrusted(
                    self._t("canvas.dat.badge"), max_len=60
                )
                if badge:
                    title_text = f"{badge} · {title_text}" if title_text else badge
            cells = [fit_cell(str(option.index), index_width)]
            cells.append(fit_cell(title_text, title_width))
            if show_region:
                cells.append(
                    fit_cell(
                        sanitize_untrusted(option.region, max_len=40),
                        region_width,
                    )
                )
            cells.append(fit_cell(size_text, size_width))
            if show_source:
                cells.append(
                    fit_cell(
                        sanitize_untrusted(option.source, max_len=160),
                        source_width,
                    )
                )
            return " ".join(cells)

        for kind, value, item in visible_entries:
            if kind == "header":
                header = sanitize_untrusted(
                    self._t(
                        "selection.group_header",
                        system=_selection_group_label(str(value)),
                        count=item,
                    ),
                    max_len=200,
                )
                lines.append(
                    self._make_line(
                        [(truncate_cell(header, width), "bold")],
                        width,
                    )
                )
                continue
            option = item
            position = int(value)
            row = build_row(option)
            style = "reverse" if position == selected_index else ""
            lines.append(self._make_line([(row, style)], width))
        if indicator_needed and len(lines) < max_lines:
            indicator = self._t(
                "selection.page_indicator",
                pos=selected_index + 1,
                total=len(options),
            )
            lines.append(self._make_line([(indicator, "dim")], width))
        return lines[:max_lines]

    def _render_confirm_buttons(self, width: int) -> Text:
        labels = [self._t("confirm.confirm"), self._t("confirm.cancel")]
        parts: list[tuple[str, str]] = []
        for index, label in enumerate(labels):
            if index:
                parts.append(("  ", ""))
            if index == self.confirm_focus:
                parts.append((f"[{label}]", "reverse bold"))
            else:
                parts.append((f" {label} ", ""))
        return self._make_line(parts, width)

    def _space_summary(self, space: Any) -> dict[str, int | None]:
        return {
            "free_bytes": _to_int(_get_field(space, "free_bytes", default=None)),
            "required_bytes": _to_int(
                _get_field(space, "required_bytes", default=None)
            ),
            "missing_bytes": _to_int(
                _get_field(space, "missing_bytes", default=None)
            ),
            "reserve_bytes": _to_int(
                _get_field(space, "reserve_bytes", default=None)
            ),
            "download_bytes": _to_int(
                _get_field(space, "download_bytes", default=None)
            ),
            "extract_bytes": _to_int(
                _get_field(space, "extract_bytes", default=None)
            ),
        }

    def _render_confirmation(
        self,
        width: int,
        max_lines: int,
    ) -> list[Text]:
        details = self.confirmation
        if details is None:
            return []
        max_lines = max(1, max_lines)
        title_value = sanitize_untrusted(
            details.title or details.filename or self._t("confirm.title"),
            max_len=1000,
        )
        title_label = self._t("confirm.labels.title")
        title_raw_lines = wrap_cell(f"{title_label}: {title_value}", width)
        title_lines = [
            self._make_line([(line, "bold")], width)
            for line in title_raw_lines
        ]
        button_line = self._render_confirm_buttons(width)
        labels = {
            "title": self._t("confirm.labels.title"),
            "filename": self._t("confirm.labels.filename"),
            "system": self._t("confirm.labels.system"),
            "region": self._t("confirm.labels.region"),
            "size": self._t("confirm.labels.size"),
            "source": self._t("confirm.labels.source"),
            "destination": self._t("confirm.labels.destination"),
            "free_space": self._t("confirm.labels.free_space"),
            "remaining": self._t("confirm.labels.remaining"),
            "warnings": self._t("confirm.labels.warnings"),
        }
        entries: list[tuple[int, int, str]] = []

        def add_detail(order: int, priority: int, key: str, value: str) -> None:
            if not value:
                return
            text = f"{labels[key]}: {value}"
            entries.append((order, priority, truncate_cell(text, width)))

        add_detail(
            0,
            1,
            "system",
            sanitize_untrusted(str(details.system), max_len=120)
            if details.system
            else "",
        )
        add_detail(
            1,
            2,
            "filename",
            sanitize_untrusted(str(details.filename), max_len=200)
            if details.filename
            else "",
        )
        add_detail(
            2,
            2,
            "region",
            sanitize_untrusted(str(details.region), max_len=80)
            if details.region
            else "",
        )
        size_bytes = _to_int(details.size_bytes)
        size_text = (
            format_size_for(self.translator, size_bytes)
            if size_bytes is not None
            else self._t("history.size_unknown")
        )
        add_detail(3, 1, "size", size_text)
        add_detail(
            4,
            2,
            "source",
            sanitize_untrusted(str(details.source), max_len=500)
            if details.source
            else "",
        )
        add_detail(
            5,
            1,
            "destination",
            sanitize_untrusted(str(details.dest_dir), max_len=500)
            if details.dest_dir
            else "",
        )
        space_values = self._space_summary(details.space)
        free_bytes = space_values.get("free_bytes")
        if free_bytes is not None:
            add_detail(
                6, 1, "free_space", format_size_for(self.translator, free_bytes)
            )
            consumed = size_bytes
            if consumed is None:
                consumed = space_values.get("download_bytes")
            if consumed is None:
                consumed = 0
            remaining = max(0, free_bytes - consumed)
            add_detail(
                7, 2, "remaining", format_size_for(self.translator, remaining)
            )

        warnings = self._confirmation_warnings(details)
        warning_lines: list[Text] = []
        if warnings:
            warning_lines.append(
                self._make_line(
                    [(truncate_cell(f"{labels['warnings']}:", width), "yellow")],
                    width,
                )
            )
            for warning in warnings:
                for wrapped in wrap_cell(f"! {warning}", width):
                    warning_lines.append(
                        self._make_line([(wrapped, "yellow")], width)
                    )

        lines: list[Text] = list(title_lines)
        if len(lines) + 1 > max_lines:
            # The full wrapped title has priority over every other row.
            if max_lines > len(lines):
                lines.append(button_line)
            return lines[:max_lines] if max_lines >= len(title_lines) else lines
        available_slots = max(0, max_lines - len(lines) - 1)
        chosen_warnings = warning_lines[:available_slots]
        available_slots -= len(chosen_warnings)
        selected_details: list[tuple[int, Text]] = []
        for order, _priority, text in sorted(
            entries, key=lambda entry: (entry[1], entry[0])
        ):
            if available_slots <= 0:
                break
            selected_details.append(
                (order, self._make_line([(text, "")], width))
            )
            available_slots -= 1
        selected_details.sort(key=lambda pair: pair[0])
        lines.extend(text for _order, text in selected_details)
        lines.extend(chosen_warnings)
        lines.append(button_line)
        return lines[:max_lines]

    def _style_picker_line(self, line: str, width: int) -> Text:
        text = str(line)
        parts: list[tuple[str, str]] = []
        if text.startswith("> "):
            parts.append((text, "reverse"))
        else:
            index = 0
            while index < len(text):
                start = text.find("[", index)
                if start == -1:
                    parts.append((text[index:], ""))
                    break
                end = text.find("]", start + 1)
                if end == -1:
                    parts.append((text[index:], ""))
                    break
                if start > index:
                    parts.append((text[index:start], ""))
                parts.append((text[start : end + 1], "reverse"))
                index = end + 1
        return self._make_line(parts, width)

    def _hint_text(self, compact: bool) -> str:
        if self.busy:
            return self._t("hints.busy")
        if self.keyboard_open:
            if compact:
                return self._t("hints.compact_keyboard")
            return self._t("keyboard.help")
        if self.confirm_active:
            if compact:
                return self._t("hints.compact_confirmation")
            return self._t("hints.confirmation")
        if self.selection_active:
            return self._t("hints.selection")
        if self.buffer:
            if compact:
                return self._t("hints.compact_editing")
            return self._t("hints.editing")
        if compact:
            return self._t("hints.compact_normal")
        return self._t("hints.normal")

    def _wrap_hint(self, hint: str, width: int, compact: bool) -> list[str]:
        if cell_len(hint) <= width:
            return [hint]
        if compact:
            return [truncate_cell(hint, width)]
        segments = [segment for segment in hint.split("  ") if segment]
        if not segments:
            return [truncate_cell(hint, width)]
        lines: list[str] = []
        current = ""
        for segment in segments:
            if cell_len(segment) > width:
                segment = truncate_cell(segment, width)
            if not current:
                current = segment
                continue
            candidate = f"{current}  {segment}"
            if cell_len(candidate) <= width:
                current = candidate
            else:
                lines.append(current)
                current = segment
        if current:
            lines.append(current)
        if len(lines) > 2:
            head = lines[:1]
            tail = "  ".join(lines[1:])
            head.append(truncate_cell(tail, width))
            lines = head
        return lines or [truncate_cell(hint, width)]

    def _help_lines_for_geometry(self) -> list[Text]:
        width, height = self._geometry()
        compact = width < 60 or height < 20
        return self._help_lines(width, compact)

    def _help_lines(self, width: int, compact: bool) -> list[Text]:
        lines: list[Text] = []
        percent = self.disk_usage_percent
        if percent is not None and percent > 90.0:
            warning = self._t(
                "warnings.disk_usage",
                percent=self._format_percent(percent),
            )
            lines.append(
                self._make_line(
                    [(truncate_cell(warning, width), "yellow")],
                    width,
                )
            )
        hint = self._hint_text(compact)
        for hint_line in self._wrap_hint(hint, width, compact):
            lines.append(
                self._make_line([(hint_line, "dim")], width)
            )
        return lines

    def render_snapshot(self) -> Any:
        width, height = self._geometry()
        compact = width < 60 or height < 20
        help_lines = self._help_lines(width, compact)
        max_help = max(1, height - 1)
        if len(help_lines) > max_help:
            help_lines = help_lines[:max_help]
        if self.busy:
            progress_text = self._format_progress_value(
                self.busy_activity, self.busy_progress
            )
            progress_line = self._make_line(
                [(truncate_cell(progress_text, width), "bold")],
                width,
            )
            input_line = self._render_input_line(
                width,
                self.buffer,
                self.cursor,
                show_cursor=False,
                style="dim",
            )
            lines = [progress_line, input_line] + help_lines
            if len(lines) > height:
                lines = lines[:height]
            return Group(*lines)
        if self.keyboard_open:
            input_line = self._render_input_line(width, self.buffer, self.cursor)
            max_grid = max(1, height - 1 - len(help_lines))
            grid_lines: list[Text] = []
            upper = max(1, min(5, max_grid))
            for candidate in range(upper, 0, -1):
                raw = self.picker.render_grid(width, candidate)
                if len(raw) <= max_grid:
                    grid_lines = [
                        self._style_picker_line(line, width) for line in raw
                    ]
                    break
            if not grid_lines:
                raw = self.picker.render_grid(width, 1)
                grid_lines = [
                    self._style_picker_line(line, width)
                    for line in raw[:max_grid]
                ]
            lines = [input_line] + grid_lines + help_lines
            if len(lines) > height:
                allowed_grid = max(0, height - 1 - len(help_lines))
                lines = [input_line] + grid_lines[:allowed_grid] + help_lines
            return Group(*lines[:height])
        if self.confirm_active:
            input_line = self._render_input_line(
                width,
                self.confirm_buffer,
                len(self.confirm_buffer),
            )
            max_content = max(1, height - 1 - len(help_lines))
            content = self._render_confirmation(width, max_content)
            lines = content + [input_line] + help_lines
            if len(lines) > height:
                lines = lines[:height]
            return Group(*lines)
        suggestions_line = self._render_suggestions_line(width)
        remaining_for_table = (
            height
            - 1
            - len(help_lines)
            - (1 if suggestions_line is not None else 0)
        )
        table_lines: list[Text] = []
        if self.selection_active and remaining_for_table > 0:
            table_lines = self._render_selection(
                width,
                remaining_for_table,
                compact,
            )
        input_line = self._render_input_line(width, self.buffer, self.cursor)
        lines: list[Text] = []
        lines.extend(table_lines)
        if suggestions_line is not None:
            lines.append(suggestions_line)
        lines.append(input_line)
        lines.extend(help_lines)
        if len(lines) > height:
            lines = lines[:height]
        return Group(*lines)


__all__ = [
    "ConfirmationDetails",
    "Option",
    "RenderMode",
    "TerminalUI",
    "fit_cell",
    "make_option",
    "normalize_confirmation",
    "option_from",
    "truncate_cell",
    "wrap_cell",
]
