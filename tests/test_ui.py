"""Tests for the Rich terminal UI."""

from __future__ import annotations

import importlib
import json
import logging
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any

cell_len = importlib.import_module("rich.cells").cell_len
Console = importlib.import_module("rich.console").Console

from core.models import (
    BiosStatus,
    CanonicalTarget,
    ConfirmationRequest,
    DownloadPlan,
    DownloadProgress,
    DownloadRecord,
    PathSpace,
    SpaceCheck,
)
from i18n import Translator
from i18n.format import format_mb, format_percent, format_size
from ui.input import EOF, Key, Wakeup
from ui.terminal_ui import (
    ConfirmationDetails,
    Option,
    RenderMode,
    TerminalUI,
    fit_cell,
    make_option,
    normalize_confirmation,
    truncate_cell,
)

ROOT = Path(__file__).resolve().parent.parent
KEYWORDS = json.loads((ROOT / "data" / "keywords.json").read_text(encoding="utf-8"))
COMMANDS = json.loads((ROOT / "data" / "commands.json").read_text(encoding="utf-8"))[
    "commands"
]


class ScriptedKeyReader:
    def __init__(self, events: list[Any]) -> None:
        self.events = list(events)
        self.timeouts: list[float] = []

    def wait(self, timeout_s: float, wake_fd: int | None = None) -> Any:
        self.timeouts.append(timeout_s)
        if self.events:
            return self.events.pop(0)
        return EOF


@dataclass
class FakeSuggestion:
    text: str
    insert: str
    kind: str = "prefix"


class FakePredictor:
    def __init__(self, suggestions: list[FakeSuggestion] | None = None) -> None:
        self.suggestions = list(suggestions or [])
        self.lang = "en"
        self.accepted: list[Any] = []

    def suggest(self, line: str, cursor: int, limit: int | None = None) -> list[Any]:
        if not line:
            return []
        items = list(self.suggestions)
        if limit is not None:
            items = items[:limit]
        return items

    def accept(self, suggestion: Any, line: str, cursor: int) -> tuple[str, int]:
        self.accepted.append(suggestion)
        text = getattr(suggestion, "insert", "")
        return text, len(text)

    def set_language(self, lang: str) -> None:
        self.lang = lang

    def learn_from_title(self, title: str) -> None:
        return None


def make_cfg(
    *,
    predictor: bool = True,
    max_suggestions: int = 4,
    max_results: int = 3,
    large_file_mb: int = 512,
    color: str = "auto",
) -> Any:
    return SimpleNamespace(
        ui=SimpleNamespace(
            language="en",
            max_results=max_results,
            large_file_mb=large_file_mb,
            color=color,
        ),
        input=SimpleNamespace(
            predictor=predictor,
            max_suggestions=max_suggestions,
        ),
    )


def make_ui(
    lang: str = "en",
    *,
    width: int = 64,
    height: int = 28,
    force_terminal: bool = True,
    predictor: Any = None,
    predictor_enabled: bool = True,
    max_suggestions: int = 4,
    max_results: int = 3,
    large_file_mb: int = 512,
    color: str = "auto",
    key_reader: Any = None,
    recent_titles_fn: Any = None,
    input_enabled: bool = True,
    refresh_hz: float = 8,
    clock: Any = None,
) -> tuple[TerminalUI, Console]:
    console = Console(
        file=StringIO(),
        force_terminal=force_terminal,
        width=width,
        height=height,
        record=True,
    )
    translator = Translator(lang)
    kwargs: dict[str, Any] = {}
    if clock is not None:
        kwargs["clock"] = clock
    ui = TerminalUI(
        console,
        translator,
        make_cfg(
            predictor=predictor_enabled,
            max_suggestions=max_suggestions,
            max_results=max_results,
            large_file_mb=large_file_mb,
            color=color,
        ),
        key_reader=key_reader,
        keywords=KEYWORDS,
        commands=COMMANDS,
        recent_titles_fn=recent_titles_fn,
        input_enabled=input_enabled,
        refresh_hz=refresh_hz,
        predictor=predictor,
        **kwargs,
    )
    return ui, console


def snapshot_lines(ui: TerminalUI, *, styled: bool = False) -> list[str]:
    width, height = ui._geometry()
    stream = StringIO()
    console = Console(
        file=stream,
        force_terminal=styled,
        color_system="standard" if styled else None,
        width=width,
        height=height,
    )
    console.print(ui.render_snapshot())
    return stream.getvalue().splitlines()


def snapshot_text(ui: TerminalUI) -> str:
    return "\n".join(snapshot_lines(ui))


def transcript_text(console: Console) -> str:
    return console.export_text()


def feed_text(ui: TerminalUI, text: str) -> None:
    for char in text:
        ui.handle_key(Key("char", char))


def options(count: int = 5) -> list[Option]:
    return [
        Option(
            index=index,
            title=f"Game Title {index}",
            region="USA" if index % 2 else "Europe",
            size_bytes=index * 1024 * 1024,
            source=f"source-{index}",
            filename=f"game-{index}.zip",
        )
        for index in range(1, count + 1)
    ]


def assert_widths(lines: list[str], width: int) -> None:
    for line in lines:
        assert cell_len(line) <= width, (cell_len(line), width, line)


# ----------------------------------------------------------------------
# Cell helpers
# ----------------------------------------------------------------------


def test_truncate_cell_handles_wide_and_combining_characters() -> None:
    assert truncate_cell("abc", 0) == ""
    assert truncate_cell("abc", -1) == ""
    assert truncate_cell("abc", 3) == "abc"
    assert truncate_cell("abcdef", 4) == "abc…"
    assert cell_len(truncate_cell("abcdef", 4)) == 4
    assert truncate_cell("中文字", 3) == "中…"
    assert truncate_cell("中文字", 4) == "中…"
    assert cell_len(truncate_cell("中文字", 4)) <= 4
    narrow = truncate_cell("中文字", 2)
    assert narrow in ("中", "…")
    assert cell_len(narrow) <= 2
    combined = "e\u0301x"
    assert truncate_cell(combined, 1, ellipsis="") == "e\u0301"
    assert truncate_cell(combined, 1) in ("e\u0301", "…")
    assert truncate_cell(combined, 2) == combined
    assert truncate_cell("e\u0301x", 2, ellipsis="") == combined
    assert truncate_cell("abc", 1, ellipsis="...") == "a"
    assert truncate_cell("abc", 1) == "…"


def test_fit_cell_pads_and_truncates_to_exact_cells() -> None:
    assert fit_cell("abc", 5) == "abc  "
    assert cell_len(fit_cell("abc", 5)) == 5
    assert cell_len(fit_cell("中文字", 4)) == 4
    assert fit_cell("abcdef", 4) == "abc…"
    assert fit_cell("abc", 0) == ""
    assert fit_cell("e\u0301", 3) == "e\u0301  "
    assert cell_len(fit_cell("e\u0301", 3)) == 3


def test_option_dat_fields_normalize_and_propagate() -> None:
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
    assert Option(index=2, title="Str", dat_verified="yes").dat_verified is True
    assert Option(index=3, title="Str", dat_verified="no").dat_verified is False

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
        {"title": "Unverified", "dat_verified": "false", "dat_name": None}
    ).dat_verified is False

    copied = make_option(verified, index=9)
    assert copied.index == 9
    assert copied.dat_verified is True
    assert copied.dat_name == "Game (USA)"

    verified.dat_verified = True
    verified.dat_name = "Game (Europe)"
    recopied = make_option(verified, index=10)
    assert recopied.dat_verified is True
    assert recopied.dat_name == "Game (Europe)"


# ----------------------------------------------------------------------
# Geometry, rendering and sanitization
# ----------------------------------------------------------------------


