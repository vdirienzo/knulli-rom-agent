"""Embedded bitmap font loader for the SDL2 interface.

Glyphs are generated from JetBrains Mono (SIL Open Font License 1.1) and stored
compressed in ``data/ui_font.bin``; no font library is needed on the console.
The compact ``KRF1`` container keeps startup parsing fast on the handheld;
the legacy zlib-compressed JSON container is still accepted as a fallback.
"""

from __future__ import annotations

import json
import struct
import zlib
from pathlib import Path
from typing import Any

FONT_DATA = Path(__file__).resolve().parent.parent / "data" / "ui_font.bin"
_MAGIC = b"KRF1"
_GLYPH_HEADER = struct.Struct("<IHhhHHH")


class Glyph:
    __slots__ = (
        "advance",
        "xoff",
        "yoff",
        "width",
        "height",
        "_pixels",
        "_offsets",
    )

    def __init__(
        self,
        advance: int,
        xoff: int,
        yoff: int,
        width: int,
        height: int,
        pixels: Any,
    ) -> None:
        self.advance = int(advance)
        self.xoff = int(xoff)
        self.yoff = int(yoff)
        self.width = int(width)
        self.height = int(height)
        self._offsets: dict[int, list[tuple[int, int]]] | None = None
        if isinstance(pixels, (bytes, bytearray, memoryview)):
            self._pixels: Any = bytes(pixels)
        else:
            packed = bytearray()
            for pixel in pixels or ():
                packed.extend((int(pixel[0]), int(pixel[1]), int(pixel[2])))
            self._pixels = bytes(packed)

    @property
    def pixels(self) -> tuple[tuple[int, int, int], ...]:
        raw = self._pixels
        if not isinstance(raw, bytes):
            return raw
        decoded = tuple(
            (raw[index], raw[index + 1], raw[index + 2])
            for index in range(0, len(raw), 3)
        )
        self._pixels = decoded
        return decoded

    def offsets(self, canvas_width: int) -> list[tuple[int, int]]:
        if self._offsets is None:
            self._offsets = {}
        cached = self._offsets.get(canvas_width)
        if cached is None:
            stride = canvas_width * 3
            raw = self._pixels
            if isinstance(raw, bytes):
                cached = [
                    (raw[index + 1] * stride + raw[index] * 3, raw[index + 2])
                    for index in range(0, len(raw), 3)
                ]
            else:
                cached = [
                    (py * stride + px * 3, alpha) for px, py, alpha in raw
                ]
            self._offsets[canvas_width] = cached
        return cached


class Font:
    __slots__ = ("px", "ascent", "line_height", "glyphs")

    def __init__(self, raw: dict[str, Any]) -> None:
        self.px = int(raw["px"])
        self.ascent = int(raw["ascent"])
        self.line_height = int(raw["line_height"])
        self.glyphs: dict[str, Glyph] = {}
        for ch, item in raw["glyphs"].items():
            advance, xoff, yoff, width, height, pixels = item
            self.glyphs[ch] = Glyph(
                advance, xoff, yoff, width, height, pixels
            )

    def glyph(self, ch: str) -> Glyph:
        found = self.glyphs.get(ch)
        if found is None:
            found = self.glyphs.get("?")
        if found is None:
            raise KeyError(f"font has no fallback glyph: {ch!r}")
        return found

    def text_width(self, text: str) -> int:
        return sum(self.glyph(ch).advance for ch in text)


_FONTS: dict[str, Font] = {}
_RAW: dict[str, Any] | None = None
_LOADED = False


def _parse_binary(payload: bytes) -> dict[str, Font]:
    fonts: dict[str, Font] = {}
    position = 0
    font_count = payload[position]
    position += 1
    for _ in range(font_count):
        name_len = payload[position]
        position += 1
        name = payload[position : position + name_len].decode("utf-8")
        position += name_len
        px, ascent, line_height = struct.unpack_from("<HHH", payload, position)
        position += 6
        glyph_count = struct.unpack_from("<H", payload, position)[0]
        position += 2
        glyphs: dict[str, Glyph] = {}
        for _ in range(glyph_count):
            (
                codepoint,
                advance,
                xoff,
                yoff,
                width,
                height,
                pixel_count,
            ) = _GLYPH_HEADER.unpack_from(payload, position)
            position += _GLYPH_HEADER.size
            byte_count = pixel_count * 3
            pixels = payload[position : position + byte_count]
            position += byte_count
            glyphs[chr(codepoint)] = Glyph(
                advance, xoff, yoff, width, height, pixels
            )
        font = Font.__new__(Font)
        font.px = px
        font.ascent = ascent
        font.line_height = line_height
        font.glyphs = glyphs
        fonts[name] = font
    return fonts


def _load_fonts() -> None:
    global _LOADED, _RAW
    if _LOADED:
        return
    _LOADED = True
    data = FONT_DATA.read_bytes()
    if data[:4] == _MAGIC:
        fonts = _parse_binary(zlib.decompress(data[4:]))
        _FONTS.update(fonts)
        return
    _RAW = json.loads(zlib.decompress(data).decode("utf-8"))


def get_font(name: str) -> Font:
    _load_fonts()
    font = _FONTS.get(name)
    if font is not None:
        return font
    if _RAW is not None:
        selected = name if name in _RAW else "normal"
        font = Font(_RAW[selected])
        _FONTS[name] = font
        return font
    fallback = _FONTS.get("normal") or next(iter(_FONTS.values()))
    _FONTS[name] = fallback
    return fallback


__all__ = ["FONT_DATA", "Font", "Glyph", "get_font"]
