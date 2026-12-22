"""Headless renderer that writes every canvas screen to image files.

``render_preview`` builds an ``SdlUI`` with a null backend, so no SDL call and
no window is needed, and writes each frame as a binary P6 PPM and as a PNG.  It
reads ``settings.json`` when a path is given and never writes state.
"""

from __future__ import annotations

import json
import struct
import zlib
from pathlib import Path
from typing import Any

import i18n
from core.settings import LANGUAGE_NAMES, LARGE_FILE_CHOICES, load_settings
from i18n import Translator
from ui.canvas import Canvas
from ui.options import Option
from ui.sdl_ui import SdlUI
from ui.sdl_views import HEIGHT, WIDTH, render_ui
from ui.theme import DEFAULT_THEME, THEME_LABELS, THEME_NAMES, get_theme

PREVIEW_SCREENS: tuple[str, ...] = (
    "home",
    "keyboard",
    "selection",
    "confirmation",
    "busy",
    "help",
    "settings",
    "settings-dropdown",
    "settings-confirmation",
    "startup",
)

PREVIEW_NOW = 10.0
_PROJECT_ROOT = Path(__file__).resolve().parent.parent


class NullBackend:
    """Backend that accepts frames and never touches SDL."""

    def present(self, canvas: Canvas) -> None:
        return None

    def poll_events(self, timeout_ms: int = 0) -> list[str]:
        return []

    def start_input(self) -> None:
        return None

    def close(self) -> None:
        return None


class PreviewController:
    """Settings controller with fixed rows, used only to draw the screens."""

    def __init__(self, cfg: Any, translator: Any) -> None:
        self._cfg = cfg
        self._translator = translator
        ui_cfg = getattr(cfg, "ui", None)
        self._max_results = int(getattr(ui_cfg, "max_results", 6) or 6)
        self._large_file_mb = int(getattr(ui_cfg, "large_file_mb", 512) or 512)
        regions = tuple(getattr(ui_cfg, "preferred_regions", ()) or ("USA",))
        self._regions = tuple(str(region) for region in regions)
        self._language = str(getattr(translator, "language", "en"))

    def rows(self) -> list[tuple[str, str]]:
        return [
            ("language", "choice"),
            ("theme", "choice"),
            ("max_results", "stepper"),
            ("region", "choice"),
            ("predictor", "toggle"),
            ("dats", "toggle"),
            ("large_file_mb", "choice"),
            ("restore_defaults", "action"),
        ]

    def get(self, key: str) -> Any:
        if key == "language":
            return self._language
        if key == "theme":
            return DEFAULT_THEME
        if key == "max_results":
            return self._max_results
        if key == "region":
            return self._regions[0] if self._regions else ""
        if key == "predictor":
            return bool(getattr(getattr(self._cfg, "input", None), "predictor", True))
        if key == "dats":
            return bool(getattr(getattr(self._cfg, "search", None), "dats_enabled", True))
        if key == "large_file_mb":
            return self._large_file_mb
        return None

    def choices(self, key: str) -> list[tuple[Any, str]]:
        if key == "language":
            auto = str(self._translator.t("settings.language_auto"))
            items: list[tuple[Any, str]] = [("auto", auto)]
            for tag in i18n.SUPPORTED_LANGUAGES:
                items.append((tag, LANGUAGE_NAMES.get(tag, tag)))
            return items
        if key == "theme":
            return [(name, THEME_LABELS.get(name, name)) for name in THEME_NAMES]
        if key == "max_results":
            return [(value, str(value)) for value in range(1, 9)]
        if key == "region":
            return [(region, region) for region in self._regions]
        if key == "large_file_mb":
            return [
                (value, str(self._translator.t("settings.large_file_value", size=value)))
                for value in LARGE_FILE_CHOICES
            ]
        return []

    def set(self, key: str, value: Any) -> None:
        return None

    def perform(self, action: str) -> None:
        return None


