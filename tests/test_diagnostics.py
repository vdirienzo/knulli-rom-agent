"""Tests for the preflight refactor and the diagnostics module."""

from __future__ import annotations

import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from core import __version__
from core.config import (
    AppConfig,
    ConfigOverrides,
    DownloadConfig,
    LLMConfig,
    PathsConfig,
    load_config,
)
from core.preflight import evaluate_checks, run_check

PROJECT_ROOT = Path(__file__).resolve().parent.parent

CHECK_KEYS = (
    "python",
    "state_dir",
    "roms_root",
    "temp_dir",
    "space",
    "network",
    "llm_host",
    "api_key",
    "tools",
    "dicts",
    "locale",
    "battery",
    "partials",
    "settings",
    "theme",
)

DIAGNOSTICS_TEXTS = {
    "diagnostics.title": "Diagnostics",
    "diagnostics.status.ok": "OK",
    "diagnostics.status.warn": "Warning",
    "diagnostics.status.fail": "Failed",
    "diagnostics.check.python": "Python version",
    "diagnostics.check.state_dir": "State directory",
    "diagnostics.check.roms_root": "ROMs directory",
    "diagnostics.check.temp_dir": "Temporary directory",
    "diagnostics.check.space": "Free space",
    "diagnostics.check.network": "Internet Archive",
    "diagnostics.check.llm_host": "Model API host",
    "diagnostics.check.api_key": "API key",
    "diagnostics.check.tools": "External tools",
    "diagnostics.check.dicts": "Frequency dictionaries",
    "diagnostics.check.locale": "Language",
    "diagnostics.check.battery": "Battery",
    "diagnostics.check.partials": "Partial downloads",
    "diagnostics.check.settings": "Settings file",
    "diagnostics.check.theme": "Theme contrast",
    "diagnostics.detail.ok": "OK",
    "diagnostics.detail.missing": "not found",
    "diagnostics.detail.will_create": "will be created at startup",
    "diagnostics.detail.not_writable": "not writable",
    "diagnostics.detail.reachable": "reachable",
    "diagnostics.detail.unreachable": "unreachable",
    "diagnostics.detail.present": "present",
    "diagnostics.detail.absent": "absent",
    "diagnostics.detail.from_env": "from {source}",
    "diagnostics.detail.from_file": "from {source}",
    "diagnostics.detail.missing_key": "not configured",
    "diagnostics.detail.free": "{free} free of {total} ({percent})",
    "diagnostics.detail.below_reserve": "{free} free; reserve is {reserve}",
    "diagnostics.detail.partials": "{count} partial files, {size}",
    "diagnostics.detail.none": "none",
    "diagnostics.detail.language": "{language} ({source})",
    "diagnostics.detail.battery": "{percent}% {status}",
    "diagnostics.detail.battery_unknown": "not available",
    "diagnostics.detail.settings_default": "defaults",
    "diagnostics.detail.settings_file": "settings file",
    "diagnostics.detail.contrast": "{passed} of {total} pairs pass",
    "diagnostics.cancelled": "Diagnostics cancelled.",
}


class FakeTranslator:
    language = "en"

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []

    def t(self, key: str, **kwargs: object) -> str:
        self.calls.append((key, dict(kwargs)))
        template = DIAGNOSTICS_TEXTS.get(key, key)
        try:
            return template.format(**kwargs)
        except (KeyError, IndexError, ValueError):
            return template

    def units(self) -> dict[str, str]:
        return {
            "b": "B",
            "kib": "KiB",
            "mib": "MiB",
            "gib": "GiB",
            "tib": "TiB",
            "mb": "MB",
        }


def _make_cfg(tmp_path: Path, *, api_key: str = "") -> AppConfig:
    state = tmp_path / "state"
    roms = tmp_path / "roms"
    state.mkdir()
    roms.mkdir()
    (state / "tmp").mkdir()
    return AppConfig(
        llm=LLMConfig(base_url="https://api.example.test/anthropic", api_key=api_key),
        paths=PathsConfig(
            roms_root=roms,
            state_dir=state,
            temp_dir=None,
            bios_root=tmp_path / "bios",
        ),
        download=DownloadConfig(min_free_reserve_mb=0),
    )


