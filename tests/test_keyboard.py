"""Tests for the app-owned five-layer on-screen keyboard."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from i18n import Translator
from ui.input import Key
from ui.keyboard import ACCENTS, LAYERS, LETTERS, SYMBOLS, KeyboardPicker, PickerItem, PickerOutcome

PAN_EUROPEAN_ACCENTS = tuple(
    "á à â ä ã ç é è ê ë í ì î ï ñ ó ò ô ö õ ú ù û ü ß œ".split()
)


def _commands():
    import json

    data = json.loads((Path(__file__).resolve().parent.parent / "data" / "commands.json").read_text(encoding="utf-8"))
    return data["commands"]


def _picker(lang: str = "en", recent=None, commands=None):
    translator = Translator(lang)
    picker = KeyboardPicker(translator, commands=commands if commands is not None else _commands(), recent_titles=recent)
    picker.open(recent)
    return picker


def test_layers_cycle_in_exact_order() -> None:
    picker = _picker()
    assert picker.layer == "letters"
    seen = [picker.layer]
    for _ in range(4):
        picker.next_layer(1)
        seen.append(picker.layer)
    assert tuple(seen) == LAYERS
    picker.next_layer(1)
    assert picker.layer == "letters"
    picker.next_layer(-1)
    assert picker.layer == "close"


def test_letters_accents_symbols_contents_and_grid_bounds() -> None:
    picker = _picker()
    values = [item.value for item in picker.items if item.kind == "char"]
    assert tuple(values) == LETTERS
    picker.move("left")
    assert picker.index == 0
    picker.move("up")
    assert picker.index == 0
    picker.move("right")
    assert picker.index == 1
    picker.move("down")
    assert picker.index > 1
    for _ in range(20):
        picker.move("down")
        picker.move("right")
    assert picker.index == len(picker.items) - 1
    picker.set_layer("accents")
    accent_chars = tuple(item.value for item in picker.items if item.kind == "char")
    assert ACCENTS == PAN_EUROPEAN_ACCENTS
    assert accent_chars == PAN_EUROPEAN_ACCENTS
    assert accent_chars[0] == "á"
    picker.set_layer("symbols")
    assert tuple(item.value for item in picker.items if item.kind == "char") == SYMBOLS


def test_accents_layer_layout_uses_seven_columns() -> None:
    picker = _picker()
    picker.set_layer("accents")
    rows = picker.layout_rows()
    assert [len(row) for row in rows[:4]] == [7, 7, 7, 5]
    assert [picker.items[index].value for index in rows[0]] == list("áàâäãçé")
    assert [picker.items[index].value for index in rows[1]] == list("èêëíìîï")
    assert [picker.items[index].value for index in rows[2]] == list("ñóòôöõú")
    assert [picker.items[index].value for index in rows[3]] == list("ùûüßœ")
    assert [picker.items[index].kind for index in rows[4]] == [
        "space",
        "submit",
        "close",
    ]


def test_accents_layer_fits_the_640x480_keyboard(monkeypatch) -> None:
    import ui.sdl_views as sdl_views
    from ui.sdl_ui import SdlUI
    from ui.sdl_views import FOOTER_RULE_Y

    class QuietBackend:
        def __init__(self) -> None:
            self.frames = 0
            self.closed = False

        def present(self, canvas) -> None:
            self.frames += 1

        def poll_events(self, timeout_ms: int = 0) -> list[str]:
            return []

        def close(self) -> None:
            self.closed = True

    buttons: list[tuple[int, int, int, int, str, bool]] = []
    original = sdl_views._key_button

    def record_button(canvas, theme, x, y, w, h, label, **kwargs):
        buttons.append((x, y, w, h, str(label), bool(kwargs.get("is_char"))))
        return original(canvas, theme, x, y, w, h, label, **kwargs)

    monkeypatch.setattr(sdl_views, "_key_button", record_button)
    ui = SdlUI(
        Translator("en"),
        SimpleNamespace(ui=SimpleNamespace(language="en", theme="cyberpunk")),
        keywords={},
        commands=[],
        backend=QuietBackend(),
    )
    assert (ui.width, ui.height) == (640, 480)
    assert ui.open_keyboard(layer="accents")
    sdl_views.render_ui(ui.canvas, ui, now=0.0)

    glyph_buttons = [button for button in buttons if button[5]]
    assert tuple(button[4] for button in glyph_buttons) == PAN_EUROPEAN_ACCENTS
    assert len(buttons) == len(PAN_EUROPEAN_ACCENTS) + 3
    for x, y, w, h, label, _is_char in buttons:
        assert h >= 36, label
        assert 0 <= x and x + w <= 640, label
        assert y + h <= FOOTER_RULE_Y, (label, y, h, FOOTER_RULE_Y)


def test_start_inserts_character_and_keeps_keyboard_open() -> None:
    picker = _picker()
    outcome = picker.handle_key(Key("enter"))
    assert outcome.action == "insert"
    assert outcome.text == "q"
    assert outcome.item is not None and outcome.item.kind == "char"
    assert picker.is_open


def test_letters_use_qwerty_rows_and_navigation() -> None:
    picker = _picker()
    rows = picker.layout_rows()
    assert [
        [picker.items[index].value for index in row]
        for row in rows[:3]
    ] == [
        list("qwertyuiop"),
        list("asdfghjkl"),
        list("zxcvbnm"),
    ]
    assert [picker.items[index].kind for index in rows[3]] == [
        "space",
        "submit",
        "close",
    ]
    assert picker.items[0].value == "q"
    picker.move("right")
    assert picker.selected_item.value == "w"
    picker.move("down")
    assert picker.selected_item.value == "s"
    picker.move("up")
    assert picker.selected_item.value == "w"
    picker.index = 19  # z, first key of the bottom row
    picker.move("down")
    assert picker.selected_item.kind == "space"
    picker.move("right")
    assert picker.selected_item.kind == "submit"
    picker.move("right")
    assert picker.selected_item.kind == "close"
    picker.move("up")
    assert picker.selected_item.value == "m"
    space_index = next(
        index for index, item in enumerate(picker.items) if item.kind == "space"
    )
    picker.index = space_index
    space_outcome = picker.handle_key(Key("enter"))
    assert space_outcome.action == "space"
    submit_index = next(
        index for index, item in enumerate(picker.items) if item.kind == "submit"
    )
    picker.index = submit_index
    submit_outcome = picker.handle_key(Key("enter"))
    assert submit_outcome.action == "submit"


def test_backspace_space_and_physical_char_outcomes() -> None:
    picker = _picker()
    assert picker.handle_key(Key("backspace")).action == "delete"
    assert picker.handle_key(Key("char", " ")).action == "space"
    outcome = picker.handle_key(Key("char", "é"))
    assert outcome.action == "insert"
    assert outcome.text == "é"
    assert picker.handle_key(Key("esc")).action == "close"
    assert picker.handle_key(Key("ctrl_c")).action == "cancel"


def test_close_layer_has_close_quit_and_cancel() -> None:
    picker = _picker()
    picker.set_layer("close")
    items = picker.items
    assert len(items) == 3
    assert items[0].kind == "close"
    assert items[1].kind == "quit"
    assert items[2].kind == "cancel"
    assert picker.index == 0
    assert picker.handle_key(Key("enter")).action == "close"
    picker.move("down")
    assert picker.handle_key(Key("enter")).action == "quit"
    picker.move("down")
    assert picker.handle_key(Key("enter")).action == "cancel"


def test_commands_layer_inserts_without_executing() -> None:
    picker = _picker(recent=["Super Mario World", "super mario world", "Metal Gear Solid"])
    picker.set_layer("commands")
    command_items = [item for item in picker.items if item.kind == "command"]
    assert len(command_items) == 8
    recent_items = [item for item in picker.items if item.kind == "recent"]
    assert [item.value for item in recent_items] == ["Super Mario World", "Metal Gear Solid"]
    outcome = picker.handle_key(Key("enter"))
    assert outcome.action == "insert"
    assert outcome.item is not None and outcome.item.kind == "command"
    assert outcome.text == command_items[0].value


def test_commands_layer_without_history_shows_disabled_row() -> None:
    picker = _picker(lang="es", recent=[])
    picker.set_layer("commands")
    disabled = [item for item in picker.items if not item.enabled]
    assert len(disabled) == 1
    assert disabled[0].kind == "disabled"


def test_labels_change_with_language() -> None:
    en = _picker("en")
    es = _picker("es")
    en.set_layer("close")
    es.set_layer("close")
    assert en.items[0].label != es.items[0].label
    assert es.items[0].label == es.translator.t("keyboard.close")
    assert es.items[1].label == es.translator.t("keyboard.quit")
    assert es.items[2].label == es.translator.t("keyboard.cancel")


def test_render_fits_width_and_rows() -> None:
    for lang in ("en", "es"):
        picker = _picker(lang, recent=["Juego muy largo con nombre enorme " * 4])
        for layer in LAYERS:
            picker.set_layer(layer)
            for width in (60, 40):
                lines = picker.render_grid(width, 5)
                assert lines
                assert all(len(line) <= width for line in lines)
                joined = "\n".join(lines)
                if width >= 60:
                    assert f"{LAYERS.index(layer) + 1}/5" in joined
                assert "/" in joined
        picker.set_layer("letters")
        lines = picker.render_grid(60, 3)
        assert len(lines) <= 6


def test_no_action_uses_west_button() -> None:
    picker = _picker()
    before = picker.index
    outcome = picker.handle_key(Key("char", "\x00"))
    assert outcome.action == "noop"
    assert picker.index == before
