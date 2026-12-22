#!/usr/bin/env python3
"""Validate the i18n JSON catalogs: format, parity, glyphs and widths."""

from __future__ import annotations

import argparse
import json
import re
import sys
import unicodedata
from pathlib import Path
from typing import Any, Callable, Iterable, Optional, Sequence

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from i18n import SUPPORTED_LANGUAGES
from ui.canvas import Canvas
from ui.font import get_font

FONT_SIZES = ("small", "normal", "bold", "title", "huge")
WIDTH_BUDGETS = {"canvas.home.settings": (123, "normal")}
FORBIDDEN_CODEPOINTS = frozenset(
    {0x202F, 0x2007, 0x2009, 0x2011, 0x2060, 0x00AD, 0x2028, 0x2029}
)
EMOJI_RANGES = (
    (0x1F000, 0x1FAFF),
    (0x1F1E6, 0x1F1FF),
    (0x2600, 0x26FF),
    (0x2700, 0x27BF),
    (0x231A, 0x231B),
    (0x23E9, 0x23F3),
    (0x23F8, 0x23FA),
    (0x25FD, 0x25FE),
    (0x2B1B, 0x2B1C),
    (0x2B50, 0x2B50),
    (0x2B55, 0x2B55),
    (0x3030, 0x3030),
    (0x303D, 0x303D),
    (0x3297, 0x3297),
    (0x3299, 0x3299),
    (0xFE0F, 0xFE0F),
    (0x20E3, 0x20E3),
    (0xE0020, 0xE007F),
)
# Keys whose English value is legitimately shared with other catalogs:
# units, percent templates and format-only or untranslated labels.
UNTRANSLATABLE = (
    "app.name",
    "app.prompt",
    "canvas.buttons.*",
    "canvas.home.system_auto",
    "canvas.home.system_group_arcade",
    "canvas.progress.total",
    "errors.config_at",
    "help.command_line",
    "help.state_line",
    "history.entry",
    "keyboard.enter",
    "keyboard.layer_indicator",
    "keyboard.page_indicator",
    "progress.download",
    "progress.eta_seconds",
    "progress.eta_unknown",
    "progress.indeterminate",
    "progress.percent",
    "progress.speed",
    "selection.group_header",
    "selection.headers.index",
    "selection.page_indicator",
    "settings.language_auto",
    "settings.large_file_value",
    "space.row",
    "space.status_ok",
    "systems.header_bios",
    "systems.row",
    "units.*",
)
_PLACEHOLDER_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
GlyphChecker = Callable[[str, str], bool]
WidthMeasurer = Callable[[str, str], int]


def _failure(path: str, key: str, problem: str) -> str:
    return f"{path}: {key}: {problem}"


def _read_catalog(
    path: Path, display: str, failures: list[str]
) -> Optional[dict[str, str]]:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        failures.append(_failure(display, "-", f"cannot read file: {exc}"))
        return None
    if raw.startswith(b"\xef\xbb\xbf"):
        failures.append(_failure(display, "-", "UTF-8 BOM is not allowed"))
        raw = raw[3:]
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        failures.append(_failure(display, "-", f"invalid UTF-8: {exc}"))
        return None

    duplicates: list[str] = []

    def pairs_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                duplicates.append(key)
            result[key] = value
        return result

    try:
        data = json.loads(text, object_pairs_hook=pairs_hook)
    except json.JSONDecodeError as exc:
        failures.append(
            _failure(
                display,
                "-",
                f"invalid JSON: {exc.msg} at {exc.lineno}:{exc.colno}",
            )
        )
        return None
    if not isinstance(data, dict):
        failures.append(
            _failure(display, "-", "top-level JSON value must be an object")
        )
        return None

    flat: dict[str, str] = {}

    def walk(node: dict[str, Any], prefix: str) -> None:
        if not node and prefix:
            failures.append(_failure(display, prefix, "empty object"))
        for key, value in node.items():
            key_path = f"{prefix}.{key}" if prefix else str(key)
            if isinstance(value, dict):
                walk(value, key_path)
            elif isinstance(value, str):
                flat[key_path] = value
            else:
                failures.append(
                    _failure(
                        display,
                        key_path,
                        "value must be a string or object",
                    )
                )

    walk(data, "")
    for key in duplicates:
        failures.append(_failure(display, key, "duplicate JSON key"))
    return flat


