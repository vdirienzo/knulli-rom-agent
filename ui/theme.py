"""Color themes for the SDL2 canvas interface."""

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
    """One palette.  The role names are the same in every theme."""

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
    name: str = ""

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


THEMES: dict[str, Theme] = {
    "cyberpunk": Theme(
        name="cyberpunk",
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
    ),
    "matrix": Theme(
        name="matrix",
        bg=(0, 8, 4),
        bg_grid=(3, 22, 11),
        panel=(3, 18, 9),
        panel_alt=(7, 32, 16),
        panel_deep=(1, 11, 5),
        border=(16, 72, 36),
        border_hi=(32, 116, 60),
        text=(200, 255, 214),
        muted=(104, 190, 128),
        faint=(56, 124, 74),
        cyan=(0, 255, 102),
        magenta=(120, 255, 160),
        violet=(60, 220, 120),
        lime=(190, 255, 90),
        amber=(220, 255, 120),
        green=(0, 230, 80),
        red=(255, 96, 96),
        row_text=(172, 220, 184),
    ),
    "amber_crt": Theme(
        name="amber_crt",
        bg=(12, 7, 0),
        bg_grid=(36, 21, 2),
        panel=(26, 15, 2),
        panel_alt=(46, 27, 4),
        panel_deep=(16, 9, 1),
        border=(100, 60, 8),
        border_hi=(156, 96, 14),
        text=(255, 214, 140),
        muted=(214, 150, 60),
        faint=(140, 92, 30),
        cyan=(255, 176, 32),
        magenta=(255, 140, 20),
        violet=(230, 120, 10),
        lime=(255, 210, 90),
        amber=(255, 196, 64),
        green=(255, 224, 130),
        red=(255, 96, 64),
        row_text=(220, 185, 120),
    ),
    "synthwave": Theme(
        name="synthwave",
        bg=(16, 6, 32),
        bg_grid=(40, 16, 72),
        panel=(30, 12, 58),
        panel_alt=(48, 20, 88),
        panel_deep=(20, 8, 40),
        border=(96, 40, 160),
        border_hi=(150, 70, 220),
        text=(250, 236, 255),
        muted=(190, 150, 230),
        faint=(124, 88, 174),
        cyan=(0, 240, 255),
        magenta=(255, 60, 172),
        violet=(170, 110, 255),
        lime=(255, 190, 60),
        amber=(255, 140, 60),
        green=(80, 255, 200),
        red=(255, 80, 120),
        row_text=(217, 203, 223),
    ),
    "game_boy": Theme(
        name="game_boy",
        bg=(15, 28, 15),
        bg_grid=(27, 48, 27),
        panel=(24, 44, 24),
        panel_alt=(36, 64, 36),
        panel_deep=(18, 34, 18),
        border=(58, 98, 58),
        border_hi=(88, 136, 88),
        text=(224, 240, 176),
        muted=(156, 180, 110),
        faint=(98, 124, 70),
        cyan=(184, 208, 120),
        magenta=(140, 168, 88),
        violet=(112, 140, 70),
        lime=(224, 240, 176),
        amber=(200, 220, 140),
        green=(168, 196, 104),
        red=(200, 90, 70),
        row_text=(194, 210, 153),
    ),
    "knulli": Theme(
        name="knulli",
        bg=(18, 18, 18),
        bg_grid=(22, 34, 36),
        panel=(22, 34, 36),
        panel_alt=(54, 68, 28),
        panel_deep=(14, 22, 24),
        border=(40, 56, 60),
        border_hi=(78, 151, 209),
        text=(244, 247, 247),
        muted=(158, 176, 180),
        faint=(108, 126, 130),
        cyan=(78, 151, 209),
        magenta=(202, 202, 110),
        violet=(126, 170, 210),
        lime=(170, 184, 86),
        amber=(214, 180, 90),
        green=(140, 203, 122),
        red=(224, 108, 117),
        row_text=(220, 230, 232),
    ),
}

THEME_NAMES: tuple[str, ...] = tuple(THEMES)
DEFAULT_THEME = "cyberpunk"

# Theme names are shown as they are, in every language.
THEME_LABELS: dict[str, str] = {
    "cyberpunk": "Cyberpunk",
    "matrix": "Matrix",
    "amber_crt": "Amber CRT",
    "synthwave": "Synthwave",
    "game_boy": "Game Boy",
    "knulli": "Knulli",
}

CYBERPUNK = THEMES[DEFAULT_THEME]
THEME = CYBERPUNK


def get_theme(name: str) -> Theme:
    """Return the named theme, or the default one for an unknown name."""
    if not isinstance(name, str):
        return THEMES[DEFAULT_THEME]
    return THEMES.get(name, THEMES[DEFAULT_THEME])
