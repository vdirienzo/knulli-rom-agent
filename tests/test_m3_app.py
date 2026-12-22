"""App wiring tests for M3 sampling, settings jobs and the input log."""

from __future__ import annotations

import json
import os
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import core.diagnostics as diagnostics_module
import main as main_module
import ui.sdl_ui as sdl_ui_module
from core.models import RomCandidate
from core.power import BatteryStatus
from core.worker import OperationResult
from i18n.format import format_time
from ui.canvas import Canvas

ROOT = Path(__file__).resolve().parent.parent


class SyncRunner:
    def __init__(self) -> None:
        self.busy = False

    def run(self, kind, work, *, on_event=None, on_tick=None, on_render=None):
        cancel = SimpleNamespace(is_set=lambda: False, wait=lambda timeout: False)

        def emit(stage, payload=None):
            if on_event is not None:
                on_event(SimpleNamespace(op_id="sync", stage=stage, payload=payload or {}))

        try:
            value = work(emit, cancel)
        except BaseException as exc:
            return OperationResult("sync", "error", error=exc)
        return OperationResult("sync", "ok", value=value)

    def cancel(self):
        return None

    def wait(self, timeout_s=None):
        return None

    def close(self, timeout_s=2.0):
        return True


class FakeProvider:
    def __init__(self, candidates=()):
        self.candidates = list(candidates)
        self.calls = []

    def search(self, query, system, region, max_results, cfg, cancel=None):
        self.calls.append((query, system, region, max_results))
        return list(self.candidates[:max_results])


class FakeClient:
    def create_message(self, *args, **kwargs):
        return {
            "role": "assistant",
            "content": [{"type": "text", "text": "Done."}],
            "stop_reason": "end_turn",
        }


class ScriptedBackend:
    """Backend whose steps can also move the fake monotonic and wall clocks."""

    def __init__(
        self,
        steps,
        *,
        now: list[float] | None = None,
        wall: list[datetime] | None = None,
        pause_for_job: bool = False,
    ) -> None:
        self.steps = deque(steps)
        self.now = now
        self.wall = wall
        self.pause_for_job = pause_for_job
        self.presented = 0
        self.closed = False

    def present(self, canvas: Canvas) -> None:
        self.presented += 1

    def poll_events(self, timeout_ms: int = 0) -> list[str]:
        if self.pause_for_job and any(
            thread.name == "knulli-settings-job" and thread.is_alive()
            for thread in threading.enumerate()
        ):
            time.sleep(0.001)
            return []
        if not self.steps:
            raise AssertionError("scripted backend ran out of actions")
        step = self.steps.popleft()
        if isinstance(step, tuple):
            action, now_value, wall_value = step
            if self.now is not None:
                self.now[0] = now_value
            if self.wall is not None:
                self.wall[0] = wall_value
            return [] if action is None else [action]
        return [step]

    def close(self) -> None:
        self.closed = True


def _install_sdl(monkeypatch, *backends):
    instances: list[Any] = []
    battery_sets: list[Any] = []
    battery_dirty: list[tuple[bool, bool]] = []
    clock_sets: list[str] = []
    shown: list[list[Any]] = []
    statuses: list[tuple[str, str, dict[str, Any]]] = []
    real_ui = sdl_ui_module.SdlUI

    class PatchedSdlUI(real_ui):
        def __init__(self, *args, **kwargs):
            kwargs["backend"] = backends[len(instances)]
            super().__init__(*args, **kwargs)
            instances.append(self)

        def set_battery(self, status: Any) -> None:
            before = bool(getattr(self, "_dirty", False))
            battery_sets.append(status)
            outcome = super().set_battery(status)
            battery_dirty.append((before, bool(getattr(self, "_dirty", False))))
            return outcome

        def set_clock_text(self, text: str) -> None:
            clock_sets.append(text)
            return super().set_clock_text(text)

        def show_diagnostics(self, rows: Any) -> None:
            shown.append(list(rows))
            return super().show_diagnostics(rows)

        def _set_settings_status(self, key: str, kind: str, **params: Any) -> None:
            statuses.append((str(key), str(kind), dict(params)))
            return super()._set_settings_status(key, kind, **params)

    monkeypatch.setattr(sdl_ui_module, "SdlUI", PatchedSdlUI)
    return SimpleNamespace(
        instances=instances,
        battery_sets=battery_sets,
        battery_dirty=battery_dirty,
        clock_sets=clock_sets,
        shown=shown,
        statuses=statuses,
    )