def test_render_geometry_widths_for_all_states() -> None:
    for width, height in ((64, 28), (60, 20), (40, 12)):
        ui, _console = make_ui(width=width, height=height)
        lines = snapshot_lines(ui)
        assert lines
        assert_widths(lines, width)
        assert len(lines) <= height

        ui.handle_key(Key("char", "a"))
        lines = snapshot_lines(ui)
        assert_widths(lines, width)
        assert len(lines) <= height

        ui.open_selection(options(5), "Choose")
        lines = snapshot_lines(ui)
        assert_widths(lines, width)
        assert len(lines) <= height

        ui.handle_key(Key("esc"))
        ui.open_confirmation(
            ConfirmationDetails(
                title="A very long title that should wrap across several lines without truncation",
                filename="game.zip",
                system="snes",
                size_bytes=10 * 1024 * 1024,
                source="https://archive.org/download/item/game.zip",
                dest_dir="/userdata/roms/snes",
                region="USA",
                space={"free_bytes": 4 * 1024 ** 3, "required_bytes": 20 * 1024 * 1024},
                warnings=["A warning line"],
            )
        )
        lines = snapshot_lines(ui)
        assert_widths(lines, width)
        assert len(lines) <= height
        ui.handle_key(Key("esc"))

        ui.open_keyboard()
        for _ in range(5):
            lines = snapshot_lines(ui)
            assert_widths(lines, width)
            assert len(lines) <= height
            ui.handle_key(Key("tab"))
        ui.handle_key(Key("esc"))

        ui.set_busy(
            "busy.downloading",
            DownloadProgress("downloading", 1024 * 1024, 4 * 1024 * 1024, 512 * 1024, 6),
        )
        lines = snapshot_lines(ui)
        assert_widths(lines, width)
        assert len(lines) <= height
        ui.clear_busy()


def test_title_truncated_in_table_and_full_in_confirmation() -> None:
    title = "Super Long Adventure Game With Many Words And A Unique Tail Marker ZZZEND"
    option = Option(
        index=1,
        title=title,
        region="USA",
        size_bytes=123456789,
        source="archive",
    )
    ui, _console = make_ui(width=64, height=28)
    ui.open_selection([option], "Candidates")
    table_text = snapshot_text(ui)
    assert "…" in table_text
    assert "ZZZEND" not in table_text
    ui.handle_key(Key("esc"))

    ui.open_confirmation(
        ConfirmationDetails(
            title=title,
            filename="game.zip",
            system="snes",
            size_bytes=123456789,
            source="https://archive.org/item",
            dest_dir="/userdata/roms/snes",
        )
    )
    confirmation_lines = snapshot_lines(ui)
    assert_widths(confirmation_lines, 64)
    joined = " ".join(" ".join(line.split()) for line in confirmation_lines)
    assert title in joined
    ui.handle_key(Key("esc"))


def test_markup_and_untrusted_text_are_literal() -> None:
    ui, console = make_ui(width=64, height=28)
    ui.show_message("[bold red]x")
    output = transcript_text(console)
    assert "[bold red]x" in output
    assert "\x1b[31m" not in output

    dirty_title = "\x1b[31m[bold red]x\x1b[0m\u202e\x07"
    option = Option(index=1, title=dirty_title, region="USA", size_bytes=10, source="s")
    ui.open_selection([option], "Choose")
    lines = snapshot_lines(ui)
    assert_widths(lines, 64)
    joined = "\n".join(lines)
    assert "[bold red]x" in joined
    assert "\x1b" not in joined
    assert "\u202e" not in joined
    assert "\x07" not in joined


def test_plain_mode_no_live_no_alternate_screen_and_echo() -> None:
    reader = ScriptedKeyReader([Key("char", "h"), Key("char", "i"), Key("enter")])
    ui, console = make_ui(
        width=60,
        height=20,
        force_terminal=False,
        key_reader=reader,
    )
    assert ui.mode is RenderMode.PLAIN
    assert ui.live is None
    result = ui.run_prompt()
    assert result == "hi"
    output = console.file.getvalue()
    assert "> hi" in output
    assert "\x1b[?1049h" not in output
    assert "\x1b[?47h" not in output
    assert "\x1b[?1047h" not in output

    ui.open_keyboard()
    ui.handle_key(Key("tab"))
    ui.close_keyboard()
    ui.open_selection(options(2), "Pick")
    ui.handle_key(Key("esc"))
    ui.open_confirmation(ConfirmationDetails(title="T", filename="f", system="s"))
    ui.handle_key(Key("esc"))
    ui.clear_view()
    output = console.file.getvalue()
    assert "---" in output
    assert "\x1b[?1049h" not in output
    assert "\x1b[?47h" not in output
    assert "\x1b[?1047h" not in output


def test_plain_mode_snapshots_on_dialog_and_color_modes() -> None:
    ui, console = make_ui(
        width=60,
        height=20,
        force_terminal=False,
        color="never",
    )
    assert ui.mode is RenderMode.PLAIN
    assert ui.console.no_color is True
    ui.open_keyboard()
    output = console.file.getvalue()
    assert "Letters" in output or "Letras" in output
    ui.close_keyboard()
    assert "\x1b[?1049" not in output

    colored, _colored_console = make_ui(
        width=60,
        height=20,
        force_terminal=False,
        color="always",
    )
    assert colored.mode is RenderMode.PLAIN
    assert colored.live is None
    assert colored.console.no_color is False


def test_live_flags_and_no_alternate_screen() -> None:
    ui, console = make_ui(width=64, height=28)
    assert ui.mode is RenderMode.LIVE
    assert ui.live is not None
    assert ui.live.auto_refresh is False
    assert ui.live._screen is False
    assert ui.live._redirect_stdout is False
    assert ui.live._redirect_stderr is False
    assert ui.live.transient is False
    with ui:
        assert ui._live_started is True
        ui.start()
        ui.handle_key(Key("char", "a"))
        ui.refresh()
        ui.clear_view()
    assert ui._live_started is False
    output = console.file.getvalue()
    assert "\x1b[?1049h" not in output
    assert "\x1b[?47h" not in output
    assert "\x1b[?1047h" not in output
    assert "\x1b[2J" in output


def test_explicit_refresh_throttle_with_fake_clock() -> None:
    now = [100.0]
    ui, _console = make_ui(width=64, height=28, clock=lambda: now[0])
    ui.start()
    assert ui.refresh_count == 0
    assert ui.refresh() is False
    now[0] = 100.2
    ui.handle_key(Key("char", "a"))
    assert ui.refresh(now=100.2) is True
    assert ui.refresh_count == 1
    now[0] = 100.25
    ui.handle_key(Key("char", "b"))
    assert ui.refresh(now=100.25) is False
    assert ui.refresh_count == 1
    now[0] = 100.35
    assert ui.refresh(now=100.35) is True
    assert ui.refresh_count == 2
    assert ui.refresh(now=101.0) is False
    ui.set_busy("busy.working")
    assert ui.refresh(now=101.0) is True
    assert ui.refresh(now=101.05) is False
    assert ui.refresh(now=101.2) is True
    ui.clear_busy()
    ui.close()


def test_refresh_hz_is_clamped_between_four_and_ten() -> None:
    ui_low, _ = make_ui(refresh_hz=1)
    assert ui_low.refresh_hz == 4.0
    ui_high, _ = make_ui(refresh_hz=99)
    assert ui_high.refresh_hz == 10.0
    assert ui_high.refresh_interval == 0.1


def test_resize_marks_and_refreshes() -> None:
    now = [10.0]
    ui, _console = make_ui(width=64, height=28, clock=lambda: now[0])
    ui.start()
    before = ui.refresh_count
    ui.on_resize()
    assert ui.resize_count == 1
    assert ui.resized is True
    assert ui.refresh_count == before + 1
    assert ui._last_refresh_time == 10.0
    ui.close()


# ----------------------------------------------------------------------
# Prompt input, suggestions, history and commands
# ----------------------------------------------------------------------


def test_run_prompt_submit_history_and_eof() -> None:
    reader = ScriptedKeyReader(
        [
            Key("char", "a"),
            Key("char", "b"),
            Key("enter"),
            Key("char", "c"),
            Key("enter"),
            EOF,
        ]
    )
    ui, console = make_ui(key_reader=reader)
    assert ui.run_prompt() == "ab"
    assert ui.run_prompt() == "c"
    assert ui.run_prompt() is None
    assert ui.history == ["ab", "c"]
    assert "> ab" in transcript_text(console)


