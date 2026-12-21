"""Embedded bitmap font loader for the SDL2 interface.

Glyphs are generated from JetBrains Mono (SIL Open Font License 1.1) and stored
compressed in ``data/ui_font.bin``; no font library is needed on the console.
"""

from __future__ import annotations

import json
import zlib
from dataclasses import dataclass
from pathlib import Path

FONT_DATA = Path(__file__).resolve().parent.parent / "data" / "ui_font.bin"


@dataclass
class Glyph:
    advance: int
    xoff: int
    yoff: int
    width: int
    height: int
    pixels: list[tuple[int, int, int]]
    _offsets: dict[int, list[tuple[int, int]]] | None = None

    def offsets(self, canvas_width: int) -> list[tuple[int, int]]:
        if self._offsets is None:
            self._offsets = {}
        cached = self._offsets.get(canvas_width)
        if cached is None:
            stride = canvas_width * 3
            cached = [(py * stride + px * 3, alpha) for px, py, alpha in self.pixels]
            self._offsets[canvas_width] = cached
        return cached


class Font:
    def __init__(self, raw: dict) -> None:
        self.px = raw["px"]
        self.ascent = raw["ascent"]
        self.line_height = raw["line_height"]
        self.glyphs: dict[str, Glyph] = {}
        for ch, item in raw["glyphs"].items():
            advance, xoff, yoff, width, height, pixels = item
            self.glyphs[ch] = Glyph(
                advance,
                xoff,
                yoff,
                width,
                height,
                [tuple(pixel) for pixel in pixels],
            )

    def glyph(self, ch: str) -> Glyph:
        found = self.glyphs.get(ch)
        if found is None:
            found = self.glyphs.get("?")
        return found

    def text_width(self, text: str) -> int:
        return sum(self.glyph(ch).advance for ch in text)


_FONTS: dict[str, Font] = {}
_RAW: dict | None = None


def _load_raw() -> dict:
    global _RAW
    if _RAW is None:
        raw = json.loads(zlib.decompress(FONT_DATA.read_bytes()).decode("utf-8"))
        _RAW = raw
    return _RAW


def get_font(name: str) -> Font:
    font = _FONTS.get(name)
    if font is None:
        raw = _load_raw()
        if name not in raw:
            name = "normal"
        font = Font(raw[name])
        _FONTS[name] = font
    return font