def _sdl_args(tmp_path: Path, *extra: str) -> list[str]:
    return [
        "--lang",
        "en",
        "--ui",
        "sdl",
        "--roms-root",
        str(tmp_path / "roms"),
        "--state-dir",
        str(tmp_path / "state"),
        *extra,
    ]


def _deps(**overrides: Any) -> dict[str, Any]:
    deps: dict[str, Any] = {
        "client": FakeClient(),
        "search_provider": FakeProvider(),
        "runner": SyncRunner(),
        "net_probe": lambda url, timeout=4: True,
    }
    deps.update(overrides)
    return deps


def _open_settings_actions(extra: list[str]) -> list[str]:
    return [
        "down",
        "down",
        "right",
        "right",
        "right",
        "east",
        *extra,
    ]


def _settings_row_actions(row_index: int, action: str) -> list[str]:
    return _open_settings_actions(["down"] * row_index + [action])


def test_initial_settings_apply_theme_chips_and_idle_timeout(
    tmp_path: Path, monkeypatch
) -> None:
    state = tmp_path / "state"
    state.mkdir()
    (state / "settings.json").write_text(
        json.dumps(
            {
                "version": 1,
                "theme": "matrix",
                "show_battery": True,
                "show_clock": True,
                "idle_timeout": 60,
            }
        ),
        encoding="utf-8",
    )
    status = BatteryStatus(capacity=77, charging=True, status="Charging")
    battery_calls: list[Any] = []
    wall = datetime(2026, 12, 22, 9, 5)

    def battery_reader() -> BatteryStatus:
        battery_calls.append(True)
        return status

    backend = ScriptedBackend(["quit"])
    records = _install_sdl(monkeypatch, backend)
    deps = _deps(battery_reader=battery_reader, wall_clock=lambda: wall)
    code = main_module.main(_sdl_args(tmp_path), deps=deps)
    assert code == 0
    ui = records.instances[0]
    assert ui.theme_name == "matrix"
    assert ui.show_battery is True
    assert ui.show_clock is True
    assert ui.idle_timeout == 60.0
    assert battery_calls == [True]
    assert records.battery_sets == [status]
    assert records.clock_sets == [format_time(wall, "en")]


def test_tick_callback_samples_battery_every_thirty_seconds_and_clock_on_minute(
    tmp_path: Path, monkeypatch
) -> None:
    now = [0.0]
    wall = [datetime(2026, 12, 22, 11, 59)]
    earlier_wall = wall[0]
    noon = datetime(2026, 12, 22, 12, 0)
    later = datetime(2026, 12, 22, 12, 1)
    status = BatteryStatus(capacity=80, charging=False, status="Discharging")
    battery_calls: list[Any] = []

    def battery_reader() -> BatteryStatus:
        battery_calls.append(True)
        return status

    steps: list[Any] = [
        ("down", 0.0, earlier_wall),
        ("down", 0.0, earlier_wall),
        ("right", 0.0, earlier_wall),
        ("right", 0.0, earlier_wall),
        ("right", 0.0, earlier_wall),
        ("east", 1000.0, noon),
    ]
    steps.extend(("down", 1000.0, noon) for _ in range(7))
    steps.extend(
        [
            ("right", 1000.0, noon),
            ("down", 1000.5, noon),
            ("right", 1001.0, noon),
            (None, 1010.0, noon),
            (None, 1030.0, later),
            (None, 1059.9, later),
            ("quit", 1059.95, later),
        ]
    )
    backend = ScriptedBackend(steps, now=now, wall=wall)
    records = _install_sdl(monkeypatch, backend)
    deps = _deps(
        battery_reader=battery_reader,
        wall_clock=lambda: wall[0],
        clock=lambda: now[0],
    )
    code = main_module.main(_sdl_args(tmp_path, "--dry-run"), deps=deps)
    assert code == 0
    ui = records.instances[0]
    assert ui.show_battery is True
    assert ui.show_clock is True
    assert battery_calls == [True, True]
    assert records.battery_sets == [status, status]
    assert records.clock_sets == [
        format_time(noon, "en"),
        format_time(later, "en"),
    ]
    assert ui.battery == status
    assert ui.clock_text == format_time(later, "en")