def test_editing_cursor_backspace_and_max_length() -> None:
    ui, _console = make_ui()
    feed_text(ui, "abc")
    assert ui.buffer == "abc"
    assert ui.cursor == 3
    ui.handle_key(Key("left"))
    assert ui.cursor == 2
    ui.handle_key(Key("backspace"))
    assert ui.buffer == "ac"
    assert ui.cursor == 1
    ui.handle_key(Key("right"))
    assert ui.cursor == 2
    ui.handle_key(Key("backspace"))
    assert ui.buffer == "a"
    ui.handle_key(Key("left"))
    ui.handle_key(Key("backspace"))
    assert ui.buffer == "a"
    assert ui.cursor == 0
    for _ in range(510):
        ui.handle_key(Key("char", "x"))
    assert len(ui.buffer) == 500
    assert ui.cursor == 499


def test_ctrl_c_empty_shows_exit_hint_and_does_not_exit() -> None:
    ui, console = make_ui()
    ui.handle_key(Key("ctrl_c"))
    output = transcript_text(console)
    assert ui.translator.t("hints.use_exit") in output
    feed_text(ui, "abc")
    ui.handle_key(Key("ctrl_c"))
    assert ui.buffer == ""
    assert ui.cursor == 0


def test_suggestions_navigation_and_tab_accept() -> None:
    predictor = FakePredictor(
        [FakeSuggestion("mario", "mario"), FakeSuggestion("metroid", "metroid")]
    )
    ui, _console = make_ui(predictor=predictor)
    ui.handle_key(Key("char", "m"))
    assert [item.text for item in ui.suggestions] == ["mario", "metroid"]
    assert ui.suggestion_index == 0
    ui.handle_key(Key("down"))
    assert ui.suggestion_index == 1
    ui.handle_key(Key("up"))
    assert ui.suggestion_index == 0
    ui.handle_key(Key("tab"))
    assert ui.buffer == "mario"
    assert predictor.accepted
    ui.handle_key(Key("esc"))
    assert ui.buffer == "mario" or ui.buffer == ""
    ui.handle_key(Key("esc"))
    assert ui.buffer == ""


def test_suggestions_dismissed_until_next_text_change() -> None:
    predictor = FakePredictor([FakeSuggestion("mario", "mario")])
    ui, _console = make_ui(predictor=predictor)
    ui.handle_key(Key("char", "m"))
    assert ui.suggestions
    ui.handle_key(Key("esc"))
    assert ui.suggestions == []
    assert ui.buffer == "m"
    ui.handle_key(Key("char", "a"))
    assert ui.suggestions
    assert ui.buffer == "ma"


def test_history_navigation_preserves_draft_and_caps_at_fifty() -> None:
    ui, _console = make_ui()
    for index in range(60):
        feed_text(ui, str(index))
        ui.handle_key(Key("enter"))
    assert len(ui.history) == 50
    assert ui.history[0] == "10"
    assert ui.history[-1] == "59"
    feed_text(ui, "draft")
    ui.handle_key(Key("up"))
    assert ui.buffer == "59"
    ui.handle_key(Key("up"))
    assert ui.buffer == "58"
    ui.handle_key(Key("down"))
    assert ui.buffer == "59"
    ui.handle_key(Key("down"))
    assert ui.buffer == "draft"
    ui.handle_key(Key("down"))
    assert ui.buffer == "draft"


def test_predictor_disabled_shows_no_suggestions_and_tab_accepts_nothing() -> None:
    predictor = FakePredictor([FakeSuggestion("mario", "mario")])
    ui, _console = make_ui(
        predictor=predictor,
        predictor_enabled=False,
    )
    ui.history = ["previous"]
    ui._reset_history_nav()
    ui.handle_key(Key("char", "m"))
    assert ui.suggestions == []
    ui.handle_key(Key("tab"))
    assert ui.buffer == "m"
    ui.handle_key(Key("up"))
    assert ui.buffer == "previous"
    ui.handle_key(Key("down"))
    assert ui.buffer == "m"


def test_slash_command_dropdown_from_data_and_completion() -> None:
    ui, _console = make_ui()
    ui.handle_key(Key("char", "/"))
    assert len(ui.suggestions) == len(COMMANDS)
    first = COMMANDS[0]
    assert ui.suggestions[0].insert == first["name"]
    assert ui.suggestions[0].label == ui.translator.t(first["i18n_key"])
    ui.handle_key(Key("down"))
    assert ui.suggestion_index == 1
    ui.handle_key(Key("up"))
    ui.handle_key(Key("tab"))
    assert ui.buffer == first["name"]
    ui.handle_key(Key("enter"))
    assert ui._submitted_text == first["name"]
    ui._submitted_text = None
    assert ui.buffer == ""


def test_slash_command_alias_filters_and_exact_enter_submits() -> None:
    first = COMMANDS[0]
    alias = first["aliases"][0]
    reader = ScriptedKeyReader(
        [Key("char", char) for char in alias] + [Key("enter")]
    )
    ui, _console = make_ui(key_reader=reader)
    result = ui.run_prompt()
    assert result == alias


def test_horizontal_scroll_keeps_cursor_visible_with_cell_width() -> None:
    ui, _console = make_ui(width=40, height=12)
    text = "START-" + "x" * 80 + "-END"
    feed_text(ui, text)
    lines = snapshot_lines(ui)
    assert_widths(lines, 40)
    input_line = next(line for line in lines if line.startswith(">"))
    assert "START" not in input_line
    assert "-END" in input_line
    assert cell_len(input_line) <= 40
    ui.handle_key(Key("left"))
    lines = snapshot_lines(ui)
    assert_widths(lines, 40)

    ui2, _console2 = make_ui(width=40, height=12)
    feed_text(ui2, "中" * 30)
    lines2 = snapshot_lines(ui2)
    assert_widths(lines2, 40)
    input_line2 = next(line for line in lines2 if line.startswith(">"))
    stripped = input_line2[2:]
    assert stripped
    assert not stripped[0].startswith("\u0301")


def test_input_cursor_reverse_style_in_snapshot() -> None:
    ui, _console = make_ui()
    ui.handle_key(Key("char", "a"))
    styled = "\n".join(snapshot_lines(ui, styled=True))
    assert "\x1b[7m" in styled


# ----------------------------------------------------------------------
# Keyboard modal
# ----------------------------------------------------------------------


def test_keyboard_opens_with_start_on_empty_and_edits() -> None:
    ui, _console = make_ui()
    ui.handle_key(Key("enter"))
    assert ui.keyboard_open
    assert ui.picker.layer == "letters"
    assert ui.buffer == ""
    ui.handle_key(Key("right"))
    assert ui.picker.index == 1
    ui.handle_key(Key("down"))
    assert ui.picker.index > 1
    selected = ui.picker.selected_item
    assert selected is not None
    ui.handle_key(Key("enter"))
    assert ui.buffer == selected.value
    assert ui.keyboard_open
    ui.handle_key(Key("char", " "))
    assert ui.buffer.endswith(" ")
    ui.handle_key(Key("backspace"))
    assert not ui.buffer.endswith(" ")
    assert ui.keyboard_open
    ui.handle_key(Key("char", "é"))
    assert ui.buffer.endswith("é")
    ui.handle_key(Key("esc"))
    assert not ui.keyboard_open
    assert ui.buffer


def test_keyboard_tab_cycles_five_layers_and_close_cell() -> None:
    ui, _console = make_ui(lang="es")
    ui.open_keyboard()
    seen = [ui.picker.layer]
    for _ in range(4):
        ui.handle_key(Key("tab"))
        seen.append(ui.picker.layer)
    assert tuple(seen) == ("letters", "accents", "symbols", "commands", "close")
    assert ui.picker.items[0].label == ui.translator.t("keyboard.close")
    assert ui.picker.items[1].label == ui.translator.t("keyboard.quit")
    assert ui.picker.items[2].label == ui.translator.t("keyboard.cancel")
    assert len(ui.picker.items) == 3
    ui.handle_key(Key("enter"))
    assert not ui.keyboard_open
    assert ui.buffer == ""

    ui.open_keyboard()
    ui.handle_key(Key("shift_tab"))
    assert ui.picker.layer == "close"
    ui.handle_key(Key("down"))
    ui.handle_key(Key("down"))
    ui.handle_key(Key("enter"))
    assert not ui.keyboard_open
    assert ui._quit_requested is False


