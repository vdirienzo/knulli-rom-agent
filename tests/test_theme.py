"""Tests for the six color themes and the pinned default home frame."""

from __future__ import annotations

import dataclasses
import hashlib

import pytest

from i18n import Translator
from ui import theme
from ui.canvas import Canvas
from ui.sdl_views import render_ui

# The frame of the default home screen; it must not change silently.
DEFAULT_HOME_FRAME_SHA256 = (
    "95df282604f88cfb5eebe55c9b2576b0f2c0ed2ea043b261bdb64089dee18de4"
)
# The same home screen with the settings controller present (four actions).
DEFAULT_HOME_FRAME_WITH_SETTINGS_SHA256 = (
    "0f385b0457b423ab9df9a22b706b37381683284ff129b2163c8d0ce6ed13bf36"
)

COLOR_ROLES = (
    "bg",
    "bg_grid",
    "panel",
    "panel_alt",
    "panel_deep",
    "border",
    "border_hi",
    "text",
    "muted",
    "faint",
    "cyan",
    "magenta",
    "violet",
    "lime",
    "amber",
    "green",
    "red",
    "row_text",
)
ACCENT_ROLES = ("cyan", "magenta", "violet", "lime", "amber", "green", "red")
DIM_RATIOS = {
    "cyan_dim": ("cyan", 0.36),
    "magenta_dim": ("magenta", 0.34),
    "violet_dim": ("violet", 0.36),
    "lime_dim": ("lime", 0.34),
    "amber_dim": ("amber", 0.34),
    "green_dim": ("green", 0.34),
}
CYBERPUNK_PALETTE = {
    "bg": (5, 6, 15),
    "bg_grid": (12, 20, 42),
    "panel": (10, 16, 36),
    "panel_alt": (18, 28, 58),
    "panel_deep": (6, 10, 24),
    "border": (32, 51, 94),
    "border_hi": (61, 93, 154),
    "text": (232, 248, 255),
    "muted": (132, 158, 200),
    "faint": (74, 96, 142),
    "cyan": (0, 245, 255),
    "magenta": (255, 43, 214),
    "violet": (150, 110, 255),
    "lime": (198, 255, 61),
    "amber": (255, 176, 32),
    "green": (57, 255, 136),
    "red": (255, 59, 107),
    "row_text": (198, 216, 242),
}


class _HomeStub:
    """Stub UI for the default home frame.

    It exposes exactly the attributes render_ui, draw_home and draw_hints read
    on the home path: translator, home_focus, buffer, transcript,
    transcript_scroll, search_all_systems, selected_system,
    system_choice_label, busy, confirm_active, selection_active,
    system_dropdown_open, keyboard_open, info_panel, startup_stage,
    disk_usage_percent and clock.
    """

    def __init__(self) -> None:
        self.translator = Translator("en")
        self.home_focus = "query"
        self.buffer = ""
        self.transcript: list[tuple[str, str]] = []
        self.transcript_scroll = 0
        self.search_all_systems = False
        self.selected_system = None
        self.busy = False
        self.confirm_active = False
        self.selection_active = False
        self.system_dropdown_open = False
        self.keyboard_open = False
        self.info_panel = None
        self.startup_stage = None
        self.disk_usage_percent = None
        self.clock = lambda: 0.0

    def system_choice_label(self) -> str:
        # The label the home screen falls back to when the UI has no callable.
        return str(self.translator.t("canvas.home.system_auto"))


def _relative_luminance(color: tuple[int, int, int]) -> float:
    linear = []
    for value in color:
        srgb = value / 255.0
        if srgb <= 0.04045:
            linear.append(srgb / 12.92)
        else:
            linear.append(((srgb + 0.055) / 1.055) ** 2.4)
    red, green, blue = linear
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def _contrast_ratio(first: tuple[int, int, int], second: tuple[int, int, int]) -> float:
    one = _relative_luminance(first)
    other = _relative_luminance(second)
    lighter, darker = max(one, other), min(one, other)
    return (lighter + 0.05) / (darker + 0.05)