def test_idle_timeout_during_confirmation_in_selection_flow_exits(
    tmp_path: Path, monkeypatch
) -> None:
    state = tmp_path / "state"
    state.mkdir()
    (state / "settings.json").write_text(
        json.dumps({"version": 1, "idle_timeout": 60}), encoding="utf-8"
    )
    candidate = RomCandidate(
        identifier="item-1943",
        system="fbneo",
        title="1943 (World)",
        filename="1943.zip",
        url="https://archive.org/download/item-1943/1943.zip",
        size_bytes=1024,
        region="World",
        regions=["World"],
        revision=None,
        disc=None,
        provider="archive_org",
        ia_source="original",
        md5=None,
        sha1=None,
        downloads=10,
        is_archive=False,
        is_bundle=False,
        format="zip",
        score=1.0,
    )
    provider = FakeProvider([candidate])
    now = [0.0]
    steps: list[Any] = (
        [f"char:{char}" for char in "1943"]
        + ["start", "east", (None, 100.0, None)]
    )
    backend = ScriptedBackend(steps, now=now)
    records = _install_sdl(monkeypatch, backend)
    deps = _deps(
        search_provider=provider,
        clock=lambda: now[0],
    )
    code = main_module.main(_sdl_args(tmp_path, "--dry-run"), deps=deps)
    assert code == 0
    ui = records.instances[0]
    assert ui._quit_requested is True
    assert ui.confirm_active is False
    assert ui.selection_active is False
    assert provider.calls and provider.calls[0][0] == "1943"
    assert not backend.steps
    assert not [
        text
        for kind, text in ui.transcript
        if kind == "agent" and "Dry run:" in text
    ]


def test_diagnostics_row_shows_rows_from_runner(tmp_path: Path, monkeypatch) -> None:
    state = tmp_path / "state"
    state.mkdir()
    (state / "settings.json").write_text('{"version": 1}\n', encoding="utf-8")
    rows = [
        ("ok", "Python version", "3.12"),
        ("warn", "Battery", "not available"),
    ]
    calls: list[tuple[Any, Any, dict[str, Any]]] = []

    def fake_run(cfg, translator, **kwargs):
        calls.append((cfg, translator, kwargs))
        return list(rows)

    monkeypatch.setattr(diagnostics_module, "run_diagnostics", fake_run)
    probe = lambda url, timeout=4: True
    battery_reader = lambda: BatteryStatus(66, True, "Charging")
    actions = _settings_row_actions(10, "east") + ["quit"]
    backend = ScriptedBackend(actions, pause_for_job=True)
    records = _install_sdl(monkeypatch, backend)
    deps = _deps(net_probe=probe, battery_reader=battery_reader)
    code = main_module.main(_sdl_args(tmp_path), deps=deps)
    assert code == 0
    assert records.shown == [rows]
    assert len(calls) == 1
    _cfg, _translator, kwargs = calls[0]
    assert kwargs["env"] is os.environ
    assert kwargs["net_probe"] is probe
    assert kwargs["battery_reader"] is battery_reader
    assert Path(kwargs["settings_path"]) == state / "settings.json"
    assert kwargs["settings_source"] == "file"
    assert Path(kwargs["state_dir"]) == state
    assert Path(kwargs["temp_dir"]) == state / "tmp"
    assert Path(kwargs["config_path"]) == ROOT / "config.yaml"
    assert isinstance(kwargs["cancel"], threading.Event)


