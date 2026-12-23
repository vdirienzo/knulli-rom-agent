"""KnulliROM-Agent command line entry point."""

from __future__ import annotations

import argparse
import os
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

from core import PROJECT_ROOT, __version__
from core.config import ConfigError, ConfigOverrides, load_config
from utils.text import reconfigure_utf8_stdio, sanitize_untrusted

_CONTROL_CHARS = set(range(0x00, 0x20)) | {0x7F}


def _target_writable(path: Any) -> bool:
    candidate = Path(path)
    while not candidate.exists():
        parent = candidate.parent
        if parent == candidate:
            return False
        candidate = parent
    try:
        return candidate.is_dir() and os.access(candidate, os.W_OK | os.X_OK)
    except OSError:
        return False


def _local_paths_for_pc(cfg: Any, args: argparse.Namespace, env: Any = None) -> Any:
    """Use XDG paths on a PC when the KNULLI /userdata defaults are unusable."""
    if getattr(args, "state_dir", None) is not None or getattr(args, "roms_root", None) is not None:
        return cfg
    paths = cfg.paths
    if not str(paths.state_dir).startswith("/userdata/"):
        return cfg
    if _target_writable(paths.state_dir):
        return cfg
    environ = os.environ if env is None else env
    home = Path(environ.get("HOME") or str(Path.home()))
    state_base = Path(environ.get("XDG_STATE_HOME") or home / ".local" / "state")
    data_base = Path(environ.get("XDG_DATA_HOME") or home / ".local" / "share")
    local_state = state_base / "knulli-rom-agent"
    local_data = data_base / "knulli-rom-agent"

    def _local_or_keep(value: Any, fallback: Path) -> Path:
        if value is not None and not str(value).startswith("/userdata/"):
            return Path(value)
        return fallback

    temp_dir = paths.temp_dir
    if temp_dir is not None and str(temp_dir).startswith("/userdata/") and not _target_writable(temp_dir):
        temp_dir = None
    new_paths = replace(
        paths,
        state_dir=local_state,
        roms_root=_local_or_keep(paths.roms_root, local_data / "roms"),
        temp_dir=temp_dir,
        bios_root=_local_or_keep(paths.bios_root, local_data / "bios"),
    )
    return replace(cfg, paths=new_paths)


def build_parser() -> argparse.ArgumentParser:
    from i18n import SUPPORTED_LANGUAGES
    from ui.theme import THEME_NAMES

    parser = argparse.ArgumentParser(
        prog="main.py",
        description="KnulliROM-Agent: find, confirm and store ROMs on KNULLI.",
        add_help=False,
    )
    parser.add_argument("--config", metavar="PATH", help="use this configuration file instead of the default config.yaml")
    parser.add_argument("--roms-root", metavar="PATH", help="override paths.roms_root for this session")
    parser.add_argument("--state-dir", metavar="PATH", help="override paths.state_dir for this session")
    parser.add_argument("--lang", choices=SUPPORTED_LANGUAGES, help="force the interface language for this session")
    parser.add_argument("--color", choices=("auto", "always", "never"), help="override the color mode")
    parser.add_argument("--theme", choices=THEME_NAMES, metavar="NAME", help="use this color theme for this session without saving it")
    parser.add_argument("--settings", metavar="PATH", help="read and write settings in this file instead of the state directory")
    parser.add_argument("--no-settings", action="store_true", help="do not read or write settings.json")
    parser.add_argument("--preview", metavar="DIR", help="render every canvas screen to image files in DIR and exit")
    parser.add_argument(
        "--ui",
        choices=("auto", "sdl", "tui"),
        default="auto",
        help="interface backend: auto (SDL when a display is available), sdl or tui",
    )
    parser.add_argument(
        "--windowed",
        action="store_true",
        help="open the SDL2 canvas interface in a 640x480 window instead of fullscreen",
    )
    parser.add_argument("--dry-run", action="store_true", help="run the full flow without downloading or writing files")
    parser.add_argument("--no-predictor", action="store_true", help="disable autocomplete suggestions")
    parser.add_argument("--version", action="store_true", help="print the version and exit")
    parser.add_argument("--check", action="store_true", help="run read-only preflight checks and exit")
    parser.add_argument("-h", "--help", action="store_true", help="show this help message and exit")
    return parser


def _print_error(message: str) -> None:
    print(f"error: {message}", file=sys.stderr)


def _clean_path_arg(value: str | None) -> str | None:
    if value is None:
        return None
    if value == "" or any(ord(ch) in _CONTROL_CHARS or 0x80 <= ord(ch) <= 0x9F for ch in value):
        raise ValueError("path argument must not be empty or contain control characters")
    return os.path.abspath(value)


