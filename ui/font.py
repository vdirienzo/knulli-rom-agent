"""Embedded bitmap font loader for the SDL2 interface.

Glyphs are generated from JetBrains Mono (SIL Open Font License 1.1) and stored
compressed in ``data/ui_font.bin``; no font library is needed on the console.
The compact ``KRF2`` container stores a tiny directory and parses glyphs on
demand, so startup only reads font metrics instead of all 1,665 glyphs. The
legacy ``KRF1`` container and zlib-compressed JSON are still accepted.
"""

from __future__ import annotations

import json
import struct
import zlib
from pathlib import Path
from typing import Any

FONT_DATA = Path(__file__).resolve().parent.parent / "data" / "ui_font.bin"
_MAGIC = b"KRF2"
_MAGIC_V1 = b"KRF1"
_GLYPH_HEADER = struct.Struct("<IHhhHHH")
_FONT_HEADER = struct.Struct("<HHHHI")


class Glyph:
    __slots__ = (
        "advance",
        "xoff",
        "yoff",
        "width",
        "height",
        "_pixels",
        "_offsets",
        "_layers",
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
        self._layers: dict[
            int, tuple[list[int], list[tuple[int, int]]]
        ] | None = None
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

    def layers(self, canvas_width: int) -> tuple[list[int], list[tuple[int, int]]]:
        """Split solid and antialiased glyph pixels for faster text blits."""
        if self._layers is None:
            self._layers = {}
        cached = self._layers.get(canvas_width)
        if cached is None:
            solid: list[int] = []
            soft: list[tuple[int, int]] = []
            stride = canvas_width * 3
            raw = self._pixels
            if isinstance(raw, bytes):
                for index in range(0, len(raw), 3):
                    alpha = raw[index + 2]
                    if alpha == 255:
                        solid.append(raw[index + 1] * stride + raw[index] * 3)
                    elif alpha:
                        soft.append(
                            (raw[index + 1] * stride + raw[index] * 3, alpha)
                        )
            else:
                for px, py, alpha in raw:
                    offset = py * stride + px * 3
                    if alpha == 255:
                        solid.append(offset)
                    elif alpha:
                        soft.append((offset, alpha))
            cached = (solid, soft)
            self._layers[canvas_width] = cached
        return cached


class Font:
    __slots__ = (
        "px",
        "ascent",
        "line_height",
        "glyphs",
        "_payload",
        "_glyph_count",
        "_glyph_offset",
        "_index",
    )

    def __init__(self, raw: dict[str, Any]) -> None:
        self.px = int(raw["px"])
        self.ascent = int(raw["ascent"])
        self.line_height = int(raw["line_height"])
        self.glyphs: dict[str, Glyph] = {}
        self._payload: bytes | None = None
        self._glyph_count = 0
        self._glyph_offset = 0
        self._index: dict[
            str, tuple[int, int, int, int, int, int, int]
        ] | None = None
        for ch, item in raw["glyphs"].items():
            advance, xoff, yoff, width, height, pixels = item
            self.glyphs[ch] = Glyph(
                advance, xoff, yoff, width, height, pixels
            )

    @classmethod
    def _lazy(
        cls,
        payload: bytes,
        px: int,
        ascent: int,
        line_height: int,
        glyph_count: int,
        glyph_offset: int,
    ) -> "Font":
        font = cls.__new__(cls)
        font.px = int(px)
        font.ascent = int(ascent)
        font.line_height = int(line_height)
        font.glyphs = {}
        font._payload = payload
        font._glyph_count = int(glyph_count)
        font._glyph_offset = int(glyph_offset)
        font._index = None
        return font

    def _build_index(self) -> dict[str, tuple[int, int, int, int, int, int, int]]:
        payload = self._payload
        if payload is None:
            self._index = {}
            return self._index
        position = self._glyph_offset
        index: dict[str, tuple[int, int, int, int, int, int, int]] = {}
        header_size = _GLYPH_HEADER.size
        for _ in range(self._glyph_count):
            (
                codepoint,
                advance,
                xoff,
                yoff,
                width,
                height,
                pixel_count,
            ) = _GLYPH_HEADER.unpack_from(payload, position)
            data_offset = position + header_size
            index[chr(codepoint)] = (
                data_offset,
                advance,
                xoff,
                yoff,
                width,
                height,
                pixel_count,
            )
            position = data_offset + pixel_count * 3
        self._index = index
        return index

    def glyph(self, ch: str) -> Glyph:
        found = self.glyphs.get(ch)
        if found is not None:
            return found
        payload = self._payload
        if payload is None:
            found = self.glyphs.get("?")
            if found is None:
                raise KeyError(f"font has no fallback glyph: {ch!r}")
            return found
        if self._index is None:
            self._build_index()
        assert self._index is not None
        key = ch if ch in self._index else "?"
        entry = self._index.get(key)
        if entry is None:
            raise KeyError(f"font has no fallback glyph: {ch!r}")
        found = self.glyphs.get(key)
        if found is not None:
            return found
        data_offset, advance, xoff, yoff, width, height, pixel_count = entry
        pixels = payload[data_offset : data_offset + pixel_count * 3]
        found = Glyph(advance, xoff, yoff, width, height, pixels)
        self.glyphs[key] = found
        return found

    def text_width(self, text: str) -> int:
        return sum(self.glyph(ch).advance for ch in text)


_FONTS: dict[str, Font] = {}
_RAW: dict[str, Any] | None = None
_LOADED = False


def _load_fonts() -> None:
    global _LOADED, _RAW
    if _LOADED:
        return
    _LOADED = True
    data = FONT_DATA.read_bytes()
    if data[:4] == _MAGIC:
        payload = zlib.decompress(data[4:])
        position = 0
        font_count = payload[position]
        position += 1
        for _ in range(font_count):
            name_len = payload[position]
            position += 1
            name = payload[position : position + name_len].decode("utf-8")
            position += name_len
            (
                px,
                ascent,
                line_height,
                glyph_count,
                glyph_offset,
            ) = _FONT_HEADER.unpack_from(payload, position)
            position += _FONT_HEADER.size
            _FONTS[name] = Font._lazy(
                payload,
                px,
                ascent,
                line_height,
                glyph_count,
                glyph_offset,
            )
        return
    if data[:4] == _MAGIC_V1:
        _load_legacy_krf1(data)
        return
    _RAW = json.loads(zlib.decompress(data).decode("utf-8"))


def _load_legacy_krf1(data: bytes) -> None:
    payload = zlib.decompress(data[4:])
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
        font._payload = None
        font._glyph_count = glyph_count
        font._glyph_offset = 0
        font._index = None
        _FONTS[name] = font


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
