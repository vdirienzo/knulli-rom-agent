"""Canvas renderer for the SDL2 interface.

Every view is drawn on a 640x480 software canvas.  The renderer reads plain
state attributes from ``SdlUI`` and never touches SDL2 directly, so tests and
previews can render frames without a display.
"""

from __future__ import annotations

import json
import math
import unicodedata
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Iterable, Sequence

from i18n.format import format_date, format_duration, format_percent, format_speed
from ui.canvas import Canvas, Color
from ui.font import get_font
from ui.theme import DEFAULT_THEME, Theme, get_theme, mix
from utils.text import format_size_for, sanitize_untrusted

WIDTH = 640
HEIGHT = 480
MARGIN = 14
HEADER_RULE_Y = 67
MAIN_Y = 78
MAIN_BOTTOM = 422
FOOTER_RULE_Y = 428
FOOTER_Y = 432

SMALL_LH = get_font("small").line_height
NORMAL_LH = get_font("normal").line_height
BOLD_LH = get_font("bold").line_height
TITLE_LH = get_font("title").line_height
HUGE_LH = get_font("huge").line_height

DOCK_Y = 362
DOCK_H = 56
TRANSCRIPT_BOTTOM = 356

CARD_HEIGHT = 54
CARD_GAP = 6
VISIBLE_CARDS = 5
HISTORY_VISIBLE_ROWS = 8

SELECTION_PANEL_X = 418
SELECTION_PANEL_W = 208
SELECTION_PANEL_Y = 76
SELECTION_PANEL_H = 340
SELECTION_LIST_W = 390

_SYSTEMS: dict[str, dict[str, Any]] | None = None


def _load_systems() -> dict[str, dict[str, Any]]:
    global _SYSTEMS
    if _SYSTEMS is None:
        try:
            path = Path(__file__).resolve().parent.parent / "data" / "systems.json"
            raw = json.loads(path.read_text(encoding="utf-8"))
            systems = raw.get("systems", []) if isinstance(raw, dict) else []
            _SYSTEMS = {
                str(item.get("name", "")).lower(): item
                for item in systems
                if isinstance(item, dict) and item.get("name")
            }
        except (OSError, ValueError, TypeError):
            _SYSTEMS = {}
    return _SYSTEMS


def system_display_name(system: str) -> str:
    key = str(system or "").strip().lower()
    if not key:
        return ""
    info = _load_systems().get(key)
    if not info:
        return key.upper()
    aliases = info.get("aliases") or []
    for alias in aliases:
        text = str(alias or "").strip()
        if text and text.casefold() != key.casefold():
            return text
    return key.upper()


def system_label(system: str) -> str:
    key = str(system or "").strip().lower()
    if not key:
        return "—"
    name = system_display_name(key)
    if name.casefold() == key.casefold():
        return name
    return f"{name} ({key})"


