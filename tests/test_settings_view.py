"""Tests for the canvas settings screen, its dropdown and its confirmation."""

from __future__ import annotations

import json
from collections import deque
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from core.settings import SettingsError, SettingsReadOnlyError
from i18n import Translator
from ui.canvas import Canvas
from ui.input import Key
from ui.sdl_ui import SdlUI
from ui.sdl_views import home_actions, render_ui
from ui.settings_view import (
    SETTINGS_PANEL,
    SETTINGS_ROW_H,
    SETTINGS_ROWS_TOP,
    SETTINGS_VISIBLE_ROWS,
)
from ui.theme import THEME_LABELS, THEME_NAMES, get_theme

ROOT = Path(__file__).resolve().parent.parent
KEYWORDS = json.loads((ROOT / "data" / "keywords.json").read_text(encoding="utf-8"))
COMMANDS = json.loads((ROOT / "data" / "commands.json").read_text(encoding="utf-8"))[
    "commands"
]

SETTINGS_ROWS = (
    ("language", "choice"),
    ("theme", "choice"),
    ("max_results", "stepper"),
    ("region", "choice"),
    ("predictor", "toggle"),
    ("dats", "toggle"),
    ("large_file_mb", "choice"),
    ("restore_defaults", "action"),
)

LONG_ROWS = (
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
)

CHOICES = {
    "language": [("auto", "Auto"), ("en", "English"), ("es", "Spanish")],
    "theme": [(name, THEME_LABELS[name]) for name in THEME_NAMES],
    "max_results": [(value, str(value)) for value in range(1, 9)],
    "region": [("USA", "USA"), ("Europe", "Europe"), ("Japan", "Japan")],
    "large_file_mb": [(128, "128 MB"), (256, "256 MB"), (512, "512 MB")],
    "idle_timeout": [(0, "Never"), (300, "5 min")],
}

VALUES = {
    "language": "en",
    "theme": "cyberpunk",
    "max_results": 6,
    "region": "USA",
    "predictor": True,
    "dats": False,
    "large_file_mb": 512,
    "show_battery": False,
    "show_clock": False,
    "idle_timeout": 300,
}


class FakeController:
    """Controller that records calls and returns fixed rows, values and choices."""

    def __init__(
        self,
        *,
        rows: Any = SETTINGS_ROWS,
        read_only: bool = False,
        save_error: bool = False,
        flush_error: bool = False,
    ) -> None:
        self._rows = list(rows)
        self.values = dict(VALUES)
        self.calls: list[tuple] = []
        self.flush_calls = 0
        self.read_only = read_only
        self.save_error = save_error
        self.flush_error = flush_error

    def rows(self) -> list[tuple[str, str]]:
        return list(self._rows)

    def get(self, key: str) -> Any:
        return self.values.get(key)

    def choices(self, key: str) -> list[tuple[Any, str]]:
        return list(CHOICES.get(key, []))

    def set(self, key: str, value: Any) -> None:
        self.calls.append(("set", key, value))
        self.values[key] = value
        if self.read_only:
            return
        if self.save_error:
            raise SettingsError("could not save settings.json")

    def perform(self, action: str) -> None:
        self.calls.append(("perform", action))
        if self.read_only:
            raise SettingsReadOnlyError("read-only mode")

    def flush(self) -> None:
        self.flush_calls += 1
        if self.flush_error:
            raise SettingsError("could not save settings.json")


