"""Software RGB canvas with the primitives used by the SDL2 interface.

The canvas has no SDL dependency so every screen can be rendered without a
display and checked in tests.  The SDL2 backend only blits the final buffer to
the window.
"""

from __future__ import annotations

import math
from typing import Sequence

from ui.font import get_font

Color = tuple[int, int, int]


class Canvas:
    def __init__(self, width: int, height: int, background: Color = (0, 0, 0)):
        self.width = width
        self.height = height
        self.buffer = bytearray(bytes(background) * (width * height))
        self._clip = (0, 0, width, height)
        self._full_clip = True
        self._text_blend_cache: dict[Color, list[tuple[int, int, int, int]]] = {}

    def set_clip(self, x: int, y: int, w: int, h: int) -> None:
        x0 = max(0, x)
        y0 = max(0, y)
        x1 = min(self.width, x + w)
        y1 = min(self.height, y + h)
        if x0 >= x1 or y0 >= y1:
            self._clip = (0, 0, 0, 0)
            self._full_clip = False
        else:
            self._clip = (x0, y0, x1, y1)
            self._full_clip = False

    def reset_clip(self) -> None:
        self._clip = (0, 0, self.width, self.height)
        self._full_clip = True

    def clear_text_blend_cache(self) -> None:
        """Drop the per-color antialiasing tables built by ``draw_text``."""
        self._text_blend_cache.clear()

    def clear(self, color: Color) -> None:
        self.buffer[:] = bytes(color) * (self.width * self.height)

    def copy_from(self, other: "Canvas") -> None:
        if (other.width, other.height) != (self.width, self.height):
            raise ValueError("canvas sizes differ")
        self.buffer[:] = other.buffer

    def fill_rect(self, x: int, y: int, w: int, h: int, color: Color) -> None:
        if w <= 0 or h <= 0:
            return
        if self._full_clip:
            x0 = x if x >= 0 else 0
            y0 = y if y >= 0 else 0
            x1 = x + w
            y1 = y + h
            if x1 > self.width:
                x1 = self.width
            if y1 > self.height:
                y1 = self.height
            if x0 >= x1 or y0 >= y1:
                return
        else:
            cx0, cy0, cx1, cy1 = self._clip
            x0 = max(cx0, x)
            y0 = max(cy0, y)
            x1 = min(cx1, x + w)
            y1 = min(cy1, y + h)
            if x0 >= x1 or y0 >= y1:
                return
        row = bytes(color) * (x1 - x0)
        width = self.width
        buffer = self.buffer
        row_len = len(row)
        for yy in range(y0, y1):
            start = (yy * width + x0) * 3
            buffer[start : start + row_len] = row

    def fill_rect_alpha(
        self, x: int, y: int, w: int, h: int, color: Color, alpha: int
    ) -> None:
        if w <= 0 or h <= 0 or alpha <= 0:
            return
        if alpha >= 255:
            self.fill_rect(x, y, w, h, color)
            return
        cx0, cy0, cx1, cy1 = self._clip
        x0 = max(cx0, x)
        y0 = max(cy0, y)
        x1 = min(cx1, x + w)
        y1 = min(cy1, y + h)
        if x0 >= x1 or y0 >= y1:
            return
        width = self.width
        buf = self.buffer
        inv = 255 - alpha
        r, g, b = color
        for yy in range(y0, y1):
            for xx in range(x0, x1):
                idx = (yy * width + xx) * 3
                buf[idx] = (r * alpha + buf[idx] * inv) // 255
                buf[idx + 1] = (g * alpha + buf[idx + 1] * inv) // 255
                buf[idx + 2] = (b * alpha + buf[idx + 2] * inv) // 255

    def rect(self, x: int, y: int, w: int, h: int, color: Color) -> None:
        if w <= 0 or h <= 0:
            return
        self.fill_rect(x, y, w, 1, color)
        self.fill_rect(x, y + h - 1, w, 1, color)
        self.fill_rect(x, y, 1, h, color)
        self.fill_rect(x + w - 1, y, 1, h, color)

    def hline(self, x: int, y: int, w: int, color: Color) -> None:
        self.fill_rect(x, y, w, 1, color)

    def vline(self, x: int, y: int, h: int, color: Color) -> None:
        self.fill_rect(x, y, 1, h, color)

    def line(
        self, x0: int, y0: int, x1: int, y1: int, color: Color, width: int = 1
    ) -> None:
        dx = abs(x1 - x0)
        dy = -abs(y1 - y0)
        sx = 1 if x0 < x1 else -1
        sy = 1 if y0 < y1 else -1
        err = dx + dy
        while True:
            self.fill_rect(x0, y0, width, width, color)
            if x0 == x1 and y0 == y1:
                break
            e2 = 2 * err
            if e2 >= dy:
                err += dy
                x0 += sx
            if e2 <= dx:
                err += dx
                y0 += sy

    def fill_polygon(self, points: Sequence[tuple[int, int]], color: Color) -> None:
        if len(points) < 3:
            return
        min_y = max(self._clip[1], int(math.floor(min(p[1] for p in points))))
        max_y = min(
            self._clip[3] - 1, int(math.ceil(max(p[1] for p in points)))
        )
        count = len(points)
        for y in range(min_y, max_y + 1):
            yc = y + 0.5
            crosses: list[float] = []
            for i in range(count):
                x1, y1 = points[i]
                x2, y2 = points[(i + 1) % count]
                if (y1 <= yc < y2) or (y2 <= yc < y1):
                    t = (yc - y1) / (y2 - y1)
                    crosses.append(x1 + t * (x2 - x1))
            crosses.sort()
            for i in range(0, len(crosses) - 1, 2):
                start = max(0, int(math.ceil(crosses[i] - 0.5)))
                end = min(self.width - 1, int(math.floor(crosses[i + 1] - 0.5)))
                if start <= end:
                    self.fill_rect(start, y, end - start + 1, 1, color)

    def text_width(self, text: str, font: str = "normal", tracking: int = 0) -> int:
        if not text:
            return 0
        width = get_font(font).text_width(text)
        if tracking:
            width += tracking * (len(text) - 1)
        return width

    def draw_text(
        self,
        x: int,
        y: int,
        text: str,
        color: Color,
        font: str = "normal",
        tracking: int = 0,
    ) -> int:
        f = get_font(font)
        pen = x
        width = self.width
        height = self.height
        buf = self.buffer
        clx0, cly0, clx1, cly1 = self._clip
        r, g, b = color
        table = self._text_blend_cache.get(color)
        if table is None:
            table = [
                (r * alpha, g * alpha, b * alpha, 255 - alpha)
                for alpha in range(256)
            ]
            self._text_blend_cache[color] = table
        for ch in text:
            glyph = f.glyph(ch)
            ox = pen + glyph.xoff
            oy = y + glyph.yoff
            if ox >= clx0 and oy >= cly0 and ox + glyph.width <= clx1 and oy + glyph.height <= cly1:
                base = (oy * width + ox) * 3
                solid, soft = glyph.layers(width)
                for offset in solid:
                    idx = base + offset
                    buf[idx] = r
                    buf[idx + 1] = g
                    buf[idx + 2] = b
                for offset, alpha in soft:
                    ra, ga, ba, inv = table[alpha]
                    idx = base + offset
                    buf[idx] = (ra + buf[idx] * inv) // 255
                    buf[idx + 1] = (ga + buf[idx + 1] * inv) // 255
                    buf[idx + 2] = (ba + buf[idx + 2] * inv) // 255
            else:
                for px, py, alpha in glyph.pixels:
                    gx = ox + px
                    gy = oy + py
                    if gx < clx0 or gy < cly0 or gx >= clx1 or gy >= cly1:
                        continue
                    if gx < 0 or gy < 0 or gx >= width or gy >= height:
                        continue
                    idx = (gy * width + gx) * 3
                    if alpha >= 255:
                        buf[idx] = r
                        buf[idx + 1] = g
                        buf[idx + 2] = b
                    elif alpha:
                        inv = 255 - alpha
                        buf[idx] = (r * alpha + buf[idx] * inv) // 255
                        buf[idx + 1] = (g * alpha + buf[idx + 1] * inv) // 255
                        buf[idx + 2] = (b * alpha + buf[idx + 2] * inv) // 255
            pen += glyph.advance + tracking
        return pen - x - (tracking if text and tracking else 0)

    def draw_triangle(
        self, cx: int, cy: int, size: int, direction: str, color: Color
    ) -> None:
        half = max(1, size // 2)
        for i in range(size):
            if direction == "up":
                w = i + 1
                self.fill_rect(cx - w, cy - half + i, 2 * w, 1, color)
            elif direction == "down":
                w = size - i
                self.fill_rect(cx - w, cy - half + i, 2 * w, 1, color)
            elif direction == "left":
                h = i + 1
                self.fill_rect(cx - half + i, cy - h, 1, 2 * h, color)
            elif direction == "right":
                h = size - i
                self.fill_rect(cx - half + i, cy - h, 1, 2 * h, color)

    def save_ppm(self, path: str) -> None:
        header = f"P6\n{self.width} {self.height}\n255\n".encode("ascii")
        with open(path, "wb") as fh:
            fh.write(header)
            fh.write(self.buffer)
