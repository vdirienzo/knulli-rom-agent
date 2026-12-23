"""Read-only preflight checks used by --check (stdlib only, no rich)."""

from __future__ import annotations

import importlib.util
import os
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

from core import PROJECT_ROOT, __version__
from core.config import AppConfig, ConfigError, ConfigOverrides, load_config, resolve_api_key
from i18n import Translator, resolve_initial_language
from utils.http import ProbeResult, probe_https


@dataclass(frozen=True)
class CheckResult:
    status: str
    name: str
    detail: str


@dataclass
class CheckReport:
    results: list[CheckResult] = field(default_factory=list)


def exit_code(report: CheckReport) -> int:
    return 1 if any(result.status == "fail" for result in report.results) else 0


def format_report(report: CheckReport) -> str:
    lines = [f"KnulliROM-Agent {__version__} check"]
    for result in report.results:
        lines.append(f"[{result.status}] {result.name}: {result.detail}")
    return "\n".join(lines)


def nearest_existing(path: Path) -> Path:
    candidate = Path(path)
    while not os.path.exists(candidate):
        parent = candidate.parent
        if parent == candidate:
            break
        candidate = parent
    return candidate


_nearest_existing = nearest_existing


def _is_within(base: Path, target: Path) -> bool:
    try:
        base_text = os.path.normpath(os.path.abspath(os.fspath(base)))
        target_text = os.path.normpath(os.path.abspath(os.fspath(target)))
        return os.path.commonpath([base_text, target_text]) == base_text
    except (ValueError, OSError):
        return False


def probe_target(
    probe: Callable[..., Any],
    url: str,
    timeout: float | int = 4,
) -> tuple[bool, Any, str]:
    """Normalize one probe outcome into (ok, status, detail) without raising."""
    try:
        outcome = probe(url, timeout=timeout)
        if isinstance(outcome, ProbeResult):
            return outcome.ok, outcome.status, outcome.detail
        if isinstance(outcome, tuple):
            ok = bool(outcome[0])
            status = outcome[1] if len(outcome) > 1 else None
            detail_text = str(outcome[2]) if len(outcome) > 2 else ""
            return ok, status, detail_text
        return bool(outcome), None, ""
    except Exception:
        return False, None, ""


def tool_presence() -> dict[str, bool]:
    """Return whether the external tools the app can use are on PATH."""
    presence: dict[str, bool] = {}
    for tool in ("vaixterm", "unzip"):
        presence[tool] = bool(shutil.which(tool))
    presence["7z/7zr"] = bool(shutil.which("7zr") or shutil.which("7z"))
    return presence


def dict_presence() -> dict[str, bool]:
    """Return whether the bundled frequency dictionaries are present."""
    return {
        lang: (PROJECT_ROOT / "data" / "dict" / f"{lang}.txt").is_file()
        for lang in ("en", "es")
    }


def _check_paths(cfg: AppConfig, verified: bool) -> CheckResult:
    paths = cfg.paths
    roms = Path(paths.roms_root)
    state = Path(paths.state_dir)
    temp = Path(paths.effective_temp_dir)
    if not verified:
        return CheckResult("warn", "paths", "not verified because configuration failed")
    if _is_within(state, roms) or _is_within(roms, state):
        return CheckResult("fail", "paths", "state_dir and roms_root must not be nested")
    if not _is_within(state, temp):
        return CheckResult("fail", "paths", "temp_dir must be inside state_dir")
    details: list[str] = []
    for label, target in (("roms_root", roms), ("state_dir", state), ("temp_dir", temp)):
        if os.path.lexists(target):
            if not target.is_dir():
                return CheckResult("fail", "paths", f"{label} exists but is not a directory: {target}")
            if not os.access(target, os.W_OK | os.X_OK):
                return CheckResult("fail", "paths", f"{label} is not writable: {target}")
            details.append(f"{label}={target}")
        else:
            ancestor = nearest_existing(target)
            if not ancestor.is_dir():
                return CheckResult("fail", "paths", f"{label} has no directory ancestor: {ancestor}")
            if not os.access(ancestor, os.W_OK | os.X_OK):
                return CheckResult("fail", "paths", f"{label} ancestor is not writable: {ancestor}")
            details.append(f"{label}={target} (will be created at startup; ancestor={ancestor})")
    return CheckResult("ok", "paths", "; ".join(details))


def _check_space(cfg: AppConfig, verified: bool) -> CheckResult:
    if not verified:
        return CheckResult("warn", "space", "not verified because configuration failed")
    paths = cfg.paths
    reserve = cfg.download.min_free_reserve_mb * 1024 * 1024
    notes: list[str] = []
    warn = False
    seen: set[str] = set()
    for label, target in (("roms_root", Path(paths.roms_root)), ("state_dir", Path(paths.state_dir))):
        ancestor = nearest_existing(target)
        key = os.path.realpath(ancestor)
        try:
            usage = shutil.disk_usage(ancestor)
        except OSError as exc:
            return CheckResult("warn", "space", f"cannot read free space for {label}: {exc.strerror or 'error'}")
        if key in seen:
            continue
        seen.add(key)
        free_mb = usage.free // (1024 * 1024)
        percent = (usage.used / usage.total * 100.0) if usage.total else 0.0
        notes.append(f"{label} free={free_mb} MiB used={percent:.1f}% ancestor={ancestor}")
        if usage.free < reserve:
            warn = True
            notes.append(f"{label} free space is below the {cfg.download.min_free_reserve_mb} MiB reserve")
        if percent > 90.0:
            warn = True
            notes.append(f"{label} usage is above 90%")
    return CheckResult("warn" if warn else "ok", "space", "; ".join(notes))


