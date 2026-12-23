"""Standard-library-only text helpers.

This module must never import rich at module import time because main.py
imports it early (including for --version and --check).
"""

from __future__ import annotations

import re
import sys
import unicodedata
from typing import Any, Mapping

from i18n.format import format_mb, format_size


class UnsafeFilenameError(ValueError):
    """Raised when a filename cannot be turned into a safe single name."""


_RESERVED_WINDOWS_NAMES = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"com{index}" for index in range(1, 10)}
    | {f"lpt{index}" for index in range(1, 10)}
)

_INVALID_FILENAME_CHARS = frozenset('\\/:*?"<>|')

_BIDI_AND_ZERO_WIDTH = frozenset(
    {
        0x061C,
        0x200B,
        0x200C,
        0x200D,
        0x200E,
        0x200F,
        0x202A,
        0x202B,
        0x202C,
        0x202D,
        0x202E,
        0x2060,
        0x2061,
        0x2062,
        0x2063,
        0x2064,
        0x2065,
        0x2066,
        0x2067,
        0x2068,
        0x2069,
        0xFEFF,
    }
)

# OSC must run before the generic CSI/ESC patterns because its payload can
# contain arbitrary characters. An unterminated OSC is dropped to the end.
_ANSI_OSC_RE = re.compile(r"(?:\x1b\]|\x9d)[^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c)?")
_ANSI_CSI_RE = re.compile(r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]")
_ANSI_SS3_RE = re.compile(r"(?:\x1bO|\x8f)[ -/]*[@-~]")
_ANSI_CHARSET_RE = re.compile(r"\x1b[()#][0-9A-Za-z]")
_ANSI_SINGLE_RE = re.compile(r"\x1b[@-Z\\-_]")


def normalize(text: str) -> str:
    """Fold accents, casefold and collapse whitespace."""
    decomposed = unicodedata.normalize("NFD", text)
    stripped = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    folded = stripped.casefold()
    return " ".join(folded.split())


def tokenize(text: str) -> list[str]:
    """Return normalized alphanumeric tokens in deterministic order."""
    normalized = normalize(text)
    tokens: list[str] = []
    current: list[str] = []
    for ch in normalized:
        if ch.isalnum():
            current.append(ch)
        elif current:
            tokens.append("".join(current))
            current = []
    if current:
        tokens.append("".join(current))
    return tokens


def human_size(
    n: int | None,
    lang: str = "en",
    *,
    units: Mapping[str, str] | None = None,
) -> str:
    """Format a byte count for display; unknown or negative values become '?'."""
    return format_size(n, lang, units=units)


def _translator_format_args(
    translator: Any,
) -> tuple[str, Mapping[str, str] | None]:
    language = getattr(translator, "language", "en")
    units_method = getattr(translator, "units", None)
    units = units_method() if callable(units_method) else None
    return language if isinstance(language, str) else "en", units


def format_size_for(translator: Any, n: Any) -> str:
    """Format a byte count with a translator's language and unit labels."""
    language, units = _translator_format_args(translator)
    return format_size(n, language, units=units)


def format_mb_for(translator: Any, n: Any) -> str:
    """Format megabytes with a translator's language and unit labels."""
    language, units = _translator_format_args(translator)
    return format_mb(n, language, units=units)


def _truncate_utf8(text: str, max_bytes: int) -> str:
    if max_bytes <= 0:
        return ""
    used = 0
    chars: list[str] = []
    for ch in text:
        size = len(ch.encode("utf-8"))
        if used + size > max_bytes:
            break
        chars.append(ch)
        used += size
    return "".join(chars)


def _is_reserved_windows_name(name: str) -> bool:
    base = name.split(".", 1)[0].strip(" ").casefold()
    return base in _RESERVED_WINDOWS_NAMES


