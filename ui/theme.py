"""Cyberpunk color palette for the SDL2 canvas interface."""

from __future__ import annotations

from dataclasses import dataclass

from ui.canvas import Color


def mix(a: Color, b: Color, t: float) -> Color:
    return (
        int(a[0] * (1.0 - t) + b[0] * t),
        int(a[1] * (1.0 - t) + b[1] * t),
        int(a[2] * (1.0 - t) + b[2] * t),
    )


@dataclass(frozen=True)
class Theme:
    bg: Color
    bg_grid: Color
    panel: Color
    panel_alt: Color
    panel_deep: Color
    border: Color
    border_hi: Color
    text: Color
    muted: Color
    faint: Color
    cyan: Color
    magenta: Color
    violet: Color
    lime: Color
    amber: Color
    green: Color
    red: Color
    row_text: Color

    @property
    def cyan_dim(self) -> Color:
        return mix(self.bg, self.cyan, 0.36)

    @property
    def magenta_dim(self) -> Color:
        return mix(self.bg, self.magenta, 0.34)

    @property
    def violet_dim(self) -> Color:
        return mix(self.bg, self.violet, 0.36)

    @property
    def lime_dim(self) -> Color:
        return mix(self.bg, self.lime, 0.34)

    @property
    def amber_dim(self) -> Color:
        return mix(self.bg, self.amber, 0.34)

    @property
    def green_dim(self) -> Color:
        return mix(self.bg, self.green, 0.34)


CYBERPUNK = Theme(
    bg=(5, 6, 15),
    bg_grid=(12, 20, 42),
    panel=(10, 16, 36),
    panel_alt=(18, 28, 58),
    panel_deep=(6, 10, 24),
    border=(32, 51, 94),
    border_hi=(61, 93, 154),
    text=(232, 248, 255),
    muted=(132, 158, 200),
    faint=(74, 96, 142),
    cyan=(0, 245, 255),
    magenta=(255, 43, 214),
    violet=(150, 110, 255),
    lime=(198, 255, 61),
    amber=(255, 176, 32),
    green=(57, 255, 136),
    red=(255, 59, 107),
    row_text=(198, 216, 242),
)

THEME = CYBERPUNK