def _check_tools() -> CheckResult:
    details: list[str] = []
    warn = False
    tools = tool_presence()
    for tool in ("vaixterm", "unzip", "7z/7zr"):
        present = tools[tool]
        details.append(f"{tool}={'yes' if present else 'no'}")
        if not present:
            warn = True
    dicts = dict_presence()
    for lang in ("en", "es"):
        present = dicts[lang]
        details.append(f"dict_{lang}={'yes' if present else 'no'}")
    return CheckResult("warn" if warn else "ok", "tools", "; ".join(details))


def evaluate_checks(
    config: AppConfig,
    *,
    env: Mapping[str, str] | None = None,
    net_probe: Callable[..., Any] | None = None,
    config_path: str | os.PathLike[str] | None = None,
    config_ok: bool = True,
) -> list[CheckResult]:
    """Run the read-only checks against an effective configuration.

    The caller loads the configuration and reports the ``config`` result
    itself.  ``config_path`` and ``config_ok`` exist so ``run_check`` keeps its
    exact output when an explicit path is used or configuration loading fails.
    """
    results: list[CheckResult] = []
    version_ok = sys.version_info >= (3, 10)
    version_text = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    results.append(
        CheckResult(
            "ok" if version_ok else "fail",
            "python",
            f"{version_text} (requires >= 3.10)" if version_ok else f"{version_text} is below the required 3.10",
        )
    )
    missing_modules = [
        name
        for name in ("rich", "pygments", "markdown_it", "mdurl")
        if importlib.util.find_spec(name) is None
    ]
    if missing_modules:
        results.append(
            CheckResult(
                "fail",
                "rich",
                "missing modules: " + ", ".join(missing_modules) + "; run scripts/bootstrap.sh",
            )
        )
    else:
        results.append(CheckResult("ok", "rich", "rich, pygments, markdown_it and mdurl are available"))

    results.append(_check_paths(config, config_ok))
    results.append(_check_space(config, config_ok))

    env_map: Mapping[str, str] = os.environ if env is None else env
    try:
        cfg_path = Path(config_path) if config_path is not None else PROJECT_ROOT / "config.yaml"
        resolution = resolve_api_key(
            config,
            env=env_map,
            project_root=PROJECT_ROOT,
            config_path=cfg_path,
        )
    except ConfigError as exc:
        results.append(CheckResult("fail", "api_key", str(exc)))
    else:
        if resolution.key is None:
            results.append(CheckResult("warn", "api_key", "missing; the app will run in local mode without a model"))
        else:
            translator = Translator("en")
            messages = [
                translator.t(warning.i18n_key, **warning.params)
                for warning in resolution.warnings
            ]
            detail = f"source={resolution.source}"
            if messages:
                detail += "; " + "; ".join(messages)
            results.append(CheckResult("warn" if resolution.warnings else "ok", "api_key", detail))

    probe = probe_https if net_probe is None else net_probe
    targets: list[tuple[str, str]] = [
        ("archive.org", "https://archive.org/"),
        ("llm", config.llm.base_url),
        ("pypi.org", "https://pypi.org/"),
    ]
    probe_details: list[str] = []
    probe_warn = False
    for label, url in targets:
        ok, status, detail_text = probe_target(probe, url)
        if ok:
            probe_details.append(f"{label}=ok" + (f" ({status})" if status is not None else ""))
        else:
            probe_warn = True
            suffix = f" ({status})" if status is not None else ""
            if detail_text:
                suffix += f": {detail_text}"
            probe_details.append(f"{label}=unreachable{suffix}")
    results.append(CheckResult("warn" if probe_warn else "ok", "https", "; ".join(probe_details)))

    results.append(_check_tools())

    try:
        initial_language, fixed = resolve_initial_language(config.ui.language, env_map)
        lang_text = f"LANG={env_map.get('LANG', '')!r} LC_ALL={env_map.get('LC_ALL', '')!r}"
        setting_text = f"ui.language={config.ui.language} -> {initial_language}"
        if not fixed:
            setting_text += " (auto)"
        results.append(CheckResult("ok", "locale", f"{lang_text}; {setting_text}"))
    except Exception:
        results.append(CheckResult("warn", "locale", "could not resolve locale"))

    return results


def run_check(
    *,
    config_path: str | os.PathLike[str] | None = None,
    overrides: ConfigOverrides | None = None,
    env: Mapping[str, str] | None = None,
    net_probe: Callable[..., Any] | None = None,
) -> CheckReport:
    """Run all read-only preflight checks without creating any files."""
    source = str(config_path) if config_path is not None else str(PROJECT_ROOT / "config.yaml")
    config_ok = True
    config: AppConfig
    try:
        config = load_config(
            config_path,
            overrides=overrides,
            env=env,
            project_root=PROJECT_ROOT,
        )
        config_result = CheckResult("ok", "config", f"loaded {source}")
    except ConfigError as exc:
        config_ok = False
        config = AppConfig()
        config_result = CheckResult("fail", "config", str(exc))

    results = evaluate_checks(
        config,
        env=env,
        net_probe=net_probe,
        config_path=config_path,
        config_ok=config_ok,
    )
    results.insert(2, config_result)
    return CheckReport(results=results)