def _is_untranslatable(key: str) -> bool:
    for pattern in UNTRANSLATABLE:
        if pattern.endswith("*"):
            if key.startswith(pattern[:-1]):
                return True
        elif key == pattern:
            return True
    return False


def _placeholders(value: str) -> tuple[set[str], bool]:
    names: set[str] = set()
    remainder: list[str] = []
    position = 0
    for match in _PLACEHOLDER_RE.finditer(value):
        remainder.append(value[position : match.start()])
        names.add(match.group(1))
        position = match.end()
    remainder.append(value[position:])
    leftover = "".join(remainder)
    return names, ("{" in leftover or "}" in leftover)


def _forbidden_issue(char: str) -> Optional[str]:
    codepoint = ord(char)
    if codepoint in FORBIDDEN_CODEPOINTS:
        return f"forbidden character U+{codepoint:04X}"
    if codepoint <= 0x1F or 0x7F <= codepoint <= 0x9F:
        return f"forbidden control character U+{codepoint:04X}"
    return None


def _is_emoji(char: str) -> bool:
    codepoint = ord(char)
    return any(start <= codepoint <= end for start, end in EMOJI_RANGES)


def _default_glyph_checker() -> GlyphChecker:
    charsets: dict[str, set[str]] = {}

    def checker(char: str, size: str) -> bool:
        chars = charsets.get(size)
        if chars is None:
            font = get_font(size)
            if getattr(font, "_payload", None) is not None:
                chars = set(font._build_index())
            else:
                chars = set(font.glyphs)
            charsets[size] = chars
        return char in chars

    return checker


def _default_width_measurer() -> WidthMeasurer:
    canvas = Canvas(640, 480)

    def measure(text: str, font: str = "normal") -> int:
        return canvas.text_width(text, font)

    return measure


def _check_plurals(display: str, flat: dict[str, str], failures: list[str]) -> None:
    for key in flat:
        if key.endswith(".one"):
            sibling = key[: -len(".one")] + ".other"
            if sibling not in flat:
                failures.append(
                    _failure(
                        display,
                        key,
                        f"plural .one key is missing sibling {sibling}",
                    )
                )
        elif key.endswith(".other"):
            sibling = key[: -len(".other")] + ".one"
            if sibling not in flat:
                failures.append(
                    _failure(
                        display,
                        key,
                        f"plural .other key is missing sibling {sibling}",
                    )
                )


