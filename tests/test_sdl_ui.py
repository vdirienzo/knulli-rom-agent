"""Tests for the SDL2 canvas interface, its input mapping and renderer."""

from __future__ import annotations

import json
import logging
import sys
import threading
import time
from collections import deque
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import main as main_module
import ui.sdl_ui as sdl_ui_module
import ui.sdl as sdl_module
from core.models import DownloadProgress, RomCandidate
from core.worker import OperationResult
from i18n import LANGUAGE_NAMES, Translator
from i18n.format import format_date, format_mb, format_percent
from ui.canvas import Canvas
from ui.input import EOF, Key
from ui.sdl_ui import SdlKeyReader, SdlUI
from ui.sdl_views import hint_pairs, home_actions, render_ui
from ui.terminal_ui import Option, make_option
from ui.theme import DEFAULT_THEME, THEME_NAMES, get_theme
from utils.text import format_size_for

ROOT = Path(__file__).resolve().parent.parent
KEYWORDS = json.loads((ROOT / "data" / "keywords.json").read_text(encoding="utf-8"))
COMMANDS = json.loads((ROOT / "data" / "commands.json").read_text(encoding="utf-8"))["commands"]


class RecordingCanvas(Canvas):
    def __init__(self, width: int, height: int):
        super().__init__(width, height)
        self.texts: list[str] = []

    def draw_text(self, x, y, text, color, font="normal", tracking=0):
        self.texts.append(str(text))
        return super().draw_text(x, y, text, color, font, tracking)


class FakeBackend:
    def __init__(self, actions=()):
        self.queue = deque(actions)
        self.presented = 0
        self.closed = False
        self.frames: list[bytes] = []

    def present(self, canvas) -> None:
        self.presented += 1
        self.frames.append(bytes(canvas.buffer))

    def poll_events(self, timeout_ms: int = 0) -> list[str]:
        if not self.queue:
            raise AssertionError("scripted backend ran out of actions")
        return [self.queue.popleft()]

    def close(self) -> None:
        self.closed = True


def make_cfg(*, large_file_mb: int = 512):
    return SimpleNamespace(
        ui=SimpleNamespace(
            language="en",
            max_results=6,
            large_file_mb=large_file_mb,
            color="auto",
        ),
        input=SimpleNamespace(predictor=True, max_suggestions=4),
        paths=SimpleNamespace(
            roms_root="/userdata/roms",
            state_dir="/userdata/system/knulli-rom-agent",
        ),
    )


class _StubController:
    """Minimal settings controller: the home row only checks that it exists."""

    def rows(self) -> list[tuple[str, str]]:
        return []

    def get(self, key: str) -> Any:
        return None

    def choices(self, key: str) -> list[tuple[Any, str]]:
        return []

    def set(self, key: str, value: Any) -> None:
        return None

    def perform(self, action: str) -> None:
        return None


def make_ui(
    *,
    lang: str = "en",
    backend=None,
    actions=(),
    cfg=None,
    recent_titles_fn=None,
    history_records_fn=None,
    systems=None,
    clock=None,
    startup: bool = False,
    settings_controller=None,
) -> SdlUI:
    if backend is None:
        backend = FakeBackend(actions)
    translator = Translator(lang, keywords=KEYWORDS)
    ui = SdlUI(
        translator,
        cfg or make_cfg(),
        keywords=KEYWORDS,
        commands=COMMANDS,
        recent_titles_fn=recent_titles_fn,
        history_records_fn=history_records_fn,
        systems=systems,
        backend=backend,
        clock=clock or (lambda: 10.0),
        startup=startup,
        settings_controller=settings_controller,
    )
    ui.canvas = RecordingCanvas(ui.width, ui.height)
    return ui


def render(ui: SdlUI) -> list[str]:
    render_ui(ui.canvas, ui, now=10.0)
    return list(ui.canvas.texts)


def sample_options(count: int = 6) -> list[Option]:
    systems = ["nes", "nes", "snes", "n64", "gba", "snes", "psx", "genesis"]
    return [
        Option(
            index=index,
            title=f"Super Mario Option {index} (USA)",
            region="USA",
            size_bytes=index * 1024 * 1024,
            source="archive_org",
            filename=f"game-{index}.snes" if index % 2 else f"game-{index}.nes",
            system=systems[(index - 1) % len(systems)],
        )
        for index in range(1, count + 1)
    ]


# ----------------------------------------------------------------------
# Input mapping and option metadata
# ----------------------------------------------------------------------


def test_embedded_fonts_are_large_enough_for_couch_reading() -> None:
    from ui.font import get_font

    assert get_font("small").px >= 13
    assert get_font("normal").px >= 16
    assert get_font("bold").px >= 16
    assert get_font("title").px >= 22
    assert get_font("huge").px >= 38


def test_option_carries_system_from_candidates_and_app_format() -> None:
    from core.app import _format_options

    candidate = RomCandidate(
        identifier="item-1",
        system="n64",
        title="Super Mario 64 (USA)",
        filename="Super Mario 64 (USA).z64",
        url="https://archive.org/download/item-1/file.z64",
        size_bytes=8 * 1024 * 1024,
        region="USA",
        regions=["USA"],
        revision=None,
        disc=None,
        provider="archive_org",
        ia_source="original",
        md5=None,
        sha1=None,
        downloads=10,
        is_archive=False,
        is_bundle=False,
        format="z64",
        score=1.0,
    )
    option = _format_options([candidate], 3, Option)[0]
    assert option.system == "n64"
    assert make_option(candidate).system == "n64"
    assert make_option({"title": "Game", "system": "snes"}).system == "snes"
    assert Option(index=1, title="T", system="gba").system == "gba"


def test_option_carries_dat_fields_from_kwargs_mappings_and_make_option() -> None:
    default = Option(index=1, title="Plain")
    assert default.dat_verified is False
    assert default.dat_name == ""

    verified = Option(
        index=1,
        title="Game",
        dat_verified=True,
        dat_name="Game (USA)",
    )
    assert verified.dat_verified is True
    assert verified.dat_name == "Game (USA)"
    assert Option(index=2, title="Str", dat_verified="true").dat_verified is True
    assert Option(index=3, title="Str", dat_verified="false").dat_verified is False

    mapped = make_option(
        {
            "title": "Mapped",
            "system": "snes",
            "dat_verified": True,
            "dat_name": "Mapped (USA)",
        }
    )
    assert mapped.dat_verified is True
    assert mapped.dat_name == "Mapped (USA)"
    assert make_option(
        {
            "title": "Unverified",
            "dat_verified": "0",
            "dat_name": None,
        }
    ).dat_verified is False

    from_object = make_option(
        SimpleNamespace(
            title="Object",
            system="snes",
            dat_verified="on",
            dat_name="Object (USA)",
        )
    )
    assert from_object.dat_verified is True
    assert from_object.dat_name == "Object (USA)"

    copied = make_option(verified, index=7)
    assert copied.index == 7
    assert copied.dat_verified is True
    assert copied.dat_name == "Game (USA)"

    verified.dat_verified = True
    verified.dat_name = "Game (Europe)"
    recopied = make_option(verified, index=8)
    assert recopied.dat_verified is True
    assert recopied.dat_name == "Game (Europe)"


def test_gamepad_and_physical_keyboard_mappings() -> None:
    assert sdl_module.controller_button_to_action(0) == "south"
    assert sdl_module.controller_button_to_action(1) == "east"
    assert sdl_module.controller_button_to_action(2) == "west"
    assert sdl_module.controller_button_to_action(3) == "north"
    assert sdl_module.controller_button_to_action(4) == "select"
    assert sdl_module.controller_button_to_action(6) == "start"
    assert sdl_module.controller_button_to_action(11) == "up"
    assert sdl_module.controller_button_to_action(12) == "down"
    assert sdl_module.controller_button_to_action(13) == "left"
    assert sdl_module.controller_button_to_action(14) == "right"
    assert sdl_module.controller_button_to_action(15) is None

    assert sdl_module.joystick_button_to_action(3, "anbernic") == "east"
    assert sdl_module.joystick_button_to_action(4, "anbernic") == "south"
    assert sdl_module.joystick_button_to_action(5, "anbernic") == "west"
    assert sdl_module.joystick_button_to_action(6, "anbernic") == "north"
    assert sdl_module.joystick_button_to_action(9, "anbernic") == "select"
    assert sdl_module.joystick_button_to_action(10, "anbernic") == "start"
    assert sdl_module.joystick_button_to_action(1, "generic") == "east"
    assert sdl_module.joystick_profile_for_name("Anbernic RG40XX-H") == "anbernic"
    assert sdl_module.joystick_profile_for_name("Generic pad") == "generic"

    assert sdl_module.hat_to_action(1) == "up"
    assert sdl_module.hat_to_action(4) == "down"
    assert sdl_module.hat_to_action(8) == "left"
    assert sdl_module.hat_to_action(2) == "right"
    assert sdl_module.hat_to_action(0) is None
    assert sdl_module.axis_to_action(0, -20000) == "left"
    assert sdl_module.axis_to_action(0, 20000) == "right"
    assert sdl_module.axis_to_action(1, -20000) == "up"
    assert sdl_module.axis_to_action(1, 20000) == "down"
    assert sdl_module.axis_to_action(4, 20000) == "prev_view"
    assert sdl_module.axis_to_action(5, 20000, profile="anbernic") is None
    assert sdl_module.controller_axis_to_action(5, 20000) == "next_view"
    assert sdl_module.controller_axis_to_action(0, -20000) == "left"

    assert sdl_module.key_to_action(sdl_module.SDLK_UP) == "up"
    assert sdl_module.key_to_action(sdl_module.SDLK_DOWN) == "down"
    assert sdl_module.key_to_action(sdl_module.SDLK_LEFT) == "left"
    assert sdl_module.key_to_action(sdl_module.SDLK_RIGHT) == "right"
    assert sdl_module.key_to_action(sdl_module.SDLK_RETURN) == "enter"
    assert sdl_module.key_to_action(sdl_module.SDLK_ESCAPE) == "south"
    assert sdl_module.key_to_action(sdl_module.SDLK_BACKSPACE) == "south"
    assert sdl_module.key_to_action(sdl_module.SDLK_TAB) == "west"
    assert sdl_module.key_to_action(ord("a")) == "char:a"
    assert sdl_module.key_to_action(ord(" ")) == "char: "
    assert sdl_module.key_to_action(ord("c"), sdl_module.KMOD_CTRL) == "ctrl_c"
    assert sdl_module.key_to_action(sdl_module.SDLK_PAGEUP) == "prev_view"
    assert sdl_module.key_to_action(sdl_module.SDLK_PAGEDOWN) == "next_view"


def test_sdl_key_reader_bridges_pad_actions_and_quit() -> None:
    backend = FakeBackend(["left", "east", "start", "ctrl_c"])
    ui = make_ui(backend=backend)
    reader = ui.key_reader
    assert isinstance(reader, SdlKeyReader)
    assert reader.poll_key(0.0) is None
    assert reader.poll_key(0.0) == Key("backspace")
    assert reader.poll_key(0.0) == Key("tab")
    assert reader.poll_key(0.0) == Key("ctrl_c")
    backend.queue.append("quit")
    assert reader.poll_key(0.0) is EOF
    assert reader.eof is True
    assert ui._quit_requested is True


# ----------------------------------------------------------------------
# Keyboard, prompt and home
# ----------------------------------------------------------------------


def test_home_keyboard_types_with_east_north_south_west_and_sends_with_start() -> None:
    actions = ["east", "right", "east", "north", "east", "south", "west", "east", "start"]
    backend = FakeBackend(actions)
    ui = make_ui(backend=backend)
    submitted = ui.run_prompt()
    assert submitted == "w á"
    assert backend.queue == deque()
    assert ui.keyboard_open is False
    assert ui.buffer == ""
    assert ui.transcript == [("user", "w á")]
    assert backend.presented >= 1

    # Start on an empty prompt opens the keyboard; East types the highlighted key.
    ui2 = make_ui(actions=["start", "east", "start"])
    assert ui2.run_prompt() == "q"
    assert ui2.keyboard_open is False


def test_keyboard_space_and_enter_cells_submit_and_cycle_layers() -> None:
    # Open keyboard, type q, move down three rows to the wide Space bar,
    # insert a space, move right to Enter and submit like Start.
    ui = make_ui(actions=["east", "east", "down", "down", "down", "east", "right", "east"])
    assert ui.run_prompt() == "q "
    assert ui.keyboard_open is False
    assert ui.buffer == ""
    assert ui.transcript == [("user", "q ")]

    # Direct Enter cell activation also submits and closes like Start.
    ui_enter = make_ui(actions=["east", "east", "down", "down", "down", "right", "east"])
    assert ui_enter.run_prompt() == "q"
    assert ui_enter.keyboard_open is False

    ui2 = make_ui(lang="es")
    ui2.handle_action("east")
    assert ui2.picker.layer == "letters"
    for expected in ("accents", "symbols", "commands", "close", "letters"):
        ui2.handle_action("next_view")
        assert ui2.picker.layer == expected
    ui2.handle_action("prev_view")
    assert ui2.picker.layer == "close"
    keyboard_texts = "\n".join(render(make_keyboard_ui(lang="es")))
    assert "Espacio" in keyboard_texts
    assert "Enter" in keyboard_texts
    assert "L1/R1" in keyboard_texts
    assert "Cerrar" in keyboard_texts


def make_keyboard_ui(lang: str = "es") -> SdlUI:
    ui = make_ui(lang=lang)
    ui.open_keyboard()
    render(ui)
    return ui


def test_keyboard_layers_commands_and_close_behaviour() -> None:
    titles = ["Super Mario World (USA)", "Chrono Trigger (USA)"]
    ui = make_ui(lang="es", recent_titles_fn=lambda: titles)
    ui.handle_action("east")
    assert ui.keyboard_open
    seen = [ui.picker.layer]
    for _ in range(4):
        ui.handle_action("west")
        seen.append(ui.picker.layer)
    assert tuple(seen) == ("letters", "accents", "symbols", "commands", "close")
    assert ui.picker.items[0].label == ui.translator.t("keyboard.close")

    # North inserts a space, South deletes it, and South on an empty buffer closes.
    ui.handle_action("north")
    assert ui.buffer == " "
    ui.handle_action("south")
    assert ui.buffer == ""
    ui.handle_action("south")
    assert ui.keyboard_open is False

    # East on the Close cell keeps the text; Cancel clears it.
    ui.handle_action("east")
    ui.handle_action("east")
    first = ui.buffer
    assert first
    close_index = next(
        index for index, item in enumerate(ui.picker.items) if item.kind == "close"
    )
    ui.picker.index = close_index
    ui.handle_action("east")
    assert ui.keyboard_open is False
    assert ui.buffer == first

    ui.handle_action("east")
    ui.picker.set_layer("close")
    ui.picker.index = next(
        index for index, item in enumerate(ui.picker.items) if item.kind == "cancel"
    )
    ui.handle_action("east")
    assert ui.keyboard_open is False
    assert ui.buffer == ""

    # Select jumps straight to the commands layer and selecting a command inserts it.
    ui.handle_action("east")
    assert ui.keyboard_open
    ui.handle_action("select")
    assert ui.keyboard_open
    assert ui.picker.layer == "commands"
    command_index = next(
        index for index, item in enumerate(ui.picker.items) if item.kind == "command"
    )
    ui.picker.index = command_index
    expected = ui.picker.items[command_index].value
    ui.handle_action("east")
    assert ui.keyboard_open is False
    assert ui.buffer == expected
    assert ui._submitted_text is None

    close_ui = make_keyboard_ui(lang="es")
    close_ui.picker.set_layer("close")
    close_ui._dirty = True
    texts = "\n".join(render(close_ui))
    assert close_ui.translator.t("keyboard.layers.close") in texts
    assert close_ui.picker.items[0].label == close_ui.translator.t("keyboard.close")
    assert close_ui.picker.items[1].label == close_ui.translator.t("keyboard.quit")
    assert close_ui.picker.items[2].label == close_ui.translator.t("keyboard.cancel")
    assert close_ui.picker.items[1].label in texts


