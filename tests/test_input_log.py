"""Tests for the opt-in SDL input diagnostic log."""

from __future__ import annotations

import ctypes
from types import SimpleNamespace

import pytest

import ui.input_log as input_log
import ui.sdl as sdl_module
from ui.sdl_ui import SdlUI


@pytest.fixture(autouse=True)
def _reset_input_log(monkeypatch):
    monkeypatch.delenv(input_log.ENV_VAR, raising=False)
    input_log.configure(None)
    yield
    input_log.configure(None)


class _SilentBackend:
    def present(self, canvas) -> None:
        return None

    def poll_events(self, timeout_ms: int = 0) -> list[str]:
        return []

    def close(self) -> None:
        return None


class _Translator:
    language = "en"

    def t(self, key: str, **kwargs) -> str:
        return key

    def units(self):
        return None


def _make_ui() -> SdlUI:
    cfg = SimpleNamespace(
        ui=SimpleNamespace(language="en", large_file_mb=512),
        paths=SimpleNamespace(
            roms_root="/userdata/roms",
            state_dir="/userdata/system/knulli-rom-agent",
        ),
    )
    return SdlUI(
        _Translator(),
        cfg,
        backend=_SilentBackend(),
        startup=True,
        clock=lambda: 1.0,
    )


class _FakeSdlLib:
    def __init__(self, events):
        self.events = list(events)

    def SDL_Init(self, flags: int) -> int:
        return 0

    def SDL_CreateWindow(self, *args) -> int:
        return 1

    def SDL_GetError(self) -> bytes:
        return b""

    def SDL_DestroyWindow(self, window) -> None:
        return None

    def SDL_Quit(self) -> None:
        return None

    def SDL_PollEvent(self, event_ptr) -> int:
        if not self.events:
            return 0
        source = self.events.pop(0)
        target = ctypes.cast(
            event_ptr, ctypes.POINTER(sdl_module.SDL_Event)
        ).contents
        ctypes.memmove(
            ctypes.addressof(target),
            ctypes.addressof(source),
            ctypes.sizeof(sdl_module.SDL_Event),
        )
        return 1


def _key_event(sym: int, *, repeat: int = 0) -> sdl_module.SDL_Event:
    event = sdl_module.SDL_Event()
    event.type = sdl_module.SDL_KEYDOWN
    event.key.type = sdl_module.SDL_KEYDOWN
    event.key.repeat = repeat
    event.key.keysym.sym = sym
    event.key.keysym.mod = 0
    return event


def _quit_event() -> sdl_module.SDL_Event:
    event = sdl_module.SDL_Event()
    event.type = sdl_module.SDL_QUIT
    event.quit.type = sdl_module.SDL_QUIT
    return event


def test_enabled_accepts_only_truthy_values_case_insensitively(monkeypatch) -> None:
    assert input_log.ENV_VAR == "KNULLI_ROM_AGENT_INPUT_LOG"
    for value in ("1", "true", "TRUE", "Yes", " on "):
        assert input_log.enabled({input_log.ENV_VAR: value}) is True
    for value in ("", "0", "false", "no", "off", "enabled", "2"):
        assert input_log.enabled({input_log.ENV_VAR: value}) is False
    assert input_log.enabled({}) is False

    monkeypatch.setenv(input_log.ENV_VAR, "yes")
    assert input_log.enabled() is True
    monkeypatch.setenv(input_log.ENV_VAR, "off")
    assert input_log.enabled() is False
    monkeypatch.delenv(input_log.ENV_VAR)
    assert input_log.enabled() is False


def test_disabled_log_writes_nothing(tmp_path, capsys) -> None:
    path = tmp_path / "input.log"
    input_log.configure(path)
    input_log.log("should not appear")
    assert not path.exists()
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""


def test_enabled_log_appends_sanitized_lines_and_caps_length(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv(input_log.ENV_VAR, "1")
    path = tmp_path / "input.log"
    input_log.configure(path)
    input_log.log("first")
    input_log.log("bad\x00\r\n\t\x07line")
    input_log.log("a" * 250)
    input_log.log("unicode caf\u00e9")
    raw = path.read_text(encoding="utf-8")
    lines = raw.splitlines()
    assert lines[0] == "first"
    assert lines[1] == "badline"
    assert lines[2] == "a" * 200
    assert lines[3] == "unicode caf\u00e9"
    assert len(lines) == 4
    for control in ("\x00", "\r", "\t", "\x07"):
        assert control not in raw
    assert all(len(line) <= 200 for line in lines)


def test_enabled_log_writes_to_stderr_without_configured_path(
    monkeypatch, capsys
) -> None:
    monkeypatch.setenv(input_log.ENV_VAR, "on")
    input_log.configure(None)
    input_log.log("to stderr\x00")
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "to stderr\n"


def test_configured_path_unavailable_fails_silently_without_mkdir(
    tmp_path, monkeypatch, capsys
) -> None:
    monkeypatch.setenv(input_log.ENV_VAR, "1")
    missing_dir = tmp_path / "missing"
    input_log.configure(missing_dir / "input.log")
    input_log.log("line")
    assert not missing_dir.exists()

    input_log.configure(tmp_path)
    input_log.log("line")
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""


def test_handle_action_logs_action_names_and_redacts_char(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv(input_log.ENV_VAR, "1")
    path = tmp_path / "input.log"
    input_log.configure(path)
    ui = _make_ui()
    ui.handle_action("char:x")
    ui.handle_action("char:secret")
    ui.handle_action("up")
    ui.handle_action("quit")
    content = path.read_text(encoding="utf-8")
    assert content.splitlines() == [
        "action=char",
        "action=char",
        "action=up",
        "action=quit",
    ]
    assert "char:x" not in content
    assert "secret" not in content
    assert "x" not in content


def test_raw_sdl_events_log_event_type_and_action_without_characters(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv(input_log.ENV_VAR, "1")
    path = tmp_path / "input.log"
    input_log.configure(path)
    events = [
        _key_event(ord("z")),
        _key_event(ord("j"), repeat=1),
        _quit_event(),
    ]
    monkeypatch.setattr(
        sdl_module, "_load_lib", lambda: _FakeSdlLib(events)
    )
    backend = sdl_module.SdlBackend(64, 64, fullscreen=False, title="test")
    backend._input_ready = True
    try:
        actions = backend.poll_events(0)
    finally:
        backend.close()
    assert actions == ["char:z", "quit"]
    content = path.read_text(encoding="utf-8")
    lines = content.splitlines()
    assert len(lines) == 3
    assert "event=SDL_KEYDOWN" in lines[0]
    assert "type=768" in lines[0]
    assert lines[0].endswith("action=char")
    assert "action=none" in lines[1]
    assert "event=SDL_QUIT" in lines[2]
    assert "type=256" in lines[2]
    assert lines[2].endswith("action=quit")
    assert "char:z" not in content
    assert "char:j" not in content
    assert "z" not in content
    assert "j" not in content