def _battery(capacity: int = 80, charging: bool = True, status: str = "Charging"):
    return SimpleNamespace(capacity=capacity, charging=charging, status=status)


def _run(cfg: AppConfig, translator: FakeTranslator, **kwargs):
    from core.diagnostics import run_diagnostics

    defaults = {
        "env": {},
        "net_probe": lambda url, timeout=4: True,
        "battery_reader": _battery,
        "settings_path": cfg.paths.state_dir / "settings.json",
        "settings_source": "defaults",
        "state_dir": cfg.paths.state_dir,
        "temp_dir": cfg.paths.effective_temp_dir,
        "cancel": None,
    }
    defaults.update(kwargs)
    return run_diagnostics(cfg, translator, **defaults)


def test_rows_cover_all_checks_with_localized_titles(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    translator = FakeTranslator()
    rows = _run(cfg, translator)

    assert len(rows) == len(CHECK_KEYS)
    assert [title for _status, title, _detail in rows] == [
        DIAGNOSTICS_TEXTS[f"diagnostics.check.{key}"] for key in CHECK_KEYS
    ]
    for status, title, detail in rows:
        assert status in ("ok", "warn", "fail")
        assert title
        assert detail
    called_keys = {key for key, _kwargs in translator.calls}
    for key in CHECK_KEYS:
        assert f"diagnostics.check.{key}" in called_keys


def test_theme_contrast_reports_passing_pairs(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    translator = FakeTranslator()
    rows = _run(cfg, translator)
    by_title = {title: (status, detail) for status, title, detail in rows}
    status, detail = by_title[DIAGNOSTICS_TEXTS["diagnostics.check.theme"]]
    assert status == "ok"
    assert detail == "102 of 102 pairs pass"
    contrast_calls = [
        kwargs
        for key, kwargs in translator.calls
        if key == "diagnostics.detail.contrast"
    ]
    assert contrast_calls
    assert contrast_calls[-1]["passed"] == 102
    assert contrast_calls[-1]["total"] == 102


def test_battery_partials_settings_and_api_key_details(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path, api_key="sk-test-secret-value")
    translator = FakeTranslator()
    temp = cfg.paths.effective_temp_dir
    (temp / "game.sfc.part").write_bytes(b"12345")
    (temp / "game.sfc.part.meta").write_bytes(b"{}")
    (temp / "other.txt").write_bytes(b"ignored")
    settings_path = cfg.paths.state_dir / "settings.json"
    settings_path.write_text('{"version": 1}\n', encoding="utf-8")
    fake_key = "sk-test-secret-value"
    rows = _run(
        cfg,
        translator,
        env={"ANTHROPIC_API_KEY": fake_key},
        settings_path=settings_path,
        settings_source="file",
    )
    by_title = {title: (status, detail) for status, title, detail in rows}

    battery_status, battery_detail = by_title[
        DIAGNOSTICS_TEXTS["diagnostics.check.battery"]
    ]
    assert battery_status == "ok"
    assert battery_detail == "80% Charging"

    partial_status, partial_detail = by_title[
        DIAGNOSTICS_TEXTS["diagnostics.check.partials"]
    ]
    assert partial_status == "warn"
    assert partial_detail.startswith("2 partial files, ")

    settings_status, settings_detail = by_title[
        DIAGNOSTICS_TEXTS["diagnostics.check.settings"]
    ]
    assert settings_status == "ok"
    assert settings_detail == "settings file"

    key_status, key_detail = by_title[DIAGNOSTICS_TEXTS["diagnostics.check.api_key"]]
    assert key_status == "ok"
    assert "env:ANTHROPIC_API_KEY" in key_detail
    assert fake_key not in key_detail
    assert all(fake_key not in detail for _status, _title, detail in rows)


def test_battery_unknown_and_missing_paths_are_tolerated(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    translator = FakeTranslator()
    rows = _run(
        cfg,
        translator,
        battery_reader=lambda: None,
        state_dir=tmp_path / "missing-state",
        temp_dir=tmp_path / "missing-state" / "tmp",
    )
    by_title = {title: (status, detail) for status, title, detail in rows}
    battery_status, battery_detail = by_title[
        DIAGNOSTICS_TEXTS["diagnostics.check.battery"]
    ]
    assert battery_status == "warn"
    assert battery_detail == "not available"
    state_status, state_detail = by_title[
        DIAGNOSTICS_TEXTS["diagnostics.check.state_dir"]
    ]
    assert state_status == "ok"
    assert state_detail == "will be created at startup"
    partial_status, partial_detail = by_title[
        DIAGNOSTICS_TEXTS["diagnostics.check.partials"]
    ]
    assert partial_status == "ok"
    assert partial_detail == "none"


def test_cancel_set_before_start_returns_empty_list_promptly(tmp_path: Path) -> None:
    from core.diagnostics import run_diagnostics

    cfg = _make_cfg(tmp_path)
    translator = FakeTranslator()
    cancel = threading.Event()
    cancel.set()

    def forbidden_probe(url, timeout=4):
        raise AssertionError("network must not be probed after cancel")

    def forbidden_battery():
        raise AssertionError("battery must not be read after cancel")

    started = time.monotonic()
    rows = run_diagnostics(
        cfg,
        translator,
        env={},
        net_probe=forbidden_probe,
        battery_reader=forbidden_battery,
        settings_path=cfg.paths.state_dir / "settings.json",
        settings_source="defaults",
        state_dir=cfg.paths.state_dir,
        temp_dir=cfg.paths.effective_temp_dir,
        cancel=cancel,
    )
    elapsed = time.monotonic() - started
    assert rows == []
    assert elapsed < 1.0
    assert translator.calls == []


def test_cancel_mid_run_returns_rows_gathered_so_far(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    translator = FakeTranslator()
    calls = 0

    def cancel() -> bool:
        nonlocal calls
        calls += 1
        return calls > 3

    rows = _run(cfg, translator, cancel=cancel)
    assert 0 < len(rows) < len(CHECK_KEYS)
    assert len(rows) == 3


def test_write_report_redacts_planted_api_key_everywhere(tmp_path: Path) -> None:
    from core.diagnostics import write_report

    fake_key = "sk-test-secret-value"
    cfg = _make_cfg(tmp_path, api_key=fake_key)
    translator = FakeTranslator()
    rows = _run(cfg, translator, env={"ANTHROPIC_API_KEY": fake_key})
    log_path = tmp_path / "agent.log"
    log_path.write_text(
        f"first line\nrequest failed with key {fake_key}\nlast line\n",
        encoding="utf-8",
    )
    report_path = tmp_path / "report.txt"
    result = write_report(
        report_path,
        cfg,
        translator,
        rows,
        env={"ANTHROPIC_API_KEY": fake_key},
        log_path=log_path,
        secrets=[fake_key],
        now=datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc),
    )
    assert result == report_path
    text = report_path.read_text(encoding="utf-8")
    assert fake_key not in text
    assert "***REDACTED***" in text
    assert '"api_key": "***REDACTED***"' in text
    assert "last line" in text
    assert __version__ in text
    assert "2026-01-02T03:04:05Z" in text
    assert DIAGNOSTICS_TEXTS["diagnostics.check.python"] in text
    assert "80% Charging" in text


def test_write_report_redacts_config_key_without_explicit_secrets(
    tmp_path: Path,
) -> None:
    from core.diagnostics import write_report

    fake_key = "sk-test-secret-value"
    cfg = _make_cfg(tmp_path, api_key=fake_key)
    translator = FakeTranslator()
    rows = [("ok", "Title", f"detail {fake_key}")]
    report_path = tmp_path / "report.txt"
    write_report(report_path, cfg, translator, rows, env={})
    text = report_path.read_text(encoding="utf-8")
    assert fake_key not in text
    assert "***REDACTED***" in text


def test_run_diagnostics_custom_config_path_uses_adjacent_dotenv_key_source(
    tmp_path: Path,
) -> None:
    cfg = _make_cfg(tmp_path)
    translator = FakeTranslator()
    custom = tmp_path / "custom"
    custom.mkdir()
    config_path = custom / "config.yaml"
    config_path.write_text("ui:\n  language: en\n", encoding="utf-8")
    dotenv_path = custom / ".env"
    secret = "sk-adjacent-dotenv-secret"
    dotenv_path.write_text(f"ANTHROPIC_API_KEY={secret}\n", encoding="utf-8")
    os.chmod(dotenv_path, 0o600)

    rows = _run(cfg, translator, env={}, config_path=config_path)
    by_title = {title: (status, detail) for status, title, detail in rows}
    status, detail = by_title[DIAGNOSTICS_TEXTS["diagnostics.check.api_key"]]
    assert status == "warn"
    assert f"dotenv:{dotenv_path}" in detail
    assert secret not in detail


def test_write_report_redacts_env_only_key_without_config_key_or_secrets(
    tmp_path: Path,
) -> None:
    from core.diagnostics import write_report

    fake_key = "sk-env-only-secret-value"
    cfg = _make_cfg(tmp_path)
    translator = FakeTranslator()
    rows = [("ok", "Title", f"detail {fake_key}")]
    report_path = tmp_path / "report.txt"
    write_report(
        report_path,
        cfg,
        translator,
        rows,
        env={"ANTHROPIC_API_KEY": fake_key},
    )
    text = report_path.read_text(encoding="utf-8")
    assert fake_key not in text
    assert "***REDACTED***" in text


def test_write_report_tolerates_missing_log_file(tmp_path: Path) -> None:
    from core.diagnostics import write_report

    cfg = _make_cfg(tmp_path)
    translator = FakeTranslator()
    report_path = tmp_path / "report.txt"
    write_report(
        report_path,
        cfg,
        translator,
        [("ok", "Title", "Detail")],
        env={},
        log_path=tmp_path / "does-not-exist.log",
    )
    assert report_path.is_file()
    text = report_path.read_text(encoding="utf-8")
    assert "Title" in text
    assert "Detail" in text


def test_write_report_keeps_last_200_log_lines(tmp_path: Path) -> None:
    from core.diagnostics import write_report

    cfg = _make_cfg(tmp_path)
    translator = FakeTranslator()
    log_path = tmp_path / "agent.log"
    log_path.write_text(
        "\n".join(f"line-{number}" for number in range(1, 301)) + "\n",
        encoding="utf-8",
    )
    report_path = tmp_path / "report.txt"
    write_report(report_path, cfg, translator, [], env={}, log_path=log_path)
    text = report_path.read_text(encoding="utf-8")
    assert "line-101" in text
    assert "line-300" in text
    assert "line-100\n" not in text
    assert "line-1\n" not in text


def test_write_report_caps_size_at_256_kib(tmp_path: Path) -> None:
    from core.diagnostics import write_report

    cfg = _make_cfg(tmp_path)
    translator = FakeTranslator()
    log_path = tmp_path / "agent.log"
    line = "x" * 400
    log_path.write_text((line + "\n") * 4000, encoding="utf-8")
    assert log_path.stat().st_size > 256 * 1024
    report_path = tmp_path / "report.txt"
    write_report(report_path, cfg, translator, [], env={}, log_path=log_path)
    data = report_path.read_bytes()
    assert len(data) <= 256 * 1024
    assert len(data) < 256 * 1024
    assert data.decode("utf-8")


def test_write_report_is_atomic_and_leaves_no_temp_file(
    tmp_path: Path, monkeypatch
) -> None:
    import core.diagnostics as diagnostics_module
    from core.diagnostics import write_report

    cfg = _make_cfg(tmp_path)
    translator = FakeTranslator()
    report_dir = tmp_path / "reports"
    report_dir.mkdir()
    report_path = report_dir / "report.txt"
    report_path.write_text("old report\n", encoding="utf-8")

    replace_calls: list[tuple[Path, Path]] = []
    real_replace = os.replace

    def recording_replace(src, dst):
        source = Path(src)
        replace_calls.append((source, Path(dst)))
        assert source.parent == report_path.parent
        assert source.exists()
        return real_replace(src, dst)

    monkeypatch.setattr(diagnostics_module.os, "replace", recording_replace)
    write_report(report_path, cfg, translator, [("ok", "T", "D")], env={})
    assert len(replace_calls) == 1
    assert replace_calls[0][1] == report_path
    assert sorted(item.name for item in report_dir.iterdir()) == ["report.txt"]
    assert "old report" not in report_path.read_text(encoding="utf-8")

    failing_dir = tmp_path / "failing"
    failing_dir.mkdir()
    failing_path = failing_dir / "report.txt"
    failing_path.write_text("keep me\n", encoding="utf-8")

    def failing_replace(src, dst):
        raise OSError("replace failed")

    monkeypatch.setattr(diagnostics_module.os, "replace", failing_replace)
    with pytest.raises(OSError):
        write_report(failing_path, cfg, translator, [("ok", "T", "D")], env={})
    assert failing_path.read_text(encoding="utf-8") == "keep me\n"
    assert sorted(item.name for item in failing_dir.iterdir()) == ["report.txt"]


def test_write_report_includes_battery_snapshot_when_available(
    tmp_path: Path, monkeypatch
) -> None:
    from core import power
    from core.diagnostics import write_report

    monkeypatch.setattr(
        power,
        "read_battery",
        lambda root="/sys/class/power_supply": SimpleNamespace(
            capacity=42, charging=False, status="Discharging"
        ),
    )
    cfg = _make_cfg(tmp_path)
    translator = FakeTranslator()
    report_path = tmp_path / "report.txt"
    write_report(report_path, cfg, translator, [], env={})
    text = report_path.read_text(encoding="utf-8")
    assert "42%" in text
    assert "Discharging" in text


def test_evaluate_checks_keeps_run_check_results_identical(tmp_path: Path) -> None:
    overrides = ConfigOverrides(
        roms_root=str(tmp_path / "roms"),
        state_dir=str(tmp_path / "state"),
    )
    env = {
        "LANG": "es_ES.UTF-8",
        "LC_ALL": "es_ES.UTF-8",
        "ANTHROPIC_API_KEY": "sk-test-secret-value",
    }
    probe = lambda url, timeout=4: True
    report = run_check(
        config_path=PROJECT_ROOT / "config.yaml",
        overrides=overrides,
        env=env,
        net_probe=probe,
    )
    cfg = load_config(
        PROJECT_ROOT / "config.yaml",
        overrides=overrides,
        env=env,
        project_root=PROJECT_ROOT,
    )
    evaluated = evaluate_checks(cfg, env=env, net_probe=probe)
    expected = [result for result in report.results if result.name != "config"]
    assert evaluated == expected
    assert [result.name for result in report.results] == [
        "python",
        "rich",
        "config",
        "paths",
        "space",
        "api_key",
        "https",
        "tools",
        "locale",
    ]
    assert all("sk-test-secret-value" not in result.detail for result in report.results)


def test_evaluate_checks_config_failure_warns_paths_and_space(tmp_path: Path) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text("download:\n  use_aria2c: true\n", encoding="utf-8")
    probe = lambda url, timeout=4: True
    report = run_check(config_path=bad, env={}, net_probe=probe)
    assert [result.name for result in report.results] == [
        "python",
        "rich",
        "config",
        "paths",
        "space",
        "api_key",
        "https",
        "tools",
        "locale",
    ]
    by_name = {result.name: result for result in report.results}
    assert by_name["config"].status == "fail"
    assert by_name["paths"].status == "warn"
    assert by_name["paths"].detail == "not verified because configuration failed"
    assert by_name["space"].status == "warn"
    assert by_name["space"].detail == "not verified because configuration failed"
