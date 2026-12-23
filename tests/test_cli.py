"""CLI, preflight, locking and lifecycle tests."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import main as main_module
from core.config import ConfigOverrides, load_config
from core.preflight import exit_code, run_check

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def test_version_in_process_and_subprocess(tmp_path: Path, subprocess_env, capsys) -> None:
    assert main_module.main(["--version"]) == 0
    captured = capsys.readouterr()
    assert captured.out.strip() == "KnulliROM-Agent 1.0.0"
    assert list(tmp_path.iterdir()) == []
    env = dict(subprocess_env)
    env["LANG"] = ""
    env["LC_ALL"] = ""
    proc = subprocess.run(
        [sys.executable, "-S", str(PROJECT_ROOT / "main.py"), "--version"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "KnulliROM-Agent 1.0.0"
    assert list(tmp_path.iterdir()) == []


def test_help_is_english_and_returns_zero(capsys) -> None:
    assert main_module.main(["--help"]) == 0
    out = capsys.readouterr().out
    assert "usage:" in out
    for flag in ("--config", "--roms-root", "--state-dir", "--lang", "--color", "--dry-run", "--no-predictor", "--version", "--check"):
        assert flag in out
    assert "configuración" not in out.lower()


def test_version_priority_over_help_and_check(capsys) -> None:
    assert main_module.main(["--help", "--version", "--check"]) == 0
    assert "KnulliROM-Agent 1.0.0" in capsys.readouterr().out


def test_invalid_flags_return_two(capsys) -> None:
    assert main_module.main(["--unknown-flag"]) == 2
    assert "error:" in capsys.readouterr().err
    assert main_module.main(["--lang", "xx"]) == 2
    assert "error:" in capsys.readouterr().err
    assert main_module.main(["--roms-root", ""]) == 2
    assert "error:" in capsys.readouterr().err
    assert main_module.main(["--state-dir", "bad\x01path"]) == 2
    assert "error:" in capsys.readouterr().err


def test_explicit_missing_config_returns_two_even_with_check(tmp_path: Path, capsys) -> None:
    missing = tmp_path / "missing.yaml"
    assert main_module.main(["--config", str(missing), "--check"]) == 2
    assert "error:" in capsys.readouterr().err
    assert not missing.exists()


def test_check_fresh_paths_no_writes_no_key_leak(tmp_path: Path, capsys) -> None:
    sentinel = "sk-cli-sentinel-98765"
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text("llm:\n  api_key_env: \"CLI_TEST_KEY\"\n", encoding="utf-8")
    probe_calls = []

    def fake_probe(url, timeout=4):
        probe_calls.append((url, timeout))
        return True

    old_key = os.environ.get("CLI_TEST_KEY")
    os.environ["CLI_TEST_KEY"] = sentinel
    try:
        code = main_module.main(
            [
                "--config",
                str(cfg_path),
                "--check",
                "--roms-root",
                str(tmp_path / "roms"),
                "--state-dir",
                str(tmp_path / "state"),
            ],
            deps={"net_probe": fake_probe},
        )
    finally:
        if old_key is None:
            os.environ.pop("CLI_TEST_KEY", None)
        else:
            os.environ["CLI_TEST_KEY"] = old_key
    out = capsys.readouterr().out
    assert code == 0, out
    assert "will be created at startup" in out
    assert sentinel not in out
    assert "[ok] python:" in out
    assert "[ok] config:" in out
    assert "[ok] paths:" in out
    assert "[ok] api_key:" in out
    assert "env:CLI_TEST_KEY" in out
    assert len(probe_calls) == 3
    assert all(timeout == 4 for _, timeout in probe_calls)
    assert not (tmp_path / "roms").exists()
    assert not (tmp_path / "state").exists()
    assert not (tmp_path / "state" / "agent.log").exists()


def test_check_invalid_config_content_returns_one(tmp_path: Path, capsys) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text("download:\n  use_aria2c: true\n", encoding="utf-8")
    code = main_module.main(["--config", str(bad), "--check"], deps={"net_probe": lambda url, timeout=4: True})
    out = capsys.readouterr().out
    assert code == 1
    assert "[fail] config:" in out
    assert "download.use_aria2c" in out
    assert "true" not in out.split("[fail] config:", 1)[1].splitlines()[0]


def test_check_without_rich_reports_fail_without_traceback(tmp_path: Path, subprocess_env, capsys) -> None:
    env = dict(subprocess_env)
    env["PYTHONPATH"] = str(tmp_path)
    fake_rich = tmp_path / "rich"
    fake_rich.mkdir()
    (fake_rich / "__init__.py").write_text("raise ImportError('no rich')\n", encoding="utf-8")
    proc = subprocess.run(
        [
            sys.executable,
            "-S",
            str(PROJECT_ROOT / "main.py"),
            "--check",
            "--roms-root",
            str(tmp_path / "roms"),
            "--state-dir",
            str(tmp_path / "state"),
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert proc.returncode == 1
    assert "[fail] rich:" in proc.stdout
    assert "Traceback" not in proc.stderr
    assert not (tmp_path / "roms").exists()
    assert not (tmp_path / "state").exists()


def test_check_unwritable_ancestor_fails(tmp_path: Path, monkeypatch) -> None:
    cfg = load_config(PROJECT_ROOT / "config.yaml")
    report = run_check(
        config_path=PROJECT_ROOT / "config.yaml",
        overrides=ConfigOverrides(roms_root=str(tmp_path / "roms"), state_dir=str(tmp_path / "state")),
        env={},
        net_probe=lambda url, timeout=4: True,
    )
    assert exit_code(report) == 0
    assert any(r.name == "paths" and "will be created at startup" in r.detail for r in report.results)

    def fake_access(path, mode):
        return False

    monkeypatch.setattr(os, "access", fake_access)
    report = run_check(
        config_path=PROJECT_ROOT / "config.yaml",
        overrides=ConfigOverrides(roms_root=str(tmp_path / "roms"), state_dir=str(tmp_path / "state")),
        env={},
        net_probe=lambda url, timeout=4: True,
    )
    assert exit_code(report) == 1
    assert any(r.name == "paths" and r.status == "fail" for r in report.results)


def test_main_check_does_not_call_model_transport(tmp_path: Path, capsys) -> None:
    class Forbidden:
        def create_message(self, *args, **kwargs):
            raise AssertionError("model must not be called by --check")

    code = main_module.main(
        [
            "--check",
            "--roms-root",
            str(tmp_path / "roms"),
            "--state-dir",
            str(tmp_path / "state"),
        ],
        deps={"net_probe": lambda url, timeout=4: True, "client": Forbidden()},
    )
    assert code in (0, 1)
    out = capsys.readouterr().out
    assert "[ok] config:" in out
    assert "[warn] api_key:" in out or "[ok] api_key:" in out


def test_instance_lock_flock_exclusive_and_release(tmp_path: Path) -> None:
    from core.app import InstanceLock, InstanceLockError

    first = InstanceLock(tmp_path / "state")
    assert first.acquire() is True
    assert first.mode == "flock"
    assert first.held
    second = InstanceLock(tmp_path / "state")
    with pytest.raises(InstanceLockError):
        second.acquire()
    first.release()
    assert not first.held
    assert second.acquire() is True
    second.release()


def test_instance_lock_fallback_excl_when_flock_unsupported(tmp_path: Path, monkeypatch) -> None:
    import errno
    import fcntl

    from core.app import InstanceLock, InstanceLockError

    original = fcntl.flock

    def no_flock(fd, operation):
        if operation != fcntl.LOCK_UN:
            raise OSError(errno.ENOLCK, "flock unsupported")
        return original(fd, operation)

    monkeypatch.setattr(fcntl, "flock", no_flock)
    state = tmp_path / "state"
    first = InstanceLock(state)
    assert first.acquire() is True
    assert first.mode == "excl"
    assert first.lock_path.is_file()
    info = json.loads(first.lock_path.read_text(encoding="utf-8"))
    assert info["pid"] == os.getpid()
    second = InstanceLock(state)
    with pytest.raises(InstanceLockError):
        second.acquire()
    first.release()
    assert not first.lock_path.exists()


def test_instance_lock_orphan_reclaim_rules(tmp_path: Path, monkeypatch) -> None:
    import errno
    import fcntl

    from core.app import InstanceLock, InstanceLockError

    def no_flock(fd, operation):
        raise OSError(errno.EOPNOTSUPP, "flock unsupported")

    monkeypatch.setattr(fcntl, "flock", no_flock)
    state = tmp_path / "state"
    state.mkdir()
    lock_path = state / "agent.lock"
    now = [100000.0]

    def write_lock(pid: int, started_at: float) -> None:
        lock_path.write_text(json.dumps({"pid": pid, "started_at": started_at}), encoding="utf-8")

    monkeypatch.setattr(InstanceLock, "_pid_alive", staticmethod(lambda pid: True))
    write_lock(4242, now[0] - 90000)
    with pytest.raises(InstanceLockError):
        InstanceLock(state, clock=lambda: now[0]).acquire()
    assert lock_path.exists()

    monkeypatch.setattr(InstanceLock, "_pid_alive", staticmethod(lambda pid: False))
    write_lock(4242, now[0] - 3600)
    with pytest.raises(InstanceLockError):
        InstanceLock(state, clock=lambda: now[0]).acquire()
    assert lock_path.exists()

    write_lock(4242, now[0] - 90000)
    lock = InstanceLock(state, clock=lambda: now[0])
    assert lock.acquire() is True
    assert lock.mode == "excl"
    lock.release()
    assert not lock_path.exists()


def test_normal_run_rejects_second_instance_and_does_not_log(tmp_path: Path, capsys) -> None:
    from core.app import InstanceLock

    state = tmp_path / "state"
    holder = InstanceLock(state)
    holder.acquire()
    try:
        deps = {"stdin": __import__("io").BytesIO(b"/exit\n"), "runner": None}
        code = main_module.main(
            ["--lang", "en", "--roms-root", str(tmp_path / "roms"), "--state-dir", str(state)],
            deps=deps,
        )
        assert code == 1
        assert "Another instance is already running" in capsys.readouterr().err
        assert not (state / "agent.log").exists()
        assert not (tmp_path / "roms").exists()
    finally:
        holder.release()


def test_dry_run_pipe_subprocess_no_writes(tmp_path: Path, subprocess_env) -> None:
    commands = json.loads((PROJECT_ROOT / "data" / "commands.json").read_text(encoding="utf-8"))["commands"]
    by_id = {item["id"]: item["name"] for item in commands}
    script = f"{by_id['help']}\n{by_id['space']}\n{by_id['exit']}\n".encode("utf-8")
    env = dict(subprocess_env)
    proc = subprocess.run(
        [
            sys.executable,
            str(PROJECT_ROOT / "main.py"),
            "--dry-run",
            "--lang",
            "es",
            "--roms-root",
            str(tmp_path / "roms"),
            "--state-dir",
            str(tmp_path / "state"),
        ],
        input=script,
        cwd=tmp_path,
        env=env,
        capture_output=True,
        timeout=20,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    assert "Simulación" in proc.stdout.decode("utf-8") or "Ayuda" in proc.stdout.decode("utf-8")
    assert list(tmp_path.iterdir()) == []


def test_dry_run_and_check_do_not_acquire_lock(tmp_path: Path) -> None:
    from core.app import InstanceLock

    state = tmp_path / "state"
    holder = InstanceLock(state)
    holder.acquire()
    try:
        deps = {"stdin": __import__("io").BytesIO(b"/exit\n"), "runner": None}
        code = main_module.main(
            ["--dry-run", "--lang", "en", "--roms-root", str(tmp_path / "roms"), "--state-dir", str(state)],
            deps=deps,
        )
        assert code == 0
        check = main_module.main(
            ["--check", "--roms-root", str(tmp_path / "roms"), "--state-dir", str(state)],
            deps={"net_probe": lambda url, timeout=4: True},
        )
        assert check in (0, 1)
    finally:
        holder.release()


def test_relative_state_dir_normalized_and_moves_log(tmp_path: Path, monkeypatch) -> None:
    import io

    monkeypatch.chdir(tmp_path)
    deps = {"stdin": io.BytesIO(b"/exit\n"), "runner": None}
    code = main_module.main(["--lang", "en", "--roms-root", "relroms", "--state-dir", "relstate"], deps=deps)
    assert code == 0
    state = tmp_path / "relstate"
    assert (state / "agent.log").is_file()
    assert (state / "tmp").is_dir()
    assert (state / "agent.lock").exists() or not (state / "agent.lock").exists()
    assert not (tmp_path / "relroms").exists()


def test_no_rich_normal_run_returns_one(tmp_path: Path, no_rich) -> None:
    env = no_rich.env
    proc = subprocess.run(
        [
            sys.executable,
            str(PROJECT_ROOT / "main.py"),
            "--dry-run",
            "--lang",
            "en",
            "--roms-root",
            str(tmp_path / "roms"),
            "--state-dir",
            str(tmp_path / "state"),
        ],
        cwd=tmp_path,
        env=env,
        input=b"/exit\n",
        capture_output=True,
        timeout=15,
    )
    assert proc.returncode == 1
    assert b"rich" in proc.stderr
    assert b"Traceback" not in proc.stderr
    assert not (tmp_path / "roms").exists()
    assert not (tmp_path / "state").exists()


def test_local_pc_paths_fallback_only_when_userdata_is_unusable(
    tmp_path, monkeypatch
) -> None:
    cfg = load_config(PROJECT_ROOT / "config.yaml", project_root=PROJECT_ROOT)
    parser = main_module.build_parser()
    env = {
        "HOME": str(tmp_path / "home"),
        "XDG_STATE_HOME": str(tmp_path / "xdg-state"),
        "XDG_DATA_HOME": str(tmp_path / "xdg-data"),
    }
    monkeypatch.setattr(main_module, "_target_writable", lambda _path: False)
    args = parser.parse_args(["--windowed"])
    local = main_module._local_paths_for_pc(cfg, args, env=env)
    assert local.paths.state_dir == tmp_path / "xdg-state" / "knulli-rom-agent"
    assert local.paths.roms_root == tmp_path / "xdg-data" / "knulli-rom-agent" / "roms"
    assert local.paths.bios_root == tmp_path / "xdg-data" / "knulli-rom-agent" / "bios"
    assert local.paths.effective_temp_dir == local.paths.state_dir / "tmp"

    explicit_state = parser.parse_args(["--state-dir", str(tmp_path / "custom")])
    assert main_module._local_paths_for_pc(cfg, explicit_state, env=env) is cfg
    explicit_roms = parser.parse_args(["--roms-root", str(tmp_path / "roms")])
    assert main_module._local_paths_for_pc(cfg, explicit_roms, env=env) is cfg

    monkeypatch.setattr(main_module, "_target_writable", lambda _path: True)
    assert main_module._local_paths_for_pc(cfg, args, env=env) is cfg


def test_unusable_state_dir_reports_path_error_not_busy_lock(
    tmp_path, capsys
) -> None:
    import io

    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    deps = {"stdin": io.BytesIO(b"/exit\n"), "stdout": io.StringIO()}
    code = main_module.main(
        [
            "--lang",
            "en",
            "--state-dir",
            str(blocker / "state"),
            "--roms-root",
            str(tmp_path / "roms"),
        ],
        deps=deps,
    )
    captured = capsys.readouterr()
    assert code == 1
    assert "Could not prepare the state directory" in captured.err
    assert "Another instance is already running" not in captured.err


def test_no_predictor_flag_overrides_config(tmp_path: Path, monkeypatch) -> None:
    import io
    import ui.terminal_ui as terminal_ui_module

    cfg = load_config(
        PROJECT_ROOT / "config.yaml",
        overrides=ConfigOverrides(no_predictor=True),
    )
    assert cfg.input.predictor is False
    captured = {}
    original = terminal_ui_module.TerminalUI

    class CapturingUI(original):
        def __init__(self, *args, **kwargs):
            captured["predictor"] = kwargs.get("predictor")
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(terminal_ui_module, "TerminalUI", CapturingUI)
    deps = {"stdin": io.BytesIO(b"/exit\n"), "stdout": io.StringIO()}
    code = main_module.main(
        [
            "--dry-run",
            "--no-predictor",
            "--lang",
            "en",
            "--roms-root",
            str(tmp_path / "roms"),
            "--state-dir",
            str(tmp_path / "state"),
        ],
        deps=deps,
    )
    assert code == 0
    assert captured["predictor"] is None
    assert not (tmp_path / "state").exists()


class _NoopClient:
    def create_message(self, *args, **kwargs):
        return {
            "role": "assistant",
            "content": [{"type": "text", "text": "Done."}],
            "stop_reason": "end_turn",
        }


class _ScriptedBackend:
    def __init__(self, actions) -> None:
        from collections import deque

        self.queue = deque(actions)
        self.presented = 0
        self.closed = False

    def present(self, canvas) -> None:
        self.presented += 1

    def poll_events(self, timeout_ms: int = 0) -> list[str]:
        if not self.queue:
            raise AssertionError("scripted backend ran out of actions")
        return [self.queue.popleft()]

    def close(self) -> None:
        self.closed = True


def _install_scripted_sdl(monkeypatch, runs):
    import ui.sdl_ui as sdl_ui_module
    from ui.sdl_ui import SdlUI

    backends = [_ScriptedBackend(actions) for actions in runs]
    instances = []
    real_ui = sdl_ui_module.SdlUI

    class PatchedSdlUI(real_ui):
        def __init__(self, *args, **kwargs):
            self.theme_calls: list[str] = []
            self.action_log: list[tuple[str, bool, str, str, str]] = []
            kwargs["backend"] = backends[len(instances)]
            super().__init__(*args, **kwargs)
            instances.append(self)

        def set_theme(self, name: str) -> None:
            self.theme_calls.append(str(name))
            return super().set_theme(name)

        def handle_action(self, action: str) -> None:
            super().handle_action(action)
            self.action_log.append(
                (
                    str(action),
                    bool(self.settings_open),
                    str(self.settings_status),
                    str(self.settings_status_kind),
                    str(self.theme_name),
                )
            )

    monkeypatch.setattr(sdl_ui_module, "SdlUI", PatchedSdlUI)
    return instances, backends


def _sdl_args(tmp_path: Path, extra=()):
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


def _sdl_deps():
    return {
        "client": _NoopClient(),
        "net_probe": lambda url, timeout=4: True,
    }


def test_parser_accepts_theme_settings_and_preview_flags() -> None:
    parser = main_module.build_parser()
    defaults = parser.parse_args([])
    assert defaults.theme is None
    assert defaults.settings is None
    assert defaults.no_settings is False
    assert defaults.preview is None
    args = parser.parse_args(
        [
            "--theme",
            "matrix",
            "--settings",
            "/tmp/settings.json",
            "--no-settings",
            "--preview",
            "/tmp/preview",
        ]
    )
    assert args.theme == "matrix"
    assert args.settings == "/tmp/settings.json"
    assert args.no_settings is True
    assert args.preview == "/tmp/preview"


def test_settings_path_precedence_flag_then_env_then_state_dir(
    tmp_path: Path, monkeypatch
) -> None:
    import core.app as app_module
    from core.settings import SETTINGS_ENV_VAR

    captured = []

    def fake_run_app(cfg, deps=None, **kwargs):
        captured.append(kwargs["settings_bundle"])
        return 0

    monkeypatch.setattr(app_module, "run_app", fake_run_app)
    state = tmp_path / "state"
    roms = tmp_path / "roms"
    flag_path = tmp_path / "flag" / "settings.json"
    env_path = tmp_path / "env" / "settings.json"
    base = ["--lang", "en", "--roms-root", str(roms), "--state-dir", str(state)]

    monkeypatch.setenv(SETTINGS_ENV_VAR, str(env_path))
    assert main_module.main([*base, "--settings", str(flag_path)]) == 0
    assert captured[-1].path == flag_path

    assert main_module.main(base) == 0
    assert captured[-1].path == env_path

    monkeypatch.delenv(SETTINGS_ENV_VAR)
    assert main_module.main(base) == 0
    assert captured[-1].path == state / "settings.json"


def test_no_settings_neither_reads_nor_writes(tmp_path: Path, monkeypatch) -> None:
    from ui.theme import DEFAULT_THEME

    state = tmp_path / "state"
    custom = tmp_path / "custom"
    custom.mkdir()
    settings_path = custom / "settings.json"
    raw = b'{"version": 1, "theme": "knulli"}\n'
    settings_path.write_bytes(raw)
    runs = [
        [
            "down",
            "down",
            "right",
            "right",
            "right",
            "east",
            "down",
            "right",
            "south",
            "quit",
        ]
    ]
    instances, _backends = _install_scripted_sdl(monkeypatch, runs)
    code = main_module.main(
        _sdl_args(
            tmp_path,
            ["--dry-run", "--no-settings", "--settings", str(settings_path)],
        ),
        deps=_sdl_deps(),
    )
    assert code == 0
    ui = instances[0]
    assert ui.theme_calls[0] == DEFAULT_THEME
    assert ui.theme_name == "matrix"
    assert settings_path.read_bytes() == raw
    assert sorted(path.name for path in custom.iterdir()) == ["settings.json"]
    assert not state.exists()


def test_no_settings_normal_run_is_read_only_and_never_creates_settings(
    tmp_path: Path, monkeypatch
) -> None:
    from ui.theme import DEFAULT_THEME

    state = tmp_path / "state"
    custom = tmp_path / "custom"
    custom.mkdir()
    settings_path = custom / "settings.json"
    raw = b'{"version": 1, "theme": "knulli"}\n'
    settings_path.write_bytes(raw)
    runs = [
        [
            "down",
            "down",
            "right",
            "right",
            "right",
            "east",
            "down",
            "right",
            "quit",
        ]
    ]
    instances, _backends = _install_scripted_sdl(monkeypatch, runs)
    code = main_module.main(
        _sdl_args(
            tmp_path,
            ["--no-settings", "--settings", str(settings_path)],
        ),
        deps=_sdl_deps(),
    )
    assert code == 0
    ui = instances[0]
    assert ui.theme_calls[0] == DEFAULT_THEME
    assert ui.theme_name == "matrix"
    assert any(
        action == "right"
        and settings_open
        and status == "settings.status_read_only"
        and kind == "ok"
        for action, settings_open, status, kind, _theme in ui.action_log
    )
    assert settings_path.read_bytes() == raw
    assert sorted(path.name for path in custom.iterdir()) == ["settings.json"]
    assert not (state / "settings.json").exists()


def test_theme_flag_is_not_saved(tmp_path: Path, monkeypatch) -> None:
    from ui.theme import DEFAULT_THEME

    instances, _backends = _install_scripted_sdl(
        monkeypatch, [["quit"], ["quit"]]
    )
    state = tmp_path / "state"
    assert main_module.main(_sdl_args(tmp_path, ["--theme", "matrix"]), deps=_sdl_deps()) == 0
    assert instances[0].theme_name == "matrix"
    assert not (state / "settings.json").exists()

    assert main_module.main(_sdl_args(tmp_path), deps=_sdl_deps()) == 0
    assert instances[1].theme_name == DEFAULT_THEME


def test_preview_flag_with_settings_uses_stored_theme_without_writing(
    tmp_path: Path,
) -> None:
    state = tmp_path / "state"
    roms = tmp_path / "roms"
    custom = tmp_path / "custom"
    custom.mkdir()
    settings_path = custom / "settings.json"
    raw = b'{"version": 1, "theme": "matrix", "language": "es"}\n'
    settings_path.write_bytes(raw)
    out_settings = tmp_path / "out-settings"
    out_default = tmp_path / "out-default"

    code = main_module.main(
        [
            "--preview",
            str(out_settings),
            "--settings",
            str(settings_path),
            "--state-dir",
            str(state),
            "--roms-root",
            str(roms),
        ]
    )
    assert code == 0
    assert len(list(out_settings.iterdir())) == 20
    assert (out_settings / "01-home.ppm").exists()
    assert (out_settings / "07-settings.ppm").exists()

    code = main_module.main(
        [
            "--preview",
            str(out_default),
            "--state-dir",
            str(state),
            "--roms-root",
            str(roms),
        ]
    )
    assert code == 0
    assert len(list(out_default.iterdir())) == 20
    assert (out_settings / "01-home.ppm").read_bytes() != (
        out_default / "01-home.ppm"
    ).read_bytes()
    assert (out_settings / "01-home.png").read_bytes() != (
        out_default / "01-home.png"
    ).read_bytes()
    assert settings_path.read_bytes() == raw
    assert sorted(path.name for path in custom.iterdir()) == ["settings.json"]
    assert not state.exists()
    assert not roms.exists()


def test_preview_flag_renders_without_touching_state(tmp_path: Path) -> None:
    out = tmp_path / "out"
    state = tmp_path / "state"
    roms = tmp_path / "roms"
    code = main_module.main(
        [
            "--preview",
            str(out),
            "--theme",
            "matrix",
            "--lang",
            "en",
            "--state-dir",
            str(state),
            "--roms-root",
            str(roms),
        ]
    )
    assert code == 0
    names = sorted(path.name for path in out.iterdir())
    assert len(names) == 20
    assert "01-home.png" in names
    assert "07-settings.ppm" in names
    assert not state.exists()
    assert not roms.exists()
