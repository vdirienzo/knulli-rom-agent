"""App-owned on-screen keyboard and preset picker state machine."""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from typing import Any, Iterable

from utils.text import sanitize_untrusted

LAYERS = ("letters", "accents", "symbols", "commands", "close")
# Rows are ordered as a QWERTY keyboard: 10, 9 and 7 letters.
LETTERS = tuple("qwertyuiopasdfghjklzxcvbnm")
LETTER_ROWS = (10, 9, 7)
ACCENTS = tuple(chr(code) for code in (0x00E1, 0x00E9, 0x00ED, 0x00F3, 0x00FA, 0x00FC, 0x00F1))
SYMBOLS = tuple("0123456789-_./:()[]+'\"")
_GRID_COLUMNS = {"accents": 4, "symbols": 6}


@dataclass(frozen=True)
class PickerItem:
    kind: str
    value: str
    label: str
    enabled: bool = True


@dataclass(frozen=True)
class PickerOutcome:
    action: str
    text: str = ""
    item: PickerItem | None = None


def _cell_width(text: str) -> int:
    width = 0
    for ch in text:
        if unicodedata.combining(ch):
            continue
        width += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return width


def _fit(text: str, width: int) -> str:
    if width <= 0:
        return ""
    if _cell_width(text) <= width:
        return text
    ellipsis = "…" if width >= 2 else ""
    limit = max(0, width - _cell_width(ellipsis))
    out: list[str] = []
    used = 0
    for ch in text:
        w = 0 if unicodedata.combining(ch) else (2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1)
        if used + w > limit:
            break
        out.append(ch)
        used += w
    return "".join(out).rstrip() + ellipsis


