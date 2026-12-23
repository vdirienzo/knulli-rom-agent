"""Tests for the headless preview renderer that writes every screen to files."""

from __future__ import annotations

import zlib
from pathlib import Path
from types import SimpleNamespace
from typing import Iterator

from ui.preview import PREVIEW_SCREENS, render_preview

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
PPM_HEADER = b"P6\n640 480\n255\n"


def make_cfg():
    from core.config import AppConfig, InputConfig, PathsConfig, UIConfig

    return AppConfig(
        ui=UIConfig(
            language="en",
            max_results=6,
            large_file_mb=512,
            color="auto",
            preferred_regions=("USA", "Europe", "Japan"),
        ),
        input=InputConfig(predictor=True, max_suggestions=4),
        paths=PathsConfig(
            roms_root=Path("/userdata/roms"),
            state_dir=Path("/userdata/system/knulli-rom-agent"),
        ),
    )


def png_chunks(raw: bytes) -> Iterator[tuple[bytes, bytes]]:
    assert raw[:8] == PNG_SIGNATURE
    offset = 8
    while offset < len(raw):
        length = int.from_bytes(raw[offset : offset + 4], "big")
        tag = raw[offset + 4 : offset + 8]
        data = raw[offset + 8 : offset + 8 + length]
        crc = int.from_bytes(raw[offset + 8 + length : offset + 12 + length], "big")
        assert crc == zlib.crc32(tag + data) & 0xFFFFFFFF, tag
        yield tag, data
        offset += 12 + length


def test_render_preview_writes_ten_screens_as_ppm_and_png(tmp_path: Path) -> None:
    paths = render_preview(tmp_path, cfg=make_cfg())
    assert len(PREVIEW_SCREENS) == 10
    written = sorted(path.name for path in tmp_path.iterdir())
    assert len(written) == 20
    assert len(paths) == 20
    assert sorted(paths) == [str(path) for path in sorted(tmp_path.iterdir())]

    expected: list[str] = []
    for index, screen in enumerate(PREVIEW_SCREENS, start=1):
        expected.append(f"{index:02d}-{screen}.ppm")
        expected.append(f"{index:02d}-{screen}.png")
    assert written == sorted(expected)

    for path in sorted(tmp_path.iterdir()):
        raw = path.read_bytes()
        if path.suffix == ".ppm":
            assert raw.startswith(PPM_HEADER)
            assert len(raw) == len(PPM_HEADER) + 640 * 480 * 3
            continue
        assert raw.startswith(PNG_SIGNATURE)
        chunks = list(png_chunks(raw))
        assert chunks[0][0] == b"IHDR"
        assert chunks[0][1] == bytes([0, 0, 2, 128, 0, 0, 1, 224, 8, 2, 0, 0, 0])
        assert any(tag == b"IDAT" for tag, _data in chunks)
        assert chunks[-1][0] == b"IEND"
        assert chunks[-1][1] == b""


def test_render_preview_honors_theme_and_lang(tmp_path: Path) -> None:
    english = tmp_path / "english"
    spanish = tmp_path / "spanish"
    matrix = tmp_path / "matrix"
    render_preview(english, cfg=make_cfg(), theme="cyberpunk", lang="en")
    render_preview(spanish, cfg=make_cfg(), theme="cyberpunk", lang="es")
    render_preview(matrix, cfg=make_cfg(), theme="matrix", lang="en")

    home_english = (english / "01-home.ppm").read_bytes()
    assert home_english != (spanish / "01-home.ppm").read_bytes()
    assert home_english != (matrix / "01-home.ppm").read_bytes()
    assert (spanish / "01-home.png").read_bytes() != (matrix / "01-home.png").read_bytes()