def test_keyboard_close_cell_keeps_text_and_cancel_clears() -> None:
    ui, _console = make_ui()
    ui.open_keyboard()
    ui.handle_key(Key("enter"))
    first = ui.buffer
    assert first
    close_index = next(
        index
        for index, item in enumerate(ui.picker.items)
        if item.kind == "close"
    )
    ui.picker.index = close_index
    ui.handle_key(Key("enter"))
    assert not ui.keyboard_open
    assert ui.buffer == first

    ui.handle_key(Key("ctrl_c"))
    assert ui.buffer == ""
    ui.open_keyboard()
    ui.picker.set_layer("close")
    ui.handle_key(Key("down"))
    ui.handle_key(Key("down"))
    ui.handle_key(Key("enter"))
    assert not ui.keyboard_open
    assert ui.buffer == ""


def test_keyboard_quit_cell_requests_exit() -> None:
    ui, _console = make_ui()
    ui.open_keyboard()
    ui.handle_key(Key("shift_tab"))
    ui.handle_key(Key("down"))
    assert ui.picker.selected_item is not None
    assert ui.picker.selected_item.kind == "quit"
    ui.handle_key(Key("enter"))
    assert not ui.keyboard_open
    assert ui._quit_requested is True

    reader = ScriptedKeyReader(
        [Key("enter"), Key("shift_tab"), Key("down"), Key("enter")]
    )
    quitting, _console2 = make_ui(key_reader=reader)
    assert quitting.run_prompt() is None
    assert quitting._quit_requested is True
    assert not quitting.keyboard_open


def test_keyboard_recent_titles_from_history_layer_insert_without_execute() -> None:
    titles = ["Super Mario World", "super mario world", "Metal Gear Solid"]
    ui, _console = make_ui(recent_titles_fn=lambda: titles)
    ui.open_keyboard()
    ui.picker.set_layer("commands")
    recent_items = [
        (index, item)
        for index, item in enumerate(ui.picker.items)
        if item.kind == "recent"
    ]
    assert [item.value for _index, item in recent_items] == [
        "Super Mario World",
        "Metal Gear Solid",
    ]
    index, item = recent_items[1]
    ui.picker.index = index
    ui.handle_key(Key("enter"))
    assert not ui.keyboard_open
    assert ui.buffer == item.value
    assert ui._submitted_text is None


def test_keyboard_enter_cell_submits_and_closes_like_start() -> None:
    ui, _console = make_ui()
    ui.open_keyboard()
    ui.handle_key(Key("enter"))  # types q
    assert ui.buffer == "q"
    submit_index = next(
        index for index, item in enumerate(ui.picker.items) if item.kind == "submit"
    )
    ui.picker.index = submit_index
    ui.handle_key(Key("enter"))
    assert not ui.keyboard_open
    assert ui.buffer == ""
    assert ui._submitted_text == "q"


def test_keyboard_commands_layer_inserts_and_closes() -> None:
    ui, _console = make_ui()
    ui.open_keyboard()
    ui.picker.set_layer("commands")
    command_item = next(
        item for item in ui.picker.items if item.kind == "command"
    )
    index = ui.picker.items.index(command_item)
    ui.picker.index = index
    ui.handle_key(Key("enter"))
    assert not ui.keyboard_open
    assert ui.buffer == command_item.value


def test_keyboard_help_localized_and_fits_compact() -> None:
    for lang in ("en", "es"):
        ui, _console = make_ui(lang=lang, width=40, height=12)
        ui.open_keyboard()
        lines = snapshot_lines(ui)
        assert_widths(lines, 40)
        assert len(lines) <= 12
        hint = ui.translator.t("hints.compact_keyboard")
        assert hint in "\n".join(lines)
        assert "oeste" not in "\n".join(lines).lower()
        assert "west" not in "\n".join(lines).lower()


def test_keyboard_accents_layer_paginates_at_60x20_and_fits_at_40x12() -> None:
    from ui.keyboard import ACCENTS

    ui, _console = make_ui(width=60, height=20)
    ui.open_keyboard()
    ui.handle_key(Key("tab"))
    assert ui.picker.layer == "accents"
    lines = snapshot_lines(ui)
    assert_widths(lines, 60)
    assert len(lines) <= 20
    text = "\n".join(lines)
    assert ui.translator.t("keyboard.page_indicator", pos=1, total=29) in text
    for glyph in ACCENTS:
        assert glyph in text

    compact, _console = make_ui(width=40, height=12)
    compact.open_keyboard()
    compact.handle_key(Key("tab"))
    assert compact.picker.layer == "accents"
    lines = snapshot_lines(compact)
    assert_widths(lines, 40)
    assert len(lines) <= 12
    text = "\n".join(lines)
    for glyph in ACCENTS:
        assert glyph in text


# ----------------------------------------------------------------------
# Selection modal
# ----------------------------------------------------------------------


def test_selection_arrows_enter_and_esc() -> None:
    reader = ScriptedKeyReader([Key("down"), Key("down"), Key("up"), Key("enter")])
    ui, console = make_ui(key_reader=reader)
    selected = ui.select(options(5), "Candidates")
    assert selected == 2
    output = transcript_text(console)
    assert ui.translator.t("selection.candidate_selected", title="Game Title 2") in output
    assert not ui.selection_active

    reader = ScriptedKeyReader([Key("esc")])
    ui2, _ = make_ui(key_reader=reader)
    assert ui2.select(options(3), "Candidates") is None
    assert not ui2.selection_active


def test_selection_backspace_empty_is_noop_and_tab_opens_keyboard() -> None:
    ui, _console = make_ui()
    ui.open_selection(options(3), "Candidates")
    ui.handle_key(Key("backspace"))
    assert ui.selection_active
    assert ui.selection_index == 0
    assert ui.buffer == ""
    ui.handle_key(Key("tab"))
    assert ui.keyboard_open
    assert ui.selection_active
    ui.handle_key(Key("esc"))
    assert not ui.keyboard_open
    assert ui.selection_active
    ui.handle_key(Key("esc"))
    assert not ui.selection_active
    assert ui.selection_result is None


def test_selection_text_resolution_and_invalid_hint() -> None:
    calls: list[str] = []

    def resolve(text: str) -> int | None:
        calls.append(text)
        if text == "usa":
            return 3
        return None

    ui, console = make_ui()
    ui.open_selection(options(5), "Candidates", resolve_text=resolve)
    feed_text(ui, "usa")
    assert ui.buffer == "usa"
    ui.handle_key(Key("enter"))
    assert calls == ["usa"]
    assert ui.selection_result == 3
    assert not ui.selection_active

    ui.open_selection(options(5), "Candidates", resolve_text=resolve)
    feed_text(ui, "nope")
    ui.handle_key(Key("enter"))
    assert ui.selection_active
    assert ui.buffer == ""
    assert ui.translator.t("selection.invalid") in transcript_text(console)


def test_selection_local_fallback_without_resolve_text() -> None:
    ui, _console = make_ui()
    ui.open_selection(options(5), "Candidates")
    feed_text(ui, "4")
    ui.handle_key(Key("enter"))
    assert ui.selection_result == 4


def test_selection_with_eight_options_fits_all_geometries_and_scrolls() -> None:
    for width, height in ((64, 28), (60, 20), (40, 12)):
        ui, _console = make_ui(width=width, height=height)
        ui.open_selection(options(8), "Candidates", initial_index=7)
        lines = snapshot_lines(ui)
        assert_widths(lines, width)
        assert len(lines) <= height
        text = snapshot_text(ui)
        assert "Game Title 8" in text
        assert ui.selection_index == 7