def test_keyboard_exit_app_cell_quits_prompt() -> None:
    backend = FakeBackend(["east", "prev_view", "down", "east"])
    ui = make_ui(backend=backend)
    assert ui.run_prompt() is None
    assert ui._quit_requested is True
    assert ui.key_reader.eof is True
    assert ui.keyboard_open is False


def test_home_physical_text_submit_clear_scroll_and_quit() -> None:
    ui = make_ui(actions=["char:H", "char:i", "ctrl_c", "quit"])
    assert ui.run_prompt() is None
    assert ui.buffer == ""

    ui2 = make_ui(actions=["char:H", "char:i", "start"])
    assert ui2.run_prompt() == "Hi"
    assert ui2.transcript == [("user", "Hi")]

    ui3 = make_ui(actions=["enter", "east", "start"])
    assert ui3.run_prompt() == "q"
    assert ui3.buffer == ""

    ui4 = make_ui(actions=["quit"])
    assert ui4.run_prompt() is None
    assert ui4.key_reader.eof is True

    ui5 = make_ui()
    ui5.print_transcript("long message " * 20)
    assert ui5.home_focus == "query"
    ui5.handle_action("down")
    assert ui5.home_focus == "system"
    ui5.handle_action("prev_view")
    assert ui5.transcript_scroll > 0
    ui5.handle_action("next_view")
    ui5.handle_action("up")
    assert ui5.home_focus == "query"
    ui5.handle_action("south")
    assert ui5.transcript
    ui5.show_help()
    ui5.handle_action("east")
    assert ui5.info_panel is None


def test_home_focus_navigation_and_minimal_actions_render() -> None:
    ui = make_ui(lang="es")
    assert ui.home_focus == "query"
    texts = "\n".join(render(ui))
    assert ui.translator.t("canvas.ready_title") in texts
    for key in ("system_label", "search", "history", "exit"):
        assert ui.translator.t(f"canvas.home.{key}") in texts
    assert ui.translator.t("canvas.home.settings") not in texts
    assert ui.translator.t("canvas.home.system_auto") in texts

    ui.handle_action("down")
    assert ui.home_focus == "system"
    ui.handle_action("down")
    assert ui.home_focus == "search"
    ui.handle_action("right")
    assert ui.home_focus == "history"
    ui.handle_action("right")
    assert ui.home_focus == "exit"
    ui.handle_action("right")
    assert ui.home_focus == "exit"
    ui.handle_action("left")
    assert ui.home_focus == "history"
    ui.handle_action("up")
    assert ui.home_focus == "system"
    ui.handle_action("char:1")
    assert ui.home_focus == "query"
    assert ui.buffer == "1"

    # With a settings controller the order is search, history, exit, settings.
    with_settings = make_ui(lang="es", settings_controller=_StubController())
    assert [key for key, _label in home_actions(with_settings)] == [
        "search",
        "history",
        "exit",
        "settings",
    ]
    with_settings.home_focus = "exit"
    with_settings.handle_action("right")
    assert with_settings.home_focus == "settings"
    with_settings.handle_action("right")
    assert with_settings.home_focus == "settings"
    with_settings.handle_action("left")
    assert with_settings.home_focus == "exit"
    assert with_settings.translator.t("canvas.home.settings") in "\n".join(
        render(with_settings)
    )


def test_theme_switch_repaints_and_clears_caches() -> None:
    ui = make_ui()
    assert ui.theme_name == DEFAULT_THEME
    assert ui.refresh(force=True) is True
    first = bytes(ui.canvas.buffer)
    assert ui._frame_cache is not None
    assert ui.canvas._text_blend_cache

    ui.set_theme("matrix")
    assert ui.theme_name == "matrix"
    assert ui._frame_cache is None
    assert ui._startup_cache is None
    assert ui.canvas._text_blend_cache == {}
    assert ui._dirty is True
    assert ui.refresh(force=True) is True
    assert bytes(ui.canvas.buffer) != first

    # An unknown name falls back to the default palette.
    ui.set_theme("sepia")
    assert ui.theme_name == DEFAULT_THEME

    # Six switches in a row repaint every frame and do not grow the blend cache.
    sizes: list[int] = []
    digests: list[str] = []
    for name in THEME_NAMES:
        ui.set_theme(name)
        assert ui.canvas._text_blend_cache == {}
        assert ui.refresh(force=True) is True
        digests.append(sha256(bytes(ui.canvas.buffer)).hexdigest())
        sizes.append(len(ui.canvas._text_blend_cache))
    assert len(set(digests)) == len(THEME_NAMES)
    assert sizes[0] == sizes[-1] or len(set(sizes)) < len(THEME_NAMES)

    startup_ui = make_ui(startup=True)
    startup_ui.start()
    assert startup_ui._startup_cache is not None
    startup_ui.set_theme("amber_crt")
    assert startup_ui._startup_cache is None
    assert startup_ui._frame_cache is None
    assert startup_ui.canvas._text_blend_cache == {}


def test_six_themes_render_distinct_home_frames() -> None:
    digests: dict[str, str] = {}
    for name in THEME_NAMES:
        ui = make_ui()
        ui.set_theme(name)
        canvas = Canvas(ui.width, ui.height)
        render_ui(canvas, ui, now=10.0)
        digests[name] = sha256(bytes(canvas.buffer)).hexdigest()
    assert len(set(digests.values())) == len(THEME_NAMES)
    assert len(THEME_NAMES) == 6


def test_physical_keyboard_page_keys_map_to_prev_and_next_view() -> None:
    ui = make_ui()
    ui.print_transcript("long message " * 20)
    ui.handle_key(Key("page_up"))
    assert ui.transcript_scroll > 0
    scrolled = ui.transcript_scroll
    ui.handle_key(Key("page_down"))
    assert ui.transcript_scroll < scrolled

    # The settings screen pages eight rows with the same keys.
    settings_ui = make_ui(settings_controller=_StubController())
    settings_ui.open_settings()
    settings_ui.settings_rows = [(f"row{index}", "action") for index in range(16)]
    settings_ui.handle_key(Key("page_down"))
    assert settings_ui.settings_index == 8
    settings_ui.handle_key(Key("page_up"))
    assert settings_ui.settings_index == 0


def test_system_dropdown_common_all_select_and_auto() -> None:
    ui = make_ui(lang="es")
    ui.handle_action("select")
    assert ui.system_dropdown_open is True
    assert ui.system_dropdown_mode == "common"
    labels = [item["label"] for item in ui.system_dropdown_items]
    assert labels[0] == ui.translator.t("canvas.home.system_all_consoles")
    assert labels[1] == ui.translator.t("canvas.home.system_auto_hint")
    assert "FBNeo" in labels and "MAME" in labels and "SNES" in labels
    assert labels[-1] == ui.translator.t("canvas.home.system_all")
    rendered = "\n".join(render(ui))
    assert ui.translator.t("canvas.home.system_title") in rendered
    assert "FBNeo" in rendered

    fbneo_index = next(
        index
        for index, item in enumerate(ui.system_dropdown_items)
        if item.get("value") == "fbneo"
    )
    for _ in range(fbneo_index):
        ui.handle_action("down")
    ui.handle_action("east")
    assert ui.system_dropdown_open is False
    assert ui.selected_system == "fbneo"
    assert ui.system_choice_label() == "FBNeo"

    ui.handle_action("select")
    assert ui.system_dropdown_index == fbneo_index
    catalog_index = len(ui.system_dropdown_items) - 1
    for _ in range(catalog_index - fbneo_index):
        ui.handle_action("down")
    ui.handle_action("east")
    assert ui.system_dropdown_open is True
    assert ui.system_dropdown_mode == "catalog"
    assert len(ui.system_dropdown_items) > 100
    assert all(item["kind"] == "system" for item in ui.system_dropdown_items)
    ui.handle_action("next_view")
    assert ui.system_dropdown_index == 7
    render(ui)
    ui.handle_action("south")
    assert ui.system_dropdown_mode == "common"
    assert ui.system_dropdown_open is True
    ui.handle_action("south")
    assert ui.system_dropdown_open is False

    ui.handle_action("select")
    auto_index = next(
        index
        for index, item in enumerate(ui.system_dropdown_items)
        if item["kind"] == "auto"
    )
    ui.system_dropdown_index = auto_index
    ui.handle_action("east")
    assert ui.selected_system is None
    assert ui.search_all_systems is False
    assert ui.system_scope() == "auto"
    assert ui.system_dropdown_open is False


def test_choose_system_modal_returns_choice_and_cancel_preserves_buffer() -> None:
    ui = make_ui(lang="es", actions=["down", "east"])
    ui.buffer = "1943"
    chosen = ui.choose_system(["fbneo", "mame"], title="Elegir sistema")
    assert chosen == "mame"
    assert ui.selected_system is None
    assert ui.system_dropdown_open is False
    assert ui.buffer == "1943"

    ui2 = make_ui(lang="es", actions=["south"])
    ui2.buffer = "1943"
    assert ui2.choose_system(["fbneo", "mame"]) is None
    assert ui2.system_dropdown_open is False
    assert ui2.buffer == "1943"
    assert ui2.selected_system is None


def test_home_history_and_exit_actions() -> None:
    records = [
        {
            "title": "1943",
            "system": "fbneo",
            "size_bytes": 1024,
            "timestamp": "2026-12-21",
            "path": "/userdata/roms/fbneo/1943.zip",
        }
    ]
    ui = make_ui(lang="es", history_records_fn=lambda: records)
    ui.home_focus = "history"
    ui.handle_action("east")
    assert ui.history_active is True
    assert ui.info_panel is None
    assert ui.history_index == 0
    assert len(ui.history_records) == 1
    rendered = "\n".join(render(ui))
    assert ui.translator.t("history.title") in rendered
    assert "1943" in rendered and "fbneo" in rendered
    ui.handle_action("south")
    assert ui.history_active is False
    assert ui.info_panel is None

    ui.home_focus = "exit"
    ui.handle_action("east")
    assert ui._quit_requested is True
    assert ui.key_reader.eof is True


def test_run_prompt_selects_manual_system_from_dropdown_before_submit() -> None:
    actions = [f"char:{char}" for char in "1943"] + [
        "select",
        "down",
        "down",
        "east",
        "start",
    ]
    backend = FakeBackend(actions)
    ui = make_ui(backend=backend)
    assert ui.run_prompt() == "1943"
    assert ui.selected_system == "fbneo"
    assert ui.system_choice_label() == "FBNeo"
    assert backend.queue == deque()


# ----------------------------------------------------------------------
# Candidate selection, system panel and confirmation
# ----------------------------------------------------------------------


def test_selection_moves_with_dpad_shows_system_panel_and_returns_index() -> None:
    options = sample_options(6)
    backend = FakeBackend(["down", "down", "down", "east"])
    ui = make_ui(backend=backend, cfg=make_cfg())
    ui.selection_title = "Candidatos"
    selected = ui.select(options, "Candidatos")
    assert selected == 4
    assert ui.selection_active is False
    assert ui.selection_result == 4

    ui.open_selection(options, "Candidatos")
    ui.selection_index = 3
    ui.selection_window_start = 0
    texts = render(ui)
    joined = "\n".join(texts)
    assert "Candidatos" in joined
    assert "Super Mario Option 4 (USA)" in joined
    assert "N64" in joined
    assert "Nintendo 64" in joined
    assert ui.translator.t("confirm.labels.system") in joined
    assert ui.translator.t("confirm.labels.region") in joined
    assert ui.translator.t("confirm.labels.size") in joined
    assert "/userdata/roms/n64" in joined
    assert "Cruz" not in texts  # English interface uses D-pad.
    assert "D-pad" in texts
    assert "A" in texts and "B" in texts and "Download" in texts
    assert "East" not in texts and "South" not in texts

    ui.handle_action("down")
    ui.handle_action("down")
    assert ui.selection_index == 5
    render(ui)
    assert ui.selection_window_start == 1
    ui.handle_action("down")
    assert ui.selection_index == 5
    ui.handle_action("up")
    assert ui.selection_index == 4
    ui.handle_action("prev_view")
    assert ui.selection_index == 0
    ui.handle_action("next_view")
    assert ui.selection_index == 5


def test_open_selection_initial_index_is_clamped() -> None:
    ui = make_ui()
    ui.open_selection(sample_options(6), "Candidates", initial_index=3)
    assert ui.selection_index == 3
    ui.open_selection(sample_options(6), "Candidates", initial_index=99)
    assert ui.selection_index == 5
    ui.open_selection(sample_options(6), "Candidates", initial_index=-1)
    assert ui.selection_index == 0
    ui.open_selection(sample_options(6), "Candidates", initial_index="bad")
    assert ui.selection_index == 0


def test_selection_cancel_quit_and_spanish_labels() -> None:
    ui = make_ui(lang="es", actions=["down", "south"])
    assert ui.select(sample_options(3), "Candidatos") is None
    assert ui.selection_result is None
    assert ui.key_reader.eof is False

    ui2 = make_ui(lang="es", actions=["quit"])
    assert ui2.select(sample_options(3), "Candidatos") is None
    assert ui2.key_reader.eof is True

    ui3 = make_ui(lang="es")
    ui3.open_selection(sample_options(6), "Candidatos")
    ui3.selection_index = 3
    texts = render(ui3)
    joined = "\n".join(texts)
    assert "Cruz" in texts and "A" in texts and "B" in texts
    assert "Este" not in texts and "Sur" not in texts
    assert "N64" in joined and "Nintendo 64" in joined
    assert "Sistema" in joined
    assert "N64 · 1 de 1" in joined


def test_selection_spanish_subtitle_for_single_system() -> None:
    ui = make_ui(lang="es")
    options = [
        Option(index=index, title=f"Juego {index}", region="USA", system="snes")
        for index in range(1, 4)
    ]
    ui.open_selection(options, "Candidatos")
    joined = "\n".join(render(ui))
    assert "Elegí la versión que querés descargar." in joined


def test_selection_empty_and_show_candidates() -> None:
    ui = make_ui()
    assert ui.select([], "Candidates") is None
    result = ui.show_candidates(
        {
            "candidates": [
                {"index": 1, "title": "Game A", "system": "snes", "size_bytes": 10}
            ]
        }
    )
    assert len(result) == 1
    assert result[0].system == "snes"
    assert ui.selection_active is True


