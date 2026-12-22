"""Canvas drawing of the settings screen, its dropdown and its confirmation.

The renderer reads plain state attributes from ``SdlUI`` and never touches SDL2,
so the screens can be drawn in tests and in the headless preview.  Every
attribute is read with a ``getattr`` default so a stub UI without the settings
state still renders.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ui.canvas import Canvas, Color
from ui.sdl_views import (
    BOLD_LH,
    HEIGHT,
    NORMAL_LH,
    WIDTH,
    chip,
    chip_width,
    fit_text,
    panel,
    wrap_text,
)
from ui.theme import Theme
from utils.text import sanitize_untrusted

SETTINGS_PANEL = (14, 78, 612, 344)
SETTINGS_ROW_H = 36
SETTINGS_VISIBLE_ROWS = 8

SETTINGS_TITLE_Y = SETTINGS_PANEL[1] + 8
SETTINGS_DIVIDER_Y = SETTINGS_PANEL[1] + 30
SETTINGS_ROWS_TOP = SETTINGS_PANEL[1] + 36
SETTINGS_STATUS_Y = SETTINGS_ROWS_TOP + SETTINGS_VISIBLE_ROWS * SETTINGS_ROW_H + 4

_VALUE_AREA_W = 250
_ROW_INSET = 12
_LABEL_INSET = 14
_DROPDOWN_MAX_W = 360
_DROPDOWN_ROW_H = 32
_CONFIRM_W = 420
_CONFIRM_H = 148
_CONFIRM_BUTTON_W = 150
_CONFIRM_BUTTON_H = 32


def _translate(translator: Any, key: str, **kwargs: Any) -> str:
    try:
        return str(translator.t(key, **kwargs))
    except Exception:
        return str(key)


def _clean(text: Any, max_len: int = 120) -> str:
    return sanitize_untrusted(str(text), max_len=max_len)


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def settings_rows(ui: Any) -> list[tuple[str, str]]:
    """Return the ``(key, kind)`` rows the controller offers."""
    rows: list[tuple[str, str]] = []
    for item in getattr(ui, "settings_rows", None) or []:
        try:
            key, kind = item
        except (TypeError, ValueError):
            continue
        rows.append((str(key), str(kind)))
    return rows


def settings_choices(ui: Any, key: str) -> list[tuple[Any, str]]:
    controller = getattr(ui, "settings_controller", None)
    getter = getattr(controller, "choices", None)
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


def settings_value(ui: Any, key: str) -> Any:
    controller = getattr(ui, "settings_controller", None)
    getter = getattr(controller, "get", None)
    if not callable(getter):
        return None
    try:
        return getter(key)
    except Exception:
        return None


def _same(first: Any, second: Any) -> bool:
    if isinstance(first, bool) != isinstance(second, bool):
        return False
    return bool(first == second)


def row_value_text(ui: Any, translator: Any, key: str, kind: str) -> str:
    """Return the text shown as the value of one row."""
    value = settings_value(ui, key)
    if kind == "toggle":
        return _translate(translator, "settings.on" if bool(value) else "settings.off")
    for candidate, label in settings_choices(ui, key):
        if _same(candidate, value):
            return label
    if value is None:
        return ""
    return str(value)


def _row_window(ui: Any, count: int) -> tuple[int, int]:
    index = _as_int(getattr(ui, "settings_index", 0), 0)
    index = max(0, min(index, max(0, count - 1)))
    scroll = _as_int(getattr(ui, "settings_scroll", 0), 0)
    if index < scroll:
        scroll = index
    elif index >= scroll + SETTINGS_VISIBLE_ROWS:
        scroll = index - SETTINGS_VISIBLE_ROWS + 1
    scroll = max(0, min(scroll, max(0, count - SETTINGS_VISIBLE_ROWS)))
    if hasattr(ui, "settings_scroll"):
        ui.settings_scroll = scroll
    return index, scroll


def _draw_row_value(
    canvas: Canvas,
    theme: Theme,
    translator: Any,
    ui: Any,
    key: str,
    kind: str,
    *,
    selected: bool,
    right_x: int,
    center_y: int,
) -> None:
    accent = theme.cyan if selected else theme.faint
    if kind == "action":
        canvas.draw_triangle(
            right_x - 4, center_y, 8, "right", theme.cyan if selected else theme.muted
        )
        return
    if kind == "toggle":
        on = bool(settings_value(ui, key))
        text = _clean(row_value_text(ui, translator, key, kind), max_len=24)
        width = chip_width(canvas, text, "small", 6)
        chip(
            canvas,
            theme,
            right_x - width,
            center_y - 10,
            text,
            theme.green if on else theme.muted,
            height=21,
        )
        return
    font = "bold" if selected else "normal"
    line_h = BOLD_LH if selected else NORMAL_LH
    text = _clean(row_value_text(ui, translator, key, kind), max_len=60)
    text = fit_text(canvas, text, font, _VALUE_AREA_W - 44)
    width = canvas.text_width(text, font)
    canvas.draw_triangle(right_x - 5, center_y, 7, "right", accent)
    canvas.draw_text(
        right_x - 16 - width,
        center_y - line_h // 2,
        text,
        theme.text if selected else theme.row_text,
        font,
    )
    canvas.draw_triangle(right_x - 16 - width - 10, center_y, 7, "left", accent)


def _draw_scrollbar(
    canvas: Canvas, theme: Theme, x: int, y: int, h: int, count: int, scroll: int
) -> None:
    if count <= SETTINGS_VISIBLE_ROWS:
        return
    canvas.fill_rect(x, y, 2, h, theme.panel_deep)
    thumb_h = max(22, int(h * SETTINGS_VISIBLE_ROWS / count))
    travel = max(1, h - thumb_h)
    thumb_y = y + int(travel * scroll / max(1, count - SETTINGS_VISIBLE_ROWS))
    canvas.fill_rect(x, thumb_y, 2, thumb_h, theme.cyan_dim)
    if scroll > 0:
        canvas.draw_triangle(x + 1, y - 6, 5, "up", theme.cyan)
    if scroll + SETTINGS_VISIBLE_ROWS < count:
        canvas.draw_triangle(x + 1, y + h + 6, 5, "down", theme.cyan)


def _status_color(theme: Theme, kind: str) -> Color:
    if kind == "error":
        return theme.red
    if kind == "ok":
        return theme.green
    return theme.muted


def draw_settings(canvas: Canvas, theme: Theme, translator: Any, ui: Any) -> None:
    """Draw the settings screen with its rows, scrollbar and status line."""
    x, y, w, h = SETTINGS_PANEL
    panel(canvas, theme, x, y, w, h, accent=theme.cyan, cut=11)
    title = _clean(_translate(translator, "settings.title"), max_len=80)
    canvas.draw_text(
        x + 18, SETTINGS_TITLE_Y, fit_text(canvas, title, "bold", w - 40), theme.text, "bold"
    )
    canvas.hline(x + 16, SETTINGS_DIVIDER_Y, w - 32, theme.border)

    rows = settings_rows(ui)
    index, scroll = _row_window(ui, len(rows))
    row_x = x + _ROW_INSET
    row_w = w - 2 * _ROW_INSET - 10
    right_x = row_x + row_w - 12
    for slot in range(SETTINGS_VISIBLE_ROWS):
        position = scroll + slot
        if position >= len(rows):
            break
        key, kind = rows[position]
        ry = SETTINGS_ROWS_TOP + slot * SETTINGS_ROW_H
        selected = position == index
        if selected:
            canvas.fill_rect(row_x, ry, row_w, SETTINGS_ROW_H, theme.panel_alt)
            canvas.fill_rect(row_x, ry, 3, SETTINGS_ROW_H, theme.cyan)
        font = "bold" if selected else "normal"
        line_h = BOLD_LH if selected else NORMAL_LH
        label = _clean(_translate(translator, f"settings.{key}"), max_len=80)
        label = fit_text(canvas, label, font, row_w - _LABEL_INSET - _VALUE_AREA_W)
        canvas.draw_text(
            row_x + _LABEL_INSET,
            ry + (SETTINGS_ROW_H - line_h) // 2,
            label,
            theme.text if selected else theme.row_text,
            font,
        )
        _draw_row_value(
            canvas,
            theme,
            translator,
            ui,
            key,
            kind,
            selected=selected,
            right_x=right_x,
            center_y=ry + SETTINGS_ROW_H // 2,
        )

    _draw_scrollbar(
        canvas,
        theme,
        x + w - 12,
        SETTINGS_ROWS_TOP,
        SETTINGS_VISIBLE_ROWS * SETTINGS_ROW_H,
        len(rows),
        scroll,
    )

    status_key = str(
        getattr(ui, "settings_status", "")
        or getattr(ui, "settings_status_key", "")
        or ""
    )
    if status_key:
        kind = str(getattr(ui, "settings_status_kind", "") or "")
        raw_params = getattr(ui, "settings_status_params", None)
        params = dict(raw_params) if isinstance(raw_params, Mapping) else {}
        text = _clean(_translate(translator, status_key, **params), max_len=160)
        canvas.draw_text(
            x + 18,
            SETTINGS_STATUS_Y,
            fit_text(canvas, text, "small", w - 40),
            _status_color(theme, kind),
            "small",
        )


def draw_settings_dropdown(canvas: Canvas, theme: Theme, translator: Any, ui: Any) -> None:
    """Draw the centered value dropdown of a choice row."""
    dropdown = getattr(ui, "settings_dropdown", None)
    if not isinstance(dropdown, dict):
        return
    choices = list(dropdown.get("choices") or [])
    if not choices:
        return
    key = str(dropdown.get("key", "") or "")
    count = len(choices)
    index = max(0, min(count - 1, _as_int(dropdown.get("index", 0), 0)))
    visible = min(SETTINGS_VISIBLE_ROWS, count)
    scroll = _as_int(dropdown.get("scroll", 0), 0)
    if index < scroll:
        scroll = index
    elif index >= scroll + visible:
        scroll = index - visible + 1
    scroll = max(0, min(scroll, max(0, count - visible)))
    dropdown["scroll"] = scroll

    title = _clean(_translate(translator, f"settings.{key}"), max_len=80)
    widest = canvas.text_width(title, "bold")
    for _value, label in choices:
        widest = max(widest, canvas.text_width(_clean(label, max_len=80), "normal"))
    w = max(220, min(_DROPDOWN_MAX_W, widest + 64))
    h = 40 + visible * _DROPDOWN_ROW_H + 12
    x = (WIDTH - w) // 2
    y = (HEIGHT - h) // 2
    panel(canvas, theme, x, y, w, h, accent=theme.cyan, cut=9)
    canvas.draw_text(x + 16, y + 8, fit_text(canvas, title, "bold", w - 32), theme.text, "bold")
    canvas.hline(x + 14, y + 30, w - 28, theme.border)

    top = y + 36
    row_w = w - 28
    for slot in range(visible):
        position = scroll + slot
        if position >= count:
            break
        _value, label = choices[position]
        ry = top + slot * _DROPDOWN_ROW_H
        selected = position == index
        if selected:
            canvas.fill_rect(x + 14, ry, row_w, _DROPDOWN_ROW_H, theme.panel_alt)
            canvas.fill_rect(x + 14, ry, 3, _DROPDOWN_ROW_H, theme.cyan)
        font = "bold" if selected else "normal"
        line_h = BOLD_LH if selected else NORMAL_LH
        text = fit_text(canvas, _clean(label, max_len=80), font, row_w - 24)
        canvas.draw_text(
            x + 26,
            ry + (_DROPDOWN_ROW_H - line_h) // 2,
            text,
            theme.text if selected else theme.row_text,
            font,
        )

    _draw_scrollbar(
        canvas,
        theme,
        x + w - 12,
        top,
        visible * _DROPDOWN_ROW_H,
        count,
        scroll,
    )


def _draw_confirm_button(
    canvas: Canvas,
    theme: Theme,
    x: int,
    y: int,
    label: str,
    *,
    focused: bool,
) -> None:
    panel(
        canvas,
        theme,
        x,
        y,
        _CONFIRM_BUTTON_W,
        _CONFIRM_BUTTON_H,
        border=theme.cyan if focused else theme.border,
        fill=theme.panel_alt if focused else theme.panel,
        cut=5,
        thickness=2 if focused else 1,
    )
    if focused:
        canvas.fill_rect(x + 8, y + 1, 14, 2, theme.lime)
    text = fit_text(canvas, label, "normal", _CONFIRM_BUTTON_W - 24)
    text_w = canvas.text_width(text, "normal")
    canvas.draw_text(
        x + (_CONFIRM_BUTTON_W - text_w) // 2,
        y + (_CONFIRM_BUTTON_H - NORMAL_LH) // 2,
        text,
        theme.lime if focused else theme.row_text,
        "normal",
    )


def draw_settings_confirm(canvas: Canvas, theme: Theme, translator: Any, ui: Any) -> None:
    """Draw the confirmation of a destructive settings action."""
    confirm = getattr(ui, "settings_confirm", None)
    if not isinstance(confirm, dict):
        return
    question_key = str(confirm.get("question", "") or "settings.confirm_restore")
    index = _as_int(confirm.get("index", 0), 0)
    w = _CONFIRM_W
    h = _CONFIRM_H
    x = (WIDTH - w) // 2
    y = (HEIGHT - h) // 2
    panel(canvas, theme, x, y, w, h, accent=theme.amber, cut=9)
    title = _clean(_translate(translator, "settings.confirm_title"), max_len=60)
    canvas.draw_text(x + 18, y + 10, fit_text(canvas, title, "bold", w - 36), theme.text, "bold")
    canvas.hline(x + 16, y + 32, w - 32, theme.border)

    question = _clean(_translate(translator, question_key), max_len=200)
    line_y = y + 42
    for line in wrap_text(canvas, question, "normal", w - 36, max_lines=2):
        canvas.draw_text(x + 18, line_y, line, theme.row_text, "normal")
        line_y += NORMAL_LH

    gap = 16
    buttons_x = x + (w - 2 * _CONFIRM_BUTTON_W - gap) // 2
    button_y = y + h - _CONFIRM_BUTTON_H - 14
    cancel = _clean(_translate(translator, "settings.confirm_cancel"), max_len=40)
    accept = _clean(_translate(translator, "settings.confirm_ok"), max_len=40)
    _draw_confirm_button(canvas, theme, buttons_x, button_y, cancel, focused=index == 0)
    _draw_confirm_button(
        canvas, theme, buttons_x + _CONFIRM_BUTTON_W + gap, button_y, accept, focused=index == 1
    )


__all__ = [
    "SETTINGS_PANEL",
    "SETTINGS_ROW_H",
    "SETTINGS_ROWS_TOP",
    "SETTINGS_STATUS_Y",
    "SETTINGS_VISIBLE_ROWS",
    "draw_settings",
    "draw_settings_confirm",
    "draw_settings_dropdown",
    "settings_choices",
    "settings_rows",
    "settings_value",
]