def test_export_report_writes_redacted_file_under_state_dir(
    tmp_path: Path, monkeypatch
) -> None:
    state = tmp_path / "state"
    settings_dir = tmp_path / "custom-settings"
    settings_dir.mkdir()
    settings_file = settings_dir / "settings.json"
    config_dir = tmp_path / "custom-config"
    config_dir.mkdir()
    config_file = config_dir / "config.yaml"
    config_file.write_text('ui:\n  language: "en"\n', encoding="utf-8")
    secret = "sk-m3-app-secret-123456789"
    monkeypatch.setenv("ANTHROPIC_API_KEY", secret)
    rows = [("warn", "Secret", f"token {secret}")]
    run_calls: list[dict[str, Any]] = []
    write_calls: list[dict[str, Any]] = []
    real_write = diagnostics_module.write_report

    def fake_run(cfg, translator, **kwargs):
        run_calls.append(
            {"cfg": cfg, "translator": translator, "kwargs": kwargs}
        )
        return list(rows)

    def spy_write(path, cfg, translator, report_rows, **kwargs):
        write_calls.append(
            {
                "path": Path(path),
                "cfg": cfg,
                "translator": translator,
                "rows": list(report_rows),
                **kwargs,
            }
        )
        return real_write(path, cfg, translator, report_rows, **kwargs)

    monkeypatch.setattr(diagnostics_module, "run_diagnostics", fake_run)
    monkeypatch.setattr(diagnostics_module, "write_report", spy_write)
    probe = lambda url, timeout=4: True
    battery_reader = lambda: BatteryStatus(50, False, "Discharging")
    actions = _settings_row_actions(11, "east") + ["quit"]
    backend = ScriptedBackend(actions, pause_for_job=True)
    records = _install_sdl(monkeypatch, backend)
    deps = {
        "search_provider": FakeProvider(),
        "runner": SyncRunner(),
        "net_probe": probe,
        "battery_reader": battery_reader,
    }
    code = main_module.main(
        _sdl_args(
            tmp_path,
            "--settings",
            str(settings_file),
            "--config",
            str(config_file),
        ),
        deps=deps,
    )
    assert code == 0
    reports = list(state.glob("diagnostics-*.txt"))
    assert len(reports) == 1
    report = reports[0]
    assert report.parent == state
    assert list(settings_dir.glob("diagnostics-*.txt")) == []
    content = report.read_text(encoding="utf-8")
    assert "token" in content
    assert secret not in content
    assert diagnostics_module.REDACTED in content
    assert len(run_calls) == 1
    run_kwargs = run_calls[0]["kwargs"]
    assert run_kwargs["env"] is os.environ
    assert run_kwargs["net_probe"] is probe
    assert run_kwargs["battery_reader"] is battery_reader
    assert Path(run_kwargs["settings_path"]) == settings_file
    assert run_kwargs["settings_source"] == "defaults"
    assert Path(run_kwargs["state_dir"]) == state
    assert Path(run_kwargs["temp_dir"]) == state / "tmp"
    assert Path(run_kwargs["config_path"]) == config_file.resolve()
    assert len(write_calls) == 1
    write_call = write_calls[0]
    assert write_call["path"] == report
    assert write_call["rows"] == rows
    assert write_call["env"] is os.environ
    assert Path(write_call["log_path"]) == state / "agent.log"
    assert write_call["secrets"] == [secret]
    assert Path(write_call["config_path"]) == config_file.resolve()
    assert any(
        key == "settings.done_report" and params.get("file") == report.name
        for key, _kind, params in records.statuses
    )