def _resolve_settings_path(flag_value: str | None, file_cfg: Any, env: Any = None) -> Path:
    from core.settings import SETTINGS_ENV_VAR, default_settings_path

    if flag_value is not None:
        return Path(flag_value)
    environ = os.environ if env is None else env
    env_value = environ.get(SETTINGS_ENV_VAR)
    if isinstance(env_value, str) and env_value.strip():
        return Path(env_value)
    return default_settings_path(file_cfg.paths.state_dir)


def _deps_value(deps: Any, name: str, default: Any = None) -> Any:
    if deps is None:
        return default
    if isinstance(deps, dict):
        return deps.get(name, default)
    return getattr(deps, name, default)


def _ensure_vendor_path() -> None:
    vendor = PROJECT_ROOT / "vendor"
    if vendor.is_dir():
        text = str(vendor)
        if text not in sys.path:
            sys.path.insert(0, text)


def main(argv: list[str] | None = None, *, deps: Any = None) -> int:
    reconfigure_utf8_stdio()
    if sys.version_info < (3, 10):
        _print_error("Python 3.10 or newer is required")
        return 2
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code
        if code is None:
            return 0
        return int(code) if isinstance(code, int) else 2
    if args.version:
        print(f"KnulliROM-Agent {__version__}")
        return 0
    if args.help:
        parser.print_help()
        return 0
    _ensure_vendor_path()
    try:
        roms_root = _clean_path_arg(args.roms_root)
        state_dir = _clean_path_arg(args.state_dir)
        settings_arg = _clean_path_arg(args.settings)
        preview_dir = _clean_path_arg(args.preview)
    except ValueError as exc:
        _print_error(str(exc))
        return 2
    overrides = ConfigOverrides(
        roms_root=roms_root,
        state_dir=state_dir,
        lang=args.lang,
        color=args.color,
        no_predictor=bool(args.no_predictor),
    )
    if args.config is not None:
        explicit = os.path.abspath(args.config)
        if not os.path.isfile(explicit) or not os.access(explicit, os.R_OK):
            _print_error(f"configuration file is not readable: {explicit}")
            return 2
        config_arg: str | None = explicit
    else:
        config_arg = None
    if args.check:
        from core.preflight import exit_code, format_report, run_check

        net_probe = _deps_value(deps, "net_probe")
        report = run_check(
            config_path=config_arg,
            overrides=overrides,
            env=os.environ,
            net_probe=net_probe,
        )
        print(format_report(report))
        return exit_code(report)
    path_overrides = ConfigOverrides(roms_root=roms_root, state_dir=state_dir)
    try:
        file_cfg = load_config(config_arg, overrides=path_overrides, project_root=PROJECT_ROOT)
    except ConfigError as exc:
        _print_error(str(exc))
        return 1
    except Exception:
        _print_error("could not load configuration")
        return 1
    file_cfg = _local_paths_for_pc(file_cfg, args)
    from core.config import apply_overrides
    from core.settings import Settings, SettingsBundle, apply_settings, load_settings

    settings_path = _resolve_settings_path(settings_arg, file_cfg)
    if args.no_settings:
        settings = Settings()
    else:
        settings, warnings = load_settings(
            settings_path,
            read_only=bool(args.dry_run or preview_dir is not None),
        )
        for warning in warnings:
            try:
                cleaned = sanitize_untrusted(str(warning), max_len=400)
                if cleaned:
                    print(f"warning: {cleaned}", file=sys.stderr)
            except Exception:
                pass
    try:
        cfg = apply_overrides(apply_settings(file_cfg, settings), overrides)
    except ConfigError as exc:
        _print_error(str(exc))
        return 1
    except Exception:
        _print_error("could not apply configuration overrides")
        return 1
    bundle = SettingsBundle(
        file_cfg=file_cfg,
        overrides=overrides,
        settings=settings,
        path=settings_path,
        read_only=bool(args.dry_run or args.no_settings),
        theme_override=args.theme,
    )
    if preview_dir is not None:
        try:
            from ui.preview import render_preview
            from ui.theme import DEFAULT_THEME

            render_preview(
                preview_dir,
                cfg=cfg,
                theme=args.theme or settings.theme or DEFAULT_THEME,
                lang=args.lang or cfg.ui.language,
                lang_value=(
                    args.lang
                    or settings.language
                    or cfg.ui.language
                    or "auto"
                ),
                settings=settings,
            )
        except Exception as exc:
            _print_error(f"could not render preview: {type(exc).__name__}")
            return 1
        return 0
    try:
        from core.app import run_app
    except Exception as exc:
        _print_error(f"could not load application: {type(exc).__name__}")
        return 1
    try:
        return int(
            run_app(
                cfg,
                deps,
                dry_run=bool(args.dry_run),
                config_path=config_arg,
                ui_mode=args.ui,
                windowed=bool(args.windowed),
                settings_bundle=bundle,
            )
        )
    except Exception as exc:
        _print_error(f"unhandled application error: {type(exc).__name__}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