def test_verified_selection_shows_localized_badge_and_canonical_name() -> None:
    for lang in ("en", "es"):
        ui = make_ui(lang=lang)
        verified = Option(
            index=1,
            title="Game Title",
            region="USA",
            size_bytes=1024,
            source="archive_org",
            filename="game.sfc",
            system="snes",
            dat_verified=True,
            dat_name="Canonical Game Title",
        )
        plain = Option(
            index=2,
            title="Other Game",
            region="USA",
            size_bytes=2048,
            source="archive_org",
            filename="other.sfc",
            system="snes",
            dat_verified=False,
            dat_name="Hidden Dat Name",
        )
        ui.open_selection([verified, plain], "Candidates")
        badge = ui.translator.t("canvas.dat.badge")
        joined = "\n".join(render(ui))
        assert badge in joined
        assert "Canonical Game Title" in joined
        assert "Hidden Dat Name" not in joined

    unverified_ui = make_ui()
    unverified_ui.open_selection(sample_options(2), "Candidates")
    unverified_joined = "\n".join(render(unverified_ui))
    assert unverified_ui.translator.t("canvas.dat.badge") not in unverified_joined
    assert "Canonical Game Title" not in unverified_joined


def test_confirmation_accepts_with_east_or_enter_and_cancels_with_south() -> None:
    details = {
        "title": "Super Mario RPG (USA)",
        "filename": "Super Mario RPG (USA).sfc",
        "system": "snes",
        "region": "USA",
        "size_bytes": 600 * 1024 * 1024,
        "source": "https://archive.org/download/item/file.sfc",
        "dest_dir": "/userdata/roms/snes",
        "space": {"free_bytes": 4 * 1024 * 1024 * 1024},
        "disk_usage": 95,
    }
    ui = make_ui(actions=["east"])
    assert ui.confirm(details) is True
    assert ui.confirm_result is True
    assert ui.confirm_active is False

    ui2 = make_ui(actions=["south"])
    assert ui2.confirm(details) is False

    ui3 = make_ui(actions=["enter"])
    assert ui3.confirm(details) is True

    ui4 = make_ui(actions=["start", "east"])
    assert ui4.confirm(details) is True

    ui5 = make_ui(actions=["quit"])
    assert ui5.confirm(details) is False
    assert ui5.key_reader.eof is True


def test_confirmation_renders_details_warnings_and_previous_disk_usage() -> None:
    ui = make_ui(cfg=make_cfg(large_file_mb=256))
    ui.set_disk_usage(97.5)
    details = {
        "title": "Super Mario RPG (USA)",
        "filename": "Super Mario RPG (USA).sfc",
        "system": "snes",
        "region": "USA",
        "size_bytes": 600 * 1024 * 1024,
        "source": "https://archive.org/download/item/file.sfc",
        "dest_dir": "/userdata/roms/snes",
        "space": {"free_bytes": 4 * 1024 * 1024 * 1024},
    }
    ui.open_confirmation(details)
    assert ui.confirm_active is True
    assert ui._rendered_warnings
    joined = " ".join("\n".join(render(ui)).split())
    assert "Super Mario RPG (USA)" in joined
    assert "Super Nintendo Entertainment System (snes)" in joined
    assert "/userdata/roms/snes" in joined
    assert "4.0 GiB" in joined
    assert ui.translator.t("confirm.labels.warnings") in joined
    assert "600.0 MiB" in joined
    expected_large = ui.translator.t(
        "warnings.large_file",
        size=format_mb(600, "en", units=ui.translator.units()),
        limit=format_mb(256, "en", units=ui.translator.units()),
    )
    assert expected_large in joined
    expected_disk = ui.translator.t(
        "warnings.disk_usage",
        percent=format_percent(97.5, "en", digits=1),
    )
    assert expected_disk in joined
    assert ui.translator.t("help.notes.download") in joined
    assert ui.disk_usage_percent == 97.5
    assert ui.confirm_result is None


# ----------------------------------------------------------------------
# Busy state, commands and read-only panels
# ----------------------------------------------------------------------


def test_confirmation_localizes_raw_warning_tokens() -> None:
    ui = make_ui(lang="es", cfg=make_cfg(large_file_mb=512))
    ui.set_disk_usage(96.1)
    ui.open_confirmation(
        {
            "title": "Super Mario World",
            "filename": "Super Mario World (USA).sfc",
            "system": "snes",
            "size_bytes": 600 * 1024 * 1024,
            "dest_dir": "/userdata/roms/snes",
            "warnings": [
                "disk_usage:96",
                "large_file:600:512",
                "bundle",
                "custom notice",
            ],
        }
    )
    warnings = ui._rendered_warnings
    joined = " ".join(" | ".join(warnings).split())
    assert "disk_usage:" not in joined
    assert "large_file:" not in joined
    assert "warnings.disk_usage" not in joined
    assert ui.translator.t("warnings.bundle") in joined
    expected_disk = ui.translator.t(
        "warnings.disk_usage",
        percent=format_percent(96.1, "es", digits=1),
    )
    expected_large = ui.translator.t(
        "warnings.large_file",
        size=format_mb(600, "es", units=ui.translator.units()),
        limit=format_mb(512, "es", units=ui.translator.units()),
    )
    assert " ".join(expected_disk.split()) in joined
    assert " ".join(expected_large.split()) in joined
    assert "custom notice" in joined
    assert not any("disk_usage" in item for item in warnings)
    rendered = " ".join("\n".join(render(ui)).split())
    assert "disk_usage:96" not in rendered
    assert "large_file:600" not in rendered


def test_confirmation_disk_usage_token_with_non_numeric_payload_falls_back() -> None:
    for lang in ("en", "es"):
        ui = make_ui(lang=lang)
        ui.open_confirmation(
            {
                "title": "Game",
                "filename": "game.zip",
                "system": "snes",
                "dest_dir": "/userdata/roms/snes",
                "warnings": ["disk_usage:abc"],
            }
        )
        expected = ui.translator.t("warnings.disk_usage", percent="abc")
        warnings = ui._rendered_warnings
        assert expected in warnings
        assert not any("disk_usage:" in item for item in warnings)
        rendered = " ".join("\n".join(render(ui)).split())
        assert " ".join(expected.split()) in rendered
        assert "disk_usage:" not in rendered


def test_confirmation_localizes_resume_warning_token() -> None:
    for lang in ("en", "es"):
        translator = Translator(lang)
        ui = make_ui(lang=lang)
        ui.open_confirmation(
            {
                "title": "Game",
                "filename": "game.zip",
                "system": "snes",
                "dest_dir": "/userdata/roms/snes",
                "warnings": ["resume:42"],
            }
        )
        expected = translator.t(
            "resume.available",
            percent=format_percent(42, lang),
        )
        warnings = ui._rendered_warnings
        assert " ".join(expected.split()) in {
            " ".join(item.split()) for item in warnings
        }
        assert not any("resume:" in item for item in warnings)
        joined = " ".join(" | ".join(warnings).split())
        assert "resume:42" not in joined
        assert "42" in expected
        assert "%" in expected
        rendered = " ".join("\n".join(render(ui)).split())
        assert " ".join(expected.split()) in rendered
        assert "resume:" not in rendered


def test_confirmation_resume_warning_with_non_numeric_payload_falls_back() -> None:
    for lang in ("en", "es"):
        translator = Translator(lang)
        ui = make_ui(lang=lang)
        ui.open_confirmation(
            {
                "title": "Game",
                "filename": "game.zip",
                "system": "snes",
                "dest_dir": "/userdata/roms/snes",
                "warnings": ["resume:abc"],
            }
        )
        expected = translator.t("resume.available", percent="abc")
        warnings = ui._rendered_warnings
        assert expected in warnings
        assert not any("resume:" in item for item in warnings)
        rendered = " ".join("\n".join(render(ui)).split())
        assert " ".join(expected.split()) in rendered
        assert "resume:" not in rendered


def test_confirmation_localizes_installed_warning_token() -> None:
    for lang in ("en", "es"):
        ui = make_ui(lang=lang)
        ui.open_confirmation(
            {
                "title": "New Game",
                "filename": "New Game (USA).sfc",
                "system": "snes",
                "dest_dir": "/userdata/roms/snes",
                "warnings": ["installed:Old Game (USA).sfc"],
            }
        )
        expected = ui.translator.t(
            "warnings.installed", filename="Old Game (USA).sfc"
        )
        warnings = ui._rendered_warnings
        assert expected in warnings
        assert not any("installed:" in item for item in warnings)
        rendered = " ".join("\n".join(render(ui)).split())
        assert expected in rendered
        assert "installed:" not in rendered


def test_busy_progress_renders_percent_stats_and_cancels_once() -> None:
    calls: list[int] = []
    ui = make_ui()
    progress = DownloadProgress(
        phase="downloading",
        downloaded_bytes=5 * 1024 * 1024,
        total_bytes=10 * 1024 * 1024,
        speed_bps=1024 * 1024,
        eta_s=5,
    )
    ui.set_busy("busy.downloading", progress, cancel_callback=lambda: calls.append(1))
    assert ui.busy is True
    assert ui.canvas is not None
    joined = "\n".join(render(ui))
    assert "Downloading..." in joined
    assert "50%" in joined
    assert "5.0 MiB / 10.0 MiB" in joined
    assert "1.0 MiB/s" in joined
    assert "5 s" in joined
    assert "Cancel" in joined

    ui.show_progress(
        DownloadProgress("downloading", 10 * 1024 * 1024, 10 * 1024 * 1024, 0, 0)
    )
    assert "100%" in "\n".join(render(ui))
    assert ui.refresh(force=True) is True

    ui.handle_key(Key("char", "b"))
    assert calls == []
    ui.handle_key(Key("backspace"))
    assert calls == [1]
    assert ui.cancel_requested is True
    ui.handle_action("east")
    ui.handle_action("south")
    ui.handle_key(Key("tab"))
    assert calls == [1]
    assert "Cancelling..." in "\n".join(render(ui))
    ui.clear_busy()
    assert ui.busy is False
    assert ui.cancel_requested is False
    assert ui.busy_activity is None
    ui.show_progress("plain progress message")
    assert ui.transcript[-1] == ("agent", "plain progress message")
    ui.show_progress(DownloadProgress("downloading", 512, 1024, 256, 2))
    assert "50%" in ui.transcript[-1][1]


def test_busy_search_progress_payload_renders_percent_and_animates() -> None:
    ui = make_ui()
    progress = {"stage": "search", "done": 1, "total": 2, "percent": 50}
    ui.set_busy("busy.searching", progress)
    joined = "\n".join(render(ui))
    assert "Searching..." in joined
    assert (
        ui.translator.t("progress.percent", percent=format_percent(50, "en"))
        in joined
    )
    assert "0 B / 2 B" not in joined

    c1 = Canvas(ui.width, ui.height)
    c2 = Canvas(ui.width, ui.height)
    render_ui(c1, ui, now=10.0)
    render_ui(c2, ui, now=10.25)
    assert _canvas_region(c1, 21, 181, 619, 199) != _canvas_region(
        c2, 21, 181, 619, 199
    )

    ui_es = make_ui(lang="es")
    ui_es.set_busy("busy.searching", progress)
    es_joined = "\n".join(render(ui_es))
    assert (
        ui_es.translator.t("progress.percent", percent=format_percent(50, "es"))
        in es_joined
    )
    assert ui_es.translator.t("busy.searching") in es_joined


def _canvas_region(
    canvas: Canvas, x0: int, y0: int, x1: int, y1: int
) -> bytes:
    row = canvas.width * 3
    return b"".join(
        bytes(canvas.buffer[(y * row + x0 * 3) : (y * row + x1 * 3)])
        for y in range(y0, y1)
    )


def test_busy_frames_follow_the_ui_clock() -> None:
    now = [10.0]
    ui = make_ui(clock=lambda: now[0])
    ui.set_busy("busy.searching")
    assert ui.clock() == 10.0
    first = bytes(ui.canvas.buffer)
    now[0] += 0.25
    assert ui.refresh(force=True) is True
    assert bytes(ui.canvas.buffer) != first


def test_header_rule_is_static_and_does_not_animate() -> None:
    ui = make_ui()
    c1 = Canvas(ui.width, ui.height)
    c2 = Canvas(ui.width, ui.height)
    render_ui(c1, ui, now=10.0)
    render_ui(c2, ui, now=10.3)
    assert _canvas_region(c1, 0, 58, 640, 75) == _canvas_region(c2, 0, 58, 640, 75)
    row = c1.width * 3
    assert bytes(c1.buffer[78 * row :]) == bytes(c2.buffer[78 * row :])


def test_busy_progress_bar_and_trace_animate_for_search_and_download() -> None:
    ui = make_ui()

    def bar(canvas: Canvas) -> bytes:
        return _canvas_region(canvas, 21, 181, 619, 199)

    def trace(canvas: Canvas) -> bytes:
        return _canvas_region(canvas, 34, 334, 606, 374)

    for activity, progress in (
        ("busy.searching", None),
        (
            "busy.downloading",
            DownloadProgress(
                phase="downloading",
                downloaded_bytes=5 * 1024 * 1024,
                total_bytes=10 * 1024 * 1024,
                speed_bps=1024 * 1024,
                eta_s=5,
            ),
        ),
    ):
        ui.set_busy(activity, progress)
        c1 = Canvas(ui.width, ui.height)
        c2 = Canvas(ui.width, ui.height)
        render_ui(c1, ui, now=10.0)
        render_ui(c2, ui, now=10.25)
        assert bar(c1) != bar(c2)
        assert trace(c1) != trace(c2)


def test_idle_prompt_does_not_redraw_without_input() -> None:
    now = [10.0]

    class TickingBackend:
        def __init__(self) -> None:
            self.polls = 0
            self.frames: list[bytes] = []
            self.closed = False

        def present(self, canvas: Canvas) -> None:
            self.frames.append(bytes(canvas.buffer))

        def poll_events(self, timeout_ms: int = 0) -> list[str]:
            self.polls += 1
            if self.polls == 1:
                now[0] += 0.25
                return []
            return ["quit"]

        def close(self) -> None:
            self.closed = True

    backend = TickingBackend()
    ui = make_ui(backend=backend, clock=lambda: now[0])
    assert ui.run_prompt() is None
    assert backend.polls >= 2
    assert backend.frames
    assert all(frame == backend.frames[0] for frame in backend.frames[1:])


def test_startup_splash_renders_stages_and_animates() -> None:
    ui = make_ui(lang="es", startup=True)
    assert ui.startup_stage == "startup.stage.ui"
    texts = " ".join(render(ui))
    assert ui.translator.t("startup.title") in texts
    assert ui.translator.t("startup.stage.ui") in texts
    assert ui.translator.t("canvas.home.search") not in texts
    c1 = Canvas(ui.width, ui.height)
    c2 = Canvas(ui.width, ui.height)
    render_ui(c1, ui, now=10.0)
    render_ui(c2, ui, now=10.25)
    assert _canvas_region(c1, 14, 78, 626, 422) != _canvas_region(c2, 14, 78, 626, 422)

    ui.set_startup_stage("startup.stage.network")
    assert ui.startup_stage == "startup.stage.network"
    texts = " ".join(render(ui))
    assert ui.translator.t("startup.stage.network") in texts

    ui.finish_startup(
        keywords=KEYWORDS,
        commands=COMMANDS,
        systems={"snes": SimpleNamespace(name="snes", downloadable=True)},
        predictor=None,
    )
    assert ui.startup_stage is None
    ui.canvas.texts.clear()
    home_texts = " ".join(render(ui))
    assert ui.translator.t("canvas.home.search") in home_texts
    assert ui.translator.t("startup.title") not in home_texts