def test_open_selection_initial_index_is_clamped() -> None:
    ui, _console = make_ui()
    ui.open_selection(options(5), "Candidates", initial_index=3)
    assert ui.selection_index == 3
    ui.open_selection(options(5), "Candidates", initial_index=99)
    assert ui.selection_index == 4
    ui.open_selection(options(5), "Candidates", initial_index=-2)
    assert ui.selection_index == 0
    ui.open_selection(options(5), "Candidates", initial_index="invalid")
    assert ui.selection_index == 0


def test_selection_clamps_and_paginates_and_hides_compact_columns() -> None:
    ui, _console = make_ui(width=64, height=28)
    ui.open_selection(options(5), "Candidates")
    for _ in range(10):
        ui.handle_key(Key("down"))
    assert ui.selection_index == 4
    ui.handle_key(Key("up"))
    ui.handle_key(Key("up"))
    assert ui.selection_index == 2
    lines = snapshot_lines(ui)
    assert_widths(lines, 64)
    text = "\n".join(lines)
    assert ui.translator.t("selection.headers.source") in text
    assert ui.translator.t("selection.headers.region") in text
    assert "3/5" in text
    ui.handle_key(Key("esc"))

    compact_ui, _ = make_ui(width=40, height=12)
    compact_ui.open_selection(options(5), "Candidates")
    compact_lines = snapshot_lines(compact_ui)
    assert_widths(compact_lines, 40)
    compact_text = "\n".join(compact_lines)
    assert compact_ui.translator.t("selection.headers.source") not in compact_text
    assert compact_ui.translator.t("selection.headers.region") not in compact_text
    assert compact_ui.translator.t("selection.headers.title") in compact_text
    assert "1/5" in compact_text


def test_selection_table_row_highlight_and_title_cells() -> None:
    ui, _console = make_ui()
    ui.open_selection([Option(index=1, title="中文游戏名称很长", region="USA", size_bytes=10)], "T")
    lines = snapshot_lines(ui)
    assert_widths(lines, 64)
    styled = "\n".join(snapshot_lines(ui, styled=True))
    assert "\x1b[7m" in styled


def test_selection_verified_badge_and_geometry_all_sizes() -> None:
    for width, height in ((64, 28), (60, 20), (40, 12)):
        for lang in ("en", "es"):
            ui, _console = make_ui(lang=lang, width=width, height=height)
            verified = Option(
                index=1,
                title="Game",
                region="USA",
                size_bytes=1024,
                source="archive",
                filename="game.sfc",
                dat_verified=True,
                dat_name="Canonical Game",
            )
            plain = Option(
                index=2,
                title="Other",
                region="USA",
                size_bytes=2048,
                source="archive",
                filename="other.sfc",
                dat_verified=False,
                dat_name="Hidden Dat Name",
            )
            ui.open_selection([verified, plain], "Candidates")
            lines = snapshot_lines(ui)
            assert_widths(lines, width)
            assert len(lines) <= height
            text = snapshot_text(ui)
            assert ui.translator.t("canvas.dat.badge") in text
            assert "Hidden Dat Name" not in text

    unverified_ui, _console = make_ui(width=64, height=28)
    unverified_ui.open_selection(options(2), "Candidates")
    assert unverified_ui.translator.t("canvas.dat.badge") not in snapshot_text(
        unverified_ui
    )


# ----------------------------------------------------------------------
# Confirmation modal
# ----------------------------------------------------------------------


def test_confirmation_buttons_focus_arrows_and_enter() -> None:
    ui, _console = make_ui()
    ui.open_confirmation(
        ConfirmationDetails(
            title="Super Mario World",
            filename="smw.zip",
            system="snes",
            size_bytes=1024,
            source="https://archive.org/x",
            dest_dir="/userdata/roms/snes",
        )
    )
    assert ui.confirm_focus == 0
    assert ui.translator.t("confirm.confirm") in snapshot_text(ui)
    assert ui.translator.t("confirm.cancel") in snapshot_text(ui)
    ui.handle_key(Key("right"))
    assert ui.confirm_focus == 1
    ui.handle_key(Key("left"))
    assert ui.confirm_focus == 0
    ui.handle_key(Key("down"))
    assert ui.confirm_focus == 1
    ui.handle_key(Key("enter"))
    assert not ui.confirm_active
    assert ui.confirm_result is False

    ui.open_confirmation(ConfirmationDetails(title="T", filename="f", system="s"))
    ui.handle_key(Key("enter"))
    assert ui.confirm_result is True


def test_confirmation_yes_no_words_from_keywords_data() -> None:
    yes_tokens = [token for token in KEYWORDS["confirm_yes"] if token]
    no_tokens = [token for token in KEYWORDS["confirm_no"] if token]
    accented_yes = next(
        (token for token in yes_tokens if any(ord(ch) > 127 for ch in token)),
        yes_tokens[0],
    )
    ui, _console = make_ui()
    ui.open_confirmation(ConfirmationDetails(title="T", filename="f", system="s"))
    feed_text(ui, accented_yes.upper())
    ui.handle_key(Key("enter"))
    assert ui.confirm_result is True

    ui.open_confirmation(ConfirmationDetails(title="T", filename="f", system="s"))
    feed_text(ui, no_tokens[0])
    ui.handle_key(Key("enter"))
    assert ui.confirm_result is False


def test_confirmation_invalid_word_shows_hint_and_keeps_modal() -> None:
    ui, console = make_ui()
    ui.open_confirmation(ConfirmationDetails(title="T", filename="f", system="s"))
    feed_text(ui, "maybe")
    assert ui.confirm_buffer == "maybe"
    ui.handle_key(Key("enter"))
    assert ui.confirm_active
    assert ui.confirm_buffer == ""
    assert ui.translator.t("confirm.invalid") in transcript_text(console)


def test_confirmation_cancel_keys_and_noop_keys() -> None:
    for key in (Key("esc"), Key("tab"), Key("ctrl_c")):
        ui, _console = make_ui()
        ui.open_confirmation(ConfirmationDetails(title="T", filename="f", system="s"))
        ui.handle_key(key)
        assert not ui.confirm_active
        assert ui.confirm_result is False

    ui, _console = make_ui()
    ui.open_confirmation(ConfirmationDetails(title="T", filename="f", system="s"))
    ui.handle_key(Key("backspace"))
    assert ui.confirm_active
    assert ui.confirm_focus == 0
    ui.handle_key(Key("char", "b"))
    assert ui.confirm_active
    assert ui.confirm_buffer == "b"
    assert ui.confirm_focus == 0


def test_confirmation_from_request_plan_and_dict() -> None:
    target = CanonicalTarget(
        url="https://archive.org/download/item/game.zip",
        system="snes",
        filename="game.zip",
        size_bytes=50 * 1024 * 1024,
        title="Game",
        source="archive.org",
    )
    space = SpaceCheck(
        ok=True,
        same_filesystem=True,
        download_bytes=50 * 1024 * 1024,
        extract_bytes=0,
        reserve_bytes=1024 ** 3,
        required_bytes=1024 ** 3 + 50 * 1024 * 1024,
        free_bytes=4 * 1024 ** 3,
        missing_bytes=0,
        paths=[
            PathSpace(
                label="roms",
                path="/userdata/roms",
                free_bytes=4 * 1024 ** 3,
                required_bytes=50 * 1024 * 1024,
                missing_bytes=0,
                ok=True,
            )
        ],
    )
    bios = BiosStatus(
        system="snes",
        bios_required=True,
        ok=False,
        required=["bios.bin"],
        present=[],
        missing=["bios.bin"],
    )
    plan = DownloadPlan(
        target=target,
        system="snes",
        filename="game.zip",
        dest_dir="/userdata/roms/snes",
        url=target.url,
        size_bytes=target.size_bytes,
        space=space,
        bios=bios,
        warnings=["existing warning"],
        needs_confirmation=True,
    )
    request = plan.confirmation_request()
    assert isinstance(request, ConfirmationRequest)
    normalized = normalize_confirmation(plan)
    assert normalized.title == "Game"
    assert normalized.system == "snes"
    assert normalized.filename == "game.zip"
    assert normalized.source == target.url
    assert normalized.dest_dir == "/userdata/roms/snes"
    assert normalized.size_bytes == target.size_bytes
    assert normalized.space is not None
    assert normalized.bios is not None
    assert normalized.warnings == ["existing warning"]

    request_normalized = normalize_confirmation(request)
    assert request_normalized.title == "Game"
    assert request_normalized.system == "snes"
    assert request_normalized.dest_dir == "/userdata/roms/snes"

    dict_normalized = normalize_confirmation(
        {
            "title": "Other",
            "system": "psx",
            "filename": "disc.cue",
            "url": "https://archive.org/other",
            "dest_dir": "/userdata/roms/psx",
            "size_bytes": 2048,
            "region": "Europe",
            "warnings": "one warning",
            "bundle": True,
            "needs_confirmation": True,
            "unknown_extension": "cue",
            "collision": "/userdata/roms/psx/disc.cue",
            "m3u": "/userdata/roms/psx/game.m3u",
            "disk_usage": 95,
        }
    )
    assert dict_normalized.bundle is True
    assert dict_normalized.unknown_extension == "cue"
    assert dict_normalized.disk_usage == 95

    ui, _console = make_ui()
    ui.open_confirmation(plan)
    lines = snapshot_lines(ui)
    assert_widths(lines, 64)
    text = "\n".join(lines)
    assert "Game" in text
    assert ui.translator.t("confirm.labels.system") in text
    assert "game.zip" in text
    assert "archive.org" in text
    assert "/userdata/roms/snes" in text
    assert ui.translator.t("confirm.confirm") in text
    assert ui.translator.t("confirm.cancel") in text
    assert "bios.bin" in text