class FakeBackend:
    def __init__(self, actions: Any = ()) -> None:
        self.queue = deque(actions)
        self.presented = 0
        self.closed = False

    def present(self, canvas: Any) -> None:
        self.presented += 1

    def poll_events(self, timeout_ms: int = 0) -> list[str]:
        return [self.queue.popleft()] if self.queue else []

    def start_input(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True


class RecordingCanvas(Canvas):
    """Canvas that records the text and rectangle calls of one frame."""

    def __init__(self, width: int, height: int) -> None:
        super().__init__(width, height)
        self.texts: list[tuple[int, int, str, tuple, str]] = []
        self.rects: list[tuple[int, int, int, int, tuple]] = []

    def draw_text(self, x, y, text, color, font="normal", tracking=0):
        self.texts.append((int(x), int(y), str(text), tuple(color), str(font)))
        return super().draw_text(x, y, text, color, font, tracking)

    def fill_rect(self, x, y, w, h, color):
        self.rects.append((int(x), int(y), int(w), int(h), tuple(color)))
        return super().fill_rect(x, y, w, h, color)


def make_cfg():
    return SimpleNamespace(
        ui=SimpleNamespace(
            language="en",
            max_results=6,
            large_file_mb=512,
            color="auto",
            preferred_regions=("USA", "Europe", "Japan"),
        ),
        input=SimpleNamespace(predictor=True, max_suggestions=4),
        paths=SimpleNamespace(
            roms_root="/userdata/roms",
            state_dir="/userdata/system/knulli-rom-agent",
        ),
    )


def make_ui(*, lang: str = "en", controller: Any = None, actions: Any = ()) -> SdlUI:
    translator = Translator(lang, keywords=KEYWORDS)
    ui = SdlUI(
        translator,
        make_cfg(),
        keywords=KEYWORDS,
        commands=COMMANDS,
        backend=FakeBackend(actions),
        clock=lambda: 10.0,
        settings_controller=controller,
    )
    ui.canvas = RecordingCanvas(ui.width, ui.height)
    return ui


def render(ui: SdlUI) -> list[str]:
    ui.canvas.texts.clear()
    ui.canvas.rects.clear()
    render_ui(ui.canvas, ui, now=10.0)
    return [item[2] for item in ui.canvas.texts]


def focus_row(ui: SdlUI, index: int) -> None:
    while ui.settings_index < index:
        ui.handle_action("down")
    while ui.settings_index > index:
        ui.handle_action("up")


def test_settings_screen_renders_every_row_and_marks_the_focused_row() -> None:
    controller = FakeController()
    ui = make_ui(controller=controller)
    assert ui.open_settings() is True
    assert ui.settings_open is True
    assert ui.modal_active is True
    focus_row(ui, 2)

    texts = render(ui)
    theme = get_theme(ui.theme_name)
    assert ui.translator.t("settings.title") in texts
    for key, _kind in controller.rows():
        assert ui.translator.t(f"settings.{key}") in texts
    assert "English" in texts
    assert ui.translator.t("settings.on") in texts
    assert ui.translator.t("settings.off") in texts

    focused_label = ui.translator.t("settings.max_results")
    focused = [item for item in ui.canvas.texts if item[2] == focused_label]
    assert len(focused) == 1
    assert focused[0][4] == "bold"
    assert focused[0][3] == theme.text

    plain_label = ui.translator.t("settings.language")
    plain = [item for item in ui.canvas.texts if item[2] == plain_label]
    assert len(plain) == 1
    assert plain[0][4] == "normal"
    assert plain[0][3] == theme.row_text

    bars = [
        rect
        for rect in ui.canvas.rects
        if rect[2] == 3 and rect[3] == SETTINGS_ROW_H and rect[4] == theme.cyan
    ]
    assert len(bars) == 1
    assert bars[0][1] == SETTINGS_ROWS_TOP + 2 * SETTINGS_ROW_H
    assert SETTINGS_PANEL == (14, 78, 612, 344)
    assert SETTINGS_VISIBLE_ROWS == 8


def test_settings_left_right_change_choice_stepper_and_toggle() -> None:
    controller = FakeController()
    ui = make_ui(controller=controller)
    ui.open_settings()

    # A choice cycles with wrap.
    ui.handle_action("left")
    assert controller.calls[-1] == ("set", "language", "auto")
    ui.handle_action("left")
    assert controller.calls[-1] == ("set", "language", "es")
    ui.handle_action("right")
    assert controller.calls[-1] == ("set", "language", "auto")

    # A stepper steps and clamps at both ends.
    focus_row(ui, 2)
    ui.handle_action("right")
    assert controller.calls[-1] == ("set", "max_results", 7)
    ui.handle_action("right")
    assert controller.calls[-1] == ("set", "max_results", 8)
    ui.handle_action("right")
    assert controller.calls[-1] == ("set", "max_results", 8)
    for _ in range(9):
        ui.handle_action("left")
    assert controller.calls[-1] == ("set", "max_results", 1)
    ui.handle_action("left")
    assert controller.calls[-1] == ("set", "max_results", 1)

    # A toggle flips.
    focus_row(ui, 4)
    ui.handle_action("right")
    assert controller.calls[-1] == ("set", "predictor", False)
    ui.handle_action("left")
    assert controller.calls[-1] == ("set", "predictor", True)

    # An action row ignores left and right.
    focus_row(ui, 7)
    before = len(controller.calls)
    ui.handle_action("left")
    ui.handle_action("right")
    assert len(controller.calls) == before
    assert ui.settings_index == 7


def test_settings_a_opens_dropdown_and_selects_the_highlighted_value() -> None:
    controller = FakeController()
    ui = make_ui(controller=controller)
    ui.open_settings()

    ui.handle_action("east")
    assert ui.settings_dropdown is not None
    assert ui.settings_dropdown["key"] == "language"
    assert ui.settings_dropdown["index"] == 1
    assert ui.settings_dropdown["choices"] == controller.choices("language")
    texts = render(ui)
    for _value, label in controller.choices("language"):
        assert label in texts

    ui.handle_action("down")
    assert ui.settings_dropdown["index"] == 2
    ui.handle_action("east")
    assert ui.settings_dropdown is None
    assert controller.calls[-1] == ("set", "language", "es")
    assert controller.get("language") == "es"
    assert ui.settings_open is True

    # A on a toggle flips it, and left/right in the dropdown wrap.
    focus_row(ui, 4)
    ui.handle_action("east")
    assert controller.calls[-1] == ("set", "predictor", False)
    focus_row(ui, 1)
    ui.handle_action("east")
    assert ui.settings_dropdown["index"] == 0
    ui.handle_action("left")
    assert ui.settings_dropdown["index"] == len(THEME_NAMES) - 1
    ui.handle_action("south")
    assert ui.settings_dropdown is None
    assert ui.settings_open is True


def test_settings_b_closes_the_dropdown_first_then_the_screen() -> None:
    controller = FakeController()
    ui = make_ui(controller=controller)
    ui.open_settings()
    ui.handle_action("east")
    assert ui.settings_dropdown is not None

    ui.handle_action("south")
    assert ui.settings_dropdown is None
    assert ui.settings_open is True
    assert controller.calls == []

    ui.handle_action("south")
    assert ui.settings_open is False
    assert ui.modal_active is False


def test_settings_action_row_opens_confirmation_with_cancel_focused() -> None:
    controller = FakeController()
    ui = make_ui(controller=controller)
    ui.open_settings()
    focus_row(ui, 7)

    ui.handle_action("east")
    assert ui.settings_confirm is not None
    assert ui.settings_confirm["action"] == "restore_defaults"
    assert ui.settings_confirm["index"] == 0
    texts = render(ui)
    assert ui.translator.t("settings.confirm_restore") in texts
    assert ui.translator.t("settings.confirm_cancel") in texts
    assert ui.translator.t("settings.confirm_ok") in texts

    ui.handle_action("east")
    assert ui.settings_confirm is None
    assert controller.calls == []
    assert ui.settings_open is True


def test_settings_confirmation_confirm_calls_perform() -> None:
    controller = FakeController()
    ui = make_ui(controller=controller)
    ui.open_settings()
    focus_row(ui, 7)
    ui.handle_action("east")

    ui.handle_action("right")
    assert ui.settings_confirm["index"] == 1
    ui.handle_action("east")
    assert ui.settings_confirm is None
    assert controller.calls == [("perform", "restore_defaults")]
    assert ui.settings_status == "settings.done_restore"
    assert ui.settings_status_kind == "ok"
    assert ui.translator.t("settings.done_restore") in render(ui)

    # B cancels without performing.
    ui.handle_action("east")
    assert ui.settings_confirm is not None
    ui.handle_action("south")
    assert ui.settings_confirm is None
    assert controller.calls == [("perform", "restore_defaults")]


def test_settings_page_keys_move_eight_rows() -> None:
    controller = FakeController(rows=LONG_ROWS)
    ui = make_ui(controller=controller)
    ui.open_settings()
    assert len(ui.settings_rows) == 16
    assert ui.settings_index == 0

    ui.handle_action("next_view")
    assert ui.settings_index == 8
    ui.handle_action("next_view")
    assert ui.settings_index == 15
    ui.handle_action("prev_view")
    assert ui.settings_index == 7
    ui.handle_action("prev_view")
    assert ui.settings_index == 0

    ui.handle_action("next_view")
    render(ui)
    assert ui.settings_scroll == 8
    ui.handle_action("prev_view")
    render(ui)
    assert ui.settings_scroll == 0

    # The physical keyboard page keys reach the same handlers.
    ui.handle_key(Key("page_down"))
    assert ui.settings_index == 8
    ui.handle_key(Key("page_up"))
    assert ui.settings_index == 0


def test_settings_status_line_shows_a_save_error() -> None:
    controller = FakeController(save_error=True)
    ui = make_ui(controller=controller)
    ui.open_settings()

    ui.handle_action("right")
    assert controller.calls == [("set", "language", "es")]
    assert ui.settings_status == "settings.status_save_error"
    assert ui.settings_status_kind == "error"
    assert controller.get("language") == "es"
    texts = render(ui)
    assert ui.translator.t("settings.status_save_error") in texts
    assert ui.settings_open is True


def test_settings_read_only_status_is_shown_on_open() -> None:
    controller = FakeController(read_only=True)
    ui = make_ui(controller=controller)
    assert ui.open_settings() is True
    assert ui.settings_status == "settings.status_read_only"
    assert ui.settings_status_kind == "ok"
    texts = render(ui)
    assert texts.count(ui.translator.t("settings.status_read_only")) == 1


def test_settings_read_only_status_is_shown_once() -> None:
    controller = FakeController(read_only=True)
    ui = make_ui(controller=controller)
    ui.open_settings()

    ui.handle_action("right")
    ui.handle_action("right")
    assert ui.settings_status == "settings.status_read_only"
    assert ui.settings_status_kind == "ok"
    assert controller.get("language") == "auto"
    message = ui.translator.t("settings.status_read_only")
    saved = ui.translator.t("settings.status_saved")
    texts = render(ui)
    assert texts.count(message) == 1
    assert saved not in texts

    # A refused action shows the read-only action status once.
    focus_row(ui, 7)
    ui.handle_action("east")
    ui.handle_action("right")
    ui.handle_action("east")
    assert controller.calls[-1] == ("perform", "restore_defaults")
    assert ui.settings_status == "settings.status_read_only_action"
    assert ui.settings_status_kind == "error"
    action_message = ui.translator.t("settings.status_read_only_action")
    texts = render(ui)
    assert texts.count(action_message) == 1
    assert saved not in texts


def test_settings_close_retries_a_pending_save() -> None:
    controller = FakeController(save_error=True)
    ui = make_ui(controller=controller)
    ui.open_settings()
    ui.handle_action("right")
    assert ui.settings_status == "settings.status_save_error"
    assert controller.flush_calls == 0

    ui.handle_action("south")
    assert ui.settings_open is False
    assert controller.flush_calls == 1


def test_settings_close_reports_a_failed_pending_save() -> None:
    controller = FakeController(save_error=True, flush_error=True)
    ui = make_ui(controller=controller)
    ui.open_settings()
    ui.handle_action("right")
    assert ui.settings_status == "settings.status_save_error"
    assert controller.flush_calls == 0

    ui.close_settings()
    assert ui.settings_open is False
    assert controller.flush_calls == 1
    message = ui.translator.t("settings.status_save_error")
    assert ("agent", message) in ui.transcript


def test_home_has_four_actions_with_a_controller_and_three_without() -> None:
    plain = make_ui()
    assert [key for key, _label in home_actions(plain)] == [
        "search",
        "history",
        "exit",
    ]
    assert plain.translator.t("canvas.home.settings") not in render(plain)

    ui = make_ui(controller=FakeController())
    assert [key for key, _label in home_actions(ui)] == [
        "search",
        "history",
        "exit",
        "settings",
    ]
    texts = render(ui)
    assert ui.translator.t("canvas.home.settings") in texts
    assert ui.canvas.text_width(ui.translator.t("canvas.home.settings"), "normal") <= 123

    ui.home_focus = "exit"
    ui.handle_action("right")
    assert ui.home_focus == "settings"
    ui.handle_action("right")
    assert ui.home_focus == "settings"
    ui.handle_action("left")
    assert ui.home_focus == "exit"
    ui.handle_action("right")
    ui.handle_action("east")
    assert ui.settings_open is True


def test_settings_is_closed_by_quit_and_cannot_open_while_busy() -> None:
    ui = make_ui(controller=FakeController())
    assert ui.open_settings() is True
    ui.handle_action("quit")
    assert ui.settings_open is False
    assert ui.modal_active is False
    assert ui._quit_requested is True

    ui.open_settings()
    assert ui.settings_open is True
    ui.set_busy("busy.working")
    assert ui.settings_open is False
    assert ui.open_settings() is False
    ui.clear_busy()
    assert ui.open_settings() is True

    # Without a controller the screen never opens.
    plain = make_ui()
    assert plain.open_settings() is False
    assert plain.settings_open is False


def test_settings_screen_renders_in_every_theme_without_error() -> None:
    controller = FakeController()
    for name in THEME_NAMES:
        ui = make_ui(controller=controller)
        ui.set_theme(name)
        assert ui.theme_name == name
        ui.open_settings()
        texts = render(ui)
        assert ui.translator.t("settings.title") in texts

        ui.handle_action("east")
        assert ui.settings_dropdown is not None
        assert ui.translator.t("settings.language") in render(ui)

        ui.handle_action("south")
        focus_row(ui, 7)
        ui.handle_action("east")
        assert ui.settings_confirm is not None
        assert ui.translator.t("settings.confirm_restore") in render(ui)
        ui.close_settings()
        assert ui.settings_open is False
