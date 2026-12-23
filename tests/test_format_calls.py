"""Tests that UI and application call sites use the localized formatters."""

from __future__ import annotations

import importlib
import io
import os
import re
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

Console = importlib.import_module("rich.console").Console

from core.app import _print_tool_result
from core.models import DownloadProgress
from i18n import SUPPORTED_LANGUAGES, Translator, load_catalog
from i18n.format import (
    format_date,
    format_duration,
    format_mb,
    format_percent,
    format_size,
    format_speed,
)
from ui.canvas import Canvas
from ui.options import ConfirmationDetails
from ui.sdl_ui import SdlUI
from ui.sdl_views import render_ui
from ui.terminal_ui import TerminalUI
from utils.text import format_mb_for, format_size_for, human_size


@pytest.fixture
def utc_timezone():
    previous = os.environ.get("TZ")
    os.environ["TZ"] = "UTC"
    if hasattr(time, "tzset"):
        time.tzset()
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = previous
        if hasattr(time, "tzset"):
            time.tzset()


class RecordingCanvas(Canvas):
    def __init__(self, width: int, height: int) -> None:
        super().__init__(width, height)
        self.texts: list[str] = []

    def draw_text(self, x, y, text, color, font="normal", tracking=0):
        self.texts.append(str(text))
        return super().draw_text(x, y, text, color, font, tracking)


class DummyBackend:
    def present(self, canvas: Canvas) -> None:
        return None

    def poll_events(self, timeout_ms: int = 0) -> list[str]:
        return []

    def close(self) -> None:
        return None


class CaptureUI:
    def __init__(self) -> None:
        self.messages: list[str] = []

    def print_transcript(self, text: Any) -> None:
        self.messages.append(str(text))


def _norm(text: str) -> str:
    return " ".join(text.split())


def _make_cfg(*, large_file_mb: int = 256) -> Any:
    return SimpleNamespace(
        ui=SimpleNamespace(
            language="en",
            max_results=6,
            large_file_mb=large_file_mb,
            color="auto",
        ),
        input=SimpleNamespace(predictor=False, max_suggestions=4),
        paths=SimpleNamespace(
            roms_root="/roms",
            state_dir="/state",
        ),
    )


def _make_terminal(lang: str) -> tuple[TerminalUI, Console]:
    translator = Translator(lang)
    console = Console(
        file=io.StringIO(),
        force_terminal=False,
        width=100,
        height=30,
        record=True,
    )
    ui = TerminalUI(
        console,
        translator,
        _make_cfg(),
        keywords={},
        commands=[],
        input_enabled=False,
    )
    return ui, console


def _make_sdl(lang: str) -> tuple[SdlUI, Translator]:
    translator = Translator(lang)
    ui = SdlUI(
        translator,
        _make_cfg(),
        keywords={},
        commands=[],
        backend=DummyBackend(),
        clock=lambda: 10.0,
    )
    ui.canvas = RecordingCanvas(ui.width, ui.height)
    return ui, translator


def test_human_size_and_translator_helpers_delegate_to_format_size() -> None:
    assert human_size(1536, "es") == "1,5 KiB"
    assert human_size(1536, "fr", units={"kib": "Kio"}) == "1,5 Kio"
    assert human_size(1024) == "1.0 KiB"
    assert human_size(None) == "?"
    assert format_size_for(Translator("es"), 1536) == "1,5 KiB"
    assert format_mb_for(Translator("de"), 2048) == "2.048 MB"


def test_history_entry_uses_localized_date_and_size(utc_timezone) -> None:
    timestamp = "2024-03-05T15:07:00Z"
    records = [
        {
            "title": "Game",
            "system": "snes",
            "size_bytes": 1536,
            "timestamp": timestamp,
            "path": "/roms/snes/game.sfc",
        }
    ]
    for lang in ("en", "es"):
        translator = Translator(lang)
        expected_date = format_date(timestamp, lang)
        expected_size = format_size(1536, lang, units=translator.units())

        ui, console = _make_terminal(lang)
        ui.show_history(records)
        output = _norm(console.export_text())
        assert _norm(expected_date) in output
        assert expected_size in output
        assert timestamp not in output

        sdl, _translator = _make_sdl(lang)
        sdl.show_history(records)
        assert sdl.history_active is True
        sdl.canvas.texts.clear()
        render_ui(sdl.canvas, sdl, now=10.0)
        rows = _norm("\n".join(sdl.canvas.texts))
        assert _norm(expected_date) in rows
        assert expected_size in rows
        assert timestamp not in rows


def test_space_summary_and_insufficient_use_localized_sizes() -> None:
    space = {
        "free_bytes": 1536,
        "required_bytes": 2 * 1024 * 1024,
        "reserve_bytes": 1024,
        "missing_bytes": 1536,
        "ok": False,
        "paths": [
            {
                "label": "roms",
                "path": "/roms",
                "free_bytes": 1536,
                "required_bytes": 2 * 1024 * 1024,
                "missing_bytes": 1536,
                "ok": False,
            }
        ],
    }
    for lang in ("en", "es"):
        translator = Translator(lang)
        units = translator.units()
        summary = translator.t(
            "space.summary",
            free=format_size(1536, lang, units=units),
            required=format_size(2 * 1024 * 1024, lang, units=units),
            reserve=format_size(1024, lang, units=units),
        )
        insufficient = translator.t(
            "space.insufficient",
            missing=format_size(1536, lang, units=units),
        )
        row = translator.t(
            "space.row",
            label="roms",
            path="/roms",
            free=format_size(1536, lang, units=units),
            required=format_size(2 * 1024 * 1024, lang, units=units),
            missing=format_size(1536, lang, units=units),
            status=translator.t("space.status_insufficient"),
        )

        ui, console = _make_terminal(lang)
        ui.show_space(space)
        output = _norm(console.export_text())
        assert _norm(summary) in output
        assert _norm(insufficient) in output
        assert _norm(row) in output

        sdl, _translator = _make_sdl(lang)
        sdl.show_space(space)
        assert sdl.info_panel is not None
        rows = _norm("\n".join(text for _style, text in sdl.info_panel["rows"]))
        assert _norm(summary) in rows
        assert _norm(insufficient) in rows
        assert _norm(row) in rows