def test_confirmation_warnings_large_file_bios_bundle_unknown_collision_m3u_disk() -> None:
    cases = [
        (
            {"size_bytes": 600 * 1024 * 1024},
            "warnings.large_file",
            {
                "size": format_mb(600, "en"),
                "limit": format_mb(512, "en"),
            },
        ),
        (
            {"bios": {"system": "psx", "bios_required": True, "ok": False, "missing": ["scph.bin"]}},
            "warnings.bios_missing",
            {"system": "psx", "files": "scph.bin"},
        ),
        ({"bundle": True}, "warnings.bundle", {}),
        ({"unknown_extension": "rar"}, "warnings.unknown_extension", {"extension": "rar"}),
        (
            {"collision": "/userdata/roms/snes/game.zip", "filename": "game.zip", "dest_dir": "/userdata/roms/snes"},
            "warnings.collision",
            {"filename": "game.zip", "path": "/userdata/roms/snes"},
        ),
        (
            {"m3u": "/userdata/roms/psx/game.m3u"},
            "warnings.m3u_collision",
            {"path": "/userdata/roms/psx/game.m3u"},
        ),
        ({"disk_usage": 95}, "warnings.disk_usage", {"percent": format_percent(95, "en")}),
    ]
    for extra, key, params in cases:
        base = {
            "title": "Title",
            "filename": "game.zip",
            "system": "snes",
            "source": "https://archive.org/x",
            "dest_dir": "/userdata/roms/snes",
        }
        base.update(extra)
        details = ConfirmationDetails(**base)
        ui, _console = make_ui(width=64, height=28)
        ui.open_confirmation(details)
        text = snapshot_text(ui)
        warning = ui.translator.t(key, **params)
        assert warning in " ".join(text.split()), (key, warning, text)
        assert_widths(snapshot_lines(ui), 64)
        if key == "warnings.disk_usage":
            assert warning in " ".join(snapshot_text(ui).split())
            assert any(
                warning in " ".join(line.split())
                for line in snapshot_lines(ui)[-2:]
            )


def test_disk_usage_warning_in_help_line_when_above_ninety() -> None:
    ui, _console = make_ui()
    ui.set_disk_usage(97)
    lines = snapshot_lines(ui)
    warning = ui.translator.t(
        "warnings.disk_usage",
        percent=format_percent(97, "en"),
    )
    assert warning in " ".join(lines[-1].split()) or warning in " ".join(lines[-2].split())
    ui.set_disk_usage(50)
    assert warning not in snapshot_text(ui)


def test_confirmation_localizes_real_plan_warning_tokens() -> None:
    raw_warnings = [
        "large_file:600:512",
        "bundle",
        "bios_missing:bios.bin",
        "collision:game.zip:/userdata/roms/snes",
        "m3u_collision:/userdata/roms/psx/game.m3u",
        "disk_usage:97",
    ]
    for lang in ("en", "es"):
        translator = Translator(lang)
        units = translator.units()
        target = CanonicalTarget(
            url="https://archive.org/download/item/game.zip",
            system="snes",
            filename="game.zip",
            size_bytes=600 * 1024 * 1024,
            title="Game",
            source="archive_org",
        )
        space = SpaceCheck(
            ok=True,
            same_filesystem=True,
            download_bytes=600 * 1024 * 1024,
            extract_bytes=0,
            reserve_bytes=0,
            required_bytes=600 * 1024 * 1024,
            free_bytes=4 * 1024 ** 3,
            missing_bytes=0,
        )
        bios = BiosStatus(
            system="snes",
            bios_required=True,
            ok=False,
            required=["bios.bin"],
            present=[],
            missing=["bios.bin"],
        )
        plan = DownloadPlan(
            target=target,
            system="snes",
            filename="game.zip",
            dest_dir="/userdata/roms/snes",
            url=target.url,
            size_bytes=600 * 1024 * 1024,
            space=space,
            bios=bios,
            warnings=raw_warnings,
            needs_confirmation=True,
        )
        request = plan.confirmation_request()
        assert request.details["warnings"] == raw_warnings

        ui, _console = make_ui(lang=lang, large_file_mb=512)
        ui.open_confirmation(request)
        rendered = ui._confirmation_warnings(ui.confirmation)
        expected = [
            translator.t(
                "warnings.large_file",
                size=format_mb(600, lang, units=units),
                limit=format_mb(512, lang, units=units),
            ),
            translator.t(
                "warnings.bios_missing",
                system="snes",
                files="bios.bin",
            ),
            translator.t("warnings.bundle"),
            translator.t(
                "warnings.collision",
                filename="game.zip",
                path="/userdata/roms/snes",
            ),
            translator.t(
                "warnings.m3u_collision",
                path="/userdata/roms/psx/game.m3u",
            ),
            translator.t(
                "warnings.disk_usage",
                percent=format_percent(97, lang),
            ),
        ]
        assert len(rendered) == len(expected), (lang, rendered)
        normalized_rendered = [" ".join(item.split()) for item in rendered]
        for warning in expected:
            normalized_warning = " ".join(warning.split())
            assert normalized_warning in normalized_rendered, (
                lang,
                warning,
                rendered,
            )
        for raw in raw_warnings:
            assert raw not in rendered, (lang, raw, rendered)
        assert "bundle" not in rendered, (lang, rendered)
        joined = " | ".join(rendered)
        for marker in (
            "large_file:",
            "bios_missing:",
            "collision:",
            "m3u_collision:",
            "disk_usage:",
        ):
            assert marker not in joined, (lang, marker, joined)
        if lang == "es":
            assert "bundle" not in joined, joined
        shown = " ".join(snapshot_text(ui).split())
        for marker in (
            "large_file:",
            "bios_missing:",
            "collision:",
            "m3u_collision:",
            "disk_usage:",
        ):
            assert marker not in shown, (lang, marker, shown)
        assert " ".join(expected[0].split()) in shown


def test_confirmation_localizes_installed_warning_at_all_geometries() -> None:
    filename = "Old Game (USA).sfc"
    for lang in ("en", "es"):
        for width, height in ((64, 28), (40, 12)):
            ui, _console = make_ui(lang=lang, width=width, height=height)
            details = ConfirmationDetails(
                title="New Game",
                filename="New Game (USA).sfc",
                system="snes",
                source="https://archive.org/x",
                dest_dir="/userdata/roms/snes",
                warnings=[f"installed:{filename}"],
            )
            ui.open_confirmation(details)
            expected = ui.translator.t("warnings.installed", filename=filename)
            warnings = ui._confirmation_warnings(ui.confirmation)
            assert expected in warnings
            assert not any("installed:" in item for item in warnings)
            lines = snapshot_lines(ui)
            assert_widths(lines, width)
            assert len(lines) <= height
            text = snapshot_text(ui)
            assert expected in " ".join(text.split())
            assert "installed:" not in text