def test_export_report_in_dry_run_leaves_no_file(tmp_path: Path, monkeypatch) -> None:
    run_calls: list[Any] = []
    write_calls: list[Any] = []
    monkeypatch.setattr(
        diagnostics_module,
        "run_diagnostics",
        lambda *args, **kwargs: run_calls.append(True) or [],
    )
    monkeypatch.setattr(
        diagnostics_module,
        "write_report",
        lambda *args, **kwargs: write_calls.append(True),
    )
    actions = _settings_row_actions(11, "east") + ["quit"]
    backend = ScriptedBackend(actions)
    records = _install_sdl(monkeypatch, backend)
    code = main_module.main(_sdl_args(tmp_path, "--dry-run"), deps=_deps())
    assert code == 0
    assert list(tmp_path.rglob("diagnostics-*.txt")) == []
    assert not (tmp_path / "state").exists()
    assert run_calls == []
    assert write_calls == []
    assert any(
        key == "settings.status_read_only_action" and kind == "error"
        for key, kind, _params in records.statuses
    )


def test_export_report_cancel_returns_none_without_writing(
    tmp_path: Path, monkeypatch
) -> None:
    state = tmp_path / "state"
    state.mkdir()
    rows = [("ok", "Python version", "3.12")]
    write_calls: list[Any] = []
    cancel_events: list[threading.Event] = []

    class CancelJobBackend(ScriptedBackend):
        def __init__(self, steps):
            super().__init__(steps)
            self.cancel_sent = False

        def poll_events(self, timeout_ms: int = 0) -> list[str]:
            if not self.steps:
                job_alive = any(
                    thread.name == "knulli-settings-job" and thread.is_alive()
                    for thread in threading.enumerate()
                )
                if job_alive:
                    if not self.cancel_sent:
                        self.cancel_sent = True
                        return ["south"]
                    time.sleep(0.001)
                    return []
                return ["quit"]
            return super().poll_events(timeout_ms)

    def fake_run(cfg, translator, **kwargs):
        cancel = kwargs["cancel"]
        assert isinstance(cancel, threading.Event)
        cancel_events.append(cancel)
        assert cancel.wait(2.0) is True
        return list(rows)

    monkeypatch.setattr(diagnostics_module, "run_diagnostics", fake_run)
    monkeypatch.setattr(
        diagnostics_module,
        "write_report",
        lambda *args, **kwargs: write_calls.append(True),
    )
    actions = _settings_row_actions(11, "east")
    backend = CancelJobBackend(actions)
    records = _install_sdl(monkeypatch, backend)
    code = main_module.main(_sdl_args(tmp_path), deps=_deps())
    assert code == 0
    assert cancel_events and cancel_events[0].is_set()
    assert list(state.glob("diagnostics-*.txt")) == []
    assert write_calls == []
    assert any(
        key == "settings.report_cancelled" and kind == "ok"
        for key, kind, _params in records.statuses
    )


def test_battery_reader_none_or_error_hides_chip_without_redraw(
    tmp_path: Path, monkeypatch
) -> None:
    wall = datetime(2026, 12, 22, 9, 5)
    for case in ("none", "error"):
        root = tmp_path / case
        state = root / "state"
        state.mkdir(parents=True)
        (state / "settings.json").write_text(
            json.dumps({"version": 1, "show_battery": True}),
            encoding="utf-8",
        )
        battery_calls: list[Any] = []

        def battery_reader(case: str = case) -> Any:
            battery_calls.append(True)
            if case == "error":
                raise RuntimeError("battery unavailable")
            return None

        now = [0.0]
        steps = [
            (None, 0.0, wall),
            (None, 30.0, wall),
            ("quit", 30.0, wall),
        ]
        backend = ScriptedBackend(steps, now=now)
        with monkeypatch.context() as patch:
            records = _install_sdl(patch, backend)
            deps = _deps(
                battery_reader=battery_reader,
                wall_clock=lambda: wall,
                clock=lambda: now[0],
            )
            code = main_module.main(_sdl_args(root), deps=deps)
        assert code == 0
        ui = records.instances[0]
        assert ui.show_battery is True
        assert ui.battery is None
        assert battery_calls == [True, True]
        assert records.battery_sets == [None, None]
        assert all(not after for _before, after in records.battery_dirty)