_SHORT_SYSTEM_LABELS = {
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


def system_short_name(system: str) -> str:
    key = str(system or "").strip().lower()
    if not key:
        return ""
    short = _SHORT_SYSTEM_LABELS.get(key)
    if short:
        return short
    return system_display_name(key) or key.upper()


# ---------------------------------------------------------------------------
# Text and shape helpers
# ---------------------------------------------------------------------------


def fit_text(canvas: Canvas, text: str, font: str, max_width: int) -> str:
    if max_width <= 0:
        return ""
    if canvas.text_width(text, font) <= max_width:
        return text
    ellipsis = "…"
    if canvas.text_width(ellipsis, font) > max_width:
        return ""
    low, high = 0, len(text)
    while low < high:
        mid = (low + high + 1) // 2
        if canvas.text_width(text[:mid] + ellipsis, font) <= max_width:
            low = mid
        else:
            high = mid - 1
    return text[:low] + ellipsis


def wrap_text(
    canvas: Canvas,
    text: str,
    font: str,
    max_width: int,
    *,
    max_lines: int | None = None,
) -> list[str]:
    if max_width <= 0:
        return []
    lines: list[str] = []
    current = ""
    for word in str(text).split():
        candidate = word if not current else f"{current} {word}"
        if canvas.text_width(candidate, font) <= max_width:
            current = candidate
            continue
        if current:
            lines.append(current)
            current = ""
        if canvas.text_width(word, font) <= max_width:
            current = word
        else:
            lines.append(fit_text(canvas, word, font, max_width))
    if current:
        lines.append(current)
    if max_lines is not None and len(lines) > max_lines:
        head = lines[: max(0, max_lines - 1)]
        tail = " ".join(lines[max(0, max_lines - 1) :])
        lines = head + [fit_text(canvas, tail, font, max_width)]
    return lines


def fit_tail(canvas: Canvas, text: str, font: str, max_width: int) -> tuple[str, int]:
    """Return the visible tail of ``text`` and its pixel width."""
    if max_width <= 0:
        return "", 0
    if canvas.text_width(text, font) <= max_width:
        return text, canvas.text_width(text, font)
    ellipsis = "…"
    if canvas.text_width(ellipsis, font) > max_width:
        return "", 0
    cut = len(text)
    while cut > 0 and canvas.text_width(ellipsis + text[cut - 1 :], font) > max_width:
        cut -= 1
    visible = ellipsis + text[cut:]
    return visible, canvas.text_width(visible, font)


def center_text(
    canvas: Canvas, cx: int, y: int, text: str, color: Color, font: str = "small"
) -> int:
    width = canvas.text_width(text, font)
    canvas.draw_text(cx - width // 2, y, text, color, font)
    return width


def right_text(
    canvas: Canvas, x_right: int, y: int, text: str, color: Color, font: str = "small"
) -> int:
    width = canvas.text_width(text, font)
    canvas.draw_text(x_right - width, y, text, color, font)
    return width


def chamfer_fill(
    canvas: Canvas, x: int, y: int, w: int, h: int, cut: int, color: Color
) -> None:
    if w <= 0 or h <= 0:
        return
    cut = max(0, min(cut, w // 2, h // 2))
    if cut == 0:
        canvas.fill_rect(x, y, w, h, color)
        return
    for i in range(cut):
        canvas.fill_rect(x, y + i, w - cut + i, 1, color)
    middle_h = h - 2 * cut
    if middle_h > 0:
        canvas.fill_rect(x, y + cut, w, middle_h, color)
    for i in range(cut):
        canvas.fill_rect(x + i, y + h - cut + i, w - i, 1, color)


def panel(
    canvas: Canvas,
    theme: Theme,
    x: int,
    y: int,
    w: int,
    h: int,
    *,
    accent: Color | None = None,
    fill: Color | None = None,
    border: Color | None = None,
    cut: int = 9,
    thickness: int = 1,
) -> None:
    if w <= 0 or h <= 0:
        return
    outer = border if border is not None else theme.border
    inner = fill if fill is not None else theme.panel
    chamfer_fill(canvas, x, y, w, h, cut, outer)
    if w > 2 * thickness and h > 2 * thickness:
        chamfer_fill(
            canvas,
            x + thickness,
            y + thickness,
            w - 2 * thickness,
            h - 2 * thickness,
            max(1, cut - thickness),
            inner,
        )
    if accent is not None:
        bar_w = min(54, max(16, w // 5))
        canvas.fill_rect(x + 10, y, bar_w, max(2, thickness), accent)


def _clean_clock_text(value: Any, max_len: int = 16) -> str:
    """Strip control characters from the internal clock text without collapsing spaces."""
    if not isinstance(value, str):
        return ""
    kept: list[str] = []
    for char in value:
        code = ord(char)
        if code < 0x20 or code == 0x7F or 0x80 <= code <= 0x9F:
            continue
        if unicodedata.category(char) in ("Cc", "Cf", "Cs"):
            continue
        kept.append(char)
    return "".join(kept)[:max_len]


def chip_width(canvas: Canvas, text: str, font: str = "small", pad: int = 6) -> int:
    return canvas.text_width(text, font) + 2 * pad


def chip(
    canvas: Canvas,
    theme: Theme,
    x: int,
    y: int,
    text: str,
    color: Color | None = None,
    *,
    font: str = "small",
    fill: Color | None = None,
    pad: int = 6,
    height: int = 21,
) -> int:
    color = theme.cyan if color is None else color
    fill = theme.panel_deep if fill is None else fill
    width = chip_width(canvas, text, font, pad)
    chamfer_fill(canvas, x, y, width, height, 3, mix(theme.bg, color, 0.58))
    chamfer_fill(
        canvas,
        x + 1,
        y + 1,
        width - 2,
        height - 2,
        2,
        mix(fill, color, 0.10),
    )
    canvas.draw_text(x + pad, y + 1, text, color, font)
    return width


def _draw_background(canvas: Canvas, theme: Theme) -> None:
    canvas.clear(theme.bg)
    for x in range(0, canvas.width, 32):
        canvas.vline(x, 0, canvas.height, theme.bg_grid)
    for y in range(0, canvas.height, 32):
        canvas.hline(0, y, canvas.width, theme.bg_grid)


# ---------------------------------------------------------------------------
# Global chrome: header and footer hints
# ---------------------------------------------------------------------------


def _cartridge_icon(canvas: Canvas, theme: Theme, x: int, y: int) -> None:
    panel(canvas, theme, x, y, 32, 38, border=theme.cyan, fill=theme.panel, cut=5)
    canvas.fill_rect(x + 6, y + 6, 20, 10, theme.cyan_dim)
    canvas.fill_rect(x + 8, y + 8, 16, 2, theme.cyan)
    canvas.fill_rect(x + 8, y + 12, 10, 2, theme.cyan)
    canvas.fill_rect(x + 6, y + 23, 20, 3, theme.border_hi)
    canvas.fill_rect(x + 6, y + 29, 20, 3, theme.magenta)
    canvas.fill_rect(x + 6, y + 34, 8, 2, theme.lime)


_ECG_TABLE_SIZE = 512
_HEADER_XS = tuple(range(0, WIDTH, 2))
_HEADER_PALETTE_CACHE: dict[Theme, tuple] = {}
_STARTUP_PALETTE_CACHE: dict[tuple[Theme, int], tuple] = {}


def _ecg_wave(phase: float) -> float:
    """Normalized P-QRS-T deflection for a phase in [0, 1)."""
    value = 0.16 * math.exp(-(((phase - 0.12) / 0.042) ** 2))
    value -= 0.20 * math.exp(-(((phase - 0.26) / 0.022) ** 2))
    value += 1.00 * math.exp(-(((phase - 0.32) / 0.030) ** 2))
    value -= 0.28 * math.exp(-(((phase - 0.37) / 0.024) ** 2))
    value += 0.24 * math.exp(-(((phase - 0.54) / 0.060) ** 2))
    return value


_ECG_TABLE = tuple(_ecg_wave(index / _ECG_TABLE_SIZE) for index in range(_ECG_TABLE_SIZE))


def _ecg_sample(phase: float) -> float:
    return _ECG_TABLE[int((phase % 1.0) * _ECG_TABLE_SIZE) & (_ECG_TABLE_SIZE - 1)]


def _header_palette(theme: Theme) -> tuple:
    cached = _HEADER_PALETTE_CACHE.get(theme)
    if cached is not None:
        return cached
    palette = []
    for x in _HEADER_XS:
        gradient = mix(theme.cyan, theme.magenta, x / max(1, WIDTH - 2))
        dim = mix(theme.bg, gradient, 0.54)
        hot = mix(gradient, theme.text, 0.46)
        baseline = bytes(mix(theme.bg, gradient, 0.34))
        palette.append((gradient, dim, hot, baseline))
    cached = tuple(palette)
    _HEADER_PALETTE_CACHE[theme] = cached
    return cached


def _draw_header_rule(canvas: Canvas, theme: Theme, now: float, busy: bool) -> None:
    """Draw the static gradient divider under the header."""
    width = canvas.width
    height = canvas.height
    if width <= 0 or height <= 0:
        return
    y = min(max(0, HEADER_RULE_Y), height - 1)
    palette = _header_palette(theme)
    count = min(len(palette), (width + 1) // 2)
    stride = width * 3
    buf = canvas.buffer
    for index in range(count):
        x = index * 2
        cols = 2 if x + 2 <= width else width - x
        if cols <= 0:
            break
        gradient = palette[index][0]
        top = bytes(mix(theme.bg, gradient, 0.46)) * cols
        bottom = bytes(mix(theme.bg, gradient, 0.22)) * cols
        row_len = cols * 3
        offset = y * stride + x * 3
        buf[offset : offset + row_len] = top
        if y + 1 < height:
            offset += stride
            buf[offset : offset + row_len] = bottom


def draw_header_rule(
    canvas: Canvas, theme: Theme, now: float, busy: bool = False
) -> None:
    """Public entry point for the static header divider."""
    _draw_header_rule(canvas, theme, now, busy)


def _battery_values(status: Any) -> tuple[int, bool] | None:
    if status is None:
        return None
    try:
        if isinstance(status, Mapping):
            capacity = status.get("capacity")
            charging = status.get("charging", False)
        else:
            capacity = getattr(status, "capacity", None)
            charging = getattr(status, "charging", False)
        if capacity is None or isinstance(capacity, bool):
            return None
        value = int(capacity)
    except Exception:
        return None
    if value < 0 or value > 100:
        return None
    try:
        is_charging = bool(charging)
    except Exception:
        return None
    return value, is_charging


def _battery_chip_width(canvas: Canvas, capacity: int, pad: int = 7) -> int:
    label = f"{capacity}%"
    return 2 * pad + 16 + 4 + canvas.text_width(label, "small")


def _draw_battery_chip(
    canvas: Canvas,
    theme: Theme,
    x: int,
    y: int,
    capacity: int,
    charging: bool,
) -> int:
    label = f"{capacity}%"
    if charging:
        color = theme.lime
    elif capacity <= 15:
        color = theme.red
    elif capacity <= 30:
        color = theme.amber
    else:
        color = theme.text
    pad = 7
    height = 22
    width = _battery_chip_width(canvas, capacity, pad)
    chamfer_fill(canvas, x, y, width, height, 3, mix(theme.bg, color, 0.58))
    chamfer_fill(
        canvas,
        x + 1,
        y + 1,
        width - 2,
        height - 2,
        2,
        mix(theme.panel_deep, color, 0.10),
    )
    icon_x = x + pad
    icon_y = y + (height - 8) // 2
    canvas.fill_rect(icon_x, icon_y, 14, 1, color)
    canvas.fill_rect(icon_x, icon_y + 7, 14, 1, color)
    canvas.fill_rect(icon_x, icon_y, 1, 8, color)
    canvas.fill_rect(icon_x + 13, icon_y, 1, 8, color)
    canvas.fill_rect(icon_x + 14, icon_y + 2, 2, 4, color)
    inner_w = 12
    fill_w = max(0, min(inner_w, int(round(inner_w * capacity / 100.0))))
    if fill_w > 0:
        canvas.fill_rect(icon_x + 1, icon_y + 1, fill_w, 6, color)
    canvas.draw_text(icon_x + 16 + 4, y + 1, label, color, "small")
    return width


def draw_header(
    canvas: Canvas,
    theme: Theme,
    translator: Any,
    disk_usage_percent: float | None,
    *,
    now: float = 0.0,
    busy: bool = False,
    clock_text: str = "",
    battery: Any = None,
) -> None:
    _cartridge_icon(canvas, theme, MARGIN, 12)
    brand = sanitize_untrusted(str(translator.t("app.name")), max_len=60)
    x_brand = MARGIN + 42
    canvas.draw_text(x_brand + 2, 7, brand, theme.magenta_dim, "title")
    canvas.draw_text(x_brand, 5, brand, theme.text, "title")
    tagline = sanitize_untrusted(str(translator.t("canvas.tagline")), max_len=80)
    canvas.draw_text(x_brand, 38, fit_text(canvas, tagline, "small", 320), theme.muted, "small")
    min_left = x_brand + canvas.text_width(tagline, "small") + 8

    x_right = WIDTH - MARGIN
    drawn_any = False

    def reserve(width: int) -> int | None:
        nonlocal x_right, drawn_any
        left = x_right - width - (8 if drawn_any else 0)
        if left < min_left:
            return None
        x_right = left
        drawn_any = True
        return left

    language = str(getattr(translator, "language", "en")).upper()
    width = chip_width(canvas, language, "small", 7)
    left = reserve(width)
    if left is not None:
        chip(
            canvas,
            theme,
            left,
            17,
            language,
            theme.violet,
            font="small",
            pad=7,
            height=22,
        )
    if disk_usage_percent is not None:
        try:
            percent = float(disk_usage_percent)
        except (TypeError, ValueError):
            percent = 0.0
        percent = max(0.0, min(100.0, percent))
        language = str(getattr(translator, "language", "en"))
        label = str(
            translator.t(
                "canvas.disk",
                percent=format_percent(percent, language),
            )
        )
        color = theme.amber if percent >= 90.0 else theme.cyan
        label = sanitize_untrusted(label, max_len=32)
        width = chip_width(canvas, label, "small", 7)
        left = reserve(width)
        if left is not None:
            chip(
                canvas,
                theme,
                left,
                17,
                label,
                color,
                font="small",
                pad=7,
                height=22,
            )

    clock_label = _clean_clock_text(clock_text, max_len=16)
    if clock_label:
        width = chip_width(canvas, clock_label, "small", 7)
        left = reserve(width)
        if left is not None:
            chip(
                canvas,
                theme,
                left,
                17,
                clock_label,
                theme.muted,
                font="small",
                pad=7,
                height=22,
            )

    battery_values = _battery_values(battery)
    if battery_values is not None:
        capacity, charging = battery_values
        width = _battery_chip_width(canvas, capacity, 7)
        left = reserve(width)
        if left is not None:
            _draw_battery_chip(canvas, theme, left, 17, capacity, charging)

    _draw_header_rule(canvas, theme, now, busy)


_BUTTON_COLORS = {
    "dpad": "row_text",
    "east": "lime",
    "south": "magenta",
    "north": "cyan",
    "west": "amber",
    "l1r1": "violet",
    "start": "cyan",
    "select": "violet",
}


def _button_color(theme: Theme, button: str) -> Color:
    return getattr(theme, _BUTTON_COLORS.get(button, "row_text"))


def hint_pairs(ui: Any, translator: Any) -> list[tuple[str, str]]:
    def button(name: str) -> str:
        return str(translator.t(f"canvas.buttons.{name}"))

    def action(name: str) -> str:
        return str(translator.t(f"canvas.actions.{name}"))

    if getattr(ui, "busy", False):
        return [("south", str(translator.t("confirm.cancel")))]
    if getattr(ui, "startup_stage", None):
        return []
    if getattr(ui, "system_dropdown_open", False):
        return [
            ("dpad", action("move")),
            ("east", action("choose")),
            ("south", action("back")),
            ("l1r1", action("page")),
        ]
    if getattr(ui, "selection_active", False):
        return [
            ("dpad", action("choose")),
            ("east", action("download")),
            ("south", action("back")),
        ]
    if getattr(ui, "confirm_active", False):
        return [
            ("east", str(translator.t("confirm.confirm"))),
            ("south", str(translator.t("confirm.cancel"))),
        ]
    if getattr(ui, "history_active", False):
        if getattr(ui, "history_confirm", False):
            return [
                ("dpad", str(translator.t("hints.settings_move"))),
                ("east", str(translator.t("hints.settings_select"))),
                ("south", str(translator.t("hints.settings_back"))),
            ]
        if getattr(ui, "history_menu", None):
            return [
                ("dpad", str(translator.t("hints.settings_move"))),
                ("east", str(translator.t("hints.settings_select"))),
                ("south", str(translator.t("hints.settings_back"))),
            ]
        return [
            ("dpad", str(translator.t("hints.settings_move"))),
            ("east", str(translator.t("hints.settings_select"))),
            ("south", str(translator.t("hints.settings_back"))),
        ]
    if getattr(ui, "info_panel", None):
        return [("dpad", action("scroll")), ("south", action("back"))]
    if getattr(ui, "settings_open", False):
        if getattr(ui, "settings_confirm", None):
            return [
                ("dpad", str(translator.t("hints.settings_move"))),
                ("east", str(translator.t("hints.settings_select"))),
                ("south", str(translator.t("hints.settings_back"))),
            ]
        if getattr(ui, "settings_dropdown", None):
            return [
                ("dpad", str(translator.t("hints.settings_move"))),
                ("east", str(translator.t("hints.settings_select"))),
                ("south", str(translator.t("hints.settings_back"))),
                ("l1r1", str(translator.t("hints.settings_page"))),
            ]
        return [
            ("dpad", str(translator.t("hints.settings_move"))),
            ("dpad", str(translator.t("hints.settings_change"))),
            ("east", str(translator.t("hints.settings_select"))),
            ("south", str(translator.t("hints.settings_back"))),
            ("l1r1", str(translator.t("hints.settings_page"))),
        ]
    if getattr(ui, "keyboard_open", False):
        items = [
            ("dpad", action("move")),
            ("east", action("choose")),
            ("south", action("delete")),
            ("north", action("space")),
            ("west", action("layer")),
            ("l1r1", action("layer")),
            ("select", action("commands")),
        ]
        if str(getattr(ui, "buffer", "")).strip():
            items.append(("start", action("send")))
        return items
    focus = str(getattr(ui, "home_focus", "query") or "query")
    items = [
        ("dpad", action("move")),
        ("east", action("edit") if focus == "query" else action("choose")),
        ("start", action("search")),
        ("select", action("system")),
    ]
    return items


def draw_hints(canvas: Canvas, theme: Theme, translator: Any, ui: Any) -> None:
    canvas.hline(MARGIN, FOOTER_RULE_Y, WIDTH - 2 * MARGIN, theme.border)
    pairs = hint_pairs(ui, translator)
    max_width = WIDTH - 2 * MARGIN
    layout: list[list[tuple[str, str, int, int, int]]] = []
    current: list[tuple[str, str, int, int, int]] = []
    current_width = 0
    for button, action in pairs:
        button_text = sanitize_untrusted(
            str(translator.t(f"canvas.buttons.{button}")), max_len=24
        )
        action_text = sanitize_untrusted(action, max_len=40)
        badge_w = canvas.text_width(button_text, "small") + 10
        action_w = canvas.text_width(action_text, "small")
        item_w = badge_w + 5 + action_w
        if current and current_width + 12 + item_w > max_width:
            layout.append(current)
            current = []
            current_width = 0
        offset = current_width + (12 if current else 0)
        current.append((button, button_text, action_text, offset, item_w))
        current_width = offset + item_w
    if current:
        layout.append(current)
    layout = layout[:2]
    line_height = SMALL_LH + 2
    start_y = FOOTER_Y + max(0, (42 - len(layout) * line_height) // 2)
    for row_index, row in enumerate(layout):
        y = start_y + row_index * line_height
        for button, button_text, action_text, offset, item_w in row:
            x = MARGIN + offset
            color = _button_color(theme, button)
            badge_w = canvas.text_width(button_text, "small") + 10
            chamfer_fill(canvas, x, y, badge_w, 20, 3, mix(theme.bg, color, 0.62))
            chamfer_fill(
                canvas,
                x + 1,
                y + 1,
                badge_w - 2,
                18,
                2,
                mix(theme.panel_deep, color, 0.14),
            )
            canvas.draw_text(x + 5, y + 1, button_text, color, "small")
            canvas.draw_text(x + badge_w + 5, y + 1, action_text, theme.row_text, "small")


def _idle_remaining_value(ui: Any) -> int | None:
    value = getattr(ui, "idle_remaining", None)
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value <= 0:
        return None
    return value


def _focused_row_rect(ui: Any) -> tuple[int, int, int, int] | None:
    """Return the focused row rectangle of the active list screen, if any."""
    if getattr(ui, "info_panel", None):
        return None
    if getattr(ui, "settings_open", False):
        if getattr(ui, "settings_dropdown", None) or getattr(
            ui, "settings_confirm", None
        ):
            return None
        rows = list(getattr(ui, "settings_rows", None) or [])
        if not rows:
            return None
        try:
            from ui.settings_view import (
                SETTINGS_PANEL,
                SETTINGS_ROW_H,
                SETTINGS_ROWS_TOP,
                SETTINGS_VISIBLE_ROWS,
            )
        except Exception:
            return None
        index = int(getattr(ui, "settings_index", 0) or 0)
        index = max(0, min(index, len(rows) - 1))
        scroll = int(getattr(ui, "settings_scroll", 0) or 0)
        if index < scroll:
            scroll = index
        elif index >= scroll + SETTINGS_VISIBLE_ROWS:
            scroll = index - SETTINGS_VISIBLE_ROWS + 1
        scroll = max(0, min(scroll, max(0, len(rows) - SETTINGS_VISIBLE_ROWS)))
        slot = index - scroll
        if 0 <= slot < SETTINGS_VISIBLE_ROWS:
            return (
                SETTINGS_PANEL[0],
                SETTINGS_ROWS_TOP + slot * SETTINGS_ROW_H,
                SETTINGS_PANEL[2],
                SETTINGS_ROW_H,
            )
        return None
    if getattr(ui, "selection_active", False) and not getattr(
        ui, "confirm_active", False
    ):
        options = list(getattr(ui, "selection_options", None) or [])
        if not options:
            return None
        index = int(getattr(ui, "selection_index", 0) or 0)
        index = max(0, min(index, len(options) - 1))
        visible = min(VISIBLE_CARDS, len(options))
        start = int(getattr(ui, "selection_window_start", 0) or 0)
        if index < start:
            start = index
        elif index >= start + visible:
            start = index - visible + 1
        start = max(0, min(start, max(0, len(options) - visible)))
        slot = index - start
        if 0 <= slot < visible:
            cy = 122 + slot * (CARD_HEIGHT + CARD_GAP)
            return (MARGIN, cy, SELECTION_LIST_W, CARD_HEIGHT)
    return None


def draw_idle_banner(
    canvas: Canvas, theme: Theme, translator: Any, ui: Any
) -> None:
    remaining = _idle_remaining_value(ui)
    if remaining is None:
        return
    text = sanitize_untrusted(
        str(translator.t("idle.warning", seconds=remaining)), max_len=120
    )
    if not text:
        return
    width = min(WIDTH - 2 * MARGIN, canvas.text_width(text, "normal") + 32)
    height = NORMAL_LH + 8
    x = (WIDTH - width) // 2
    y = FOOTER_RULE_Y - height - 2
    focused = _focused_row_rect(ui)
    if focused is not None:
        fx, fy, fw, fh = focused
        if not (
            x + width <= fx
            or fx + fw <= x
            or y + height <= fy
            or fy + fh <= y
        ):
            y = max(MAIN_Y + 2, fy - height - 4)
    panel(
        canvas,
        theme,
        x,
        y,
        width,
        height,
        border=theme.amber,
        fill=theme.panel_deep,
        cut=5,
    )
    center_text(
        canvas,
        WIDTH // 2,
        y + (height - NORMAL_LH) // 2,
        fit_text(canvas, text, "normal", width - 20),
        theme.amber,
        "normal",
    )


# ---------------------------------------------------------------------------
# Home and transcript
# ---------------------------------------------------------------------------


def home_actions(ui: Any) -> list[tuple[str, str]]:
    """Return the home action buttons as ``(focus key, catalog key)`` pairs."""
    actions = [
        ("search", "canvas.home.search"),
        ("history", "canvas.home.history"),
        ("exit", "canvas.home.exit"),
    ]
    if getattr(ui, "settings_controller", None) is not None:
        actions.append(("settings", "canvas.home.settings"))
    return actions


def _input_dock(
    canvas: Canvas,
    theme: Theme,
    translator: Any,
    buffer: str,
    *,
    y: int = DOCK_Y,
    height: int = DOCK_H,
    focused: bool = True,
) -> None:
    panel(
        canvas,
        theme,
        MARGIN,
        y,
        WIDTH - 2 * MARGIN,
        height,
        accent=theme.cyan if focused else None,
        border=theme.cyan if focused else theme.border,
        fill=theme.panel_alt if focused else theme.panel,
        cut=9,
        thickness=2 if focused else 1,
    )
    label = sanitize_untrusted(str(translator.t("canvas.input_label")), max_len=30)
    canvas.draw_text(MARGIN + 16, y + 4, label, theme.muted, "small")
    x_text = MARGIN + 16
    y_text = y + 23
    max_width = WIDTH - 2 * MARGIN - 40
    clean = sanitize_untrusted(buffer, max_len=500)
    cursor_w = 8
    if not clean:
        canvas.fill_rect(x_text, y_text + 2, cursor_w, 18, theme.cyan)
        placeholder = sanitize_untrusted(
            str(translator.t("canvas.placeholder")), max_len=120
        )
        placeholder = fit_text(canvas, placeholder, "normal", max_width - 14)
        canvas.draw_text(x_text + cursor_w + 4, y_text, placeholder, theme.muted, "normal")
        return
    visible, width = fit_tail(canvas, clean, "normal", max_width - cursor_w - 2)
    canvas.draw_text(x_text, y_text, visible, theme.text, "normal")
    cursor_x = x_text + width + 2
    canvas.fill_rect(cursor_x, y_text + 2, cursor_w, 18, theme.cyan)


def _transcript_blocks(
    canvas: Canvas, theme: Theme, translator: Any, entries: Sequence[tuple[str, str]]
) -> tuple[list[dict[str, Any]], int]:
    blocks: list[dict[str, Any]] = []
    text_width = WIDTH - 2 * MARGIN - 28
    for kind, text in entries:
        clean = sanitize_untrusted(str(text), max_len=4096)
        if not clean.strip():
            continue
        is_user = kind == "user"
        label = (
            sanitize_untrusted(str(translator.t("canvas.you")), max_len=24)
            if is_user
            else ""
        )
        font = "bold" if is_user else "normal"
        lines = wrap_text(canvas, clean, font, text_width)
        if not lines:
            continue
        height = 7 + (SMALL_LH if label else 0) + len(lines) * NORMAL_LH + 7
        blocks.append(
            {
                "kind": kind,
                "label": label,
                "lines": lines,
                "font": font,
                "height": height,
                "accent": theme.magenta if is_user else theme.cyan,
                "fill": mix(theme.panel, theme.magenta, 0.10) if is_user else theme.panel,
                "border": theme.magenta_dim if is_user else theme.border,
            }
        )
    return blocks, (7 + NORMAL_LH * 4)


def _draw_transcript(
    canvas: Canvas,
    theme: Theme,
    translator: Any,
    ui: Any,
    *,
    area_top: int = 82,
    area_bottom: int = TRANSCRIPT_BOTTOM,
) -> None:
    entries = list(getattr(ui, "transcript", []) or [])
    area_height = area_bottom - area_top
    blocks, _ = _transcript_blocks(canvas, theme, translator, entries)
    if not blocks:
        _draw_ready_panel(canvas, theme, translator, y=area_top + 8)
        return
    gap = 6
    total_height = sum(block["height"] for block in blocks) + gap * (len(blocks) - 1)
    max_scroll = max(0, total_height - area_height)
    scroll = getattr(ui, "transcript_scroll", 0)
    try:
        scroll = max(0, min(max_scroll, int(scroll)))
    except (TypeError, ValueError):
        scroll = 0
    if hasattr(ui, "transcript_scroll"):
        ui.transcript_scroll = scroll
    offset = max_scroll - scroll
    y = area_top - offset
    canvas.set_clip(MARGIN, area_top, WIDTH - 2 * MARGIN, area_height)
    for block in blocks:
        h = block["height"]
        if y + h >= area_top and y <= area_bottom:
            panel(
                canvas,
                theme,
                MARGIN,
                y,
                WIDTH - 2 * MARGIN,
                h,
                fill=block["fill"],
                border=block["border"],
                cut=6,
            )
            canvas.fill_rect(MARGIN + 2, y + 2, 3, h - 4, block["accent"])
            text_x = MARGIN + 14
            line_y = y + 7
            if block["label"]:
                canvas.draw_text(text_x, line_y, block["label"], block["accent"], "small")
                line_y += SMALL_LH
            for line in block["lines"]:
                canvas.draw_text(
                    text_x,
                    line_y,
                    line,
                    theme.text if block["kind"] == "user" else theme.row_text,
                    block["font"],
                )
                line_y += NORMAL_LH
        y += h + gap
    canvas.reset_clip()
    if max_scroll > 0:
        track_x = WIDTH - MARGIN - 4
        canvas.fill_rect(track_x, area_top + 2, 2, area_height - 4, theme.panel_deep)
        thumb_h = max(24, int(area_height * area_height / total_height))
        travel = area_height - 4 - thumb_h
        thumb_y = area_top + 2 + int(travel * (max_scroll - scroll) / max_scroll)
        canvas.fill_rect(track_x, thumb_y, 2, thumb_h, theme.cyan_dim)
        if scroll < max_scroll:
            canvas.draw_triangle(
                WIDTH - MARGIN - 3, area_top + 1, 5, "up", theme.cyan
            )
        if scroll > 0:
            canvas.draw_triangle(
                WIDTH - MARGIN - 3, area_bottom - 1, 5, "down", theme.cyan
            )


def _draw_ready_panel(
    canvas: Canvas,
    theme: Theme,
    translator: Any,
    *,
    y: int = 122,
    h: int = 150,
) -> None:
    x = MARGIN
    w = WIDTH - 2 * MARGIN
    panel(canvas, theme, x, y, w, h, accent=theme.cyan, cut=12)
    canvas.fill_rect(x + 10, y, 64, 2, theme.magenta)
    title = sanitize_untrusted(str(translator.t("canvas.ready_title")), max_len=120)
    canvas.draw_text(x + 22, y + 22, fit_text(canvas, title, "title", 430), theme.cyan, "title")
    body = sanitize_untrusted(str(translator.t("canvas.ready_body")), max_len=400)
    body_lines = wrap_text(canvas, body, "normal", 430, max_lines=3)
    line_y = y + 62
    for line in body_lines:
        canvas.draw_text(x + 22, line_y, line, theme.row_text, "normal")
        line_y += NORMAL_LH
    # Decorative prompt tile.
    tile_x = x + w - 90
    tile_y = y + 34
    panel(canvas, theme, tile_x, tile_y, 68, 72, border=theme.cyan_dim, fill=theme.panel_deep, cut=8)
    canvas.line(tile_x + 22, tile_y + 18, tile_x + 42, tile_y + 36, theme.cyan, 4)
    canvas.line(tile_x + 42, tile_y + 36, tile_x + 22, tile_y + 54, theme.cyan, 4)
    canvas.fill_rect(tile_x + 48, tile_y + 46, 6, 12, theme.magenta)


_STARTUP_STAGE_DEFAULTS = {
    "startup.stage.ui": "Opening the canvas interface...",
    "startup.stage.data": "Loading systems and configuration...",
    "startup.stage.files": "Checking folders and cleaning temporary files...",
    "startup.stage.tools": "Preparing search and download tools...",
    "startup.stage.network": "Checking Internet connection...",
    "startup.stage.ready": "Ready",
}


def _startup_stage_text(translator: Any, stage_key: Any) -> str:
    key = str(stage_key or "startup.stage.ui")
    text = ""
    try:
        text = str(translator.t(key))
    except Exception:
        text = ""
    if not text or text == key:
        text = _STARTUP_STAGE_DEFAULTS.get(key, "Loading...")
    return sanitize_untrusted(text, max_len=96)


def _startup_palette(theme: Theme, inner_w: int) -> tuple:
    key = (theme, inner_w)
    cached = _STARTUP_PALETTE_CACHE.get(key)
    if cached is not None:
        return cached
    palette = []
    for offset in range(0, inner_w, 2):
        gradient = mix(theme.cyan, theme.magenta, offset / max(1, inner_w - 1))
        dim = mix(theme.panel_deep, gradient, 0.55)
        hot = mix(gradient, theme.text, 0.48)
        palette.append((gradient, dim, hot))
    cached = tuple(palette)
    _STARTUP_PALETTE_CACHE[key] = cached
    return cached


def _draw_startup_signal_inner(
    canvas: Canvas,
    theme: Theme,
    x: int,
    y: int,
    w: int,
    h: int,
    now: float,
) -> None:
    inner_x = x + 10
    inner_y = y + 10
    inner_w = w - 20
    inner_h = h - 20
    if inner_w <= 0 or inner_h <= 0:
        return
    canvas.fill_rect(inner_x, inner_y, inner_w, inner_h, theme.panel_deep)
    grid_x = mix(theme.panel_deep, theme.border, 0.42)
    grid_y = mix(theme.panel_deep, theme.border, 0.32)
    for gx in range(inner_x, inner_x + inner_w, 28):
        canvas.vline(gx, inner_y, inner_h, grid_x)
    for gy in range(inner_y, inner_y + inner_h, 16):
        canvas.hline(inner_x, gy, inner_w, grid_y)

    baseline = y + h // 2
    beat_px = 160.0
    shift = float(now) * 0.95
    amplitude = min(34.0, max(8.0, (h - 36) / 2.0))
    palette = _startup_palette(theme, inner_w)
    width = canvas.width
    height = canvas.height
    stride = width * 3
    buf = canvas.buffer
    points: list[tuple[int, int, float]] = []
    for index, offset in enumerate(range(0, inner_w, 2)):
        px = inner_x + offset
        if px >= width:
            break
        phase = (offset / beat_px - shift) % 1.0
        value = _ecg_sample(phase)
        py = int(round(baseline - value * amplitude))
        if py < inner_y + 1:
            py = inner_y + 1
        elif py > inner_y + inner_h - 2:
            py = inner_y + inner_h - 2
        energy = -value if value < 0.0 else value
        if energy > 1.0:
            energy = 1.0
        points.append((px, py, energy))

    max_x = min(width, inner_x + inner_w)
    for index in range(1, len(points)):
        x0, y0, e0 = points[index - 1]
        _x1, y1, e1 = points[index]
        energy = e0 if e0 > e1 else e1
        if energy <= 0.12:
            continue
        gradient = palette[index - 1][0]
        glow = bytes(
            mix(theme.panel_deep, gradient, 0.30 + 0.34 * energy)
        )
        top = (y0 if y0 < y1 else y1) - 1
        bottom = (y0 if y0 > y1 else y1) + 1
        if top < inner_y:
            top = inner_y
        if bottom >= inner_y + inner_h:
            bottom = inner_y + inner_h - 1
        start_x = x0 - 1
        if start_x < inner_x:
            start_x = inner_x
        cols = 3
        if start_x + cols > max_x:
            cols = max_x - start_x
        if cols <= 0:
            continue
        row_bytes = glow * cols
        row_len = cols * 3
        for yy in range(top, bottom + 1):
            if yy >= height:
                break
            off = yy * stride + start_x * 3
            buf[off : off + row_len] = row_bytes

    sweep_x = inner_x + int((float(now) * 140.0) % max(1, inner_w))
    if sweep_x < width:
        canvas.fill_rect(
            sweep_x, inner_y, 1, inner_h, mix(theme.panel_deep, theme.cyan, 0.55)
        )
        canvas.fill_rect(sweep_x - 1, inner_y, 3, 2, theme.cyan)
        canvas.fill_rect(
            sweep_x - 1, inner_y + inner_h - 2, 3, 2, theme.cyan
        )

    previous_y: int | None = None
    for index, (px, py, energy) in enumerate(points):
        _gradient, dim, hot = palette[index]
        blend = energy * 1.15
        if blend > 1.0:
            blend = 1.0
        color = bytes(mix(dim, hot, blend))
        cols = 2 if px + 2 <= max_x else max_x - px
        if cols <= 0:
            continue
        row_bytes = color * cols
        row_len = cols * 3
        if previous_y is None:
            off = py * stride + px * 3
            off = max(0, min(len(buf) - row_len, off))
            buf[off : off + row_len] = row_bytes
        else:
            top = previous_y if previous_y < py else py
            bottom = py if previous_y < py else previous_y
            for yy in range(top, bottom + 1):
                off = yy * stride + px * 3
                buf[off : off + row_len] = row_bytes
        previous_y = py


def _draw_startup_signal(
    canvas: Canvas,
    theme: Theme,
    x: int,
    y: int,
    w: int,
    h: int,
    now: float,
) -> None:
    panel(
        canvas,
        theme,
        x,
        y,
        w,
        h,
        fill=theme.panel_deep,
        border=theme.border_hi,
        cut=7,
    )
    canvas.fill_rect(x + 10, y, 42, 2, theme.lime)
    _draw_startup_signal_inner(canvas, theme, x, y, w, h, now)


def _draw_startup_spinner(
    canvas: Canvas, theme: Theme, cx: int, cy: int, now: float
) -> None:
    for index in range(8):
        angle = float(now) * 4.2 + index * (math.tau / 8.0)
        sx = int(round(cx + math.cos(angle) * 8.0)) - 1
        sy = int(round(cy + math.sin(angle) * 8.0)) - 1
        color = mix(theme.faint, theme.lime, index / 7.0)
        canvas.fill_rect(sx, sy, 3, 3, color)


def _draw_startup_bar(
    canvas: Canvas,
    theme: Theme,
    bar_x: int,
    bar_y: int,
    bar_w: int,
    bar_h: int,
    now: float,
) -> None:
    inner_x = bar_x + 6
    inner_y = bar_y + 6
    inner_w = bar_w - 12
    inner_h = bar_h - 12
    seg_w = 10
    seg_gap = 3
    count = max(1, (inner_w + seg_gap) // (seg_w + seg_gap))
    span = 13
    lead = int((float(now) * 19.0) % max(1, count + span)) - span
    for index in range(count):
        sx = inner_x + index * (seg_w + seg_gap)
        if sx + seg_w > inner_x + inner_w:
            break
        offset = index - lead
        if 0 <= offset < span:
            ratio = offset / max(1, span - 1)
            color = mix(
                theme.bg,
                mix(theme.cyan, theme.magenta, ratio),
                0.35 + 0.65 * (ratio ** 1.5),
            )
            if offset == span - 1:
                color = mix(color, theme.lime, 0.55)
            elif offset == span - 2:
                color = mix(color, theme.text, 0.30)
        else:
            color = theme.panel_alt
        canvas.fill_rect(sx, inner_y, seg_w, inner_h, color)


def draw_startup(
    canvas: Canvas, theme: Theme, translator: Any, ui: Any, now: float
) -> None:
    panel(
        canvas,
        theme,
        MARGIN,
        78,
        WIDTH - 2 * MARGIN,
        MAIN_BOTTOM - 78,
        accent=theme.cyan,
        cut=11,
    )
    canvas.fill_rect(MARGIN + 10, 78, 54, 2, theme.cyan)
    canvas.fill_rect(MARGIN + 68, 78, 18, 2, theme.magenta)
    canvas.fill_rect(MARGIN + 90, 78, 8, 2, theme.lime)
    x = MARGIN + 22
    w = WIDTH - 2 * MARGIN - 44
    title = sanitize_untrusted(
        str(translator.t("startup.title")), max_len=120
    )
    if not title or title == "startup.title":
        title = "Starting KnulliROM-Agent"
    canvas.draw_text(x, 98, fit_text(canvas, title, "title", w), theme.text, "title")

    subtitle = sanitize_untrusted(
        str(translator.t("startup.subtitle")), max_len=160
    )
    if not subtitle or subtitle == "startup.subtitle":
        subtitle = "Preparing the ROM finder and gamepad controls"
    canvas.draw_text(
        x, 136, fit_text(canvas, subtitle, "small", w), theme.muted, "small"
    )

    _draw_startup_signal(canvas, theme, x, 162, w, 118, now)

    stage_key = getattr(ui, "startup_stage", None) or "startup.stage.ui"
    stage_text = _startup_stage_text(translator, stage_key)
    stage_y = 294
    spin_cx = x + 11
    spin_cy = stage_y + 10
    _draw_startup_spinner(canvas, theme, spin_cx, spin_cy, now)
    canvas.draw_text(
        x + 28,
        stage_y,
        fit_text(canvas, stage_text, "bold", w - 28),
        theme.lime,
        "bold",
    )

    bar_x = x
    bar_y = 328
    bar_w = w
    bar_h = 28
    panel(
        canvas,
        theme,
        bar_x,
        bar_y,
        bar_w,
        bar_h,
        fill=theme.panel_deep,
        border=theme.border,
        cut=5,
    )
    _draw_startup_bar(canvas, theme, bar_x, bar_y, bar_w, bar_h, now)

    hint = sanitize_untrusted(str(translator.t("startup.hint")), max_len=160)
    if not hint or hint == "startup.hint":
        hint = "The console is loading; please wait a moment."
    canvas.draw_text(
        x, 372, fit_text(canvas, hint, "small", w), theme.muted, "small"
    )


def draw_startup_animation(canvas: Canvas, theme: Theme, now: float) -> None:
    """Redraw only the moving parts of the cached startup screen."""
    x = MARGIN + 22
    w = WIDTH - 2 * MARGIN - 44
    _draw_startup_signal_inner(canvas, theme, x, 162, w, 118, now)
    spin_cx = x + 11
    spin_cy = 294 + 10
    canvas.fill_rect(spin_cx - 11, spin_cy - 11, 23, 23, theme.panel)
    _draw_startup_spinner(canvas, theme, spin_cx, spin_cy, now)
    _draw_startup_bar(canvas, theme, x, 328, w, 28, now)


def _draw_home_search_deck(
    canvas: Canvas, theme: Theme, translator: Any, ui: Any
) -> None:
    focus = str(getattr(ui, "home_focus", "query") or "query")
    buffer = str(getattr(ui, "buffer", "") or "")
    _input_dock(
        canvas,
        theme,
        translator,
        buffer,
        y=82,
        height=56,
        focused=focus == "query",
    )

    row_x = MARGIN
    row_y = 142
    row_w = WIDTH - 2 * MARGIN
    row_h = 32
    system_focused = focus == "system"
    panel(
        canvas,
        theme,
        row_x,
        row_y,
        row_w,
        row_h,
        border=theme.cyan if system_focused else theme.border,
        fill=theme.panel_alt if system_focused else theme.panel,
        cut=6,
        thickness=2 if system_focused else 1,
    )
    if system_focused:
        canvas.fill_rect(row_x + 8, row_y + 1, 14, 2, theme.lime)
    label = sanitize_untrusted(
        str(translator.t("canvas.home.system_label")), max_len=24
    )
    canvas.draw_text(row_x + 16, row_y + 8, label, theme.muted, "small")
    label_w = canvas.text_width(label, "small")
    choice_getter = getattr(ui, "system_choice_label", None)
    try:
        if callable(choice_getter):
            choice_label = str(choice_getter())
        else:
            selected = getattr(ui, "selected_system", None)
            if selected:
                choice_label = system_short_name(selected)
            elif bool(getattr(ui, "search_all_systems", False)):
                choice_label = str(
                    translator.t("canvas.home.system_all_consoles")
                )
            else:
                choice_label = str(translator.t("canvas.home.system_auto"))
    except Exception:
        choice_label = str(translator.t("canvas.home.system_auto"))
    value_x = row_x + 16 + label_w + 16
    value_text = fit_text(
        canvas,
        sanitize_untrusted(choice_label, max_len=80),
        "bold",
        row_w - (value_x - row_x) - 42,
    )
    canvas.draw_text(
        value_x,
        row_y + 6,
        value_text,
        theme.lime if system_focused else theme.text,
        "bold",
    )
    triangle_x = row_x + row_w - 22
    canvas.draw_triangle(
        triangle_x,
        row_y + row_h // 2,
        8,
        "down",
        theme.cyan if system_focused else theme.muted,
    )

    actions = home_actions(ui)
    if not actions:
        return
    gap = 8
    action_y = 178
    action_h = 38
    action_w = (row_w - (len(actions) - 1) * gap) // len(actions)
    for offset, (key, label_key) in enumerate(actions):
        x = row_x + offset * (action_w + gap)
        selected = focus == key
        panel(
            canvas,
            theme,
            x,
            action_y,
            action_w,
            action_h,
            border=theme.cyan if selected else theme.border,
            fill=theme.panel_alt if selected else theme.panel,
            cut=6,
            thickness=2 if selected else 1,
        )
        if selected:
            canvas.fill_rect(x + 8, action_y + 1, 14, 2, theme.lime)
        text = fit_text(
            canvas,
            sanitize_untrusted(str(translator.t(label_key)), max_len=40),
            "normal",
            action_w - 24,
        )
        text_w = canvas.text_width(text, "normal")
        canvas.draw_text(
            x + (action_w - text_w) // 2,
            action_y + (action_h - NORMAL_LH) // 2,
            text,
            theme.lime if selected else theme.row_text,
            "normal",
        )


def draw_home(canvas: Canvas, theme: Theme, translator: Any, ui: Any) -> None:
    _draw_home_search_deck(canvas, theme, translator, ui)
    _draw_transcript(
        canvas,
        theme,
        translator,
        ui,
        area_top=224,
        area_bottom=MAIN_BOTTOM,
    )


def draw_system_dropdown(canvas: Canvas, theme: Theme, translator: Any, ui: Any) -> None:
    items = list(getattr(ui, "system_dropdown_items", []) or [])
    index = int(getattr(ui, "system_dropdown_index", 0) or 0)
    if items:
        index = max(0, min(index, len(items) - 1))
    else:
        index = 0
    panel(
        canvas,
        theme,
        MARGIN,
        MAIN_Y,
        WIDTH - 2 * MARGIN,
        MAIN_BOTTOM - MAIN_Y,
        accent=theme.cyan,
        cut=10,
    )
    canvas.fill_rect(MARGIN + 10, MAIN_Y, 64, 2, theme.magenta)
    title = sanitize_untrusted(
        str(
            getattr(ui, "system_dropdown_title", "")
            or translator.t("canvas.home.system_title")
        ),
        max_len=80,
    )
    canvas.draw_text(
        MARGIN + 18,
        MAIN_Y + 12,
        fit_text(canvas, title, "title", 360),
        theme.cyan,
        "title",
    )
    if items:
        indicator = f"{index + 1}/{len(items)}"
        right_text(canvas, WIDTH - MARGIN - 18, MAIN_Y + 18, indicator, theme.muted, "small")
    else:
        canvas.draw_text(
            MARGIN + 18,
            MAIN_Y + 58,
            str(translator.t("keyboard.empty")),
            theme.muted,
            "normal",
        )
        return

    list_x = MARGIN + 18
    list_w = WIDTH - 2 * MARGIN - 52
    row_h = 34
    row_gap = 4
    visible_rows = 7
    top = MAIN_Y + 48
    window_start = int(getattr(ui, "system_dropdown_window_start", 0) or 0)
    if index < window_start:
        window_start = index
    elif index >= window_start + visible_rows:
        window_start = index - visible_rows + 1
    window_start = max(0, min(window_start, max(0, len(items) - visible_rows)))
    if hasattr(ui, "system_dropdown_window_start"):
        ui.system_dropdown_window_start = window_start
    for slot in range(visible_rows):
        position = window_start + slot
        if position >= len(items):
            break
        item = items[position]
        selected = position == index
        ry = top + slot * (row_h + row_gap)
        panel(
            canvas,
            theme,
            list_x,
            ry,
            list_w,
            row_h,
            border=theme.cyan if selected else theme.border,
            fill=theme.panel_alt if selected else theme.panel,
            cut=5,
            thickness=2 if selected else 1,
        )
        if selected:
            canvas.fill_rect(list_x + 8, ry + 1, 14, 2, theme.lime)
        group = sanitize_untrusted(
            str(item.get("group", "") or ""), max_len=24
        )
        group_w = (canvas.text_width(group, "small") + 18) if group else 0
        label = sanitize_untrusted(str(item.get("label", "") or ""), max_len=120)
        font = "bold" if selected or item.get("kind") == "auto" else "normal"
        text = fit_text(canvas, label, font, list_w - 32 - group_w)
        line_h = BOLD_LH if font == "bold" else NORMAL_LH
        canvas.draw_text(
            list_x + 16,
            ry + (row_h - line_h) // 2,
            text,
            theme.lime if selected else theme.row_text,
            font,
        )
        if group:
            right_text(
                canvas,
                list_x + list_w - 14,
                ry + (row_h - SMALL_LH) // 2,
                group,
                theme.muted,
                "small",
            )
    if len(items) > visible_rows:
        track_x = WIDTH - MARGIN - 20
        track_y = top
        track_h = visible_rows * row_h + (visible_rows - 1) * row_gap
        canvas.fill_rect(track_x, track_y, 2, track_h, theme.panel_deep)
        thumb_h = max(22, int(track_h * visible_rows / len(items)))
        travel = max(1, track_h - thumb_h)
        thumb_y = track_y + int(
            travel * window_start / max(1, len(items) - visible_rows)
        )
        canvas.fill_rect(track_x, thumb_y, 2, thumb_h, theme.cyan_dim)
        if window_start > 0:
            canvas.draw_triangle(track_x + 1, track_y - 7, 5, "up", theme.cyan)
        if window_start + visible_rows < len(items):
            canvas.draw_triangle(
                track_x + 1, track_y + track_h + 7, 5, "down", theme.cyan
            )


# ---------------------------------------------------------------------------
# On-screen keyboard
# ---------------------------------------------------------------------------

_GRID_COLUMNS = {"accents": 7, "symbols": 6}
_LAYER_ORDER = ("letters", "accents", "symbols", "commands", "close")


def _key_button(
    canvas: Canvas,
    theme: Theme,
    x: int,
    y: int,
    w: int,
    h: int,
    label: str,
    *,
    selected: bool,
    font: str,
    is_char: bool,
    enabled: bool = True,
) -> None:
    panel(
        canvas,
        theme,
        x,
        y,
        w,
        h,
        border=theme.cyan if selected else theme.border,
        fill=theme.panel_alt if selected else theme.panel,
        cut=5,
        thickness=2 if selected else 1,
    )
    if selected:
        canvas.fill_rect(x + 8, y + 1, 14, 2, theme.lime)
    text_font = "bold" if is_char else font
    text = sanitize_untrusted(str(label), max_len=24)
    if not is_char:
        text = fit_text(canvas, text, text_font, w - 12)
    text_w = canvas.text_width(text, text_font)
    line_h = get_font(text_font).line_height
    color = (
        theme.lime
        if selected
        else (theme.muted if not enabled else theme.row_text)
    )
    canvas.draw_text(
        x + (w - text_w) // 2,
        y + (h - line_h) // 2,
        text,
        color,
        text_font,
    )


def draw_keyboard(canvas: Canvas, theme: Theme, translator: Any, ui: Any) -> None:
    picker = getattr(ui, "picker", None)
    if picker is None:
        return
    _input_dock(canvas, theme, translator, str(getattr(ui, "buffer", "")), y=MAIN_Y, height=58)

    layer = getattr(picker, "layer", "letters")
    items = list(getattr(picker, "items", []) or [])
    index = int(getattr(picker, "index", 0))
    tabs_y = MAIN_Y + 64
    x = MARGIN
    for name in _LAYER_ORDER:
        label = sanitize_untrusted(
            str(translator.t(f"keyboard.layers.{name}")), max_len=24
        )
        active = name == layer
        width = canvas.text_width(label, "small") + 14
        if active:
            chamfer_fill(canvas, x, tabs_y, width, 26, 4, theme.cyan)
            chamfer_fill(canvas, x + 1, tabs_y + 1, width - 2, 24, 3, theme.panel_alt)
            canvas.draw_text(x + 7, tabs_y + 4, label, theme.cyan, "small")
            canvas.fill_rect(x + 5, tabs_y + 24, width - 10, 2, theme.lime)
        else:
            chamfer_fill(canvas, x, tabs_y, width, 26, 4, theme.border)
            chamfer_fill(canvas, x + 1, tabs_y + 1, width - 2, 24, 3, theme.panel_deep)
            canvas.draw_text(x + 7, tabs_y + 4, label, theme.muted, "small")
        x += width + 8

    area_y = tabs_y + 34
    area_bottom = MAIN_BOTTOM
    area_h = area_bottom - area_y
    area_w = WIDTH - 2 * MARGIN
    if not items:
        return

    if layer in ("letters", "accents", "symbols"):
        rows = picker.layout_rows() if hasattr(picker, "layout_rows") else []
        char_rows: list[list[int]] = []
        action_rows: list[list[int]] = []
        for row in rows:
            if row and all(
                0 <= item_index < len(items)
                and getattr(items[item_index], "kind", "") in ("space", "submit", "close", "quit", "cancel")
                for item_index in row
            ):
                action_rows.append(row)
            else:
                char_rows.append(row)
        if not char_rows:
            return
        action_h = 40
        action_gap = 10
        action_block = 0
        if action_rows:
            action_block = (
                action_gap
                + len(action_rows) * action_h
                + max(0, len(action_rows) - 1) * 8
            )
        if layer == "letters":
            gap_x = 6
            cell_w = (area_w - 9 * gap_x) // 10
            key_h = 46
            row_gap = 7
        else:
            cols = _GRID_COLUMNS[layer]
            gap_x = 6
            cell_w = (area_w - (cols - 1) * gap_x) // cols
            row_count = len(char_rows)
            available = area_h - action_block - max(0, row_count - 1) * gap_x
            max_key_h = 58 if layer == "accents" else 43
            key_h = min(max_key_h, max(36, available // max(1, row_count)))
            row_gap = gap_x
        grid_h = len(char_rows) * key_h + max(0, len(char_rows) - 1) * row_gap
        total_h = grid_h + action_block
        y0 = area_y + max(0, (area_h - total_h) // 2)
        for row_index, row in enumerate(char_rows):
            row_w = len(row) * cell_w + (len(row) - 1) * gap_x
            row_x = MARGIN + (area_w - row_w) // 2
            row_y = y0 + row_index * (key_h + row_gap)
            for col, item_index in enumerate(row):
                if not (0 <= item_index < len(items)):
                    continue
                item = items[item_index]
                _key_button(
                    canvas,
                    theme,
                    row_x + col * (cell_w + gap_x),
                    row_y,
                    cell_w,
                    key_h,
                    str(item.label),
                    selected=item_index == index,
                    font="bold",
                    is_char=getattr(item, "kind", "") == "char",
                    enabled=bool(getattr(item, "enabled", True)),
                )
        for action_index, row in enumerate(action_rows):
            count = max(1, len(row))
            if count >= 3:
                widths = [244, 148, 128] + [128] * (count - 3)
            elif count == 2:
                widths = [245, 245]
            else:
                widths = [250]
            button_gap = 12
            total_w = sum(widths[:count]) + (count - 1) * button_gap
            row_x = (WIDTH - total_w) // 2
            row_y = y0 + grid_h + action_gap + action_index * (action_h + 8)
            current_x = row_x
            for button_col, item_index in enumerate(row):
                if not (0 <= item_index < len(items)):
                    continue
                item = items[item_index]
                button_w = widths[min(button_col, len(widths) - 1)]
                _key_button(
                    canvas,
                    theme,
                    current_x,
                    row_y,
                    button_w,
                    action_h,
                    str(item.label),
                    selected=item_index == index,
                    font="normal",
                    is_char=False,
                    enabled=bool(getattr(item, "enabled", True)),
                )
                current_x += button_w + button_gap
        return

    # Single-column list: commands, recents and close/cancel actions.
    row_h = 36
    row_gap = 5
    visible_rows = min(len(items), 6)
    list_w = 520
    start_x = (WIDTH - list_w) // 2
    total_h = visible_rows * row_h + max(0, visible_rows - 1) * row_gap
    start_y = area_y + max(0, (area_h - total_h) // 2)
    first = 0 if index < visible_rows else index - visible_rows + 1
    first = max(0, min(first, max(0, len(items) - visible_rows)))
    for slot in range(visible_rows):
        position = first + slot
        if position >= len(items):
            break
        item = items[position]
        selected = position == index
        ry = start_y + slot * (row_h + row_gap)
        panel(
            canvas,
            theme,
            start_x,
            ry,
            list_w,
            row_h,
            border=theme.cyan if selected else theme.border,
            fill=theme.panel_alt if selected else theme.panel,
            cut=5,
            thickness=2 if selected else 1,
        )
        if selected:
            canvas.fill_rect(start_x + 8, ry + 1, 14, 2, theme.lime)
        label = sanitize_untrusted(str(item.label), max_len=120)
        centered = getattr(item, "kind", "") in ("close", "quit", "cancel")
        if centered:
            text = fit_text(canvas, label, "normal", list_w - 28)
            text_w = canvas.text_width(text, "normal")
            canvas.draw_text(
                start_x + (list_w - text_w) // 2,
                ry + (row_h - NORMAL_LH) // 2,
                text,
                theme.lime if selected else theme.row_text,
                "normal",
            )
        else:
            value = sanitize_untrusted(str(getattr(item, "value", "")), max_len=120)
            right_w = 0
            if getattr(item, "kind", "") == "command" and value and value != label:
                right_w = canvas.text_width(value, "small") + 18
            text = fit_text(canvas, label, "normal", list_w - 32 - right_w)
            color = theme.faint if not item.enabled else (
                theme.lime if selected else theme.row_text
            )
            canvas.draw_text(
                start_x + 16,
                ry + (row_h - NORMAL_LH) // 2,
                text,
                color,
                "normal",
            )
            if right_w:
                right_text(
                    canvas,
                    start_x + list_w - 14,
                    ry + (row_h - SMALL_LH) // 2,
                    fit_text(canvas, value, "small", right_w),
                    theme.muted,
                    "small",
                )
    if len(items) > visible_rows:
        track_x = start_x + list_w + 8
        track_y = start_y
        track_h = total_h
        canvas.fill_rect(track_x, track_y, 2, track_h, theme.panel_deep)
        thumb_h = max(20, int(track_h * visible_rows / len(items)))
        travel = track_h - thumb_h
        thumb_y = track_y + int(travel * first / max(1, len(items) - visible_rows))
        canvas.fill_rect(track_x, thumb_y, 2, thumb_h, theme.cyan_dim)
        if first > 0:
            canvas.draw_triangle(track_x + 1, track_y - 6, 5, "up", theme.cyan)
        if first + visible_rows < len(items):
            canvas.draw_triangle(
                track_x + 1, track_y + track_h + 6, 5, "down", theme.cyan
            )
        indicator = str(
            translator.t(
                "keyboard.page_indicator",
                pos=index + 1,
                total=len(items),
            )
        )
        right_text(canvas, WIDTH - MARGIN, tabs_y + 4, indicator, theme.muted, "small")


# ---------------------------------------------------------------------------
# Candidate selection with the system panel on the right
# ---------------------------------------------------------------------------


def _option_value(option: Any, name: str, default: Any = "") -> Any:
    if isinstance(option, dict):
        return option.get(name, default)
    return getattr(option, name, default)


def _option_verified(option: Any) -> bool:
    value = _option_value(option, "dat_verified", False)
    if isinstance(value, str):
        return value.strip().casefold() in ("1", "true", "yes", "on")
    return bool(value)


def _format_meta(
    canvas: Canvas,
    option: Any,
    translator: Any,
    *,
    system_prefix: str = "",
) -> str:
    region = sanitize_untrusted(str(_option_value(option, "region", "") or ""), max_len=40)
    size_bytes = _option_value(option, "size_bytes", None)
    if size_bytes is not None:
        try:
            size_text = format_size_for(translator, int(size_bytes))
        except (TypeError, ValueError):
            size_text = str(translator.t("history.size_unknown"))
    else:
        size_text = str(translator.t("history.size_unknown"))
    filename = str(_option_value(option, "filename", "") or "")
    extension = ""
    if filename:
        base = filename.replace("\\", "/").rsplit("/", 1)[-1]
        if "." in base:
            extension = "." + base.rsplit(".", 1)[-1].lower()
    parts = [part for part in (region or "—", size_text, extension) if part]
    if system_prefix:
        parts.insert(0, sanitize_untrusted(system_prefix, max_len=40))
    if _option_verified(option):
        badge = sanitize_untrusted(
            str(translator.t("canvas.dat.badge")), max_len=60
        )
        if badge:
            parts.insert(1 if system_prefix else 0, badge)
    return " · ".join(parts)


def draw_selection(canvas: Canvas, theme: Theme, translator: Any, ui: Any) -> None:
    options = list(getattr(ui, "selection_options", []) or [])
    if not options:
        title = sanitize_untrusted(
            str(getattr(ui, "selection_title", "") or translator.t("selection.title")),
            max_len=80,
        )
        canvas.draw_text(MARGIN, MAIN_Y, fit_text(canvas, title, "title", 300), theme.text, "title")
        message = sanitize_untrusted(str(translator.t("selection.empty")), max_len=120)
        canvas.draw_text(MARGIN, MAIN_Y + 42, message, theme.muted, "normal")
        return
    index = max(0, min(len(options) - 1, int(getattr(ui, "selection_index", 0))))
    title = sanitize_untrusted(
        str(getattr(ui, "selection_title", "") or translator.t("selection.title")),
        max_len=80,
    )
    canvas.draw_text(MARGIN, 72, fit_text(canvas, title, "title", 270), theme.text, "title")

    def group_key(option: Any) -> str:
        return str(getattr(option, "group", "") or getattr(option, "system", "") or "")

    distinct_groups = {group_key(option) for option in options if group_key(option)}
    grouped = len(distinct_groups) > 1
    if grouped:
        selected_group = group_key(options[index])
        group_positions = [
            position
            for position, option in enumerate(options)
            if group_key(option) == selected_group
        ]
        group_position = (
            group_positions.index(index) + 1 if index in group_positions else 1
        )
        rail = str(
            translator.t(
                "canvas.selection.group_position",
                system=system_short_name(selected_group),
                position=group_position,
                total=len(group_positions),
            )
        )
        rail_text = fit_text(
            canvas,
            sanitize_untrusted(rail, max_len=120),
            "small",
            SELECTION_LIST_W,
        )
        canvas.draw_text(MARGIN, 101, rail_text, theme.cyan, "small")
    else:
        subtitle = sanitize_untrusted(str(translator.t("canvas.selection.subtitle")), max_len=120)
        canvas.draw_text(MARGIN, 101, fit_text(canvas, subtitle, "small", SELECTION_LIST_W), theme.muted, "small")
    count_text = str(
        translator.t("canvas.selection.index", pos=index + 1, total=len(options))
    )
    right_text(canvas, MARGIN + SELECTION_LIST_W, 78, count_text, theme.cyan, "small")

    list_x = MARGIN
    list_w = SELECTION_LIST_W
    top = 122
    visible = min(VISIBLE_CARDS, len(options))
    window_start = int(getattr(ui, "selection_window_start", 0) or 0)
    if index < window_start:
        window_start = index
    elif index >= window_start + visible:
        window_start = index - visible + 1
    window_start = max(0, min(window_start, max(0, len(options) - visible)))
    if hasattr(ui, "selection_window_start"):
        ui.selection_window_start = window_start
    selected_card_cy = top + CARD_HEIGHT // 2
    for slot in range(visible):
        position = window_start + slot
        if position >= len(options):
            break
        option = options[position]
        cy = top + slot * (CARD_HEIGHT + CARD_GAP)
        selected = position == index
        if selected:
            selected_card_cy = cy + CARD_HEIGHT // 2
        panel(
            canvas,
            theme,
            list_x,
            cy,
            list_w,
            CARD_HEIGHT,
            border=theme.cyan if selected else theme.border,
            fill=theme.panel_alt if selected else theme.panel,
            cut=7,
            thickness=2 if selected else 1,
        )
        if selected:
            canvas.fill_rect(list_x + 2, cy + 2, 4, CARD_HEIGHT - 4, theme.cyan)
            canvas.fill_rect(list_x + 2, cy + 2, 4, 12, theme.lime)
        badge_x = list_x + 16
        badge_y = cy + 14
        badge_fill = theme.lime if selected else theme.panel_deep
        badge_border = theme.lime if selected else theme.border_hi
        chamfer_fill(canvas, badge_x, badge_y, 26, 26, 5, badge_border)
        chamfer_fill(canvas, badge_x + 1, badge_y + 1, 24, 24, 4, badge_fill)
        number = str(_option_value(option, "index", position + 1))
        number_w = canvas.text_width(number, "bold")
        canvas.draw_text(
            badge_x + (26 - number_w) // 2,
            badge_y + 2,
            number,
            theme.bg if selected else theme.cyan,
            "bold",
        )
        card_title = _option_value(option, "title", "") or ""
        if _option_verified(option):
            canonical_title = str(
                _option_value(option, "dat_name", "") or ""
            ).strip()
            if canonical_title:
                card_title = canonical_title
        title_text = sanitize_untrusted(str(card_title), max_len=300)
        title_text = fit_text(canvas, title_text, "bold", list_w - 64)
        canvas.draw_text(
            list_x + 52,
            cy + 4,
            title_text,
            theme.text if selected else theme.row_text,
            "bold",
        )
        meta = _format_meta(
            canvas,
            option,
            translator,
            system_prefix=system_short_name(group_key(option)) if grouped else "",
        )
        canvas.draw_text(
            list_x + 52,
            cy + 28,
            fit_text(canvas, meta, "small", list_w - 64),
            theme.row_text if selected else theme.muted,
            "small",
        )

    if len(options) > visible:
        track_x = list_x + list_w - 8
        track_y = top + 2
        track_h = visible * CARD_HEIGHT + (visible - 1) * CARD_GAP - 4
        canvas.fill_rect(track_x, track_y, 2, track_h, theme.panel_deep)
        thumb_h = max(22, int(track_h * visible / len(options)))
        travel = max(1, track_h - thumb_h)
        thumb_y = track_y + int(
            travel * window_start / max(1, len(options) - visible)
        )
        canvas.fill_rect(track_x, thumb_y, 2, thumb_h, theme.cyan_dim)
        if window_start > 0:
            canvas.draw_triangle(track_x + 1, track_y - 7, 5, "up", theme.cyan)
        if window_start + visible < len(options):
            canvas.draw_triangle(
                track_x + 1, track_y + track_h + 7, 5, "down", theme.cyan
            )

    # Signal beam from the selected card to the system panel on the right.
    beam_y = selected_card_cy
    canvas.fill_rect(list_x + list_w, beam_y - 1, 6, 2, theme.cyan)
    canvas.fill_rect(list_x + list_w + 6, beam_y - 1, 4, 2, theme.magenta)
    canvas.fill_rect(list_x + list_w + 10, beam_y - 1, 3, 2, theme.lime)
    canvas.fill_polygon(
        [
            (list_x + list_w + 10, beam_y - 4),
            (list_x + list_w + 15, beam_y),
            (list_x + list_w + 10, beam_y + 4),
        ],
        theme.cyan,
    )

    option = options[index]
    system = sanitize_untrusted(
        str(_option_value(option, "system", "") or ""), max_len=32
    ).strip()
    _draw_system_panel(
        canvas,
        theme,
        translator,
        ui,
        option,
        system,
        SELECTION_PANEL_X,
        SELECTION_PANEL_Y,
        SELECTION_PANEL_W,
        SELECTION_PANEL_H,
    )


def _draw_system_panel(
    canvas: Canvas,
    theme: Theme,
    translator: Any,
    ui: Any,
    option: Any,
    system: str,
    x: int,
    y: int,
    w: int,
    h: int,
) -> None:
    panel(
        canvas,
        theme,
        x,
        y,
        w,
        h,
        accent=theme.magenta,
        fill=theme.panel,
        border=theme.border_hi,
        cut=10,
    )
    inner_x = x + 12
    inner_w = w - 24
    canvas.set_clip(x + 2, y + 2, w - 4, h - 4)
    label = sanitize_untrusted(
        str(translator.t("confirm.labels.system")), max_len=32
    )
    canvas.draw_text(inner_x, y + 10, label, theme.muted, "small")
    code = sanitize_untrusted(system.upper(), max_len=24) or "—"
    code_font = "bold"
    for candidate in ("huge", "title", "bold"):
        if canvas.text_width(code, candidate) <= inner_w:
            code_font = candidate
            break
    else:
        code = fit_text(canvas, code, "bold", inner_w)
    code_y = y + 28
    canvas.draw_text(inner_x + 2, code_y + 2, code, theme.magenta_dim, code_font)
    canvas.draw_text(inner_x, code_y, code, theme.cyan, code_font)
    code_h = {"huge": HUGE_LH, "title": TITLE_LH, "bold": BOLD_LH}[code_font]
    cursor_y = code_y + code_h + 1
    canvas.fill_rect(inner_x, cursor_y, 44, 3, theme.lime)
    canvas.fill_rect(inner_x + 46, cursor_y, 18, 3, theme.magenta)
    cursor_y += 9
    if system:
        display = sanitize_untrusted(system_display_name(system), max_len=120)
        if display.casefold() != system.casefold():
            for line in wrap_text(canvas, display, "small", inner_w, max_lines=2):
                canvas.draw_text(inner_x, cursor_y, line, theme.row_text, "small")
                cursor_y += SMALL_LH
            cursor_y += 3
    canvas.hline(inner_x, cursor_y, inner_w, theme.border)
    cursor_y += 9

    region = sanitize_untrusted(
        str(_option_value(option, "region", "") or ""), max_len=40
    ) or "—"
    size_bytes = _option_value(option, "size_bytes", None)
    if size_bytes is not None:
        try:
            size_text = format_size_for(translator, int(size_bytes))
        except (TypeError, ValueError):
            size_text = str(translator.t("history.size_unknown"))
    else:
        size_text = str(translator.t("history.size_unknown"))

    region_w = 70
    size_x = inner_x + region_w
    size_w = inner_w - region_w
    canvas.draw_text(
        inner_x,
        cursor_y,
        sanitize_untrusted(str(translator.t("confirm.labels.region")), max_len=32),
        theme.muted,
        "small",
    )
    canvas.draw_text(
        size_x,
        cursor_y,
        sanitize_untrusted(str(translator.t("confirm.labels.size")), max_len=32),
        theme.muted,
        "small",
    )
    cursor_y += 17
    canvas.draw_text(
        inner_x,
        cursor_y,
        fit_text(canvas, region, "bold", region_w - 4),
        theme.text,
        "bold",
    )
    canvas.draw_text(
        size_x,
        cursor_y,
        fit_text(canvas, size_text, "bold", size_w),
        theme.text,
        "bold",
    )
    cursor_y += BOLD_LH + 5
    canvas.hline(inner_x, cursor_y - 3, inner_w, theme.panel_alt)
    cursor_y += 1

    filename = sanitize_untrusted(
        str(_option_value(option, "filename", "") or ""), max_len=240
    )
    folder = ""
    if system:
        paths = getattr(getattr(ui, "cfg", None), "paths", None)
        roms_root = str(getattr(paths, "roms_root", "/userdata/roms") or "/userdata/roms")
        folder = roms_root.rstrip("/") + "/" + system.lower()
    source = sanitize_untrusted(
        str(_option_value(option, "source", "") or ""), max_len=120
    )
    if _option_verified(option):
        badge = sanitize_untrusted(
            str(translator.t("canvas.dat.badge")), max_len=60
        )
        if badge:
            source = f"{badge} · {source}" if source else badge

    def draw_field(
        label_key: str,
        value: str,
        value_font: str = "small",
        max_wrap_lines: int | None = None,
    ) -> None:
        nonlocal cursor_y
        if cursor_y + 18 > y + h - 8:
            return
        label_text = sanitize_untrusted(str(translator.t(label_key)), max_len=32)
        canvas.draw_text(inner_x, cursor_y, label_text, theme.muted, "small")
        cursor_y += 16
        available = y + h - 8 - cursor_y
        line_h = NORMAL_LH if value_font == "normal" else SMALL_LH
        max_lines = max(1, available // line_h)
        if max_wrap_lines is not None:
            max_lines = max(1, min(max_lines, max_wrap_lines))
        lines = wrap_text(canvas, value or "—", value_font, inner_w, max_lines=max_lines)
        for line in lines:
            if cursor_y + line_h > y + h - 6:
                break
            canvas.draw_text(
                inner_x, cursor_y, line, theme.row_text, value_font
            )
            cursor_y += line_h
        cursor_y += 4

    draw_field("confirm.labels.filename", filename, "small")
    draw_field("canvas.selection.folder", folder, "small")
    draw_field("confirm.labels.source", source, "small")
    canvas.reset_clip()


# ---------------------------------------------------------------------------
# Confirmation
# ---------------------------------------------------------------------------


def draw_confirm(canvas: Canvas, theme: Theme, translator: Any, ui: Any) -> None:
    details = getattr(ui, "confirmation", None)
    if details is None:
        return
    panel(canvas, theme, MARGIN, 76, WIDTH - 2 * MARGIN, 344, accent=theme.lime, cut=11)
    inner_x = MARGIN + 16
    inner_w = WIDTH - 2 * MARGIN - 32
    kind = str(getattr(details, "kind", "download") or "download")
    kind_key = "confirm.kind_local_file" if kind == "local_file" else "confirm.kind_download"
    kind_text = sanitize_untrusted(str(translator.t(kind_key)), max_len=40)
    kind_w = chip(canvas, theme, inner_x, 88, kind_text, theme.cyan, height=21)
    prompt = sanitize_untrusted(str(translator.t("confirm.prompt")), max_len=120)
    canvas.draw_text(inner_x + kind_w + 10, 91, prompt, theme.muted, "small")

    title_value = (
        str(getattr(details, "title", "") or "")
        or str(getattr(details, "filename", "") or "")
        or str(translator.t("confirm.title"))
    )
    title_text = sanitize_untrusted(title_value, max_len=400)
    title_lines = wrap_text(canvas, title_text, "title", inner_w - 4, max_lines=2)
    title_y = 112
    for line in title_lines:
        canvas.draw_text(inner_x, title_y, line, theme.text, "title")
        title_y += TITLE_LH
    divider_y = title_y + 1
    canvas.hline(inner_x, divider_y, inner_w, theme.border)
    details_top = divider_y + 8
    col_gap = 18
    left_x = inner_x
    left_w = 348
    right_x = inner_x + left_w + col_gap
    right_w = inner_w - left_w - col_gap
    canvas.vline(inner_x + left_w + col_gap // 2, details_top, 170, theme.panel_alt)

    canvas.set_clip(inner_x, details_top, inner_w, 324 - details_top)

    def inline_rows(
        x: int,
        width: int,
        rows: Sequence[tuple[str, str]],
        start_y: int,
        value_font: str = "normal",
        label_w: int = 80,
    ) -> int:
        y = start_y
        for label_key, value in rows:
            label = sanitize_untrusted(str(translator.t(label_key)), max_len=32)
            canvas.draw_text(x, y + 2, label, theme.muted, "small")
            value_x = x + label_w
            value_w = max(24, width - label_w)
            lines = wrap_text(canvas, value or "—", value_font, value_w)
            line_h = NORMAL_LH if value_font == "normal" else SMALL_LH
            for line in lines:
                canvas.draw_text(x + label_w, y, line, theme.row_text, value_font)
                y += line_h
            y += 2
        return y

    size_bytes = getattr(details, "size_bytes", None)
    if size_bytes is not None:
        try:
            size_text = format_size_for(translator, int(size_bytes))
        except (TypeError, ValueError):
            size_text = str(translator.t("history.size_unknown"))
    else:
        size_text = str(translator.t("history.size_unknown"))
    system = str(getattr(details, "system", "") or "")
    left_rows = [
        ("confirm.labels.system", system_label(system) if system else "—"),
        ("confirm.labels.region", str(getattr(details, "region", "") or "—")),
        ("confirm.labels.size", size_text),
        ("confirm.labels.filename", str(getattr(details, "filename", "") or "—")),
        ("confirm.labels.source", str(getattr(details, "source", "") or "—")),
    ]
    left_end = inline_rows(left_x, left_w, left_rows, details_top + 2, "normal", 78)

    space = getattr(details, "space", None)

    def _space_int(name: str) -> int | None:
        value = None
        if space is not None:
            if isinstance(space, dict):
                value = space.get(name)
            else:
                value = getattr(space, name, None)
        if value is None:
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    free_bytes = _space_int("free_bytes")
    dest = str(getattr(details, "dest_dir", "") or "—")
    right_rows: list[tuple[str, str]] = [
        ("confirm.labels.destination", dest),
    ]
    if free_bytes is not None:
        right_rows.append(
            (
                "confirm.labels.free_space",
                format_size_for(translator, free_bytes),
            )
        )
        consumed = int(size_bytes) if isinstance(size_bytes, int) else 0
        remaining = max(0, free_bytes - consumed)
        right_rows.append(
            (
                "confirm.labels.remaining",
                format_size_for(translator, remaining),
            )
        )
    right_y = details_top + 2
    for label_key, value in right_rows:
        label = sanitize_untrusted(str(translator.t(label_key)), max_len=40)
        canvas.draw_text(right_x, right_y, label, theme.muted, "small")
        right_y += 17
        for line in wrap_text(canvas, value or "—", "small", right_w):
            canvas.draw_text(right_x, right_y, line, theme.row_text, "small")
            right_y += SMALL_LH
        right_y += 3
    canvas.reset_clip()

    # Warnings strip.
    warnings = list(getattr(ui, "_rendered_warnings", []) or [])
    warn_y = 326
    warn_h = 62
    if warnings:
        panel(
            canvas,
            theme,
            inner_x,
            warn_y,
            inner_w,
            warn_h,
            border=theme.amber,
            fill=mix(theme.panel_deep, theme.amber, 0.08),
            cut=6,
        )
        label = sanitize_untrusted(
            str(translator.t("confirm.labels.warnings")), max_len=32
        )
        canvas.draw_text(inner_x + 10, warn_y + 4, label, theme.amber, "small")
        y = warn_y + 22
        max_lines = 2
        shown = 0
        for warning in warnings:
            if shown >= max_lines:
                break
            clean = sanitize_untrusted(str(warning), max_len=300)
            for line in wrap_text(canvas, f"- {clean}", "small", inner_w - 20):
                if shown >= max_lines:
                    break
                canvas.draw_text(inner_x + 10, y, line, theme.row_text, "small")
                y += SMALL_LH
                shown += 1
            if shown >= max_lines and len(warnings) > 1:
                break
    else:
        label = sanitize_untrusted(
            str(translator.t("confirm.labels.warnings")), max_len=32
        )
        canvas.draw_text(
            inner_x,
            warn_y + 18,
            f"{label}: {translator.t('confirm.no_warnings')}",
            theme.muted,
            "small",
        )
    legal = sanitize_untrusted(str(translator.t("help.notes.download")), max_len=120)
    canvas.draw_text(
        inner_x,
        397,
        fit_text(canvas, legal, "small", inner_w),
        theme.muted,
        "small",
    )


# ---------------------------------------------------------------------------
# Busy / download progress
# ---------------------------------------------------------------------------


def _progress_values(activity: Any, progress: Any) -> dict[str, Any]:
    def field(obj: Any, *names: str) -> Any:
        if obj is None:
            return None
        if isinstance(obj, dict):
            for name in names:
                if name in obj and obj[name] is not None:
                    return obj[name]
            return None
        for name in names:
            value = getattr(obj, name, None)
            if value is not None:
                return value
        return None

    def as_int(value: Any) -> int | None:
        if value is None or isinstance(value, bool):
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    stage = field(progress, "stage")
    if isinstance(stage, str) and stage.strip().casefold() == "search":
        # Search progress reports item counts (done/total), not byte totals.
        downloaded = 0
        total = None
    else:
        downloaded = as_int(field(progress, "downloaded_bytes", "downloaded")) or 0
        total = as_int(field(progress, "total_bytes", "total"))
    if total is not None and total <= 0:
        total = None
    speed_raw = field(progress, "speed_bps", "speed")
    try:
        speed = float(speed_raw or 0.0)
    except (TypeError, ValueError):
        speed = 0.0
    eta_raw = field(progress, "eta_s", "eta")
    try:
        eta = float(eta_raw) if eta_raw is not None else None
    except (TypeError, ValueError):
        eta = None
    percent = field(progress, "percent")
    try:
        percent_value = int(percent) if percent is not None else None
    except (TypeError, ValueError):
        percent_value = None
    if percent_value is None and total:
        percent_value = int(downloaded * 100 / total)
    if percent_value is not None:
        percent_value = max(0, min(100, percent_value))
    return {
        "downloaded": downloaded,
        "total": total,
        "speed": speed,
        "eta": eta,
        "percent": percent_value,
    }


def draw_busy(canvas: Canvas, theme: Theme, translator: Any, ui: Any, now: float) -> None:
    panel(canvas, theme, MARGIN, 76, WIDTH - 2 * MARGIN, 344, accent=theme.magenta, cut=11)
    inner_x = MARGIN + 20
    inner_w = WIDTH - 2 * MARGIN - 40
    activity = getattr(ui, "busy_activity", None)
    progress = getattr(ui, "busy_progress", None)
    cancel_requested = bool(getattr(ui, "cancel_requested", False))

    if cancel_requested:
        activity_text = str(translator.t("busy.cancelling"))
    elif isinstance(activity, str) and activity.startswith("busy."):
        activity_text = str(translator.t(activity))
    else:
        activity_text = str(activity or translator.t("busy.working"))
    activity_text = sanitize_untrusted(activity_text, max_len=120)

    values = _progress_values(activity, progress)
    language = str(getattr(translator, "language", "en"))
    units_method = getattr(translator, "units", None)
    units = units_method() if callable(units_method) else None
    percent = values["percent"]
    if isinstance(progress, str) and progress.strip():
        activity_text = sanitize_untrusted(progress, max_len=200)
        percent = None

    title_width = inner_w - (150 if percent is not None else 0)
    canvas.draw_text(
        inner_x,
        115,
        fit_text(canvas, activity_text, "title", max(140, title_width)),
        theme.amber if cancel_requested else theme.cyan,
        "title",
    )
    if percent is not None:
        percent_text = str(
            translator.t(
                "progress.percent",
                percent=format_percent(percent, language),
            )
        )
        canvas.draw_text(
            WIDTH - MARGIN - 20 - canvas.text_width(percent_text, "huge"),
            92,
            percent_text,
            theme.lime,
            "huge",
        )

    bar_x = inner_x
    bar_y = 174
    bar_w = inner_w
    bar_h = 32
    panel(canvas, theme, bar_x, bar_y, bar_w, bar_h, fill=theme.panel_deep, border=theme.border, cut=5)
    inner_bar_x = bar_x + 6
    inner_bar_y = bar_y + 6
    inner_bar_w = bar_w - 12
    inner_bar_h = bar_h - 12
    seg_w = 10
    seg_gap = 3
    count = max(1, (inner_bar_w + seg_gap) // (seg_w + seg_gap))
    if cancel_requested:
        filled = 0
    elif percent is not None:
        filled = int(round(count * percent / 100.0))
    else:
        filled = 0
    if percent is not None:
        # Filled segments keep a moving sheen and a pulsing leading edge so
        # the bar stays alive between throttled progress updates.
        shimmer_pos = (now * 18.0) % (count + 10.0) - 5.0
        head_pulse = 0.5 + 0.5 * math.sin(now * 6.5)
        for i in range(count):
            sx = inner_bar_x + i * (seg_w + seg_gap)
            if sx + seg_w > inner_bar_x + inner_bar_w:
                break
            sheen = max(0.0, 1.0 - abs(i - shimmer_pos) / 4.5)
            if i < filled:
                color = mix(theme.cyan, theme.magenta, i / max(1, count - 1))
                if sheen > 0.0:
                    color = mix(color, theme.text, 0.42 * sheen)
                if i == filled - 1:
                    color = mix(color, theme.lime, 0.30 + 0.35 * head_pulse)
                canvas.fill_rect(sx, inner_bar_y, seg_w, inner_bar_h, color)
            else:
                color = theme.panel_alt
                if sheen > 0.0:
                    color = mix(color, theme.border_hi, 0.22 * sheen)
                canvas.fill_rect(sx, inner_bar_y, seg_w, inner_bar_h, color)
    else:
        # Indeterminate comet: a bright leading edge with a fading tail.
        span = 12
        lead = int((now * 18.0) % max(1, count + span)) - span
        for i in range(count):
            sx = inner_bar_x + i * (seg_w + seg_gap)
            if sx + seg_w > inner_bar_x + inner_bar_w:
                break
            offset = i - lead
            if 0 <= offset < span:
                ratio = offset / max(1, span - 1)
                color = mix(
                    theme.bg,
                    mix(theme.cyan, theme.magenta, ratio),
                    0.35 + 0.65 * (ratio ** 1.5),
                )
                if offset == span - 1:
                    color = mix(color, theme.lime, 0.55)
                elif offset == span - 2:
                    color = mix(color, theme.text, 0.30)
            else:
                color = theme.panel_alt
            canvas.fill_rect(sx, inner_bar_y, seg_w, inner_bar_h, color)

    # Statistics row.
    stats: list[tuple[str, str]] = []
    if values["downloaded"] or values["total"]:
        if values["total"]:
            received = (
                f"{format_size_for(translator, values['downloaded'])} / "
                f"{format_size_for(translator, values['total'])}"
            )
        else:
            received = format_size_for(translator, values["downloaded"])
        stats.append((str(translator.t("canvas.progress.received")), received))
    if values["speed"]:
        stats.append(
            (
                str(translator.t("canvas.progress.speed")),
                str(
                    translator.t(
                        "progress.speed",
                        speed=format_speed(
                            int(values["speed"]),
                            language,
                            units=units,
                        ),
                    )
                ),
            )
        )
    if values["eta"] is not None:
        seconds = int(max(0.0, values["eta"]))
        eta_text = str(
            translator.t(
                "progress.eta_seconds",
                eta=format_duration(seconds, language),
            )
        )
        stats.append((str(translator.t("canvas.progress.eta")), eta_text))
    if stats:
        visible_stats = stats[:3]
        weights = {
            1: (1.0,),
            2: (0.58, 0.42),
            3: (0.46, 0.30, 0.24),
        }.get(len(visible_stats), tuple(1.0 / len(visible_stats) for _ in visible_stats))
        sx = inner_x
        for i, (label, value) in enumerate(visible_stats):
            col_w = int(inner_w * weights[i])
            if i:
                canvas.vline(sx - 8, 242, 58, theme.border)
            canvas.draw_text(
                sx,
                244,
                fit_text(canvas, sanitize_untrusted(label, max_len=40), "small", col_w - 12),
                theme.muted,
                "small",
            )
            canvas.draw_text(
                sx,
                265,
                fit_text(canvas, sanitize_untrusted(value, max_len=48), "bold", col_w - 12),
                theme.text,
                "bold",
            )
            sx += col_w
    else:
        message = sanitize_untrusted(str(translator.t("busy.working")), max_len=120)
        canvas.draw_text(inner_x, 262, message, theme.muted, "normal")

    # Oscilloscope-style data trace along the bottom of the panel.
    trace_base = 356
    previous: tuple[int, int] | None = None
    for offset in range(0, inner_w, 4):
        wave = int(
            8.0 * math.sin(offset / 17.0 + now * 1.7)
            + 3.0 * math.sin(offset / 6.0 - now * 2.4)
        )
        px = inner_x + offset
        py = trace_base + wave
        if previous is not None:
            ratio = offset / max(1, inner_w)
            color = mix(theme.cyan_dim, theme.magenta_dim, ratio)
            canvas.line(previous[0], previous[1], px, py, color, 1)
        previous = (px, py)
    pulse_x = inner_x + int((now * 72.0) % max(1, inner_w))
    canvas.fill_rect(
        pulse_x, trace_base - 14, 1, 28, mix(theme.bg, theme.cyan, 0.40)
    )
    pulse_offset = pulse_x - inner_x
    pulse_wave = int(
        8.0 * math.sin(pulse_offset / 17.0 + now * 1.7)
        + 3.0 * math.sin(pulse_offset / 6.0 - now * 2.4)
    )
    pulse_y = trace_base + pulse_wave
    canvas.fill_rect(pulse_x - 2, pulse_y - 2, 5, 5, theme.lime)
    canvas.fill_rect(pulse_x - 1, pulse_y - 1, 3, 3, theme.text)


# ---------------------------------------------------------------------------
# Scrollable information panels (help, systems, history, space)
# ---------------------------------------------------------------------------

_INFO_STYLES = {
    "title": ("title", "text"),
    "heading": ("bold", "cyan"),
    "body": ("normal", "row_text"),
    "muted": ("small", "muted"),
    "label": ("small", "muted"),
    "value": ("normal", "text"),
    "accent": ("bold", "violet"),
    "warn": ("small", "amber"),
    "ok": ("small", "lime"),
    "fail": ("small", "red"),
    "command": ("normal", "row_text"),
}


def draw_info(canvas: Canvas, theme: Theme, translator: Any, ui: Any) -> None:
    info = getattr(ui, "info_panel", None)
    if not info:
        return
    panel(canvas, theme, MARGIN, 76, WIDTH - 2 * MARGIN, 344, accent=theme.cyan, cut=11)
    inner_x = MARGIN + 16
    inner_w = WIDTH - 2 * MARGIN - 32
    title = sanitize_untrusted(str(info.get("title", "")), max_len=120)
    canvas.draw_text(inner_x, 84, fit_text(canvas, title, "title", inner_w), theme.cyan, "title")
    canvas.hline(inner_x, 118, inner_w, theme.border)

    rows = list(info.get("rows", []) or [])
    area_top = 124
    area_bottom = 408
    area_h = area_bottom - area_top
    rendered: list[tuple[str, str]] = []
    for style, text in rows:
        font, _color_name = _INFO_STYLES.get(style, ("normal", "row_text"))
        clean = sanitize_untrusted(str(text), max_len=600)
        if not clean:
            rendered.append((style, ""))
            continue
        for line in wrap_text(canvas, clean, font, inner_w):
            rendered.append((style, line))
    line_heights = {
        "title": TITLE_LH + 2,
        "heading": BOLD_LH + 2,
        "body": NORMAL_LH + 1,
        "value": NORMAL_LH + 1,
        "command": NORMAL_LH + 1,
        "accent": BOLD_LH + 2,
        "muted": SMALL_LH + 1,
        "label": SMALL_LH + 1,
        "warn": SMALL_LH + 1,
        "ok": SMALL_LH + 1,
        "fail": SMALL_LH + 1,
    }
    total_h = sum(line_heights.get(style, NORMAL_LH + 1) + 1 for style, _ in rendered)
    max_scroll = max(0, total_h - area_h)
    scroll = int(info.get("scroll", 0) or 0)
    scroll = max(0, min(max_scroll, scroll))
    info["scroll"] = scroll
    offsets: list[int] = []
    y = 0
    for style, _line in rendered:
        offsets.append(y)
        y += line_heights.get(style, NORMAL_LH + 1) + 1
    canvas.set_clip(MARGIN + 2, area_top, WIDTH - 2 * MARGIN - 4, area_h)
    for position, (style, line) in enumerate(rendered):
        line_y = area_top + offsets[position] - scroll
        line_h = line_heights.get(style, NORMAL_LH + 1)
        if line_y + line_h < area_top or line_y > area_bottom:
            continue
        if not line:
            continue
        font, color_name = _INFO_STYLES.get(style, ("normal", "row_text"))
        color = getattr(theme, color_name)
        if style == "label":
            color = theme.muted
        elif style == "muted":
            color = theme.muted
        canvas.draw_text(inner_x, line_y, line, color, font)
    canvas.reset_clip()
    if max_scroll > 0:
        track_x = WIDTH - MARGIN - 8
        canvas.fill_rect(track_x, area_top, 2, area_h, theme.panel_deep)
        thumb_h = max(24, int(area_h * area_h / total_h))
        travel = area_h - thumb_h
        thumb_y = area_top + int(travel * scroll / max_scroll)
        canvas.fill_rect(track_x, thumb_y, 2, thumb_h, theme.cyan_dim)


# ---------------------------------------------------------------------------
# Selectable history panel
# ---------------------------------------------------------------------------

_HISTORY_ROW_H = 24
_HISTORY_ROW_GAP = 1
_HISTORY_STATUS_KEYS = frozenset(
    {"settings.status_error", "history.error_redownload"}
)


def _history_field(record: Any, *names: str, default: Any = None) -> Any:
    if isinstance(record, Mapping):
        for name in names:
            if name in record and record[name] is not None:
                return record[name]
        return default
    for name in names:
        value = getattr(record, name, None)
        if value is not None:
            return value
    return default


def _history_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _draw_history_menu(
    canvas: Canvas, theme: Theme, translator: Any, ui: Any
) -> None:
    menu = getattr(ui, "history_menu", None)
    if not isinstance(menu, Mapping):
        return
    labels = [
        sanitize_untrusted(
            str(translator.t(key)),
            max_len=80,
        )
        for key in (
            "history.action_redownload",
            "history.action_delete",
            "history.action_cancel",
        )
    ]
    count = len(labels)
    index = _history_int(menu.get("index", 0))
    index = 0 if index is None else max(0, min(count - 1, index))
    widest = max(canvas.text_width(label, "normal") for label in labels)
    width = max(240, min(420, widest + 64))
    row_h = 32
    height = count * row_h + 20
    x = (WIDTH - width) // 2
    y = (HEIGHT - height) // 2
    panel(canvas, theme, x, y, width, height, accent=theme.cyan, cut=9)
    for slot, label in enumerate(labels):
        ry = y + 10 + slot * row_h
        selected = slot == index
        if selected:
            canvas.fill_rect(x + 10, ry, width - 20, row_h, theme.panel_alt)
            canvas.fill_rect(x + 10, ry, 3, row_h, theme.cyan)
        font = "bold" if selected else "normal"
        line_h = BOLD_LH if selected else NORMAL_LH
        canvas.draw_text(
            x + 24,
            ry + (row_h - line_h) // 2,
            fit_text(canvas, label, font, width - 44),
            theme.text if selected else theme.row_text,
            font,
        )


def _draw_history_confirm(
    canvas: Canvas, theme: Theme, translator: Any, ui: Any
) -> None:
    from ui.settings_view import (
        _CONFIRM_BUTTON_H,
        _CONFIRM_BUTTON_W,
        _CONFIRM_H,
        _CONFIRM_W,
        _draw_confirm_button,
    )

    index = _history_int(getattr(ui, "history_confirm_index", 0))
    index = 1 if index == 1 else 0
    width = _CONFIRM_W
    height = _CONFIRM_H
    x = (WIDTH - width) // 2
    y = (HEIGHT - height) // 2
    panel(canvas, theme, x, y, width, height, accent=theme.amber, cut=9)
    title = sanitize_untrusted(
        str(translator.t("settings.confirm_title")), max_len=60
    )
    canvas.draw_text(
        x + 18, y + 10, fit_text(canvas, title, "bold", width - 36), theme.text, "bold"
    )
    canvas.hline(x + 16, y + 32, width - 32, theme.border)

    question = sanitize_untrusted(
        str(translator.t("history.confirm_delete")), max_len=200
    )
    line_y = y + 42
    for line in wrap_text(canvas, question, "normal", width - 36, max_lines=2):
        canvas.draw_text(x + 18, line_y, line, theme.row_text, "normal")
        line_y += NORMAL_LH

    gap = 16
    buttons_x = x + (width - 2 * _CONFIRM_BUTTON_W - gap) // 2
    button_y = y + height - _CONFIRM_BUTTON_H - 14
    cancel = sanitize_untrusted(
        str(translator.t("settings.confirm_cancel")), max_len=40
    )
    accept = sanitize_untrusted(
        str(translator.t("settings.confirm_ok")), max_len=40
    )
    _draw_confirm_button(
        canvas, theme, buttons_x, button_y, cancel, focused=index == 0
    )
    _draw_confirm_button(
        canvas,
        theme,
        buttons_x + _CONFIRM_BUTTON_W + gap,
        button_y,
        accept,
        focused=index == 1,
    )


def _history_date_text(record: Any, translator: Any) -> str:
    raw = _history_field(record, "timestamp", "date", "created_at", default="")
    if not raw:
        return "—"
    try:
        text = format_date(raw, getattr(translator, "language", "en"))
    except Exception:
        text = str(raw)
    return sanitize_untrusted(str(text or "—"), max_len=80)


def draw_history(canvas: Canvas, theme: Theme, translator: Any, ui: Any) -> None:
    """Draw the selectable download history panel and its overlays."""
    panel_x = MARGIN
    panel_y = MAIN_Y
    panel_w = WIDTH - 2 * MARGIN
    panel_h = MAIN_BOTTOM - MAIN_Y
    panel(canvas, theme, panel_x, panel_y, panel_w, panel_h, accent=theme.cyan, cut=11)
    inner_x = panel_x + 16
    inner_w = panel_w - 32
    title = sanitize_untrusted(
        str(translator.t("history.title")), max_len=80
    )
    canvas.draw_text(
        inner_x,
        panel_y + 8,
        fit_text(canvas, title, "bold", panel_w - 40),
        theme.cyan,
        "bold",
    )
    canvas.hline(inner_x, panel_y + 30, inner_w, theme.border)

    records = list(getattr(ui, "history_records", None) or [])
    count = len(records)
    index = _history_int(getattr(ui, "history_index", 0))
    index = 0 if index is None else max(0, min(index, max(0, count - 1)))
    scroll = _history_int(getattr(ui, "history_scroll", 0))
    scroll = 0 if scroll is None else max(0, scroll)
    if index < scroll:
        scroll = index
    elif index >= scroll + HISTORY_VISIBLE_ROWS:
        scroll = index - HISTORY_VISIBLE_ROWS + 1
    scroll = max(0, min(scroll, max(0, count - HISTORY_VISIBLE_ROWS)))
    if hasattr(ui, "history_scroll"):
        try:
            ui.history_scroll = scroll
        except Exception:
            pass

    rows_top = panel_y + 36
    list_w = inner_w
    row_w = list_w - 12
    if not records:
        empty_text = sanitize_untrusted(
            str(translator.t("history.empty")), max_len=120
        )
        canvas.draw_text(
            inner_x,
            rows_top + 12,
            fit_text(canvas, empty_text, "normal", row_w),
            theme.muted,
            "normal",
        )
    else:
        for slot in range(HISTORY_VISIBLE_ROWS):
            position = scroll + slot
            if position >= count:
                break
            record = records[position]
            ry = rows_top + slot * (_HISTORY_ROW_H + _HISTORY_ROW_GAP)
            selected = position == index
            if selected:
                canvas.fill_rect(inner_x, ry, row_w, _HISTORY_ROW_H, theme.panel_alt)
                canvas.fill_rect(inner_x, ry, 3, _HISTORY_ROW_H, theme.cyan)
            row_title = sanitize_untrusted(
                str(_history_field(record, "title", "name", default="") or ""),
                max_len=160,
            )
            row_system = sanitize_untrusted(
                str(_history_field(record, "system", default="") or ""),
                max_len=60,
            )
            system_text = fit_text(canvas, row_system, "small", 80) if row_system else ""
            system_w = (
                canvas.text_width(system_text, "small") + 10 if system_text else 0
            )
            font = "bold" if selected else "normal"
            line_h = BOLD_LH if selected else NORMAL_LH
            canvas.draw_text(
                inner_x + 12,
                ry + (_HISTORY_ROW_H - line_h) // 2,
                fit_text(canvas, row_title, font, row_w - 24 - system_w),
                theme.text if selected else theme.row_text,
                font,
            )
            if system_text:
                canvas.draw_text(
                    inner_x + row_w - 10 - canvas.text_width(system_text, "small"),
                    ry + (_HISTORY_ROW_H - SMALL_LH) // 2,
                    system_text,
                    theme.muted,
                    "small",
                )
        if count > HISTORY_VISIBLE_ROWS:
            track_x = panel_x + panel_w - 20
            track_y = rows_top
            track_h = (
                HISTORY_VISIBLE_ROWS * _HISTORY_ROW_H
                + (HISTORY_VISIBLE_ROWS - 1) * _HISTORY_ROW_GAP
            )
            canvas.fill_rect(track_x, track_y, 2, track_h, theme.panel_deep)
            thumb_h = max(22, int(track_h * HISTORY_VISIBLE_ROWS / count))
            travel = max(1, track_h - thumb_h)
            thumb_y = track_y + int(
                travel * scroll / max(1, count - HISTORY_VISIBLE_ROWS)
            )
            canvas.fill_rect(track_x, thumb_y, 2, thumb_h, theme.cyan_dim)
            if scroll > 0:
                canvas.draw_triangle(track_x + 1, track_y - 6, 5, "up", theme.cyan)
            if scroll + HISTORY_VISIBLE_ROWS < count:
                canvas.draw_triangle(
                    track_x + 1, track_y + track_h + 6, 5, "down", theme.cyan
                )

        record = records[index]
        detail_y = rows_top + HISTORY_VISIBLE_ROWS * (
            _HISTORY_ROW_H + _HISTORY_ROW_GAP
        ) + 4
        canvas.hline(inner_x, detail_y - 4, inner_w, theme.border)
        size_bytes = _history_int(
            _history_field(record, "size_bytes", "size", default=None)
        )
        size_text = (
            format_size_for(translator, size_bytes)
            if size_bytes is not None
            else str(translator.t("history.size_unknown"))
        )
        detail_fields = [
            (
                "history.header_title",
                sanitize_untrusted(
                    str(_history_field(record, "title", "name", default="") or "—"),
                    max_len=160,
                ),
                "bold",
            ),
            (
                "history.header_system",
                sanitize_untrusted(
                    str(_history_field(record, "system", default="") or "—"),
                    max_len=60,
                ),
                "normal",
            ),
            (
                "history.header_size",
                size_text,
                "normal",
            ),
            (
                "history.header_date",
                _history_date_text(record, translator),
                "normal",
            ),
            (
                "history.header_path",
                sanitize_untrusted(
                    str(_history_field(record, "path", "dest_dir", default="") or "—"),
                    max_len=240,
                ),
                "normal",
            ),
        ]
        labels = [
            sanitize_untrusted(str(translator.t(key)), max_len=40)
            for key, _value, _font in detail_fields
        ]
        label_w = max(canvas.text_width(label, "small") for label in labels) + 10
        value_w = max(80, inner_w - label_w)
        detail_y += 2
        _title_key, title_value, title_font = detail_fields[0]
        canvas.draw_text(inner_x, detail_y + 2, labels[0], theme.muted, "small")
        canvas.draw_text(
            inner_x + label_w,
            detail_y,
            fit_text(canvas, title_value, title_font, value_w),
            theme.text,
            title_font,
        )
        detail_y += 24
        x_cursor = inner_x
        for field_index in (1, 2, 3):
            label = labels[field_index]
            _key, value, font = detail_fields[field_index]
            label_w_here = canvas.text_width(label, "small")
            remaining = inner_x + inner_w - x_cursor
            max_value_w = remaining - label_w_here - 8
            if field_index < 3:
                later_w = sum(
                    canvas.text_width(labels[later], "small") + 8 + 20
                    for later in range(field_index + 1, 4)
                )
                max_value_w = min(
                    max_value_w,
                    remaining - label_w_here - 8 - 20 - later_w,
                )
            if max_value_w < 20:
                break
            value_text = fit_text(canvas, value, font, min(220, max_value_w))
            value_w_here = canvas.text_width(value_text, font)
            canvas.draw_text(x_cursor, detail_y + 2, label, theme.muted, "small")
            canvas.draw_text(
                x_cursor + label_w_here + 8,
                detail_y,
                value_text,
                theme.text,
                font,
            )
            x_cursor += label_w_here + 8 + value_w_here + 20
        detail_y += 24
        _path_key, path_value, path_font = detail_fields[4]
        canvas.draw_text(inner_x, detail_y + 2, labels[4], theme.muted, "small")
        canvas.draw_text(
            inner_x + label_w,
            detail_y,
            fit_text(canvas, path_value, path_font, value_w),
            theme.text,
            path_font,
        )

    status_key = str(getattr(ui, "history_status", "") or "")
    if status_key:
        status_text = sanitize_untrusted(
            str(translator.t(status_key)), max_len=160
        )
        if status_key in _HISTORY_STATUS_KEYS:
            status_color = theme.red
        elif status_key == "history.done_delete":
            status_color = theme.green
        else:
            status_color = theme.muted
        canvas.draw_text(
            inner_x,
            panel_y + panel_h - 24,
            fit_text(canvas, status_text, "small", inner_w),
            status_color,
            "small",
        )

    if getattr(ui, "history_confirm", False):
        _draw_history_confirm(canvas, theme, translator, ui)
    elif isinstance(getattr(ui, "history_menu", None), Mapping):
        _draw_history_menu(canvas, theme, translator, ui)


# ---------------------------------------------------------------------------
# Frame entry point
# ---------------------------------------------------------------------------


def render_ui(canvas: Canvas, ui: Any, now: float | None = None) -> None:
    theme = get_theme(getattr(ui, "theme_name", DEFAULT_THEME))
    translator = ui.translator
    current = 0.0
    if now is None:
        clock = getattr(ui, "clock", None)
        try:
            current = float(clock()) if callable(clock) else 0.0
        except Exception:
            current = 0.0
    else:
        current = float(now)
    _draw_background(canvas, theme)
    busy = bool(getattr(ui, "busy", False))
    show_clock = bool(getattr(ui, "show_clock", False))
    show_battery = bool(getattr(ui, "show_battery", False))
    draw_header(
        canvas,
        theme,
        translator,
        getattr(ui, "disk_usage_percent", None),
        now=current,
        busy=busy,
        clock_text=getattr(ui, "clock_text", "") if show_clock else "",
        battery=getattr(ui, "battery", None) if show_battery else None,
    )
    if getattr(ui, "startup_stage", None):
        draw_startup(canvas, theme, translator, ui, current)
    elif busy:
        draw_busy(canvas, theme, translator, ui, current)
    elif getattr(ui, "confirm_active", False):
        draw_confirm(canvas, theme, translator, ui)
    elif getattr(ui, "selection_active", False):
        draw_selection(canvas, theme, translator, ui)
    elif getattr(ui, "system_dropdown_open", False):
        draw_system_dropdown(canvas, theme, translator, ui)
    elif getattr(ui, "keyboard_open", False):
        draw_keyboard(canvas, theme, translator, ui)
    elif getattr(ui, "settings_open", False):
        from ui.settings_view import (
            draw_settings,
            draw_settings_confirm,
            draw_settings_dropdown,
        )

        if getattr(ui, "info_panel", None):
            draw_info(canvas, theme, translator, ui)
        else:
            draw_settings(canvas, theme, translator, ui)
            if getattr(ui, "settings_dropdown", None):
                draw_settings_dropdown(canvas, theme, translator, ui)
            if getattr(ui, "settings_confirm", None):
                draw_settings_confirm(canvas, theme, translator, ui)
    elif getattr(ui, "history_active", False):
        draw_history(canvas, theme, translator, ui)
    elif getattr(ui, "info_panel", None):
        draw_info(canvas, theme, translator, ui)
    else:
        draw_home(canvas, theme, translator, ui)
    draw_idle_banner(canvas, theme, translator, ui)
    draw_hints(canvas, theme, translator, ui)
    canvas.reset_clip()


__all__ = [
    "HEIGHT",
    "HISTORY_VISIBLE_ROWS",
    "WIDTH",
    "draw_history",
    "draw_system_dropdown",
    "fit_text",
    "home_actions",
    "render_ui",
    "system_display_name",
    "system_label",
    "system_short_name",
    "wrap_text",
]