def test_confirmation_localizes_resume_warning_token() -> None:
    for lang in ("en", "es"):
        translator = Translator(lang)
        ui, _console = make_ui(lang=lang)
        ui.open_confirmation(
            ConfirmationDetails(
                title="Game",
                filename="game.zip",
                system="snes",
                source="https://archive.org/x",
                dest_dir="/userdata/roms/snes",
                warnings=["resume:42"],
            )
        )
        expected = translator.t(
            "resume.available",
            percent=format_percent(42, lang),
        )
        warnings = ui._confirmation_warnings(ui.confirmation)
        assert " ".join(expected.split()) in {
            " ".join(item.split()) for item in warnings
        }
        assert not any("resume:" in item for item in warnings)
        assert "42" in expected
        assert "%" in expected
        text = " ".join(snapshot_text(ui).split())
        assert " ".join(expected.split()) in text
        assert "resume:" not in text


def test_confirmation_resume_warning_with_non_numeric_payload_falls_back() -> None:
    for lang in ("en", "es"):
        translator = Translator(lang)
        ui, _console = make_ui(lang=lang)
        ui.open_confirmation(
            ConfirmationDetails(
                title="Game",
                filename="game.zip",
                system="snes",
                source="https://archive.org/x",
                dest_dir="/userdata/roms/snes",
                warnings=["resume:abc"],
            )
        )
        expected = translator.t("resume.available", percent="abc")
        warnings = ui._confirmation_warnings(ui.confirmation)
        assert expected in warnings
        assert not any("resume:" in item for item in warnings)
        text = " ".join(snapshot_text(ui).split())
        assert " ".join(expected.split()) in text
        assert "resume:" not in text


def test_confirmation_title_is_wrapped_not_truncated() -> None:
    title = " ".join(f"word{index}" for index in range(20)) + " FINALTOKEN"
    ui, _console = make_ui(width=40, height=12)
    ui.open_confirmation(
        ConfirmationDetails(
            title=title,
            filename="game.zip",
            system="snes",
            size_bytes=10,
        )
    )
    lines = snapshot_lines(ui)
    assert_widths(lines, 40)
    joined = " ".join(" ".join(line.split()) for line in lines)
    assert "FINALTOKEN" in joined
    assert "word0" in joined


# ----------------------------------------------------------------------
# Busy state and progress
# ----------------------------------------------------------------------


def test_busy_progress_row_and_cancel_once() -> None:
    calls: list[int] = []
    progress = DownloadProgress(
        phase="downloading",
        downloaded_bytes=5 * 1024 * 1024,
        total_bytes=10 * 1024 * 1024,
        speed_bps=1024 * 1024,
        eta_s=5,
    )
    ui, _console = make_ui()
    ui.set_busy("busy.downloading", progress, cancel_callback=lambda: calls.append(1))
    assert ui.busy
    lines = snapshot_lines(ui)
    assert_widths(lines, 64)
    text = "\n".join(lines)
    assert "50%" in text
    assert "5.0 MiB/10.0 MiB" in text
    assert "1.0 MiB/s" in text
    assert "5 s" in text
    assert ui.translator.t("hints.busy") in text

    ui.handle_key(Key("char", "b"))
    assert calls == []
    ui.handle_key(Key("backspace"))
    assert calls == [1]
    assert ui.cancel_requested is True
    ui.handle_key(Key("tab"))
    ui.handle_key(Key("esc"))
    ui.handle_key(Key("ctrl_c"))
    assert calls == [1]
    ui.handle_key(Key("enter"))
    assert ui.buffer == ""
    ui.clear_busy()
    assert not ui.busy
    assert ui.cancel_requested is False


def test_busy_cancel_for_each_cancel_key() -> None:
    for key in (
        Key("backspace"),
        Key("tab"),
        Key("esc"),
        Key("ctrl_c"),
    ):
        calls: list[int] = []
        ui, _console = make_ui()
        ui.set_busy("busy.working", cancel_callback=lambda: calls.append(1))
        ui.handle_key(key)
        assert calls == [1], key
        ui.handle_key(Key("backspace"))
        assert calls == [1], key
        ui.clear_busy()


def test_busy_disables_keyboard_and_selection_input() -> None:
    ui, _console = make_ui()
    ui.set_busy("busy.thinking")
    ui.handle_key(Key("enter"))
    assert not ui.keyboard_open
    ui.handle_key(Key("tab"))
    assert not ui.keyboard_open
    ui.handle_key(Key("char", "a"))
    assert ui.buffer == ""
    ui.clear_busy()


def test_show_progress_updates_busy_and_prints_when_idle() -> None:
    ui, console = make_ui()
    ui.set_busy("busy.working")
    ui.show_progress(DownloadProgress("downloading", 512, 1024, 256, 2))
    text = snapshot_text(ui)
    assert "50%" in text
    assert "512 B/1.0 KiB" in text
    assert "2 s" in text
    ui.clear_busy()
    ui.show_progress("plain progress message")
    assert "plain progress message" in transcript_text(console)


def test_busy_search_progress_percent_without_byte_totals() -> None:
    ui, _console = make_ui()
    progress = {"stage": "search", "done": 1, "total": 2, "percent": 50}
    ui.set_busy("busy.searching", progress)
    lines = snapshot_lines(ui)
    assert_widths(lines, 64)
    text = snapshot_text(ui)
    expected = ui.translator.t(
        "progress.percent",
        percent=format_percent(50, "en"),
    )
    assert expected in text
    assert ui.translator.t("busy.searching") in text
    assert "0 B / 2 B" not in text

    no_total = ui._format_progress_value("busy.searching", {"percent": 25})
    assert (
        ui.translator.t("progress.percent", percent=format_percent(25, "en"))
        in no_total
    )
    assert ui.translator.t("busy.searching") in no_total

    ui_es, _console_es = make_ui(lang="es", width=40, height=12)
    ui_es.set_busy("busy.searching", progress)
    lines_es = snapshot_lines(ui_es)
    assert_widths(lines_es, 40)
    assert len(lines_es) <= 12
    expected_es = ui_es.translator.t(
        "progress.percent",
        percent=format_percent(50, "es"),
    )
    assert " ".join(expected_es.split()) in " ".join(snapshot_text(ui_es).split())
    assert ui_es.translator.t("busy.searching") in snapshot_text(ui_es)


# ----------------------------------------------------------------------
# Help and read-only command output
# ----------------------------------------------------------------------


def test_show_help_both_languages_labels_and_no_west() -> None:
    outputs: dict[str, str] = {}
    for lang in ("en", "es"):
        ui, console = make_ui(lang=lang, width=64, height=28)
        ui.show_help()
        outputs[lang] = transcript_text(console)
        text = outputs[lang]
        normalized = " ".join(text.split())
        assert ui.translator.t("help.title") in text
        assert " ".join(ui.translator.t("help.open_keyboard").split()) in normalized
        assert " ".join(ui.translator.t("help.notes.response").split()) in normalized
        assert ui.translator.t(f"languages.{lang}") in text
        assert "D-pad" in text
        assert "Start" in text
        assert "Select" in text
        for command in COMMANDS:
            assert command["name"] in text
            for alias in command["aliases"]:
                assert alias in text
        assert "oeste" not in text.lower()
        assert "west" not in text.lower()
        assert "East (A): cancel" not in text
    assert outputs["en"] != outputs["es"]
    assert "East (A)" in outputs["en"]
    assert "North (X)" in outputs["en"]
    assert "Este (A)" in outputs["es"]
    assert "Norte (X)" in outputs["es"]
    assert outputs["en"].splitlines() != outputs["es"].splitlines()