def test_preview_controller_reports_resolved_theme_and_requested_language() -> None:
    from i18n import Translator
    from ui.preview import PreviewController
    from ui.settings_view import row_value_text
    from ui.theme import THEME_LABELS

    translator = Translator("en")
    controller = PreviewController(
        make_cfg(), translator, theme="matrix", lang_value="auto"
    )
    assert controller.get("theme") == "matrix"
    assert controller.get("language") == "auto"
    ui = SimpleNamespace(settings_controller=controller)
    assert row_value_text(ui, translator, "theme", "choice") == THEME_LABELS["matrix"]
    assert row_value_text(ui, translator, "language", "choice") == translator.t(
        "settings.language_auto"
    )
    labels = dict(controller.choices("language"))
    assert labels["auto"] == translator.t("settings.language_auto")


def test_preview_controller_formats_large_file_choices_with_locale() -> None:
    from core.settings import LARGE_FILE_CHOICES
    from i18n import SUPPORTED_LANGUAGES, Translator
    from ui.preview import PreviewController
    from utils.text import format_mb_for

    for tag in SUPPORTED_LANGUAGES:
        translator = Translator(tag)
        controller = PreviewController(make_cfg(), translator, lang_value="auto")
        assert controller.choices("large_file_mb") == [
            (value, format_mb_for(translator, value))
            for value in LARGE_FILE_CHOICES
        ], tag
    french = PreviewController(make_cfg(), Translator("fr"), lang_value="auto")
    assert dict(french.choices("large_file_mb"))[1024] == "1\u00a0024 Mo"


