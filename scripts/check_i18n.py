#!/usr/bin/env python3
"""Validate the i18n JSON catalogs: format, parity, glyphs and widths."""

from __future__ import annotations

import argparse
import json
import re
import struct
import unicodedata
import zlib
from pathlib import Path
from typing import Any, Callable, Iterable, Optional, Sequence

PROJECT_ROOT = Path(__file__).resolve().parent.parent

FONT_SIZES = ("small", "normal", "bold", "title", "huge")
SUPPORTED_LANGUAGES = ("en", "es", "fr", "de", "it", "pt-BR")
_FONT_MAGIC = b"KRF2"
_FONT_HEADER = struct.Struct("<HHHHI")
_GLYPH_HEADER = struct.Struct("<IHhhHHH")
WIDTH_BUDGETS = {"canvas.home.settings": (123, "normal")}
SETTINGS_ROW_LABEL_KEYS = frozenset(
    {
        "settings.language",
        "settings.theme",
        "settings.max_results",
        "settings.region",
        "settings.predictor",
        "settings.dats",
        "settings.large_file_mb",
        "settings.show_battery",
        "settings.show_clock",
        "settings.idle_timeout",
        "settings.diagnostics",
        "settings.export_report",
        "settings.clear_history",
        "settings.clear_lexicon",
        "settings.discard_partials",
        "settings.restore_defaults",
    }
)
SETTINGS_LABEL_BUDGET = (300, "normal")
SETTINGS_HINT_PREFIX = "hints.settings_"
SETTINGS_HINT_BUDGET = (612, "normal")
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
    "diagnostics.check.network",
    "diagnostics.detail.battery",
    "diagnostics.detail.language",
    "diagnostics.detail.ok",
    "diagnostics.status.ok",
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
    "settings.idle_minutes",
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


class _CatalogObject(dict):
    """JSON object that remembers duplicate keys encountered while parsing."""

    def __init__(self, pairs: list[tuple[str, Any]]) -> None:
        super().__init__()
        self.duplicate_keys: list[str] = []
        for key, value in pairs:
            if key in self:
                self.duplicate_keys.append(key)
            self[key] = value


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

    try:
        data = json.loads(text, object_pairs_hook=_CatalogObject)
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
        duplicates = getattr(node, "duplicate_keys", ())
        for duplicate in duplicates:
            key_path = f"{prefix}.{duplicate}" if prefix else str(duplicate)
            failures.append(
                _failure(display, key_path, "duplicate JSON key")
            )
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
    return flat


def _is_untranslatable(key: str) -> bool:
    for pattern in UNTRANSLATABLE:
        if pattern.endswith("*"):
            if key.startswith(pattern[:-1]):
                return True
        elif key == pattern:
            return True
    return False


def _width_budget(key: str) -> Optional[tuple[int, str]]:
    budget = WIDTH_BUDGETS.get(key)
    if budget is not None:
        return budget
    if key in SETTINGS_ROW_LABEL_KEYS:
        return SETTINGS_LABEL_BUDGET
    if key.startswith(SETTINGS_HINT_PREFIX):
        return SETTINGS_HINT_BUDGET
    return None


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


class FontFormatError(ValueError):
    """Raised when the KRF2 font container is missing or malformed."""