def test_six_themes_are_complete_distinct_and_named() -> None:
    assert len(theme.THEMES) == 6
    assert set(theme.THEMES) == set(theme.THEME_NAMES)
    assert theme.THEME_NAMES == (
        "cyberpunk",
        "matrix",
        "amber_crt",
        "synthwave",
        "game_boy",
        "knulli",
    )
    assert tuple(theme.THEMES) == theme.THEME_NAMES
    assert theme.DEFAULT_THEME == "cyberpunk"
    # Every role is present and bg_scan is not one of them.
    assert [field.name for field in dataclasses.fields(theme.Theme)] == list(
        COLOR_ROLES
    ) + ["name"]
    assert not hasattr(theme.Theme, "bg_scan")
    for name, palette in theme.THEMES.items():
        assert palette.name == name
        for role in COLOR_ROLES:
            color = getattr(palette, role)
            assert isinstance(color, tuple) and len(color) == 3, (name, role)
            assert all(
                isinstance(value, int)
                and not isinstance(value, bool)
                and 0 <= value <= 255
                for value in color
            ), (name, role)
    signatures = {
        tuple(getattr(palette, role) for role in COLOR_ROLES)
        for palette in theme.THEMES.values()
    }
    assert len(signatures) == 6
    assert set(theme.THEME_LABELS) == set(theme.THEMES)
    assert all(label.strip() for label in theme.THEME_LABELS.values())


def test_cyberpunk_keeps_the_previous_palette() -> None:
    assert theme.CYBERPUNK == theme.Theme(name="cyberpunk", **CYBERPUNK_PALETTE)
    assert theme.THEMES["cyberpunk"] == theme.CYBERPUNK
    assert theme.THEME == theme.CYBERPUNK


def test_default_home_frame_is_unchanged() -> None:
    canvas = Canvas(640, 480)
    render_ui(canvas, _HomeStub(), now=0.0)
    digest = hashlib.sha256(bytes(canvas.buffer)).hexdigest()
    assert digest == DEFAULT_HOME_FRAME_SHA256


def test_default_four_action_home_frame_is_unchanged() -> None:
    class _SettingsStub:
        def rows(self) -> list[tuple[str, str]]:
            return []

        def get(self, key: str) -> object:
            return None

    stub = _HomeStub()
    stub.settings_controller = _SettingsStub()
    canvas = Canvas(640, 480)
    render_ui(canvas, stub, now=0.0)
    digest = hashlib.sha256(bytes(canvas.buffer)).hexdigest()
    assert digest == DEFAULT_HOME_FRAME_WITH_SETTINGS_SHA256


def test_every_theme_meets_contrast_thresholds() -> None:
    for name, palette in theme.THEMES.items():
        assert _contrast_ratio(palette.text, palette.bg) >= 7.0, name
        assert _contrast_ratio(palette.muted, palette.bg) >= 4.5, name
        assert _contrast_ratio(palette.faint, palette.bg) >= 3.0, name
        for role in ACCENT_ROLES:
            accent = getattr(palette, role)
            assert _contrast_ratio(accent, palette.bg) >= 3.0, (name, role)
            assert _contrast_ratio(accent, palette.panel_deep) >= 3.0, (name, role)


def test_get_theme_falls_back_to_the_default() -> None:
    assert theme.get_theme("matrix") is theme.THEMES["matrix"]
    default = theme.THEMES[theme.DEFAULT_THEME]
    for unknown in ("sepia", "", None, 5):
        assert theme.get_theme(unknown) is default


def test_theme_is_frozen() -> None:
    palette = theme.THEMES["matrix"]
    with pytest.raises(dataclasses.FrozenInstanceError):
        palette.bg = (0, 0, 0)  # type: ignore[misc]
    assert palette == theme.THEMES["matrix"]
    assert hash(palette) == hash(theme.THEMES["matrix"])


def test_derived_dim_colors_keep_their_ratios() -> None:
    for name, palette in theme.THEMES.items():
        for derived, (accent, ratio) in DIM_RATIOS.items():
            expected = theme.mix(palette.bg, getattr(palette, accent), ratio)
            assert getattr(palette, derived) == expected, (name, derived)
    # The default palette keeps the exact colors the frames were built with.
    cyberpunk = theme.THEMES["cyberpunk"]
    assert cyberpunk.cyan_dim == (3, 92, 101)
    assert cyberpunk.magenta_dim == (90, 18, 82)
    assert cyberpunk.violet_dim == (57, 43, 101)
    assert cyberpunk.lime_dim == (70, 90, 30)
    assert cyberpunk.amber_dim == (90, 63, 20)
    assert cyberpunk.green_dim == (22, 90, 56)