def test_preview_controller_rows_match_real_controller(tmp_path: Path) -> None:
    from core.settings import DEFAULT_IDLE_TIMEOUT, IDLE_TIMEOUTS
    from core.settings_controller import SettingsController
    from i18n import Translator
    from ui.preview import PreviewController

    translator = Translator("en")
    real = SettingsController(
        file_cfg=make_cfg(),
        settings_path=tmp_path / "settings.json",
        translator=translator,
        ui=SimpleNamespace(),
        cfg_sink=lambda _cfg: None,
    )
    preview = PreviewController(make_cfg(), translator)
    expected_rows = [
        ("language", "choice"),
        ("theme", "choice"),
        ("max_results", "stepper"),
        ("region", "choice"),
        ("predictor", "toggle"),
        ("dats", "toggle"),
        ("large_file_mb", "choice"),
        ("show_battery", "toggle"),
        ("show_clock", "toggle"),
        ("idle_timeout", "choice"),
        ("diagnostics", "action"),
        ("export_report", "action"),
        ("clear_history", "action"),
        ("clear_lexicon", "action"),
        ("discard_partials", "action"),
        ("restore_defaults", "action"),
    ]
    assert preview.rows() == expected_rows
    assert preview.rows() == real.rows()
    expected_idle = [
        (
            value,
            translator.t("settings.idle_never")
            if value == 0
            else translator.t("settings.idle_minutes", minutes=value // 60),
        )
        for value in IDLE_TIMEOUTS
    ]
    assert preview.choices("idle_timeout") == expected_idle
    assert preview.choices("idle_timeout") == real.choices("idle_timeout")
    assert preview.get("idle_timeout") == DEFAULT_IDLE_TIMEOUT
    assert preview.get("show_battery") is False
    assert preview.get("show_clock") is False


def test_render_preview_settings_image_uses_requested_language_value(
    tmp_path: Path,
) -> None:
    auto_dir = tmp_path / "auto"
    tag_dir = tmp_path / "tag"
    render_preview(
        auto_dir, cfg=make_cfg(), theme="matrix", lang="es", lang_value="auto"
    )
    render_preview(tag_dir, cfg=make_cfg(), theme="matrix", lang="es", lang_value="es")
    assert (auto_dir / "07-settings.ppm").read_bytes() != (
        tag_dir / "07-settings.ppm"
    ).read_bytes()


def test_render_preview_applies_stored_settings_to_cfg(
    tmp_path: Path, monkeypatch
) -> None:
    import ui.preview as preview_module

    seen = []
    original = preview_module._render_screen

    def capture(screen, *, cfg, theme, lang, lang_value, settings=None):
        seen.append((screen, cfg, theme, lang, lang_value, settings))
        return original(
            screen,
            cfg=cfg,
            theme=theme,
            lang=lang,
            lang_value=lang_value,
            settings=settings,
        )

    monkeypatch.setattr(preview_module, "_render_screen", capture)
    settings_path = tmp_path / "settings.json"
    raw = (
        b'{"version": 1, "theme": "matrix", "language": "auto", '
        b'"max_results": 3, "predictor": false}\n'
    )
    settings_path.write_bytes(raw)
    out = tmp_path / "out"
    render_preview(out, cfg=make_cfg(), settings_path=settings_path)
    assert len(seen) == len(PREVIEW_SCREENS)
    screen, cfg, theme, _lang, lang_value, loaded_settings = seen[0]
    assert screen == "home"
    assert theme == "matrix"
    assert lang_value == "auto"
    assert cfg.ui.max_results == 3
    assert cfg.input.predictor is False
    assert loaded_settings is not None
    assert loaded_settings.theme == "matrix"
    assert loaded_settings.max_results == 3
    assert loaded_settings.predictor is False
    assert settings_path.read_bytes() == raw


def test_render_preview_uses_saved_show_clock_and_chips_without_writing_state(
    tmp_path: Path,
) -> None:
    from core.settings import Settings
    from i18n import Translator
    from i18n.format import format_time
    from ui.preview import PREVIEW_TIME, PreviewController, _build_ui
    from ui.settings_view import row_value_text

    state = tmp_path / "state"
    state.mkdir()
    settings_path = state / "settings.json"
    raw = (
        b'{"version": 1, "show_battery": true, "show_clock": true, '
        b'"idle_timeout": 60}\n'
    )
    settings_path.write_bytes(raw)
    out_default = tmp_path / "default"
    out_saved = tmp_path / "saved"
    render_preview(out_default, cfg=make_cfg(), theme="matrix", lang="en")
    render_preview(
        out_saved,
        cfg=make_cfg(),
        theme="matrix",
        lang="en",
        settings_path=settings_path,
    )
    assert (out_saved / "01-home.ppm").read_bytes() != (
        out_default / "01-home.ppm"
    ).read_bytes()
    assert (out_saved / "07-settings.ppm").read_bytes() != (
        out_default / "07-settings.ppm"
    ).read_bytes()
    assert settings_path.read_bytes() == raw
    assert sorted(path.name for path in state.iterdir()) == ["settings.json"]

    translator = Translator("en")
    saved = Settings(show_battery=True, show_clock=True, idle_timeout=60)
    controller = PreviewController(make_cfg(), translator, settings=saved)
    assert controller.get("show_battery") is True
    assert controller.get("show_clock") is True
    assert controller.get("idle_timeout") == 60
    settings_ui = SimpleNamespace(settings_controller=controller)
    assert row_value_text(
        settings_ui, translator, "show_clock", "toggle"
    ) == translator.t("settings.on")

    ui = _build_ui(
        make_cfg(),
        theme="matrix",
        lang="en",
        lang_value="en",
        startup=False,
        settings=saved,
    )
    assert ui.show_battery is True
    assert ui.show_clock is True
    assert ui.idle_timeout == 60.0
    assert ui.clock_text == format_time(PREVIEW_TIME, "en")


def test_render_preview_writes_no_state(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    settings_path = state / "settings.json"
    raw = b'{"version": 1, "theme": "matrix", "language": "es"}\n'
    settings_path.write_bytes(raw)

    out = tmp_path / "out"
    render_preview(out, cfg=make_cfg(), settings_path=settings_path)
    names = sorted(path.name for path in out.iterdir())
    assert len(names) == 20
    assert all(name.endswith((".ppm", ".png")) for name in names)
    assert settings_path.read_bytes() == raw
    assert sorted(path.name for path in state.iterdir()) == ["settings.json"]

    # The settings file is read: its theme and language reach the frames.
    default = tmp_path / "default"
    render_preview(default, cfg=make_cfg())
    assert (out / "01-home.ppm").read_bytes() != (default / "01-home.ppm").read_bytes()