def test_show_help_non_english_shows_language_name_without_missing_key_warnings(
    caplog,
) -> None:
    for lang in ("fr", "de", "it", "pt-BR"):
        ui, console = make_ui(lang=lang, width=64, height=28)
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            ui.show_help()
        text = transcript_text(console)
        expected_name = ui.translator.t(f"languages.{lang}")
        assert expected_name in text, lang
        assert f"languages.{lang}" not in text, lang
        missing = [
            record.getMessage()
            for record in caplog.records
            if "Missing translation key" in record.getMessage()
        ]
        assert not missing, (lang, missing)


def test_show_systems_history_space_and_message() -> None:
    ui, console = make_ui(width=60, height=20)
    ui.show_systems(
        [
            {"name": "snes", "folder": "snes", "bios_required": False},
            {"name": "psx", "folder": "psx", "bios_required": True},
        ]
    )
    output = transcript_text(console)
    assert ui.translator.t("systems.title") in output
    assert "snes" in output
    assert "psx" in output
    assert ui.translator.t("systems.bios_yes") in output
    assert ui.translator.t("systems.bios_no") in output

    ui2, console2 = make_ui(width=60, height=20)
    ui2.show_systems([])
    assert ui2.translator.t("systems.empty") in transcript_text(console2)

    ui3, console3 = make_ui(width=60, height=20)
    records = [
        DownloadRecord(
            timestamp="2026-12-20T10:00:00",
            system="snes",
            title="Older Game",
            filename="older.zip",
            path="/userdata/roms/snes/older.zip",
            size_bytes=1024,
            provider="archive",
            source_url="https://archive.org/older",
        ),
        DownloadRecord(
            timestamp="2026-12-21T10:00:00",
            system="psx",
            title="Newer Game",
            filename="newer.zip",
            path="/userdata/roms/psx/newer.zip",
            size_bytes=2048,
            provider="archive",
            source_url="https://archive.org/newer",
        ),
    ]
    ui3.show_history(records)
    history_output = transcript_text(console3)
    assert history_output.index("Newer Game") < history_output.index("Older Game")
    assert "2026-12-20T10:00:00" not in history_output
    assert "2026-12-21T10:00:00" not in history_output
    ui4, console4 = make_ui(width=60, height=20)
    ui4.show_history([])
    assert ui4.translator.t("history.empty") in transcript_text(console4)

    space = SpaceCheck(
        ok=False,
        same_filesystem=True,
        download_bytes=100,
        extract_bytes=0,
        reserve_bytes=1024,
        required_bytes=1124,
        free_bytes=500,
        missing_bytes=624,
        paths=[
            PathSpace(
                label="roms",
                path="/userdata/roms",
                free_bytes=500,
                required_bytes=1124,
                missing_bytes=624,
                ok=False,
            )
        ],
    )
    ui5, console5 = make_ui(width=60, height=20)
    ui5.show_space(
        space,
        paths_info={
            "temp_dir": {
                "configured": "/userdata/system/knulli-rom-agent/tmp",
                "resolved": "/userdata/system",
            },
            "usage_percent": 95,
        },
    )
    space_output = transcript_text(console5)
    assert ui5.translator.t("space.title") in space_output
    assert (
        ui5.translator.t(
            "space.summary",
            free=format_size(500, "en"),
            required=format_size(1124, "en"),
            reserve=format_size(1024, "en"),
        )
        in space_output
    )
    assert (
        ui5.translator.t(
            "space.insufficient",
            missing=format_size(624, "en"),
        )
        in space_output
    )
    assert "/userdata/roms" in space_output
    assert "/userdata/system" in space_output
    assert ui5.disk_usage_percent == 95.0
    assert (
        ui5.translator.t(
            "warnings.disk_usage",
            percent=format_percent(95, "en"),
        )
        in snapshot_text(ui5)
    )

    ui6, console6 = make_ui(width=60, height=20)
    ui6.show_space(None)
    assert ui6.translator.t("space.empty") in transcript_text(console6)

    ui7, console7 = make_ui()
    ui7.show_message("errors.internal")
    assert ui7.translator.t("errors.internal") in transcript_text(console7)


def test_show_candidates_accepts_search_result_candidates_and_dicts() -> None:
    ui, _console = make_ui()
    payload = {
        "candidates": [
            {
                "title": "First Game",
                "region": "USA",
                "size_bytes": 1024,
                "provider": "archive",
                "filename": "first.zip",
            },
            {
                "title": "Second Game",
                "region": "Europe",
                "size_bytes": 2048,
                "source": "src",
                "filename": "second.zip",
            },
        ]
    }
    result = ui.show_candidates(payload)
    assert len(result) == 2
    assert ui.selection_active is True
    assert ui.selection_options[0].index == 1
    assert ui.selection_options[1].title == "Second Game"
    assert make_option(result[0]).source == "archive"
    text = snapshot_text(ui)
    assert "First Game" in text
    assert "Second Game" in text
    assert ui.translator.t("selection.headers.size") in text


def test_clear_view_live_and_plain_sequences() -> None:
    ui_live, console_live = make_ui(width=64, height=28)
    with ui_live:
        ui_live.clear_view()
    live_output = console_live.file.getvalue()
    assert "\x1b[2J" in live_output
    assert "\x1b[H" in live_output
    assert "\x1b[3J" in live_output
    assert "\x1b[?1049h" not in live_output
    assert "\x1b[?47h" not in live_output
    assert "\x1b[?1047h" not in live_output

    ui_plain, console_plain = make_ui(width=60, height=20, force_terminal=False)
    ui_plain.clear_view()
    output = console_plain.file.getvalue()
    assert "-" in output
    assert "\x1b[" not in output


def test_reset_session_clears_modal_and_buffer_state() -> None:
    ui, _console = make_ui()
    feed_text(ui, "hello")
    ui.open_keyboard()
    ui.open_selection(options(2), "Pick")
    ui.open_confirmation(ConfirmationDetails(title="T", filename="f", system="s"))
    ui.reset_session()
    assert ui.buffer == ""
    assert ui.cursor == 0
    assert ui.history == []
    assert not ui.keyboard_open
    assert not ui.selection_active
    assert not ui.confirm_active
    assert ui.suggestions == []


def test_real_predictor_smoke_if_available() -> None:
    try:
        from ui.predictor import Predictor
    except Exception:
        return
    translator = Translator("en")
    predictor = Predictor(
        ROOT / "data" / "lexicon",
        ROOT / "data" / "dict",
        None,
        KEYWORDS,
        "en",
        4,
        commands=COMMANDS,
    )
    ui, _console = make_ui(predictor=predictor)
    feed_text(ui, "/he")
    assert ui.suggestions
    assert any(item.insert == COMMANDS[0]["name"] for item in ui.suggestions)
    ui.handle_key(Key("tab"))
    assert ui.buffer == COMMANDS[0]["name"]
    ui.handle_key(Key("esc"))
    feed_text(ui, "ma")
    lines = snapshot_lines(ui)
    assert_widths(lines, 64)


def test_selection_grouped_headers_are_visible_at_all_geometries() -> None:
    options = [
        Option(index=1, title="Alpha (USA)", region="USA", size_bytes=1024, source="a", filename="a.sfc", system="snes", group="snes"),
        Option(index=2, title="Beta (USA)", region="USA", size_bytes=2048, source="b", filename="b.sfc", system="snes", group="snes"),
        Option(index=3, title="Gamma (USA)", region="USA", size_bytes=4096, source="c", filename="c.d64", system="c64", group="c64"),
        Option(index=4, title="Delta (USA)", region="Europe", size_bytes=512, source="d", filename="d.d64", system="c64", group="c64"),
    ]
    ui, _console = make_ui(width=64, height=28, max_results=8)
    ui.open_selection(options, "Candidates")
    ui.selection_index = 2
    joined = "\n".join(snapshot_lines(ui))
    assert "SNES (2)" in joined
    assert "C64 (2)" in joined
    assert "Gamma (USA)" in joined

    for width, height in ((60, 20), (40, 12)):
        compact_ui, _console = make_ui(width=width, height=height, max_results=8)
        compact_ui.open_selection(options, "Candidates")
        compact_ui.selection_index = 3
        lines = snapshot_lines(compact_ui)
        assert_widths(lines, width)
        text = "\n".join(lines)
        assert "Delta (USA)" in text