def test_startup_animation_tick_redraws_dynamic_regions() -> None:
    backend = FakeBackend([])
    ui = make_ui(lang="es", backend=backend, startup=True)
    ui.start()
    first = bytes(ui.canvas.buffer)
    assert ui.refresh_startup_animation(now=10.4) is True
    second = bytes(ui.canvas.buffer)
    assert second != first
    assert ui.startup_stage == "startup.stage.ui"


def test_sdl_ui_imports_without_rich(no_rich) -> None:
    proc = no_rich.run(
        [sys.executable, "-c", "import ui.sdl_ui, ui.options; print('ok')"],
        cwd=ROOT,
    )
    assert proc.returncode == 0, proc.stderr
    assert "ok" in proc.stdout


def _patch_sdl_ui_with_backend(monkeypatch, backend):
    instances: list[SdlUI] = []
    real_ui = sdl_ui_module.SdlUI

    class PatchedSdlUI(real_ui):
        def __init__(self, *args, **kwargs):
            kwargs["backend"] = backend
            super().__init__(*args, **kwargs)
            self.canvas = RecordingCanvas(self.width, self.height)
            instances.append(self)

    monkeypatch.setattr(sdl_ui_module, "SdlUI", PatchedSdlUI)
    return instances


def _run_sdl_main_with_deps(tmp_path, deps):
    return main_module.main(
        [
            "--dry-run",
            "--lang",
            "en",
            "--ui",
            "sdl",
            "--roms-root",
            str(tmp_path / "roms"),
            "--state-dir",
            str(tmp_path / "state"),
        ],
        deps=deps,
    )


def test_run_app_sdl_offline_startup_shows_warning(tmp_path, monkeypatch) -> None:
    calls: list[tuple[str, float]] = []

    def offline_probe(url: str, timeout: float = 4) -> Any:
        calls.append((url, timeout))
        return SimpleNamespace(ok=False, status=None, detail="offline")

    backend = FakeBackend(["south", "quit"])
    instances = _patch_sdl_ui_with_backend(monkeypatch, backend)
    code = _run_sdl_main_with_deps(
        tmp_path, {"runner": SyncRunner(), "net_probe": offline_probe}
    )
    assert code == 0
    assert calls and calls[0][0] == "https://archive.org/"
    assert calls[0][1] <= 3.0
    ui = instances[0]
    assert ui.info_panel is None
    joined = " ".join("\n".join(ui.canvas.texts).split())
    assert ui.translator.t("startup.offline_title") in joined
    assert ui.translator.t("startup.offline_detail") in joined
    assert any(
        kind == "agent"
        and ui.translator.t("startup.offline_short") in text
        for kind, text in ui.transcript
    )
    assert not list(tmp_path.iterdir())


def test_run_app_sdl_online_startup_has_no_offline_warning(
    tmp_path, monkeypatch
) -> None:
    calls: list[str] = []

    def online_probe(url: str, timeout: float = 4) -> Any:
        calls.append(url)
        return SimpleNamespace(ok=True, status=200, detail="HTTP 200")

    backend = FakeBackend(["quit"])
    instances = _patch_sdl_ui_with_backend(monkeypatch, backend)
    code = _run_sdl_main_with_deps(
        tmp_path, {"runner": SyncRunner(), "net_probe": online_probe}
    )
    assert code == 0
    assert calls == ["https://archive.org/"]
    ui = instances[0]
    joined = " ".join("\n".join(ui.canvas.texts).split())
    assert ui.translator.t("startup.offline_title") not in joined
    assert ui.translator.t("startup.offline_short") not in "\n".join(
        text for _kind, text in ui.transcript
    )
    assert not list(tmp_path.iterdir())


def test_read_only_panels_scroll_and_close() -> None:
    ui = make_ui()
    ui.show_help()
    assert ui.info_panel is not None
    assert ui.info_panel["title"] == ui.translator.t("help.title")
    row_texts = "\n".join(text for _style, text in ui.info_panel["rows"])
    assert ui.translator.t("canvas.help.controls_title") in row_texts
    assert ui.translator.t("canvas.help.line_keyboard") in row_texts
    assert ui.translator.t("help.notes.download") in row_texts
    joined = " ".join("\n".join(render(ui)).split())
    assert ui.translator.t("help.title") in joined
    assert ui.translator.t("help.header_commands") in joined
    assert "/help" in joined
    ui.info_panel["scroll"] = 300
    scrolled = " ".join("\n".join(render(ui)).split())
    assert ui.translator.t("canvas.help.controls_title") in scrolled
    assert ui.translator.t("canvas.help.line_keyboard") in scrolled
    ui.info_panel["scroll"] = 0
    ui.handle_action("down")
    assert ui.info_panel["scroll"] > 0
    ui.handle_action("up")
    assert ui.info_panel["scroll"] == 0
    ui.handle_action("south")
    assert ui.info_panel is None

    ui.show_systems([{"name": "snes", "folder": "snes", "bios_required": False}])
    joined = "\n".join(render(ui))
    assert "snes" in joined
    assert ui.translator.t("systems.bios_no") in joined
    ui.handle_action("east")
    assert ui.info_panel is None

    ui.show_history(
        [
            {
                "title": "Game",
                "system": "snes",
                "size_bytes": 1024,
                "timestamp": "2026-12-20",
                "path": "/userdata/roms/snes/game.sfc",
            }
        ]
    )
    assert ui.history_active is True
    assert ui.info_panel is None
    joined = "\n".join(render(ui))
    assert "Game" in joined and "snes" in joined
    ui.handle_action("south")
    assert ui.history_active is False

    ui.show_space(
        {
            "free_bytes": 1000,
            "required_bytes": 500,
            "reserve_bytes": 100,
            "ok": True,
            "paths": [
                {
                    "label": "tmp",
                    "path": "/userdata/system/tmp",
                    "free_bytes": 1000,
                    "required_bytes": 500,
                    "missing_bytes": 0,
                    "ok": True,
                }
            ],
        },
        paths_info={"roms_root": "/userdata/roms"},
    )
    joined = "\n".join(render(ui))
    assert ui.translator.t("space.title") in joined
    assert "/userdata/roms" in joined
    ui.handle_action("south")
    assert ui.info_panel is None

    ui.show_space(None)
    assert ui.translator.t("space.empty") in "\n".join(render(ui))


class _LanguagePredictor:
    def __init__(self) -> None:
        self.languages: list[str] = []

    def set_language(self, lang: str) -> None:
        self.languages.append(lang)


def _set_lang_env(monkeypatch, value: str) -> None:
    monkeypatch.delenv("LANGUAGE", raising=False)
    monkeypatch.delenv("LC_ALL", raising=False)
    monkeypatch.delenv("LC_MESSAGES", raising=False)
    monkeypatch.setenv("LANG", value)


def test_apply_language_auto_resolves_from_the_environment(
    monkeypatch,
) -> None:
    _set_lang_env(monkeypatch, "")
    ui = make_ui(lang="en")
    predictor = _LanguagePredictor()
    ui.predictor = predictor
    ui._dirty = False
    ui.apply_language("auto")
    assert ui.translator.language == "es"
    assert ui.translator.auto_enabled is False
    assert predictor.languages[-1] == "es"
    assert ui._dirty is True

    _set_lang_env(monkeypatch, "fr_FR.UTF-8")
    ui._dirty = False
    ui.predictor = predictor
    ui.apply_language("auto")
    assert ui.translator.language == "fr"
    assert predictor.languages[-1] == "fr"
    assert ui._dirty is True

    _set_lang_env(monkeypatch, "en_US.UTF-8")
    ui._dirty = False
    ui.apply_language("auto")
    assert ui.translator.language == "en"
    assert predictor.languages[-1] == "en"
    assert ui._dirty is True


def test_apply_language_explicit_tag_applies_and_updates_predictor(
    monkeypatch,
) -> None:
    _set_lang_env(monkeypatch, "en_US.UTF-8")
    ui = make_ui(lang="en")
    predictor = _LanguagePredictor()
    ui.predictor = predictor
    ui._dirty = False
    ui.apply_language("es")
    assert ui.translator.language == "es"
    assert ui.translator.auto_enabled is False
    assert predictor.languages[-1] == "es"
    assert ui._dirty is True


def test_language_disk_usage_clear_and_reset_behaviour() -> None:
    ui = make_ui(lang="en")
    ui.set_disk_usage(97.2)
    joined = " ".join("\n".join(render(ui)).split())
    expected_en = ui.translator.t(
        "canvas.disk",
        percent=format_percent(97.2, "en"),
    )
    assert " ".join(expected_en.split()) in joined
    assert "EN" in joined
    assert ui.translator.t("canvas.ready_title") in joined
    assert ui.translator.t("canvas.ready_body") in joined

    ui.set_language("es")
    joined = " ".join("\n".join(render(ui)).split())
    expected_es = ui.translator.t(
        "canvas.disk",
        percent=format_percent(97.2, "es"),
    )
    assert " ".join(expected_es.split()) in joined
    assert "ES" in joined
    assert "¿Qué juego estás buscando?" in joined

    ui.print_transcript("uno")
    ui.selected_system = "snes"
    ui.home_focus = "search"
    ui.open_keyboard()
    ui.buffer = "algo"
    ui.show_help()
    assert ui.info_panel is not None
    ui.reset_session()
    assert ui.transcript == []
    assert ui.buffer == ""
    assert ui.home_focus == "query"
    assert ui.selected_system is None
    assert ui.system_dropdown_open is False
    assert ui.keyboard_open is False
    assert ui.info_panel is None
    assert ui.selection_active is False
    assert ui.confirm_active is False

    ui.print_transcript("x")
    ui.clear_view()
    assert ui.transcript == []


def test_progress_and_help_spanish_translation_maintenance() -> None:
    ui = make_ui(lang="es")
    ui.print_transcript("hola")
    ui.show_message("app.ready")
    assert ui.transcript[-1] == ("agent", ui.translator.t("app.ready"))
    ui.show_message("plain text stays")
    assert ui.transcript[-1] == ("agent", "plain text stays")