def test_confirmation_warnings_use_localized_sizes_and_percentages() -> None:
    for lang in ("en", "es"):
        translator = Translator(lang)
        units = translator.units()
        details = ConfirmationDetails(
            title="Game",
            filename="game.zip",
            system="snes",
            size_bytes=600 * 1024 * 1024,
            disk_usage=96.1,
        )
        expected_large = translator.t(
            "warnings.large_file",
            size=format_mb(600, lang, units=units),
            limit=format_mb(256, lang, units=units),
        )
        expected_disk = translator.t(
            "warnings.disk_usage",
            percent=format_percent(96.1, lang, digits=1),
        )

        ui, _console = _make_terminal(lang)
        warnings = _norm(" | ".join(ui._confirmation_warnings(details)))
        assert _norm(expected_large) in warnings
        assert _norm(expected_disk) in warnings

        sdl, _translator = _make_sdl(lang)
        warnings = _norm(" | ".join(sdl._confirmation_warnings(details)))
        assert _norm(expected_large) in warnings
        assert _norm(expected_disk) in warnings


def test_progress_strings_use_localized_percent_size_speed_and_duration() -> None:
    progress = DownloadProgress(
        phase="downloading",
        downloaded_bytes=1536 * 1024,
        total_bytes=3 * 1024 * 1024,
        speed_bps=1536,
        eta_s=65,
    )
    for lang in ("en", "es"):
        translator = Translator(lang)
        units = translator.units()
        expected = translator.t(
            "progress.download",
            percent=format_percent(50, lang),
            downloaded=format_size(1536 * 1024, lang, units=units),
            total=format_size(3 * 1024 * 1024, lang, units=units),
            speed=format_speed(1536, lang, units=units),
            eta=translator.t(
                "progress.eta_seconds",
                eta=format_duration(65, lang),
            ),
        )

        ui, _console = _make_terminal(lang)
        assert ui._format_progress_value("busy.downloading", progress) == expected

        sdl, _translator = _make_sdl(lang)
        assert sdl._format_idle_progress(progress) == expected

        sdl.set_busy("busy.downloading", progress)
        sdl.set_disk_usage(97.2)
        render_ui(sdl.canvas, sdl, now=10.0)
        joined = _norm("\n".join(sdl.canvas.texts))
        percent_text = translator.t(
            "progress.percent",
            percent=format_percent(50, lang),
        )
        received = (
            f"{format_size(1536 * 1024, lang, units=units)} / "
            f"{format_size(3 * 1024 * 1024, lang, units=units)}"
        )
        speed_text = translator.t(
            "progress.speed",
            speed=format_speed(1536, lang, units=units),
        )
        eta_text = translator.t(
            "progress.eta_seconds",
            eta=format_duration(65, lang),
        )
        disk_text = translator.t(
            "canvas.disk",
            percent=format_percent(97.2, lang),
        )
        assert _norm(percent_text) in joined
        assert _norm(received) in joined
        assert _norm(speed_text) in joined
        assert _norm(eta_text) in joined
        assert _norm(disk_text) in joined


def test_download_success_files_picks_plural_through_tn() -> None:
    path = "/roms/snes/game.sfc"
    for lang in ("en", "es"):
        translator = Translator(lang)
        messages = {}
        for count in (1, 2):
            ui = CaptureUI()
            files = [f"{path}.{index}" for index in range(count)]
            _print_tool_result(
                ui,
                translator,
                {"status": "done", "path": path, "files": files},
            )
            expected = translator.tn(
                "download.success_files",
                count,
                count=count,
                path=path,
            )
            assert ui.messages[0] == expected
            messages[count] = expected
        assert messages[1] != messages[2]


def test_language_unknown_and_usage_list_all_six_tags() -> None:
    placeholder = re.compile(r"\{([^{}]+)\}")
    for lang in ("en", "es"):
        catalog = load_catalog(lang)
        unknown = catalog["language"]["unknown"]
        for tag in (*SUPPORTED_LANGUAGES, "auto"):
            assert tag in unknown, (lang, tag, unknown)
        assert placeholder.findall(unknown) == ["language"]
        usage = catalog["commands"]["language"]["usage"]
        for tag in (*SUPPORTED_LANGUAGES, "auto"):
            assert tag in usage, (lang, tag, usage)


def test_preview_language_value_uses_effective_config_language(
    tmp_path: Path, monkeypatch
) -> None:
    import main as main_module
    import ui.preview as preview_module

    config_path = tmp_path / "config.yaml"
    config_path.write_text('ui:\n  language: "fr"\n', encoding="utf-8")
    seen: dict[str, Any] = {}

    def fake_render(directory: Any, **kwargs: Any) -> list[str]:
        seen.update(kwargs)
        return []

    monkeypatch.setattr(preview_module, "render_preview", fake_render)
    code = main_module.main(
        [
            "--config",
            str(config_path),
            "--preview",
            str(tmp_path / "out"),
            "--no-settings",
            "--state-dir",
            str(tmp_path / "state"),
            "--roms-root",
            str(tmp_path / "roms"),
        ]
    )
    assert code == 0
    assert seen["lang"] == "fr"
    assert seen["lang_value"] == "fr"