def _load_font_faces(path: Path) -> dict[str, dict[str, int]]:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise FontFormatError(f"cannot read font: {exc}") from exc
    if raw[:4] != _FONT_MAGIC:
        raise FontFormatError("expected a KRF2 container")
    try:
        payload = zlib.decompress(raw[4:])
    except zlib.error as exc:
        raise FontFormatError(f"cannot decompress font: {exc}") from exc
    if not payload:
        raise FontFormatError("empty font payload")
    font_count = payload[0]
    position = 1
    headers: list[tuple[str, int, int]] = []
    for _ in range(font_count):
        if position >= len(payload):
            raise FontFormatError("truncated face header")
        name_len = payload[position]
        position += 1
        if position + name_len > len(payload):
            raise FontFormatError("truncated face name")
        try:
            name = payload[position : position + name_len].decode("utf-8")
        except UnicodeDecodeError as exc:
            raise FontFormatError("invalid face name encoding") from exc
        position += name_len
        if position + _FONT_HEADER.size > len(payload):
            raise FontFormatError("truncated face metadata")
        _px, _ascent, _line_height, glyph_count, glyph_offset = (
            _FONT_HEADER.unpack_from(payload, position)
        )
        position += _FONT_HEADER.size
        headers.append((name, glyph_count, glyph_offset))
    faces: dict[str, dict[str, int]] = {}
    for name, glyph_count, glyph_offset in headers:
        position = glyph_offset
        advances: dict[str, int] = {}
        for _ in range(glyph_count):
            if position + _GLYPH_HEADER.size > len(payload):
                raise FontFormatError(
                    f"truncated glyph record in face {name!r}"
                )
            (
                codepoint,
                advance,
                _xoff,
                _yoff,
                _width,
                _height,
                pixel_count,
            ) = _GLYPH_HEADER.unpack_from(payload, position)
            position += _GLYPH_HEADER.size
            data_end = position + pixel_count * 3
            if data_end > len(payload):
                raise FontFormatError(
                    f"truncated glyph pixels in face {name!r}"
                )
            position = data_end
            try:
                char = chr(codepoint)
            except ValueError as exc:
                raise FontFormatError(
                    f"invalid codepoint U+{codepoint:X} in face {name!r}"
                ) from exc
            advances[char] = advance
        faces[name] = advances
    missing = [name for name in FONT_SIZES if name not in faces]
    if missing:
        raise FontFormatError("missing font face(s): " + ", ".join(missing))
    return faces


def _glyph_checker_for_faces(
    faces: dict[str, dict[str, int]],
) -> GlyphChecker:
    def checker(char: str, size: str) -> bool:
        return char in faces[size]

    return checker


def _width_measurer_for_faces(
    faces: dict[str, dict[str, int]],
) -> WidthMeasurer:
    def measure(text: str, font: str = "normal") -> int:
        advances = faces.get(font, faces["normal"])
        fallback = advances.get("?", faces["normal"].get("?", 0))
        return sum(advances.get(char, fallback) for char in text)

    return measure


def _supported_languages(root_path: Path, failures: list[str]) -> list[str]:
    path = root_path / "i18n" / "languages.json"
    display = "i18n/languages.json"
    if not path.is_file():
        return list(SUPPORTED_LANGUAGES)
    try:
        raw = path.read_bytes()
    except OSError as exc:
        failures.append(_failure(display, "-", f"cannot read file: {exc}"))
        return list(SUPPORTED_LANGUAGES)
    if raw.startswith(b"\xef\xbb\xbf"):
        failures.append(_failure(display, "-", "UTF-8 BOM is not allowed"))
        raw = raw[3:]
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        failures.append(_failure(display, "-", f"invalid UTF-8: {exc}"))
        return list(SUPPORTED_LANGUAGES)
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        failures.append(
            _failure(
                display,
                "-",
                f"invalid JSON: {exc.msg} at {exc.lineno}:{exc.colno}",
            )
        )
        return list(SUPPORTED_LANGUAGES)
    if not isinstance(data, dict) or not data:
        failures.append(
            _failure(display, "-", "expected a non-empty JSON object")
        )
        return list(SUPPORTED_LANGUAGES)
    tags: list[str] = []
    for tag in data:
        if not isinstance(tag, str) or not tag:
            failures.append(
                _failure(display, "-", "language tag must be a non-empty string")
            )
            continue
        tags.append(tag)
    return tags or list(SUPPORTED_LANGUAGES)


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
    supported = _supported_languages(root_path, failures)

    if langs is None:
        requested = list(supported)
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
        for tag in supported:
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

    font_data: Optional[dict[str, dict[str, int]]] = None
    if glyph_checker is None or width_measurer is None:
        try:
            font_data = _load_font_faces(
                root_path / "data" / "ui_font.bin"
            )
        except FontFormatError as exc:
            failures.append(_failure("data/ui_font.bin", "-", str(exc)))
    if glyph_checker is None and font_data is not None:
        glyph_checker = _glyph_checker_for_faces(font_data)
    if width_measurer is None and font_data is not None:
        width_measurer = _width_measurer_for_faces(font_data)

    glyph_cache: dict[tuple[str, str], bool] = {}

    def glyph_available(char: str, size: str) -> bool:
        assert glyph_checker is not None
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

            if glyph_checker is not None:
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

        if width_measurer is not None:
            for key, value in flat.items():
                budget = _width_budget(key)
                if budget is None:
                    continue
                limit, font = budget
                width = width_measurer(value, font)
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