def test_frame_dump_writes_ppm_when_enabled(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("KNULLI_ROM_AGENT_FRAME_DIR", str(tmp_path / "frames"))
    ui = make_ui()
    ui.refresh(force=True)
    ui.refresh(force=True)
    files = sorted((tmp_path / "frames").glob("frame-*.ppm"))
    assert [path.name for path in files] == ["frame-0001.ppm", "frame-0002.ppm"]
    raw = files[0].read_bytes()
    assert raw.startswith(b"P6\n640 480\n255\n")
    assert len(raw) == len(b"P6\n640 480\n255\n") + 640 * 480 * 3


def test_sdl_backend_with_dummy_driver_presents_and_closes(monkeypatch) -> None:
    monkeypatch.setenv("SDL_VIDEODRIVER", "dummy")
    try:
        backend = sdl_module.SdlBackend(640, 480, fullscreen=False, title="test")
    except RuntimeError as exc:
        pytest.skip(f"SDL2 dummy driver unavailable: {exc}")
    try:
        from ui.canvas import Canvas

        canvas = Canvas(640, 480)
        canvas.clear((10, 20, 30))
        backend.present(canvas)
        assert backend.poll_events(0) == []
    finally:
        backend.close()


# ----------------------------------------------------------------------
# CLI selection and full run_app integration
# ----------------------------------------------------------------------


class SyncRunner:
    def __init__(self) -> None:
        self.busy = False

    def run(self, kind, work, *, on_event=None, on_tick=None, on_render=None):
        cancel = SimpleNamespace(is_set=lambda: False, wait=lambda timeout: False)

        def emit(stage, payload=None):
            if on_event is not None:
                on_event(SimpleNamespace(op_id="sync", stage=stage, payload=payload or {}))

        try:
            value = work(emit, cancel)
        except BaseException as exc:
            return OperationResult("sync", "error", error=exc)
        return OperationResult("sync", "ok", value=value)

    def cancel(self):
        return None

    def wait(self, timeout_s=None):
        return None

    def close(self, timeout_s=2.0):
        return True


class FakeProvider:
    def __init__(self, candidates):
        self.candidates = list(candidates)
        self.calls = []
        self.last_warnings = []
        self.last_cancelled = False

    def search(self, query, system, region, max_results, cfg, cancel=None):
        self.calls.append((query, system, region, max_results))
        return list(self.candidates[:max_results])


class FakeClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def create_message(self, system, messages, tools, **kwargs):
        self.calls.append({"messages": json.loads(json.dumps(messages)), "tools": tools})
        if not self.responses:
            return {
                "role": "assistant",
                "content": [{"type": "text", "text": "Done."}],
                "stop_reason": "end_turn",
            }
        return self.responses.pop(0)


def _candidate(index: int, system: str, title: str, filename: str, fmt: str) -> RomCandidate:
    return RomCandidate(
        identifier=f"item-{index}",
        system=system,
        title=title,
        filename=filename,
        url=f"https://archive.org/download/item-{index}/{filename}",
        size_bytes=1024 * index,
        region="USA",
        regions=["USA"],
        revision=None,
        disc=None,
        provider="archive_org",
        ia_source="original",
        md5=None,
        sha1=None,
        downloads=10,
        is_archive=False,
        is_bundle=False,
        format=fmt,
        score=1.0,
    )


def test_run_app_sdl_mode_failure_reports_error(tmp_path, monkeypatch, capsys) -> None:
    def broken_ui(*args, **kwargs):
        raise RuntimeError("no display available")

    monkeypatch.setattr(sdl_ui_module, "SdlUI", broken_ui)
    code = main_module.main(
        [
            "--dry-run",
            "--lang",
            "en",
            "--ui",
            "sdl",
            "--roms-root",
            str(tmp_path / "roms"),
            "--state-dir",
            str(tmp_path / "state"),
        ]
    )
    captured = capsys.readouterr()
    assert code == 1
    assert "Could not open the SDL2 interface" in captured.err
    assert "no display available" in captured.err
    assert list(tmp_path.iterdir()) == []


def test_windowed_flag_opens_sdl_window_instead_of_fullscreen(tmp_path, monkeypatch) -> None:
    captured: dict = {}

    class CapturingSdlUI:
        def __init__(self, *args, **kwargs):
            captured.update(kwargs)
            raise RuntimeError("stop after capturing SDL options")

    monkeypatch.setattr(sdl_ui_module, "SdlUI", CapturingSdlUI)
    code = main_module.main(
        [
            "--dry-run",
            "--lang",
            "en",
            "--ui",
            "sdl",
            "--roms-root",
            str(tmp_path / "roms"),
            "--state-dir",
            str(tmp_path / "state"),
        ]
    )
    assert code == 1
    assert captured["fullscreen"] is True

    captured.clear()
    code = main_module.main(
        [
            "--dry-run",
            "--lang",
            "en",
            "--ui",
            "sdl",
            "--windowed",
            "--roms-root",
            str(tmp_path / "roms"),
            "--state-dir",
            str(tmp_path / "state"),
        ]
    )
    assert code == 1
    assert captured["fullscreen"] is False


def test_windowed_flag_selects_sdl_under_auto_when_display_exists(tmp_path, monkeypatch) -> None:
    captured: dict = {}

    class CapturingSdlUI:
        def __init__(self, *args, **kwargs):
            captured.update(kwargs)
            raise RuntimeError("stop after capturing SDL options")

    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr(sdl_ui_module, "SdlUI", CapturingSdlUI)
    code = main_module.main(
        [
            "--dry-run",
            "--lang",
            "en",
            "--windowed",
            "--roms-root",
            str(tmp_path / "roms"),
            "--state-dir",
            str(tmp_path / "state"),
        ]
    )
    assert code == 1
    assert captured["fullscreen"] is False


def test_run_app_sdl_end_to_end_candidate_selection_and_confirm(
    tmp_path, monkeypatch, capsys
) -> None:
    provider = FakeProvider(
        [
            _candidate(1, "snes", "Super Mario World (USA)", "smw.sfc", "sfc"),
            _candidate(2, "snes", "Super Mario All-Stars (USA)", "smw2.sfc", "sfc"),
        ]
    )
    tool_response = {
        "role": "assistant",
        "content": [
            {
                "type": "tool_use",
                "id": "tu_search",
                "name": "search_roms",
                "input": {"query": "Super Mario", "system": "snes"},
            }
        ],
        "stop_reason": "tool_use",
    }
    final_response = {
        "role": "assistant",
        "content": [{"type": "text", "text": "Found options."}],
        "stop_reason": "end_turn",
    }
    client = FakeClient([tool_response, final_response])
    query = "Super Mario World"
    actions = ["char:" + ch for ch in query] + ["start", "down", "east", "east", "quit"]
    backend = FakeBackend(actions)
    instances: list[SdlUI] = []
    real_ui = sdl_ui_module.SdlUI

    class PatchedSdlUI(real_ui):
        def __init__(self, *args, **kwargs):
            kwargs["backend"] = backend
            super().__init__(*args, **kwargs)
            self.canvas = RecordingCanvas(self.width, self.height)
            instances.append(self)

    monkeypatch.setattr(sdl_ui_module, "SdlUI", PatchedSdlUI)
    deps = {
        "client": client,
        "search_provider": provider,
        "runner": SyncRunner(),
    }
    code = main_module.main(
        [
            "--dry-run",
            "--lang",
            "en",
            "--ui",
            "sdl",
            "--roms-root",
            str(tmp_path / "roms"),
            "--state-dir",
            str(tmp_path / "state"),
        ],
        deps=deps,
    )
    assert code == 0, capsys.readouterr().err
    assert list(tmp_path.iterdir()) == []
    assert len(instances) == 1
    ui = instances[0]
    assert backend.queue == deque()
    assert provider.calls and provider.calls[0][0] == "Super Mario World"
    assert provider.calls[0][1] is None
    assert client.calls == []
    assert ui.transcript and ui.transcript[0] == ("user", query)
    texts = " ".join("\n".join(ui.canvas.texts).split())
    assert "Super Mario World (USA)" in texts
    assert "Super Mario All-Stars (USA)" in texts
    assert "SNES" in texts
    assert "Super Nintendo Entertainment System" in texts
    assert "Confirm" in texts and "Cancel" in texts
    chosen = ui.selection_options[1]
    assert chosen.system == "snes"
    dry_run_messages = [
        text for kind, text in ui.transcript if kind == "agent" and "Dry run:" in text
    ]
    assert dry_run_messages
    assert f"/{chosen.system}/" in dry_run_messages[0]
    assert chosen.filename in dry_run_messages[0]
    assert chosen.title in texts
    assert "SNES" in texts


def test_sdl_confirmation_back_returns_to_candidates_without_researching(
    tmp_path, monkeypatch, capsys
) -> None:
    provider = FakeProvider(
        [
            _candidate(index, "snes", f"Game {index} (USA)", f"game{index}.sfc", "sfc")
            for index in range(1, 9)
        ]
    )
    client = FakeClient([])
    actions = (
        [f"char:{char}" for char in "Super Mario World"]
        + ["start"]
        + ["down"] * 7
        + ["east", "south", "east", "east", "quit"]
    )
    code, ui, backend = _run_sdl_app_for_test(
        tmp_path, monkeypatch, actions, provider=provider, client=client
    )
    assert code == 0, capsys.readouterr().err
    assert backend.queue == deque()
    assert len(provider.calls) == 1
    assert provider.calls[0][0] == "Super Mario World"
    assert client.calls == []
    assert len(ui.selection_options) == 8
    dry_runs = [
        text
        for kind, text in ui.transcript
        if kind == "agent" and "Dry run:" in text
    ]
    assert len(dry_runs) == 1
    expected_selected = ui.selection_options[7].filename
    assert expected_selected == "game8.sfc"
    assert expected_selected in dry_runs[0]
    assert not any(
        "confirmation was cancelled" in text.casefold()
        for _kind, text in ui.transcript
    )


def test_sdl_selection_scrolls_to_eighth_option() -> None:
    ui = make_ui(actions=["down"] * 7 + ["east"], cfg=make_cfg())
    selected = ui.select(sample_options(8), "Candidates")
    assert selected == 8
    assert ui.selection_index == 7
    assert ui.selection_window_start == 3
    ui2 = make_ui()
    ui2.open_selection(sample_options(8), "Candidates", initial_index=7)
    texts = " ".join(render(ui2))
    assert "Super Mario Option 8 (USA)" in texts
    assert ui2.selection_index == 7
    assert ui2.selection_window_start == 3


def _run_sdl_app_for_test(
    tmp_path,
    monkeypatch,
    actions,
    *,
    provider,
    client=None,
    lang: str | None = "en",
):
    backend = FakeBackend(actions)
    instances: list[SdlUI] = []
    real_ui = sdl_ui_module.SdlUI

    class PatchedSdlUI(real_ui):
        def __init__(self, *args, **kwargs):
            kwargs["backend"] = backend
            super().__init__(*args, **kwargs)
            self.canvas = RecordingCanvas(self.width, self.height)
            instances.append(self)

    monkeypatch.setattr(sdl_ui_module, "SdlUI", PatchedSdlUI)
    deps = {
        "search_provider": provider,
        "runner": SyncRunner(),
    }
    if client is not None:
        deps["client"] = client
    args = [
        "--dry-run",
        "--ui",
        "sdl",
        "--roms-root",
        str(tmp_path / "roms"),
        "--state-dir",
        str(tmp_path / "state"),
    ]
    if lang is not None:
        args.extend(["--lang", lang])
    code = main_module.main(args, deps=deps)
    assert instances
    return code, instances[0], backend


def test_run_app_sdl_title_only_1943_auto_without_llm(
    tmp_path, monkeypatch, capsys
) -> None:
    provider = FakeProvider(
        [_candidate(1, "fbneo", "1943 (World)", "1943.zip", "zip")]
    )
    client = FakeClient([])
    actions = [f"char:{char}" for char in "1943"] + [
        "start",
        "east",
        "east",
        "quit",
    ]
    code, ui, backend = _run_sdl_app_for_test(
        tmp_path, monkeypatch, actions, provider=provider, client=client
    )
    assert code == 0, capsys.readouterr().err
    assert list(tmp_path.iterdir()) == []
    assert backend.queue == deque()
    assert provider.calls and provider.calls[0][0] == "1943"
    assert provider.calls[0][1] is None
    assert client.calls == []
    assert ui.transcript[0] == ("user", "1943")
    assert any(
        kind == "agent" and "Searching 1943 across all consoles..." in text
        for kind, text in ui.transcript
    )
    dry_run = [
        text
        for kind, text in ui.transcript
        if kind == "agent" and "Dry run:" in text
    ]
    assert dry_run and "/fbneo/" in dry_run[0]


def test_run_app_sdl_ambiguous_title_opens_system_dropdown(
    tmp_path, monkeypatch, capsys
) -> None:
    provider = FakeProvider(
        [_candidate(1, "nes", "Tetris (World)", "tetris.nes", "nes")]
    )
    client = FakeClient([])
    actions = [f"char:{char}" for char in "Tetris"] + [
        "select",
        "down",
        "east",
        "start",
        "east",
        "east",
        "east",
        "quit",
    ]
    code, ui, backend = _run_sdl_app_for_test(
        tmp_path, monkeypatch, actions, provider=provider, client=client
    )
    assert code == 0, capsys.readouterr().err
    assert list(tmp_path.iterdir()) == []
    assert backend.queue == deque()
    assert provider.calls and provider.calls[0][0] == "Tetris"
    assert provider.calls[0][1] == "nes"
    assert ui.selected_system is None
    assert ui.search_all_systems is False
    assert client.calls == []
    assert "Choose system" in "\n".join(ui.canvas.texts)
    assert "NES" in "\n".join(ui.canvas.texts)


def test_run_app_sdl_manual_system_dropdown_overrides_auto(
    tmp_path, monkeypatch, capsys
) -> None:
    provider = FakeProvider(
        [_candidate(1, "mame", "1943 (World)", "1943.zip", "zip")]
    )
    client = FakeClient([])
    actions = [f"char:{char}" for char in "1943"] + [
        "select",
        "down",
        "down",
        "down",
        "east",
        "start",
        "east",
        "east",
        "quit",
    ]
    code, ui, backend = _run_sdl_app_for_test(
        tmp_path, monkeypatch, actions, provider=provider, client=client
    )
    assert code == 0, capsys.readouterr().err
    assert list(tmp_path.iterdir()) == []
    assert backend.queue == deque()
    assert provider.calls and provider.calls[0][0] == "1943"
    assert provider.calls[0][1] == "mame"
    assert ui.selected_system == "mame"
    assert client.calls == []


def test_run_app_sdl_pasted_url_uses_selected_system_dry_run(
    tmp_path, monkeypatch, capsys
) -> None:
    provider = FakeProvider([])
    client = FakeClient([])
    url = "https://archive.org/download/a/game.sfc"
    actions = [f"char:{char}" for char in url] + [
        "select",
        "down",
        "down",
        "down",
        "down",
        "down",
        "east",
        "start",
        "east",
        "quit",
    ]
    code, ui, backend = _run_sdl_app_for_test(
        tmp_path, monkeypatch, actions, provider=provider, client=client
    )
    assert code == 0, capsys.readouterr().err
    assert list(tmp_path.iterdir()) == []
    assert backend.queue == deque()
    assert provider.calls == []
    assert client.calls == []
    assert ui.selected_system == "snes"
    dry_run = [text for _kind, text in ui.transcript if "Dry run:" in text]
    assert dry_run and "/snes/" in dry_run[0]


# ----------------------------------------------------------------------
# All-consoles search scope and grouped candidate rendering
# ----------------------------------------------------------------------


def test_system_scope_defaults_to_all_consoles_and_switches_modes() -> None:
    ui = make_ui(lang="es")
    assert ui.search_all_systems is True
    assert ui.system_scope() == "all"
    assert ui.system_choice_label() == ui.translator.t(
        "canvas.home.system_all_consoles"
    )

    ui.handle_action("select")
    assert ui.system_dropdown_open is True
    kinds = [item["kind"] for item in ui.system_dropdown_items]
    assert kinds[0] == "search_all"
    assert kinds[1] == "auto"
    assert kinds[-1] == "catalog"
    assert ui.system_dropdown_items[0]["label"] == ui.translator.t(
        "canvas.home.system_all_consoles"
    )
    assert ui.system_dropdown_items[-1]["label"] == ui.translator.t(
        "canvas.home.system_all"
    )

    auto_index = next(
        index
        for index, item in enumerate(ui.system_dropdown_items)
        if item["kind"] == "auto"
    )
    ui.system_dropdown_index = auto_index
    ui.handle_action("east")
    assert ui.system_dropdown_open is False
    assert ui.selected_system is None
    assert ui.search_all_systems is False
    assert ui.system_scope() == "auto"
    assert ui.system_choice_label() == ui.translator.t("canvas.home.system_auto")

    ui.handle_action("select")
    fbneo_index = next(
        index
        for index, item in enumerate(ui.system_dropdown_items)
        if item.get("value") == "fbneo"
    )
    ui.system_dropdown_index = fbneo_index
    ui.handle_action("east")
    assert ui.selected_system == "fbneo"
    assert ui.system_scope() == "manual"
    assert ui.system_choice_label() == "FBNeo"

    ui.handle_action("select")
    all_index = next(
        index
        for index, item in enumerate(ui.system_dropdown_items)
        if item["kind"] == "search_all"
    )
    ui.system_dropdown_index = all_index
    ui.handle_action("east")
    assert ui.selected_system is None
    assert ui.search_all_systems is True
    assert ui.system_scope() == "all"

    ui.selected_system = "snes"
    ui.search_all_systems = False
    ui.reset_session()
    assert ui.selected_system is None
    assert ui.search_all_systems is True
    assert ui.system_scope() == "all"


def test_system_dropdown_catalog_mode_back_returns_to_common() -> None:
    ui = make_ui(lang="en")
    ui.handle_action("select")
    catalog_index = next(
        index
        for index, item in enumerate(ui.system_dropdown_items)
        if item["kind"] == "catalog"
    )
    ui.system_dropdown_index = catalog_index
    ui.handle_action("east")
    assert ui.system_dropdown_open is True
    assert ui.system_dropdown_mode == "catalog"
    assert len(ui.system_dropdown_items) > 100
    ui.handle_action("south")
    assert ui.system_dropdown_mode == "common"
    assert ui.system_dropdown_open is True
    ui.handle_action("south")
    assert ui.system_dropdown_open is False


def test_group_options_by_system_only_marks_mixed_results() -> None:
    from core.app import _group_options_by_system

    single = [Option(index=1, title="A", system="snes"), Option(index=2, title="B", system="snes")]
    assert all(option.group == "" for option in _group_options_by_system(single))

    mixed = [
        Option(index=1, title="A", system="snes"),
        Option(index=2, title="B", system="snes"),
        Option(index=3, title="C", system="c64"),
    ]
    grouped = _group_options_by_system(mixed)
    assert [(option.index, option.group) for option in grouped] == [
        (1, "snes"),
        (2, "snes"),
        (3, "c64"),
    ]


def test_grouped_selection_renders_sticky_rail_and_card_system_prefix() -> None:
    ui = make_ui(lang="en")
    options = [
        Option(
            index=1,
            title="Alpha (USA)",
            region="USA",
            size_bytes=1024,
            source="archive_org",
            filename="alpha.sfc",
            system="snes",
            group="snes",
        ),
        Option(
            index=2,
            title="Beta (USA)",
            region="USA",
            size_bytes=2048,
            source="archive_org",
            filename="beta.sfc",
            system="snes",
            group="snes",
        ),
        Option(
            index=3,
            title="Gamma (USA)",
            region="USA",
            size_bytes=1024,
            source="archive_org",
            filename="gamma.d64",
            system="c64",
            group="c64",
        ),
        Option(
            index=4,
            title="Delta (USA)",
            region="USA",
            size_bytes=2048,
            source="archive_org",
            filename="delta.d64",
            system="c64",
            group="c64",
        ),
    ]
    ui.open_selection(options, "Candidates")
    ui.selection_index = 2
    joined = "\n".join(render(ui))
    assert "C64 · 1 of 2" in joined
    assert "C64" in joined
    assert "Gamma (USA)" in joined
    assert ui.translator.t("canvas.selection.subtitle") not in joined


def test_grouped_selection_with_single_group_keeps_plain_layout() -> None:
    ui = make_ui(lang="en")
    options = [
        Option(index=1, title="Alpha", region="USA", system="snes"),
        Option(index=2, title="Beta", region="USA", system="snes"),
    ]
    ui.open_selection(options, "Candidates")
    joined = "\n".join(render(ui))
    assert ui.translator.t("canvas.selection.subtitle") in joined
    assert "· 1 of 2" not in joined


def test_run_app_sdl_default_all_consoles_search_groups_results(
    tmp_path, monkeypatch, capsys
) -> None:
    provider = FakeProvider(
        [
            _candidate(1, "snes", "Super Mario World (USA)", "smw.sfc", "sfc"),
            _candidate(2, "c64", "Super Mario World (Europe)", "smw.d64", "d64"),
        ]
    )
    client = FakeClient([])
    actions = [f"char:{char}" for char in "Super Mario"] + [
        "start",
        "south",
        "quit",
    ]
    code, ui, backend = _run_sdl_app_for_test(
        tmp_path, monkeypatch, actions, provider=provider, client=client
    )
    assert code == 0, capsys.readouterr().err
    assert provider.calls and provider.calls[0][0] == "Super Mario"
    assert provider.calls[0][1] is None
    assert ui.search_all_systems is True
    assert {option.group for option in ui.selection_options} == {"snes", "c64"}
    dry_run = [text for _kind, text in ui.transcript if "Dry run:" in text]
    assert dry_run == []


def test_run_app_sdl_auto_scope_searches_single_system(
    tmp_path, monkeypatch, capsys
) -> None:
    provider = FakeProvider([_candidate(1, "fbneo", "1943 (World)", "1943.zip", "zip")])
    client = FakeClient([])
    actions = [f"char:{char}" for char in "1943"] + [
        "select",
        "down",
        "east",
        "start",
        "south",
        "quit",
    ]
    code, ui, backend = _run_sdl_app_for_test(
        tmp_path, monkeypatch, actions, provider=provider, client=client
    )
    assert code == 0, capsys.readouterr().err
    assert provider.calls and provider.calls[0][1] == "fbneo"
    assert ui.selected_system is None
    assert ui.search_all_systems is False


def test_run_app_sdl_manual_dropdown_overrides_default_all(
    tmp_path, monkeypatch, capsys
) -> None:
    provider = FakeProvider([_candidate(1, "mame", "1943 (World)", "1943.zip", "zip")])
    client = FakeClient([])
    actions = [f"char:{char}" for char in "1943"] + [
        "select",
        "down",
        "down",
        "down",
        "east",
        "start",
        "south",
        "quit",
    ]
    code, ui, backend = _run_sdl_app_for_test(
        tmp_path, monkeypatch, actions, provider=provider, client=client
    )
    assert code == 0, capsys.readouterr().err
    assert provider.calls and provider.calls[0][1] == "mame"
    assert ui.selected_system == "mame"


def test_run_app_sdl_url_under_all_scope_uses_detected_system(
    tmp_path, monkeypatch, capsys
) -> None:
    provider = FakeProvider([])
    client = FakeClient([])
    url = "https://archive.org/download/a/game.sfc"
    actions = [f"char:{char}" for char in url] + ["start", "east", "quit"]
    code, ui, backend = _run_sdl_app_for_test(
        tmp_path, monkeypatch, actions, provider=provider, client=client
    )
    assert code == 0, capsys.readouterr().err
    assert provider.calls == []
    assert ui.selected_system is None
    assert ui.search_all_systems is True
    dry_run = [text for _kind, text in ui.transcript if "Dry run:" in text]
    assert dry_run and "/snes/" in dry_run[0]


# ----------------------------------------------------------------------
# Settings wiring in run_app
# ----------------------------------------------------------------------


def test_run_app_sdl_home_has_four_actions_with_a_settings_bundle(
    tmp_path, monkeypatch
) -> None:
    backend = FakeBackend(["quit"])
    instances = _patch_sdl_ui_with_backend(monkeypatch, backend)
    deps = {"runner": SyncRunner(), "net_probe": lambda url, timeout=4: True}
    code = _run_sdl_main_with_deps(tmp_path, deps)
    assert code == 0
    ui = instances[0]
    assert ui.settings_controller is not None
    assert home_actions(ui) == [
        ("search", "canvas.home.search"),
        ("history", "canvas.home.history"),
        ("exit", "canvas.home.exit"),
        ("settings", "canvas.home.settings"),
    ]


def test_run_app_sdl_settings_menu_changes_theme_and_persists(
    tmp_path, monkeypatch
) -> None:
    from core.settings import load_settings

    menu_actions = [
        "down",
        "down",
        "right",
        "right",
        "right",
        "east",
        "down",
        "right",
        "south",
        "quit",
    ]
    backends = [FakeBackend(menu_actions), FakeBackend(["quit"])]
    instances: list[SdlUI] = []
    real_ui = sdl_ui_module.SdlUI

    class PatchedSdlUI(real_ui):
        def __init__(self, *args, **kwargs):
            kwargs["backend"] = backends[len(instances)]
            super().__init__(*args, **kwargs)
            self.canvas = RecordingCanvas(self.width, self.height)
            instances.append(self)

    monkeypatch.setattr(sdl_ui_module, "SdlUI", PatchedSdlUI)
    deps = {
        "client": FakeClient([]),
        "search_provider": FakeProvider([]),
        "runner": SyncRunner(),
        "net_probe": lambda url, timeout=4: True,
    }
    args = [
        "--lang",
        "en",
        "--ui",
        "sdl",
        "--roms-root",
        str(tmp_path / "roms"),
        "--state-dir",
        str(tmp_path / "state"),
    ]
    assert main_module.main(args, deps=deps) == 0
    assert len(instances) == 1
    assert instances[0].theme_name == "matrix"
    settings_path = tmp_path / "state" / "settings.json"
    assert settings_path.is_file()
    stored, warnings = load_settings(settings_path)
    assert warnings == []
    assert stored.theme == "matrix"

    assert main_module.main(args, deps=deps) == 0
    assert len(instances) == 2
    assert instances[1].theme_name == "matrix"


def test_lang_auto_is_accepted_after_menu_changes_to_auto(
    tmp_path, monkeypatch, capsys
) -> None:
    _set_lang_env(monkeypatch, "es_ES.UTF-8")
    menu = ["down", "down", "right", "right", "right", "east"]
    menu += ["east", "up", "east", "south"]
    actions = menu + [f"char:{char}" for char in "/lang auto"] + ["start", "quit"]
    code, ui, _backend = _run_sdl_app_for_test(
        tmp_path,
        monkeypatch,
        actions,
        provider=FakeProvider([]),
        client=FakeClient([]),
        lang="en",
    )
    assert code == 0, capsys.readouterr().err
    assert ui.translator.language == "es"
    assert ui.transcript[-1][1] == ui.translator.t(
        "language.auto",
        language=LANGUAGE_NAMES["es"],
    )


def test_lang_auto_is_rejected_after_menu_changes_to_a_fixed_language(
    tmp_path, monkeypatch, capsys
) -> None:
    _set_lang_env(monkeypatch, "es_ES.UTF-8")
    menu = ["down", "down", "right", "right", "right", "east"]
    menu += ["east", "down", "east", "south"]
    actions = menu + [f"char:{char}" for char in "/lang auto"] + ["start", "quit"]
    code, ui, _backend = _run_sdl_app_for_test(
        tmp_path,
        monkeypatch,
        actions,
        provider=FakeProvider([]),
        client=FakeClient([]),
        lang=None,
    )
    assert code == 0, capsys.readouterr().err
    assert ui.translator.language == "en"
    expected = ui.translator.t(
        "commands.argument_usage",
        usage=ui.translator.t("commands.language.usage"),
    )
    assert ui.transcript[-1][1] == expected


def test_help_panel_in_non_english_catalog_shows_language_name_without_warnings(
    caplog,
) -> None:
    for lang in ("fr", "de", "it", "pt-BR"):
        ui = make_ui(lang=lang)
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            ui.show_help()
        assert ui.info_panel is not None
        rows = "\n".join(text for _style, text in ui.info_panel["rows"])
        expected_name = ui.translator.t(f"languages.{lang}")
        assert expected_name in rows, lang
        assert f"languages.{lang}" not in rows, lang
        missing = [
            record.getMessage()
            for record in caplog.records
            if "Missing translation key" in record.getMessage()
        ]
        assert not missing, (lang, missing)


def test_lang_without_arguments_prints_current_language_name_in_french(
    tmp_path, monkeypatch, capsys, caplog
) -> None:
    actions = [f"char:{char}" for char in "/lang"] + ["start", "quit"]
    with caplog.at_level(logging.WARNING):
        code, ui, _backend = _run_sdl_app_for_test(
            tmp_path,
            monkeypatch,
            actions,
            provider=FakeProvider([]),
            client=FakeClient([]),
            lang="fr",
        )
    assert code == 0, capsys.readouterr().err
    assert ui.translator.language == "fr"
    expected = ui.translator.t(
        "language.current", language=LANGUAGE_NAMES["fr"]
    )
    assert ui.transcript[-1][1] == expected
    assert LANGUAGE_NAMES["fr"] in ui.transcript[-1][1]
    assert not [
        record
        for record in caplog.records
        if "Missing translation key" in record.getMessage()
    ]


def test_lang_tag_prints_german_endonym_in_french_interface(
    tmp_path, monkeypatch, capsys, caplog
) -> None:
    actions = [f"char:{char}" for char in "/lang de"] + ["start", "quit"]
    with caplog.at_level(logging.WARNING):
        code, ui, _backend = _run_sdl_app_for_test(
            tmp_path,
            monkeypatch,
            actions,
            provider=FakeProvider([]),
            client=FakeClient([]),
            lang="fr",
        )
    assert code == 0, capsys.readouterr().err
    assert ui.translator.language == "de"
    expected = ui.translator.t(
        "language.changed", language=LANGUAGE_NAMES["de"]
    )
    assert ui.transcript[-1][1] == expected
    assert LANGUAGE_NAMES["de"] in ui.transcript[-1][1]
    assert not [
        record
        for record in caplog.records
        if "Missing translation key" in record.getMessage()
    ]


def test_run_app_sdl_without_bundle_keeps_three_actions(tmp_path) -> None:
    from core.app import run_app
    from core.config import ConfigOverrides, load_config

    cfg = load_config(
        ROOT / "config.yaml",
        overrides=ConfigOverrides(
            roms_root=str(tmp_path / "roms"),
            state_dir=str(tmp_path / "state"),
            lang="en",
        ),
        project_root=ROOT,
    )
    backend = FakeBackend(["quit"])
    ui = make_ui(cfg=cfg, backend=backend)
    deps = {
        "ui": ui,
        "client": FakeClient([]),
        "search_provider": FakeProvider([]),
        "runner": SyncRunner(),
    }
    code = run_app(cfg, deps, dry_run=True, ui_mode="sdl")
    assert code == 0
    assert ui.settings_controller is None
    assert home_actions(ui) == [
        ("search", "canvas.home.search"),
        ("history", "canvas.home.history"),
        ("exit", "canvas.home.exit"),
    ]


# ----------------------------------------------------------------------
# M3 header chips, idle exit, diagnostics panel and settings jobs
# ----------------------------------------------------------------------


class _StyledCanvas(Canvas):
    def __init__(self, width: int, height: int) -> None:
        super().__init__(width, height)
        self.text_draws: list[tuple[int, int, str, tuple, str]] = []

    def draw_text(self, x, y, text, color, font="normal", tracking=0):
        self.text_draws.append((int(x), int(y), str(text), tuple(color), str(font)))
        return super().draw_text(x, y, text, color, font, tracking)


class _QuietBackend:
    def __init__(self, actions: Any = ()) -> None:
        self.queue = deque(actions)
        self.presented = 0
        self.closed = False

    def present(self, canvas: Any) -> None:
        self.presented += 1

    def poll_events(self, timeout_ms: int = 0) -> list[str]:
        if self.queue:
            return [self.queue.popleft()]
        time.sleep(0.001)
        return []

    def close(self) -> None:
        self.closed = True


class _JobController(_StubController):
    def __init__(
        self,
        *,
        rows: Any = None,
        runner: Any = None,
        writer: Any = None,
        read_only: bool = False,
    ) -> None:
        self._rows = list(
            rows
            if rows is not None
            else (
                ("diagnostics", "action"),
                ("export_report", "action"),
                ("clear_history", "action"),
            )
        )
        self.diagnostics_runner = runner
        self.report_writer = writer
        self.read_only = read_only
        self.last_action_key = ""
        self.last_action_params: dict[str, Any] = {}
        self.perform_calls: list[str] = []

    def rows(self) -> list[tuple[str, str]]:
        return list(self._rows)

    def perform(self, action: str) -> None:
        self.perform_calls.append(action)
        if self.read_only:
            from core.settings import SettingsReadOnlyError

            raise SettingsReadOnlyError("read-only mode")


def test_header_draws_clock_and_battery_chips_only_when_enabled() -> None:
    ui = make_ui()
    ui.set_battery(SimpleNamespace(capacity=80, charging=False))
    ui.set_clock_text("12:34")

    ui.canvas.texts.clear()
    texts = render(ui)
    assert "12:34" not in texts
    assert "80%" not in texts

    ui.set_show_clock(True)
    ui.set_show_battery(True)
    ui.canvas.texts.clear()
    texts = render(ui)
    assert "12:34" in texts
    assert "80%" in texts

    ui.set_show_clock(False)
    ui.set_show_battery(False)
    ui.canvas.texts.clear()
    texts = render(ui)
    assert "12:34" not in texts
    assert "80%" not in texts

    # A malformed battery status hides the chip and never raises.
    ui.set_show_battery(True)
    for malformed in (
        SimpleNamespace(capacity="bad", charging=False),
        SimpleNamespace(capacity=True, charging=False),
        {"capacity": None, "charging": True},
        None,
    ):
        ui.set_battery(malformed)
        ui.canvas.texts.clear()
        texts = render(ui)
        assert "%" not in "\n".join(texts)


def test_header_english_clock_chip_preserves_no_break_space() -> None:
    from datetime import datetime
    from i18n.format import format_time

    clock_text = format_time(datetime(2024, 3, 5, 15, 7), "en")
    assert clock_text == "3:07\u00a0PM"
    ui = make_ui(lang="en")
    ui.set_clock_text(clock_text)
    ui.set_show_clock(True)
    ui.canvas.texts.clear()
    texts = render(ui)
    assert clock_text in texts
    assert "3:07 PM" not in texts

    ui.set_clock_text("3:07\u00a0PM\x00")
    ui.canvas.texts.clear()
    texts = render(ui)
    assert "3:07\u00a0PM" in texts


def test_header_battery_colors_by_capacity_and_charging() -> None:
    theme = get_theme(DEFAULT_THEME)
    cases = (
        (SimpleNamespace(capacity=10, charging=True), theme.lime),
        (SimpleNamespace(capacity=15, charging=False), theme.red),
        (SimpleNamespace(capacity=16, charging=False), theme.amber),
        (SimpleNamespace(capacity=30, charging=False), theme.amber),
        (SimpleNamespace(capacity=31, charging=False), theme.text),
        ({"capacity": 5, "charging": False}, theme.red),
    )
    for battery, expected in cases:
        ui = make_ui()
        ui.set_show_battery(True)
        ui.set_battery(battery)
        canvas = _StyledCanvas(ui.width, ui.height)
        render_ui(canvas, ui, now=10.0)
        capacity = (
            battery["capacity"]
            if isinstance(battery, dict)
            else battery.capacity
        )
        label = f"{capacity}%"
        matches = [entry for entry in canvas.text_draws if entry[2] == label]
        assert matches, label
        assert matches[-1][3] == expected, label


def test_header_chips_skip_when_tagline_collides() -> None:
    ui = make_ui()
    original_t = ui.translator.t
    long_tagline = "X" * 160

    def fake_t(key: str, **kwargs: Any) -> str:
        if key == "canvas.tagline":
            return long_tagline
        return original_t(key, **kwargs)

    ui.translator.t = fake_t  # type: ignore[method-assign]
    ui.set_show_clock(True)
    ui.set_show_battery(True)
    ui.set_clock_text("12:34")
    ui.set_battery(SimpleNamespace(capacity=55, charging=False))
    ui.canvas.texts.clear()
    texts = render(ui)
    assert "12:34" not in texts
    assert "55%" not in texts


def test_home_does_not_redraw_when_chips_are_off() -> None:
    now = [10.0]
    ticks: list[float] = []

    class TickingBackend:
        def __init__(self) -> None:
            self.polls = 0
            self.frames: list[bytes] = []
            self.closed = False

        def present(self, canvas: Canvas) -> None:
            self.frames.append(bytes(canvas.buffer))

        def poll_events(self, timeout_ms: int = 0) -> list[str]:
            self.polls += 1
            if self.polls <= 2:
                now[0] += 30.0
                return []
            return ["quit"]

        def close(self) -> None:
            self.closed = True

    backend = TickingBackend()
    ui = make_ui(backend=backend, clock=lambda: now[0])

    def tick(current: float) -> None:
        ticks.append(current)
        ui.set_battery(SimpleNamespace(capacity=75, charging=True))
        ui.set_clock_text("12:34")

    ui.set_tick_callback(tick)
    assert ui.run_prompt() is None
    assert len(ticks) >= 2
    assert backend.frames
    assert all(frame == backend.frames[0] for frame in backend.frames[1:])


def test_clock_text_change_marks_frame_dirty_once() -> None:
    ui = make_ui()
    ui.set_show_clock(True)
    assert ui.refresh(force=True, now=10.0) is True
    assert ui.refresh() is False

    ui.set_clock_text("12:00")
    assert ui._dirty is True
    ui.canvas.texts.clear()
    assert ui.refresh() is True
    assert ui._dirty is False
    assert "12:00" in ui.canvas.texts

    ui.set_clock_text("12:00")
    assert ui._dirty is False
    ui.set_clock_text("12:01")
    assert ui._dirty is True
    assert ui.refresh() is True
    assert ui._dirty is False

    ui.set_show_clock(False)
    assert ui.refresh() is True
    ui.set_clock_text("12:02")
    assert ui._dirty is False


def test_idle_warning_appears_in_last_twenty_seconds() -> None:
    from ui.sdl_views import FOOTER_RULE_Y

    now = [0.0]
    ui = make_ui(clock=lambda: now[0])
    assert ui.idle_timeout == 300.0
    assert ui.last_input_at is None
    assert ui.idle_remaining is None
    ui.set_idle_timeout(30.0)

    ui._tick_idle(now[0])
    assert ui.last_input_at == 0.0
    assert ui.idle_remaining is None

    now[0] = 11.0
    ui._tick_idle(now[0])
    assert ui.idle_remaining == 19
    assert ui._dirty is True

    canvas = _StyledCanvas(ui.width, ui.height)
    render_ui(canvas, ui, now=now[0])
    warning = ui.translator.t("idle.warning", seconds=19)
    matches = [item for item in canvas.text_draws if item[2] == warning]
    assert matches
    assert matches[0][4] == "normal"
    assert matches[0][1] + 22 <= FOOTER_RULE_Y

    # No redraw until the shown second actually changes.
    ui._dirty = False
    now[0] = 11.4
    ui._tick_idle(now[0])
    assert ui.idle_remaining == 19
    assert ui._dirty is False
    now[0] = 12.1
    ui._tick_idle(now[0])
    assert ui.idle_remaining == 18
    assert ui._dirty is True

    ui.reset_idle()
    assert ui.idle_remaining is None
    canvas = _StyledCanvas(ui.width, ui.height)
    render_ui(canvas, ui, now=now[0])
    assert ui.translator.t("idle.warning", seconds=18) not in [
        item[2] for item in canvas.text_draws
    ]


def test_idle_exit_quits_after_timeout_and_any_input_resets() -> None:
    now = [0.0]
    ui = make_ui(clock=lambda: now[0])
    ui.set_idle_timeout(30.0)
    ui._tick_idle(0.0)

    now[0] = 20.0
    ui._tick_idle(now[0])
    assert ui.idle_remaining == 10
    ui.handle_action("down")
    assert ui.last_input_at == 20.0
    assert ui.idle_remaining is None
    assert ui._quit_requested is False

    now[0] = 35.0
    ui._tick_idle(now[0])
    assert ui.idle_remaining == 15
    ui.handle_key(Key("up"))
    assert ui.last_input_at == 35.0
    assert ui.idle_remaining is None

    now[0] = 64.9
    ui._tick_idle(now[0])
    assert ui.idle_remaining == 1
    assert ui._quit_requested is False
    now[0] = 65.0
    ui._tick_idle(now[0])
    assert ui._quit_requested is True
    assert ui.key_reader.eof is True


def test_idle_paused_while_busy_and_during_startup() -> None:
    now = [0.0]
    ui = make_ui(clock=lambda: now[0])
    ui.set_idle_timeout(30.0)
    ui._tick_idle(0.0)

    now[0] = 100.0
    ui.set_busy("busy.working")
    ui._tick_idle(now[0])
    assert ui._quit_requested is False
    assert ui.idle_remaining is None
    ui.clear_busy()
    assert ui.last_input_at == 100.0
    ui._tick_idle(now[0])
    assert ui._quit_requested is False

    now[0] = 129.0
    ui._tick_idle(now[0])
    assert ui.idle_remaining == 1

    now2 = [1000.0]
    startup = make_ui(clock=lambda: now2[0], startup=True)
    startup.set_idle_timeout(30.0)
    startup.set_idle_timeout(-5)
    startup.set_idle_timeout("not-a-number")
    startup.set_idle_timeout(None)
    assert startup.idle_timeout == 30.0
    startup._tick_idle(now2[0])
    assert startup.last_input_at is None
    assert startup.idle_remaining is None
    assert startup._quit_requested is False
    startup.startup_stage = None
    startup._tick_idle(now2[0])
    assert startup.last_input_at == 1000.0
    assert startup._quit_requested is False
    now2[0] = 1031.0
    startup._tick_idle(now2[0])
    assert startup._quit_requested is True

    now3 = [0.0]
    disabled = make_ui(clock=lambda: now3[0])
    disabled.set_idle_timeout(0)
    disabled._tick_idle(0.0)
    now3[0] = 10000.0
    disabled._tick_idle(now3[0])
    assert disabled._quit_requested is False


def test_settings_status_resolves_params() -> None:
    controller = _JobController(rows=[("export_report", "action")])
    ui = make_ui(settings_controller=controller)
    assert ui.open_settings() is True
    ui._set_settings_status(
        "settings.done_report", "ok", file="diagnostics-20261222.txt"
    )
    assert ui.settings_status == "settings.done_report"
    assert ui.settings_status_key == "settings.done_report"
    assert ui.settings_status_kind == "ok"
    assert ui.settings_status_params == {"file": "diagnostics-20261222.txt"}

    ui.canvas.texts.clear()
    texts = render(ui)
    expected = ui.translator.t(
        "settings.done_report", file="diagnostics-20261222.txt"
    )
    assert expected in texts
    assert "{file}" not in "\n".join(texts)

    controller.last_action_key = "settings.done_report"
    controller.last_action_params = {"file": "later.txt"}
    ui._settings_perform("export_report")
    assert controller.perform_calls == ["export_report"]
    assert ui.settings_status == "settings.done_report"
    assert ui.settings_status_params == {"file": "later.txt"}
    ui.canvas.texts.clear()
    texts = render(ui)
    assert ui.translator.t("settings.done_report", file="later.txt") in texts


def test_settings_diagnostics_runs_runner_with_cancel() -> None:
    cancel_events: list[threading.Event] = []
    started = threading.Event()
    thread_info: dict[str, Any] = {}

    def runner(cancel: Any) -> list[tuple[str, str, str]]:
        assert isinstance(cancel, threading.Event)
        cancel_events.append(cancel)
        thread_info["daemon"] = threading.current_thread().daemon
        thread_info["name"] = threading.current_thread().name
        started.set()
        assert cancel.wait(2.0) is True
        return [("warn", "Network", "cancelled")]

    controller = _JobController(runner=runner)
    backend = _QuietBackend(["south"])
    ui = make_ui(backend=backend, settings_controller=controller)
    assert ui.open_settings() is True
    ui.handle_action("east")

    assert started.is_set()
    assert controller.perform_calls == []
    assert cancel_events and cancel_events[0].is_set()
    assert thread_info["daemon"] is True
    assert thread_info["name"] != "MainThread"
    assert ui.busy is False
    assert ui.cancel_requested is False
    assert ui.settings_status == "diagnostics.cancelled"
    assert ui.settings_status_kind == "ok"
    assert ui.settings_open is True
    assert ui.info_panel is None
    ui.canvas.texts.clear()
    assert ui.translator.t("diagnostics.cancelled") in "\n".join(render(ui))


def test_show_diagnostics_opens_info_panel_with_status_styles() -> None:
    from ui.sdl_views import _INFO_STYLES

    ui = make_ui()
    ui.show_diagnostics(
        [
            ("ok", "Python", "3.12"),
            ("warn", "Disk", "low"),
            ("fail", "Network\n\x1b[31mdown", "line1\x00line2"),
        ]
    )
    assert ui.info_panel is not None
    assert ui.info_panel["title"] == ui.translator.t("diagnostics.title")
    rows = ui.info_panel["rows"]
    assert [style for style, _text in rows] == ["ok", "warn", "fail"]
    assert rows[0][1] == (
        f"Python — {ui.translator.t('diagnostics.status.ok')}: 3.12"
    )
    assert rows[1][1] == (
        f"Disk — {ui.translator.t('diagnostics.status.warn')}: low"
    )
    assert "\x1b" not in rows[2][1]
    assert "\x00" not in rows[2][1]
    assert rows[2][1].startswith("Network down — ")
    assert _INFO_STYLES["fail"] == ("small", "red")

    canvas = _StyledCanvas(ui.width, ui.height)
    render_ui(canvas, ui, now=10.0)
    fail_text = [item for item in canvas.text_draws if "Network down" in item[2]]
    assert fail_text
    assert fail_text[-1][3] == get_theme(ui.theme_name).red


def test_settings_diagnostics_success_and_error() -> None:
    controller = _JobController(
        runner=lambda cancel: [
            ("ok", "Python", "3.12"),
            ("warn", "Disk", "low"),
        ]
    )
    ui = make_ui(backend=_QuietBackend(), settings_controller=controller)
    assert ui.open_settings() is True
    ui._settings_perform("diagnostics")
    assert controller.perform_calls == []
    assert ui.busy is False
    assert ui.info_panel is not None
    assert ui.info_panel["title"] == ui.translator.t("diagnostics.title")
    assert [style for style, _text in ui.info_panel["rows"]] == ["ok", "warn"]
    assert ui.settings_open is True

    def broken(cancel: Any) -> None:
        raise RuntimeError("boom")

    broken_controller = _JobController(runner=broken)
    ui2 = make_ui(
        backend=_QuietBackend(), settings_controller=broken_controller
    )
    assert ui2.open_settings() is True
    ui2._settings_perform("diagnostics")
    assert ui2.busy is False
    assert ui2.info_panel is None
    assert ui2.settings_open is True
    assert ui2.settings_status == "settings.status_error"
    assert ui2.settings_status_kind == "error"


def test_diagnostics_panel_opened_from_settings_is_interactive() -> None:
    runner_calls: list[Any] = []
    writer_calls: list[Any] = []

    def runner(cancel: Any) -> list[tuple[str, str, str]]:
        runner_calls.append(cancel)
        return [("ok", "Python", "3.12")]

    def writer(cancel: Any) -> Path:
        writer_calls.append(cancel)
        return Path("diagnostics-20261222.txt")

    controller = _JobController(
        rows=[("export_report", "action"), ("diagnostics", "action")],
        runner=runner,
        writer=writer,
    )
    ui = make_ui(backend=_QuietBackend(), settings_controller=controller)
    assert ui.open_settings() is True
    ui._settings_perform("diagnostics")
    assert ui.info_panel is not None
    assert ui.settings_open is True
    assert len(runner_calls) == 1

    scroll = ui.info_panel["scroll"]
    ui.handle_action("down")
    assert ui.info_panel is not None
    assert ui.info_panel["scroll"] == scroll + 24
    assert ui.settings_index == 0
    assert len(runner_calls) == 1

    ui.handle_action("south")
    assert ui.info_panel is None
    assert ui.settings_open is True
    assert len(runner_calls) == 1
    assert writer_calls == []

    # Reopening the panel keeps East on the panel, never on a hidden row.
    ui.show_diagnostics([("ok", "Python", "3.12")])
    assert ui.info_panel is not None
    ui.handle_action("east")
    assert ui.info_panel is None
    assert ui.settings_open is True
    assert writer_calls == []


def test_select_and_confirm_return_immediately_after_quit_requested() -> None:
    ui = make_ui(backend=_QuietBackend())
    ui._request_quit()
    assert ui.select(sample_options(3), "Candidates") is None
    assert ui.selection_active is False
    assert ui.confirm({"title": "Super Mario World"}) is False
    assert ui.confirm_active is False


def test_settings_export_report_runs_writer_and_sets_status(tmp_path) -> None:
    calls: list[threading.Event] = []

    def writer(cancel: Any) -> Path:
        assert isinstance(cancel, threading.Event)
        calls.append(cancel)
        return tmp_path / "diagnostics-20261222.txt"

    controller = _JobController(writer=writer)
    ui = make_ui(backend=_QuietBackend(), settings_controller=controller)
    assert ui.open_settings() is True
    ui._settings_perform("export_report")
    assert len(calls) == 1
    assert calls[0].is_set() is False
    assert ui.busy is False
    assert ui.settings_open is True
    assert ui.settings_status == "settings.done_report"
    assert ui.settings_status_kind == "ok"
    assert ui.settings_status_params == {"file": "diagnostics-20261222.txt"}
    ui.canvas.texts.clear()
    texts = render(ui)
    assert (
        ui.translator.t(
            "settings.done_report", file="diagnostics-20261222.txt"
        )
        in texts
    )

    cancel_event: list[threading.Event] = []

    def cancelling_writer(cancel: Any) -> Path | None:
        cancel_event.append(cancel)
        assert cancel.wait(2.0) is True
        return None

    cancel_controller = _JobController(writer=cancelling_writer)
    ui2 = make_ui(
        backend=_QuietBackend(["south"]),
        settings_controller=cancel_controller,
    )
    assert ui2.open_settings() is True
    ui2._settings_perform("export_report")
    assert cancel_event and cancel_event[0].is_set()
    assert ui2.busy is False
    assert ui2.settings_open is True
    assert ui2.settings_status == "settings.report_cancelled"
    assert ui2.settings_status_kind == "ok"

    none_controller = _JobController(writer=lambda cancel: None)
    ui_none = make_ui(
        backend=_QuietBackend(), settings_controller=none_controller
    )
    assert ui_none.open_settings() is True
    ui_none._settings_perform("export_report")
    assert ui_none.busy is False
    assert ui_none.settings_open is True
    assert ui_none.settings_status == "settings.report_cancelled"
    assert ui_none.settings_status_kind == "ok"

    def failing_writer(cancel: Any) -> Path:
        raise OSError("disk full")

    error_controller = _JobController(writer=failing_writer)
    ui3 = make_ui(
        backend=_QuietBackend(), settings_controller=error_controller
    )
    assert ui3.open_settings() is True
    ui3._settings_perform("export_report")
    assert ui3.busy is False
    assert ui3.settings_open is True
    assert ui3.settings_status == "settings.error_report"
    assert ui3.settings_status_kind == "error"


def test_settings_jobs_respect_read_only() -> None:
    runner_calls: list[Any] = []
    writer_calls: list[Any] = []
    controller = _JobController(
        runner=lambda cancel: runner_calls.append(cancel) or [],
        writer=lambda cancel: writer_calls.append(cancel) or Path("x"),
        read_only=True,
    )
    ui = make_ui(backend=_QuietBackend(), settings_controller=controller)
    assert ui.open_settings() is True
    ui._settings_perform("diagnostics")
    assert runner_calls == []
    assert ui.busy is False
    assert ui.settings_status == "settings.status_read_only_action"
    assert ui.settings_status_kind == "error"
    ui._settings_perform("export_report")
    assert writer_calls == []
    assert ui.settings_status == "settings.status_read_only_action"
    assert ui.settings_status_kind == "error"
    ui._settings_perform("clear_history")
    assert controller.perform_calls == ["clear_history"]
    assert ui.settings_status == "settings.status_read_only_action"
    assert ui.settings_status_kind == "error"


# ----------------------------------------------------------------------
# Selectable history panel
# ----------------------------------------------------------------------


def _history_records(count: int) -> list[dict[str, Any]]:
    """Return oldest-first records, matching StateStore.load_history()."""
    return [
        {
            "title": f"Game {index:02d}",
            "system": "snes" if index % 2 else "nes",
            "size_bytes": index * 1024,
            "timestamp": f"2026-12-{index:02d}T10:00:00Z",
            "path": f"/userdata/roms/snes/game-{index:02d}.sfc",
        }
        for index in range(1, count + 1)
    ]


def test_history_panel_lists_newest_first_and_renders_detail() -> None:
    records = _history_records(25)
    ui = make_ui(lang="es")
    ui.show_history(records)
    assert ui.history_active is True
    assert ui.modal_active is True
    assert ui.info_panel is None
    assert len(ui.history_records) == 20
    assert ui.history_records[0]["title"] == "Game 25"
    assert ui.history_records[-1]["title"] == "Game 06"
    assert ui.history_index == 0
    assert ui.history_scroll == 0
    assert ui.history_menu is None
    assert ui.history_confirm is False
    assert ui.history_status == ""

    texts = render(ui)
    joined = "\n".join(texts)
    assert ui.translator.t("history.title") in joined
    for title in ("Game 25", "Game 24", "Game 18"):
        assert title in joined, title
    assert "Game 17" not in joined
    selected = ui.history_records[0]
    assert selected["title"] in texts
    assert selected["system"] in texts
    assert format_size_for(ui.translator, selected["size_bytes"]) in texts
    assert format_date(selected["timestamp"], "es") in texts
    assert selected["path"] in texts
    for key in (
        "history.header_title",
        "history.header_system",
        "history.header_size",
        "history.header_date",
        "history.header_path",
    ):
        assert ui.translator.t(key) in texts

    ui2 = make_ui(lang="en")
    ui2.show_history({"records": _history_records(2)})
    assert [record["title"] for record in ui2.history_records] == [
        "Game 02",
        "Game 01",
    ]


def test_history_panel_cursor_paging_and_scroll() -> None:
    ui = make_ui(lang="en")
    ui.show_history(_history_records(20))
    ui.handle_action("up")
    assert ui.history_index == 0
    assert ui.history_scroll == 0
    for _ in range(8):
        ui.handle_action("down")
    assert ui.history_index == 8
    assert ui.history_scroll == 1
    ui.handle_action("up")
    assert ui.history_index == 7
    assert ui.history_scroll <= ui.history_index < ui.history_scroll + 8
    for _ in range(30):
        ui.handle_action("down")
    assert ui.history_index == 19
    assert ui.history_scroll == 12
    ui.handle_action("down")
    assert ui.history_index == 19
    for _ in range(30):
        ui.handle_action("up")
    assert ui.history_index == 0
    assert ui.history_scroll == 0

    ui.show_history(_history_records(20))
    ui.handle_action("next_view")
    assert ui.history_index == 8
    assert ui.history_scroll == 8
    ui.handle_action("next_view")
    assert ui.history_index == 16
    assert ui.history_scroll == 12
    ui.handle_action("prev_view")
    assert ui.history_index == 8
    assert ui.history_scroll == 1
    ui.handle_action("prev_view")
    assert ui.history_index == 0
    assert ui.history_scroll == 0


def test_history_menu_redownload_cancel_and_run_prompt() -> None:
    records = _history_records(3)
    ui = make_ui(lang="en")
    ui.show_history(records)
    ui.handle_action("down")
    assert ui.history_index == 1
    ui.handle_action("east")
    assert ui.history_menu == {"index": 0}
    joined = "\n".join(render(ui))
    for key in (
        "history.action_redownload",
        "history.action_delete",
        "history.action_cancel",
    ):
        assert ui.translator.t(key) in joined, key
    ui.handle_action("down")
    assert ui.history_menu == {"index": 1}
    ui.handle_action("down")
    assert ui.history_menu == {"index": 2}
    ui.handle_action("down")
    assert ui.history_menu == {"index": 2}
    ui.handle_action("up")
    assert ui.history_menu == {"index": 1}
    ui.handle_action("up")
    assert ui.history_menu == {"index": 0}
    ui.handle_action("up")
    assert ui.history_menu == {"index": 0}
    ui.handle_action("down")
    ui.handle_action("down")
    ui.handle_action("east")
    assert ui.history_menu is None
    assert ui.history_active is True
    assert len(ui.history_records) == 3

    backend = FakeBackend(["east", "east", "east"])
    prompt_ui = make_ui(
        lang="en", backend=backend, history_records_fn=lambda: records
    )
    prompt_ui.home_focus = "history"
    assert prompt_ui.run_prompt() == ""
    pending = prompt_ui.take_history_redownload()
    assert pending is not None
    assert pending["title"] == "Game 03"
    assert prompt_ui.take_history_redownload() is None
    assert prompt_ui.history_active is False
    assert prompt_ui.history_records == []
    assert prompt_ui.history_index == 0
    assert prompt_ui.history_menu is None
    assert prompt_ui.history_confirm is False
    assert prompt_ui.history_status == ""


def test_history_delete_confirmation_cancel_confirm_and_failure() -> None:
    calls: list[int] = []

    def delete(index: int) -> bool:
        calls.append(index)
        return True

    ui = make_ui(lang="es")
    ui.history_delete_fn = delete
    ui.show_history(_history_records(3))
    ui.handle_action("down")
    ui.handle_action("east")
    ui.handle_action("down")
    assert ui.history_menu == {"index": 1}
    ui.handle_action("east")
    assert ui.history_confirm is True
    assert ui.history_menu is None
    assert ui.history_confirm_index == 0
    joined = "\n".join(render(ui))
    assert ui.translator.t("history.confirm_delete") in joined
    assert ui.translator.t("settings.confirm_cancel") in joined
    assert ui.translator.t("settings.confirm_ok") in joined
    assert ui.translator.t("settings.confirm_title") in joined

    # Cancel is focused by default: East right away cancels without deleting.
    ui.handle_action("east")
    assert ui.history_confirm is False
    assert calls == []
    assert [r["title"] for r in ui.history_records] == [
        "Game 03",
        "Game 02",
        "Game 01",
    ]
    assert ui.history_index == 1

    ui.handle_action("east")
    ui.handle_action("down")
    ui.handle_action("east")
    ui.handle_action("right")
    assert ui.history_confirm_index == 1
    ui.handle_action("east")
    assert calls == [1]
    assert ui.history_confirm is False
    assert [r["title"] for r in ui.history_records] == ["Game 03", "Game 01"]
    assert ui.history_index == 1
    assert ui.history_status == "history.done_delete"
    ui.canvas.texts.clear()
    assert ui.translator.t("history.done_delete") in "\n".join(render(ui))

    def failing(index: int) -> bool:
        calls.append(index)
        return False

    ui.history_delete_fn = failing
    ui.handle_action("east")
    ui.handle_action("down")
    ui.handle_action("east")
    ui.handle_action("right")
    ui.handle_action("east")
    assert ui.history_confirm is False
    assert len(ui.history_records) == 2
    assert ui.history_status == "settings.status_error"
    ui.canvas.texts.clear()
    assert ui.translator.t("settings.status_error") in "\n".join(render(ui))

    def broken(index: int) -> bool:
        calls.append(index)
        raise RuntimeError("boom")

    ui.history_delete_fn = broken
    ui.handle_action("east")
    ui.handle_action("down")
    ui.handle_action("east")
    ui.handle_action("right")
    ui.handle_action("east")
    assert len(ui.history_records) == 2
    assert ui.history_status == "settings.status_error"

    # Without a callback the local entry is removed.
    ui.history_delete_fn = None
    ui.handle_action("east")
    ui.handle_action("down")
    ui.handle_action("east")
    ui.handle_action("right")
    ui.handle_action("east")
    assert [r["title"] for r in ui.history_records] == ["Game 03"]
    assert ui.history_status == "history.done_delete"


def test_history_confirm_navigation_and_deleting_last_entry() -> None:
    ui = make_ui(lang="en")
    calls: list[int] = []
    ui.history_delete_fn = lambda index: calls.append(index) or True
    ui.show_history(_history_records(1))
    ui.handle_action("east")
    ui.handle_action("down")
    ui.handle_action("east")
    assert ui.history_confirm is True
    ui.handle_action("right")
    assert ui.history_confirm_index == 1
    ui.handle_action("left")
    assert ui.history_confirm_index == 0
    ui.handle_action("down")
    assert ui.history_confirm_index == 1
    ui.handle_action("up")
    assert ui.history_confirm_index == 0
    ui.handle_action("south")
    assert ui.history_confirm is False
    assert calls == []
    assert len(ui.history_records) == 1

    ui.handle_action("east")
    ui.handle_action("down")
    ui.handle_action("east")
    ui.handle_action("down")
    ui.handle_action("enter")
    assert calls == [0]
    assert ui.history_records == []
    assert ui.history_index == 0
    assert ui.history_scroll == 0
    assert ui.history_active is True
    assert ui.history_status == "history.done_delete"
    joined = "\n".join(render(ui))
    assert ui.translator.t("history.empty") in joined
    assert ui.translator.t("history.done_delete") in joined
    ui.handle_action("south")
    assert ui.history_active is False


@pytest.mark.parametrize("result_value", [None, 0, False])
def test_history_delete_rejects_falsy_callback_and_clamps_index(
    result_value: Any,
) -> None:
    seen: list[int] = []

    def delete(index: int) -> Any:
        seen.append(index)
        return result_value

    ui = make_ui(lang="en")
    ui.history_delete_fn = delete
    ui.show_history(_history_records(3))
    ui.history_index = 99
    ui.history_confirm = True
    ui.history_confirm_index = 1
    ui._history_delete_selected()
    assert seen == [2]
    assert ui.history_index == 2
    assert ui.history_status == "settings.status_error"
    assert ui.history_confirm is False
    assert len(ui.history_records) == 3

    seen.clear()
    ui.history_index = -5
    ui.history_confirm = True
    ui.history_confirm_index = 1
    ui._history_delete_selected()
    assert seen == [0]
    assert ui.history_index == 0
    assert ui.history_status == "settings.status_error"
    assert len(ui.history_records) == 3


def test_history_empty_panel_and_modal_lifecycle() -> None:
    ui = make_ui(lang="en")
    ui.show_help()
    assert ui.info_panel is not None
    ui.show_history([])
    assert ui.history_active is True
    assert ui.info_panel is None
    assert ui.history_records == []
    assert ui.modal_active is True
    joined = "\n".join(render(ui))
    assert ui.translator.t("history.title") in joined
    assert ui.translator.t("history.empty") in joined
    for action in ("up", "down", "prev_view", "next_view", "east", "enter", "start"):
        ui.handle_action(action)
    assert ui.history_active is True
    assert ui.history_menu is None
    assert ui.history_confirm is False
    assert ui.history_index == 0
    ui.handle_action("south")
    assert ui.history_active is False
    assert ui.modal_active is False

    ui.show_history(_history_records(2))
    assert ui.modal_active is True
    ui.set_busy("busy.working")
    assert ui.busy is True
    assert ui.history_active is False
    assert ui.history_records == []
    ui.clear_busy()

    ui.show_history(_history_records(2))
    ui.close_history()
    assert ui.history_active is False
    assert ui.modal_active is False

    ui.show_history(_history_records(2))
    ui._request_quit()
    assert ui.history_active is False
    assert ui._quit_requested is True

    ui2 = make_ui(lang="en")
    ui2.show_history(_history_records(2))
    ui2.show_help()
    assert ui2.history_active is False
    assert ui2.info_panel is not None
    ui2.show_history(_history_records(2))
    assert ui2.info_panel is None
    assert ui2.history_active is True


def test_history_hints_fit_612_px_in_all_six_languages() -> None:
    canvas = Canvas(640, 480)
    max_width = 640 - 2 * 14
    for lang in ("en", "es", "fr", "de", "it", "pt-BR"):
        ui = make_ui(lang=lang)
        ui.show_history(_history_records(2))
        states = [
            ("list", False, None),
            ("menu", False, {"index": 0}),
            ("confirm", True, None),
        ]
        for name, confirm, menu in states:
            ui.history_confirm = confirm
            ui.history_menu = menu
            pairs = hint_pairs(ui, ui.translator)
            assert pairs, (lang, name)
            total = 0
            for position, (button, action) in enumerate(pairs):
                button_text = str(ui.translator.t(f"canvas.buttons.{button}"))
                badge_w = canvas.text_width(button_text, "small") + 10
                action_w = canvas.text_width(action, "small")
                item_w = badge_w + 5 + action_w
                if position:
                    total += 12
                total += item_w
            assert total <= max_width, (lang, name, total)
            joined = " ".join(action for _button, action in pairs)
            for key in (
                "hints.settings_move",
                "hints.settings_select",
                "hints.settings_back",
            ):
                assert ui.translator.t(key) in joined, (lang, name, key)