class KeyboardPicker:
    """Pure five-layer keyboard/preset picker; the UI owns rendering styles."""

    def __init__(
        self,
        translator: Any,
        *,
        commands: list[dict[str, Any]],
        recent_titles: list[str] | None = None,
        max_recent: int = 8,
    ) -> None:
        self.translator = translator
        self.commands = list(commands or [])
        self.max_recent = max(0, int(max_recent))
        self.recent_titles: list[str] = []
        self._set_recent(recent_titles or [])
        self.layer_index = 0
        self.index = 0
        self.window_start = 0
        self.is_open = False
        self._items: list[PickerItem] = []
        self._rebuild()

    @property
    def layer(self) -> str:
        return LAYERS[self.layer_index]

    @property
    def items(self) -> list[PickerItem]:
        return list(self._items)

    @property
    def selected_item(self) -> PickerItem | None:
        if 0 <= self.index < len(self._items):
            return self._items[self.index]
        return None

    def _t(self, key: str, **kwargs: Any) -> str:
        try:
            return str(self.translator.t(key, **kwargs))
        except Exception:
            return key

    def _set_recent(self, titles: Iterable[str]) -> None:
        result: list[str] = []
        seen: set[str] = set()
        for title in titles:
            clean = sanitize_untrusted(str(title), max_len=120).strip()
            if not clean:
                continue
            folded = clean.casefold()
            if folded in seen:
                continue
            seen.add(folded)
            result.append(clean)
            if len(result) >= self.max_recent:
                break
        self.recent_titles = result

    def open(self, recent_titles: list[str] | None = None) -> None:
        if recent_titles is not None:
            self._set_recent(recent_titles)
        self.is_open = True
        self.layer_index = 0
        self.index = 0
        self.window_start = 0
        self._rebuild()

    def close(self) -> None:
        self.is_open = False

    def _submit_item(self) -> PickerItem:
        return PickerItem("submit", "", self._t("keyboard.enter"))

    def _close_item(self) -> PickerItem:
        return PickerItem("close", "", self._t("keyboard.close"))

    def _cancel_item(self) -> PickerItem:
        return PickerItem("cancel", "", self._t("keyboard.cancel"))

    def _rebuild(self) -> None:
        layer = self.layer
        items: list[PickerItem] = []
        if layer in ("letters", "accents", "symbols"):
            rows_items = [PickerItem("char", ch, ch) for ch in LETTERS]
            if layer == "accents":
                rows_items = [PickerItem("char", ch, ch) for ch in ACCENTS]
            elif layer == "symbols":
                rows_items = [PickerItem("char", ch, ch) for ch in SYMBOLS]
            items = rows_items
            items.append(self._submit_item())
            items.append(self._close_item())
        elif layer == "commands":
            for command in self.commands:
                command_id = str(command.get("id", ""))
                name = str(command.get("name", ""))
                if not name:
                    continue
                label = self._t(str(command.get("i18n_key", "")), default=name)
                if label == str(command.get("i18n_key", "")):
                    label = name
                aliases = command.get("aliases") or []
                alias = str(aliases[0]) if aliases else ""
                value = name
                items.append(PickerItem("command", value, label, True))
                if alias:
                    # Preserve the English alias as metadata in the value? Keep
                    # the label clean; render_grid appends the alias when it fits.
                    pass
            if self.recent_titles:
                for title in self.recent_titles:
                    items.append(PickerItem("recent", title, title, True))
            else:
                items.append(
                    PickerItem(
                        "disabled",
                        "",
                        self._t("keyboard.recent_none"),
                        False,
                    )
                )
            items.append(self._close_item())
        else:
            items = [self._close_item(), self._cancel_item()]
        self._items = items
        if self.index >= len(items):
            self.index = max(0, len(items) - 1)
        if self.index < 0:
            self.index = 0

    def _columns(self) -> int:
        if self.layer in _GRID_COLUMNS:
            return _GRID_COLUMNS[self.layer]
        return 1

    def layout_rows(self) -> list[list[int]]:
        """Return item indices grouped by visual rows for the current layer."""
        total = len(self._items)
        if self.layer == "letters":
            rows: list[list[int]] = []
            position = 0
            for size in LETTER_ROWS:
                if position >= total:
                    break
                rows.append(list(range(position, min(total, position + size))))
                position += size
            if position < total:
                rows.append(list(range(position, total)))
            return rows
        columns = _GRID_COLUMNS.get(self.layer, 1)
        if columns <= 1:
            return [[index] for index in range(total)]
        return [
            list(range(start, min(total, start + columns)))
            for start in range(0, total, columns)
        ]

    def move(self, direction: str) -> bool:
        if not self._items:
            return False
        if direction not in ("up", "down", "left", "right"):
            return False
        total = len(self._items)
        old = self.index
        if self.layer == "letters":
            rows = self.layout_rows()
            current_row_index = 0
            current_col = 0
            for row_index, row in enumerate(rows):
                if self.index in row:
                    current_row_index = row_index
                    current_col = row.index(self.index)
                    break
            current_row = rows[current_row_index] if rows else [0]
            if direction == "left":
                self.index = current_row[max(0, current_col - 1)]
            elif direction == "right":
                self.index = current_row[min(len(current_row) - 1, current_col + 1)]
            else:
                delta = -1 if direction == "up" else 1
                target_row_index = max(0, min(len(rows) - 1, current_row_index + delta))
                if target_row_index != current_row_index:
                    target_row = rows[target_row_index]
                    if len(current_row) <= 1:
                        target_col = len(target_row) // 2
                    elif len(target_row) <= 1:
                        target_col = 0
                    else:
                        ratio = current_col / (len(current_row) - 1)
                        target_col = int(round(ratio * (len(target_row) - 1)))
                    self.index = target_row[target_col]
            return self.index != old
        columns = self._columns()
        if columns <= 1:
            if direction == "up":
                self.index = max(0, self.index - 1)
            elif direction == "down":
                self.index = min(total - 1, self.index + 1)
            # Horizontal directions are no-ops on single-column lists.
        else:
            row, col = divmod(self.index, columns)
            max_row = (total - 1) // columns
            if direction == "left":
                if col > 0:
                    self.index -= 1
            elif direction == "right":
                if self.index + 1 < total and col + 1 < columns:
                    self.index += 1
            elif direction == "up":
                if row > 0:
                    target = (row - 1) * columns + col
                    if target >= total:
                        target = total - 1
                    self.index = target
            elif direction == "down":
                if row < max_row:
                    target = (row + 1) * columns + col
                    if target >= total:
                        target = total - 1
                    self.index = target
        return self.index != old

    def next_layer(self, step: int = 1) -> str:
        self.layer_index = (self.layer_index + int(step)) % len(LAYERS)
        if self.layer == "close":
            self.index = 0
        else:
            self.index = 0
        self.window_start = 0
        self._rebuild()
        return self.layer

    def set_layer(self, name: str) -> str:
        if name in LAYERS:
            self.layer_index = LAYERS.index(name)
            self.index = 0
            self.window_start = 0
            self._rebuild()
        return self.layer

    def activate(self) -> PickerOutcome:
        item = self.selected_item
        if item is None or not item.enabled:
            return PickerOutcome("noop", item=item)
        if item.kind == "char":
            return PickerOutcome("insert", item.value, item)
        if item.kind == "submit":
            return PickerOutcome("submit", "", item)
        if item.kind == "close":
            return PickerOutcome("close", "", item)
        if item.kind == "cancel":
            return PickerOutcome("cancel", "", item)
        if item.kind in ("command", "recent"):
            return PickerOutcome("insert", item.value, item)
        return PickerOutcome("noop", item=item)

    def handle_key(self, key: Any, input_state: Any = None, *, rows: int = 5) -> PickerOutcome:
        name = getattr(key, "name", None)
        char = getattr(key, "char", None)
        if name == "up":
            self.move("up")
            return PickerOutcome("noop")
        if name == "down":
            self.move("down")
            return PickerOutcome("noop")
        if name == "left":
            self.move("left")
            return PickerOutcome("noop")
        if name == "right":
            self.move("right")
            return PickerOutcome("noop")
        if name == "tab":
            self.next_layer(1)
            return PickerOutcome("noop")
        if name == "shift_tab":
            self.next_layer(-1)
            return PickerOutcome("noop")
        if name == "enter":
            return self.activate()
        if name == "backspace":
            return PickerOutcome("delete")
        if name == "esc":
            return PickerOutcome("close")
        if name == "ctrl_c":
            return PickerOutcome("cancel")
        if name == "char" and isinstance(char, str) and char:
            if char == " ":
                return PickerOutcome("space")
            if char.isprintable():
                return PickerOutcome("insert", char)
        return PickerOutcome("noop")

    def _visible_items(self, rows: int) -> tuple[list[tuple[int, PickerItem]], int, int]:
        total = len(self._items)
        if total == 0:
            return [], 0, 0
        if self.layer in _GRID_COLUMNS:
            columns = _GRID_COLUMNS[self.layer]
            total_rows = (total + columns - 1) // columns
            visible_rows = max(1, min(rows, total_rows))
            selected_row = self.index // columns
            start_row = max(0, min(selected_row - visible_rows + 1, total_rows - visible_rows))
            start = start_row * columns
            end = min(total, start + visible_rows * columns)
            return [(i, self._items[i]) for i in range(start, end)], start, total
        visible = max(1, min(rows, total))
        if self.index < self.window_start:
            self.window_start = self.index
        if self.index >= self.window_start + visible:
            self.window_start = self.index - visible + 1
        max_start = max(0, total - visible)
        self.window_start = max(0, min(self.window_start, max_start))
        start = self.window_start
        end = min(total, start + visible)
        return [(i, self._items[i]) for i in range(start, end)], start, total

    def _layer_tabs(self, width: int) -> str:
        labels: list[str] = []
        for layer in LAYERS:
            label = self._t(f"keyboard.layers.{layer}")
            if layer == self.layer:
                labels.append(f"[{label}]")
            else:
                labels.append(label)
        indicator = self._t(
            "keyboard.layer_indicator",
            current=self.layer_index + 1,
            total=len(LAYERS),
        )
        line = f"{self._t('keyboard.title')}: " + " ".join(labels) + f"  {indicator}"
        return _fit(line, width)

    def _command_alias(self, item: PickerItem) -> str:
        if item.kind != "command":
            return ""
        for command in self.commands:
            if str(command.get("name", "")) == item.value:
                aliases = command.get("aliases") or []
                return str(aliases[0]) if aliases else ""
        return ""

    def render_grid(self, width: int, rows: int) -> list[str]:
        width = max(1, int(width))
        rows = max(1, int(rows))
        lines: list[str] = []
        lines.append(self._layer_tabs(width))
        header_key = ""
        if self.layer == "commands":
            header_key = "keyboard.commands_header"
        if header_key:
            lines.append(_fit(self._t(header_key), width))
        if self.layer == "letters":
            letter_rows = self.layout_rows()
            total_rows = len(letter_rows)
            current_row_index = 0
            for row_index, row in enumerate(letter_rows):
                if self.index in row:
                    current_row_index = row_index
                    break
            visible_rows = max(1, min(rows, total_rows))
            start_row = 0
            if total_rows > visible_rows:
                start_row = max(
                    0,
                    min(
                        current_row_index - visible_rows + 1,
                        total_rows - visible_rows,
                    ),
                )
            for row_index, row in enumerate(letter_rows[start_row : start_row + visible_rows]):
                action_row = row and all(
                    self._items[index].kind in ("submit", "close", "cancel")
                    for index in row
                )
                if action_row:
                    cells = []
                    for idx in row:
                        label = self._items[idx].label
                        text = f"[{label}]" if idx == self.index else f" {label} "
                        cells.append(
                            _fit(text, max(3, width // max(1, len(row))))
                        )
                    lines.append(_fit("   " + " ".join(cells), width))
                    continue
                indent = {10: 0, 9: 1, 7: 2}.get(len(row), 1)
                cells = []
                for idx in row:
                    label = self._items[idx].label
                    text = f"[{label}]" if idx == self.index else f" {label} "
                    cells.append(_fit(text, 3))
                lines.append(_fit(" " * indent + " ".join(cells), width))
        else:
            visible, start, total = self._visible_items(rows)
            if not visible:
                lines.append(_fit(self._t("keyboard.empty"), width))
                return lines[: max(1, rows + 2)]
            if self.layer in _GRID_COLUMNS:
                columns = _GRID_COLUMNS[self.layer]
                rows_count = (len(visible) + columns - 1) // columns
                for r in range(rows_count):
                    cells = []
                    for c in range(columns):
                        pos = r * columns + c
                        if pos >= len(visible):
                            break
                        idx, item = visible[pos]
                        label = item.label
                        if item.kind == "char":
                            text = f" {label} "
                        else:
                            text = f" {label} "
                        if idx == self.index:
                            text = f"[{label}]"
                        text = _fit(text, 3 if item.kind == "char" else max(3, width // max(1, columns)))
                        cells.append(text.ljust(3) if item.kind == "char" else text)
                    line = " ".join(cells).rstrip()
                    lines.append(_fit(line, width))
            else:
                for idx, item in visible:
                    marker = ">" if idx == self.index else " "
                    label = item.label
                    alias = self._command_alias(item)
                    text = f"{marker} {label}"
                    if alias:
                        candidate = f"{text} ({alias})"
                        if _cell_width(candidate) <= width:
                            text = candidate
                    if not item.enabled:
                        text = f"  {label}"
                    lines.append(_fit(text, width))
        if len(self._items) > max(1, rows) or self.layer in ("commands", "close"):
            indicator = self._t(
                "keyboard.page_indicator",
                pos=self.index + 1,
                total=len(self._items),
            )
            if lines and _cell_width(lines[-1] + "  " + indicator) <= width:
                lines[-1] = lines[-1] + "  " + indicator
            else:
                lines.append(_fit(indicator, width))
        return lines