def validate(
    root: Path | str,
    langs: Optional[Iterable[str]] = None,
    require_all: bool = False,
    *,
    glyph_checker: Optional[GlyphChecker] = None,
    width_measurer: Optional[WidthMeasurer] = None,
) -> list[str]:
    """Validate catalogs under ``root/i18n`` and return failure lines."""
    root_path = Path(root)
    i18n_dir = root_path / "i18n"
    failures: list[str] = []

    if langs is None:
        requested = list(SUPPORTED_LANGUAGES)
        explicit = False
    else:
        requested = []
        for tag in langs:
            if tag not in requested:
                requested.append(tag)
        explicit = True

    selected_paths: dict[str, Path] = {}
    for tag in requested:
        path = i18n_dir / f"{tag}.json"
        display = f"i18n/{tag}.json"
        if path.is_file():
            selected_paths[tag] = path
        elif explicit or require_all:
            failures.append(_failure(display, "-", "missing file"))

    if require_all:
        for tag in SUPPORTED_LANGUAGES:
            if tag in requested:
                continue
            if not (i18n_dir / f"{tag}.json").is_file():
                failures.append(
                    _failure(f"i18n/{tag}.json", "-", "missing file")
                )

    catalogs: dict[str, Optional[dict[str, str]]] = {}
    for tag, path in selected_paths.items():
        display = f"i18n/{tag}.json"
        catalogs[tag] = _read_catalog(path, display, failures)

    en_display = "i18n/en.json"
    en_flat = catalogs.get("en")
    en_path = i18n_dir / "en.json"
    if en_flat is None and "en" not in selected_paths and en_path.is_file():
        en_flat = _read_catalog(en_path, en_display, failures)
    if en_flat is None and any(tag != "en" for tag in selected_paths):
        if not any(line.startswith(en_display + ": ") for line in failures):
            failures.append(
                _failure(en_display, "-", "missing English reference catalog")
            )

    if glyph_checker is None:
        glyph_checker = _default_glyph_checker()
    if width_measurer is None:
        width_measurer = _default_width_measurer()

    glyph_cache: dict[tuple[str, str], bool] = {}

    def glyph_available(char: str, size: str) -> bool:
        pair = (char, size)
        if pair not in glyph_cache:
            glyph_cache[pair] = bool(glyph_checker(char, size))
        return glyph_cache[pair]

    for tag in requested:
        if tag not in selected_paths:
            continue
        flat = catalogs.get(tag)
        if flat is None:
            continue
        display = f"i18n/{tag}.json"
        is_english = tag == "en"

        for key, value in flat.items():
            if not value.strip():
                failures.append(_failure(display, key, "empty value"))

            seen_codepoints: set[int] = set()
            for char in value:
                codepoint = ord(char)
                if codepoint in seen_codepoints:
                    continue
                issue = _forbidden_issue(char)
                if issue is not None:
                    seen_codepoints.add(codepoint)
                    failures.append(_failure(display, key, issue))

            if unicodedata.normalize("NFC", value) != value:
                failures.append(
                    _failure(display, key, "value is not normalized to NFC")
                )

            seen_emoji: set[int] = set()
            for char in value:
                codepoint = ord(char)
                if codepoint in seen_emoji:
                    continue
                if _is_emoji(char):
                    seen_emoji.add(codepoint)
                    failures.append(
                        _failure(
                            display,
                            key,
                            f"emoji or pictographic symbol U+{codepoint:04X}",
                        )
                    )

            _names, stray_brace = _placeholders(value)
            if stray_brace:
                failures.append(
                    _failure(display, key, "stray brace in value")
                )

            missing_by_char: list[tuple[str, list[str]]] = []
            for char in dict.fromkeys(value):
                missing_sizes = [
                    size
                    for size in FONT_SIZES
                    if not glyph_available(char, size)
                ]
                if missing_sizes:
                    missing_by_char.append((char, missing_sizes))
            for char, missing_sizes in missing_by_char:
                failures.append(
                    _failure(
                        display,
                        key,
                        f"missing glyph U+{ord(char):04X} at font size(s): "
                        + ", ".join(missing_sizes),
                    )
                )

        _check_plurals(display, flat, failures)

        if not is_english and en_flat is not None:
            target_keys = set(flat)
            english_keys = set(en_flat)
            for key in sorted(english_keys - target_keys):
                failures.append(
                    _failure(
                        display,
                        key,
                        "missing key present in i18n/en.json",
                    )
                )
            for key in sorted(target_keys - english_keys):
                failures.append(
                    _failure(
                        display,
                        key,
                        "extra key not present in i18n/en.json",
                    )
                )
            for key in sorted(target_keys & english_keys):
                expected_names, _ = _placeholders(en_flat[key])
                actual_names, _ = _placeholders(flat[key])
                if expected_names != actual_names:
                    expected = ", ".join(
                        "{" + name + "}" for name in sorted(expected_names)
                    )
                    actual = ", ".join(
                        "{" + name + "}" for name in sorted(actual_names)
                    )
                    failures.append(
                        _failure(
                            display,
                            key,
                            f"placeholder mismatch: expected [{expected}], "
                            f"got [{actual}]",
                        )
                    )
                if (
                    flat[key] == en_flat[key]
                    and not _is_untranslatable(key)
                ):
                    failures.append(
                        _failure(
                            display,
                            key,
                            "value is identical to English",
                        )
                    )

        for key, (limit, font) in WIDTH_BUDGETS.items():
            if key not in flat:
                continue
            width = width_measurer(flat[key], font)
            if width > limit:
                failures.append(
                    _failure(
                        display,
                        key,
                        f"width {width} px exceeds budget {limit} px",
                    )
                )

    return failures


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Validate the i18n JSON catalogs."
    )
    parser.add_argument(
        "--lang",
        action="append",
        nargs="+",
        dest="langs",
        metavar="TAG",
        help="Catalog language tag to check; may be repeated.",
    )
    parser.add_argument(
        "--require-all",
        action="store_true",
        help="Fail when a supported catalog is missing.",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=PROJECT_ROOT,
        help="Project root containing i18n/ and data/.",
    )
    args = parser.parse_args(argv)
    langs = (
        [tag for group in args.langs for tag in group]
        if args.langs is not None
        else None
    )
    failures = validate(
        args.root,
        langs=langs,
        require_all=args.require_all,
    )
    for line in failures:
        print(line)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