def test_run_app_settings_wiring_tolerates_ui_without_tick_callback_or_chip_setters(
    tmp_path: Path,
) -> None:
    class NoTickUI:
        settings_open = False

        def __init__(self) -> None:
            self.transcripts: list[str] = []

        def print_transcript(self, text: Any) -> None:
            self.transcripts.append(str(text))

        def run_prompt(self) -> None:
            return None

    class TickWithoutChipSettersUI:
        settings_open = False
        show_battery = True
        show_clock = True

        def __init__(self) -> None:
            self.transcripts: list[str] = []
            self.tick_callback: Any = None
            self.ticks: list[float] = []

        def print_transcript(self, text: Any) -> None:
            self.transcripts.append(str(text))

        def set_tick_callback(self, callback: Any) -> None:
            self.tick_callback = callback

        def run_prompt(self) -> None:
            assert callable(self.tick_callback)
            for current in (0.0, 30.0):
                self.ticks.append(current)
                self.tick_callback(current)
            return None

    wall = datetime(2026, 12, 22, 9, 5)
    battery_calls: list[Any] = []

    def battery_reader() -> BatteryStatus:
        battery_calls.append(True)
        return BatteryStatus(66, True, "Charging")

    fixtures = (
        ("no_tick", NoTickUI()),
        ("tick_no_chip_setters", TickWithoutChipSettersUI()),
    )
    for name, ui_obj in fixtures:
        code = main_module.main(
            _sdl_args(tmp_path / name, "--dry-run"),
            deps=_deps(
                ui=ui_obj,
                battery_reader=battery_reader,
                wall_clock=lambda: wall,
            ),
        )
        assert code == 0
        if isinstance(ui_obj, TickWithoutChipSettersUI):
            assert ui_obj.ticks == [0.0, 30.0]
    assert battery_calls == [True, True]


def test_input_log_configures_state_file_when_enabled(tmp_path: Path, monkeypatch) -> None:
    import ui.input_log as input_log_module

    calls: list[Any] = []
    original_configure = input_log_module.configure
    monkeypatch.setenv("KNULLI_ROM_AGENT_INPUT_LOG", "1")

    def spy_configure(path: Any) -> None:
        calls.append(path)
        original_configure(path)

    monkeypatch.setattr(input_log_module, "configure", spy_configure)
    try:
        backend = ScriptedBackend(["quit"])
        _install_sdl(monkeypatch, backend)
        code = main_module.main(_sdl_args(tmp_path), deps=_deps())
        assert code == 0
        assert len(calls) == 1
        assert Path(calls[0]) == tmp_path / "state" / "input.log"
        assert (tmp_path / "state").is_dir()
    finally:
        input_log_module.configure(None)


def test_input_log_uses_stderr_without_state_dir_or_in_dry_run(
    tmp_path: Path, monkeypatch
) -> None:
    import ui.input_log as input_log_module

    calls: list[Any] = []
    original_configure = input_log_module.configure
    monkeypatch.setenv("KNULLI_ROM_AGENT_INPUT_LOG", "1")

    def spy_configure(path: Any) -> None:
        calls.append(path)
        original_configure(path)

    monkeypatch.setattr(input_log_module, "configure", spy_configure)
    try:
        dry_backend = ScriptedBackend(["quit"])
        existing_backend = ScriptedBackend(["quit"])
        _install_sdl(monkeypatch, dry_backend, existing_backend)
        code = main_module.main(
            _sdl_args(tmp_path, "--dry-run"), deps=_deps()
        )
        assert code == 0
        assert calls == [None]
        assert not (tmp_path / "state").exists()

        state = tmp_path / "state"
        state.mkdir()
        calls.clear()
        code = main_module.main(
            _sdl_args(tmp_path, "--dry-run"), deps=_deps()
        )
        assert code == 0
        assert calls == [None]
        assert list(state.iterdir()) == []
    finally:
        input_log_module.configure(None)