def sanitize_filename(name: str, max_bytes: int = 255) -> str:
    """Return a safe single-component filename or raise UnsafeFilenameError.

    NFKC normalization is applied, control/bidi/zero-width characters are
    removed, reserved characters are replaced with underscores, leading and
    trailing spaces and dots are trimmed, Windows reserved device names are
    rejected, and overlong names are truncated on the stem while preserving
    the extension when possible.
    """
    if not isinstance(name, str):
        raise UnsafeFilenameError("filename must be a string")
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes <= 0:
        raise UnsafeFilenameError("max_bytes must be a positive integer")
    if "\x00" in name:
        raise UnsafeFilenameError("NUL byte is not allowed in a filename")

    normalized = unicodedata.normalize("NFKC", name)
    if "\x00" in normalized:
        raise UnsafeFilenameError("NUL byte is not allowed in a filename")

    chars: list[str] = []
    for ch in normalized:
        code = ord(ch)
        if code in _BIDI_AND_ZERO_WIDTH:
            continue
        category = unicodedata.category(ch)
        if category in ("Cc", "Cf", "Cs", "Zl", "Zp"):
            continue
        if ch in _INVALID_FILENAME_CHARS:
            chars.append("_")
        else:
            chars.append(ch)

    cleaned = "".join(chars).strip(" .")
    if not cleaned:
        raise UnsafeFilenameError("filename is empty after sanitization")
    if _is_reserved_windows_name(cleaned):
        raise UnsafeFilenameError("reserved Windows device name is not allowed")

    if len(cleaned.encode("utf-8")) <= max_bytes:
        return cleaned

    stem = cleaned
    ext = ""
    last_dot = cleaned.rfind(".")
    if last_dot > 0:
        stem = cleaned[:last_dot]
        ext = cleaned[last_dot:]

    if ext:
        ext_bytes = len(ext.encode("utf-8"))
        if ext_bytes < max_bytes:
            budget = max_bytes - ext_bytes
            truncated_stem = _truncate_utf8(stem, budget).rstrip(" .")
            if truncated_stem:
                result = truncated_stem + ext
                if (
                    len(result.encode("utf-8")) <= max_bytes
                    and not _is_reserved_windows_name(result)
                ):
                    return result

    result = _truncate_utf8(cleaned, max_bytes).rstrip(" .")
    if not result:
        raise UnsafeFilenameError("filename is empty after truncation")
    if _is_reserved_windows_name(result):
        raise UnsafeFilenameError("reserved Windows device name is not allowed")
    return result


def casefold_key(name: str) -> str:
    """Return the case-insensitive comparison key for exFAT-style matching."""
    return name.casefold()


def _truncate_display(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    if limit <= 0:
        return ""
    if limit <= 3:
        return "." * limit
    return text[: limit - 3].rstrip() + "..."


def sanitize_untrusted(text: str, max_len: int = 300) -> str:
    """Sanitize untrusted text for one-line UI or tool-result display.

    Removes ANSI CSI/OSC/SS3 sequences, C0/C1/DEL controls, bidi controls,
    zero-width characters and other format controls, collapses whitespace and
    truncates with '...'. Never raises; non-string input becomes ''.
    """
    if not isinstance(text, str):
        return ""
    try:
        limit = int(max_len)
    except Exception:
        limit = 300
    if limit <= 0:
        return ""

    try:
        cleaned = _ANSI_OSC_RE.sub("", text)
        cleaned = _ANSI_CSI_RE.sub("", cleaned)
        cleaned = _ANSI_SS3_RE.sub("", cleaned)
        cleaned = _ANSI_CHARSET_RE.sub("", cleaned)
        cleaned = _ANSI_SINGLE_RE.sub("", cleaned)
        cleaned = cleaned.replace("\r", " ").replace("\n", " ").replace("\t", " ")

        kept: list[str] = []
        for ch in cleaned:
            code = ord(ch)
            if code in _BIDI_AND_ZERO_WIDTH:
                continue
            if code < 0x20 or code == 0x7F or 0x80 <= code <= 0x9F:
                continue
            category = unicodedata.category(ch)
            if category in ("Cc", "Cf", "Cs"):
                continue
            kept.append(ch)
        collapsed = " ".join("".join(kept).split())
        return _truncate_display(collapsed, limit)
    except Exception:
        return ""


def reconfigure_utf8_stdio() -> None:
    """Ask stdout/stderr to use UTF-8 without failing on unusual streams."""
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        if stream is None or getattr(stream, "closed", False):
            continue
        reconfigure = getattr(stream, "reconfigure", None)
        if not callable(reconfigure):
            continue
        try:
            reconfigure(encoding="utf-8", errors="backslashreplace")
        except Exception:
            pass