def _commands() -> list[dict[str, Any]]:
    try:
        raw = json.loads(
            (_PROJECT_ROOT / "data" / "commands.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return []
    commands = raw.get("commands") if isinstance(raw, dict) else None
    if not isinstance(commands, list):
        return []
    return [item for item in commands if isinstance(item, dict)]


def _translator(lang: str | None) -> Translator:
    for candidate in (lang, "en"):
        if candidate is None:
            continue
        try:
            return Translator(candidate)
        except ValueError:
            continue
    return Translator("en")


def _sample_options() -> list[Option]:
    samples = (
        ("Super Mario World (USA)", "snes", "USA", 512 * 1024),
        ("Chrono Trigger (USA)", "snes", "USA", 3 * 1024 * 1024),
        ("Super Mario 64 (USA)", "n64", "USA", 8 * 1024 * 1024),
        ("Tetris (World)", "nes", "World", 24 * 1024),
        ("1943 (World)", "fbneo", "World", 256 * 1024),
    )
    return [
        Option(
            index=position,
            title=title,
            system=system,
            region=region,
            size_bytes=size,
            source="archive_org",
            filename=f"game-{position}.rom",
        )
        for position, (title, system, region, size) in enumerate(samples, start=1)
    ]


def _sample_confirmation() -> dict[str, Any]:
    return {
        "title": "Super Mario World (USA)",
        "filename": "Super Mario World (USA).sfc",
        "system": "snes",
        "region": "USA",
        "size_bytes": 512 * 1024,
        "source": "https://archive.org/download/item/file.sfc",
        "dest_dir": "/userdata/roms/snes",
        "space": {"free_bytes": 4 * 1024 * 1024 * 1024},
    }


def _build_ui(cfg: Any, *, theme: str, lang: str | None, startup: bool) -> SdlUI:
    translator = _translator(lang)
    ui = SdlUI(
        translator,
        cfg,
        commands=_commands(),
        backend=NullBackend(),
        clock=lambda: PREVIEW_NOW,
        startup=startup,
        settings_controller=PreviewController(cfg, translator),
    )
    ui.set_theme(theme)
    return ui


def _prepare(ui: SdlUI, screen: str) -> None:
    if screen == "keyboard":
        ui.open_keyboard()
    elif screen == "selection":
        ui.open_selection(_sample_options(), ui._t("selection.title"))
    elif screen == "confirmation":
        ui.open_confirmation(_sample_confirmation())
    elif screen == "busy":
        # Set directly: set_busy would render and present an extra frame.
        ui.busy = True
        ui.busy_activity = "busy.downloading"
        ui.busy_progress = {
            "downloaded_bytes": 5 * 1024 * 1024,
            "total_bytes": 10 * 1024 * 1024,
            "speed_bps": 1024 * 1024,
            "eta_s": 5,
        }
    elif screen == "help":
        ui.show_help()
    elif screen == "settings":
        ui.open_settings()
    elif screen == "settings-dropdown":
        ui.open_settings()
        ui.handle_action("east")
    elif screen == "settings-confirmation":
        ui.open_settings()
        for _ in range(max(0, len(ui.settings_rows) - 1)):
            ui.handle_action("down")
        ui.handle_action("east")


def _render_screen(screen: str, *, cfg: Any, theme: str, lang: str | None) -> Canvas:
    ui = _build_ui(cfg, theme=theme, lang=lang, startup=screen == "startup")
    _prepare(ui, screen)
    render_ui(ui.canvas, ui, now=PREVIEW_NOW)
    return ui.canvas


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    body = tag + data
    return (
        struct.pack(">I", len(data))
        + body
        + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)
    )


def png_bytes(canvas: Canvas) -> bytes:
    """Encode the canvas as an 8-bit truecolor PNG."""
    stride = canvas.width * 3
    raw = bytearray()
    for y in range(canvas.height):
        raw.append(0)
        raw.extend(canvas.buffer[y * stride : (y + 1) * stride])
    header = struct.pack(">IIBBBBB", canvas.width, canvas.height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", header)
        + _png_chunk(b"IDAT", zlib.compress(bytes(raw), 6))
        + _png_chunk(b"IEND", b"")
    )


def _resolve(
    theme: str | None, lang: str | None, settings_path: Any
) -> tuple[str, str | None]:
    stored_theme: str | None = None
    stored_lang: str | None = None
    if settings_path is not None:
        # read_only keeps a damaged file in place: the preview writes nothing.
        settings, _warnings = load_settings(settings_path, read_only=True)
        stored_theme = settings.theme
        stored_lang = settings.language
    name = theme or stored_theme or DEFAULT_THEME
    return get_theme(name).name, (lang or stored_lang)


def render_preview(
    directory: Any,
    *,
    cfg: Any,
    theme: str | None = None,
    lang: str | None = None,
    settings_path: Any = None,
) -> list[str]:
    """Render every screen into ``directory`` and return the written paths."""
    target = Path(directory)
    target.mkdir(parents=True, exist_ok=True)
    resolved_theme, resolved_lang = _resolve(theme, lang, settings_path)
    written: list[str] = []
    for index, screen in enumerate(PREVIEW_SCREENS, start=1):
        canvas = _render_screen(
            screen, cfg=cfg, theme=resolved_theme, lang=resolved_lang
        )
        stem = f"{index:02d}-{screen}"
        ppm = target / f"{stem}.ppm"
        png = target / f"{stem}.png"
        canvas.save_ppm(str(ppm))
        png.write_bytes(png_bytes(canvas))
        written.append(str(ppm))
        written.append(str(png))
    return written


__all__ = [
    "HEIGHT",
    "PREVIEW_NOW",
    "PREVIEW_SCREENS",
    "WIDTH",
    "NullBackend",
    "PreviewController",
    "png_bytes",
    "render_preview",
]
