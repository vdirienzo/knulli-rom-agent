"""Locale-aware number, size, percent, duration and date formatting tables.

The tables are derived from CLDR conventions and never touch
``locale.setlocale`` because the device only ships the C and C.UTF-8 locales.
"""

from __future__ import annotations

import math
from datetime import date, datetime, time, timezone
from typing import Any, Mapping

SEPARATORS: dict[str, tuple[str, str]] = {
    "en": (",", "."),
    "es": (".", ","),
    "fr": ("\u00a0", ","),
    "de": (".", ","),
    "it": (".", ","),
    "pt-BR": (".", ","),
}

_PERCENT_SPACE_LANGUAGES = frozenset({"es", "fr", "de"})
_NO_FOUR_DIGIT_GROUPING = frozenset({"es", "it"})
_FRENCH_SINGULAR_ZERO = frozenset({"fr", "pt-BR"})

_DEFAULT_UNITS: dict[str, str] = {
    "b": "B",
    "kib": "KiB",
    "mib": "MiB",
    "gib": "GiB",
    "tib": "TiB",
    "mb": "MB",
}
_SIZE_LEVELS = ("b", "kib", "mib", "gib", "tib")


def _normalize_lang(lang: Any) -> str:
    if not isinstance(lang, str):
        return "en"
    text = lang.strip()
    for separator in (".", "@"):
        if separator in text:
            text = text.split(separator, 1)[0]
    text = text.replace("_", "-")
    base = text.split("-", 1)[0].lower()
    if base == "pt":
        return "pt-BR"
    if base in ("en", "es", "fr", "de", "it"):
        return base
    return "en"


def _unit_labels(units: Mapping[str, str] | None) -> dict[str, str]:
    labels = dict(_DEFAULT_UNITS)
    if units:
        for key, value in units.items():
            labels[str(key).lower()] = str(value)
    return labels


def _format_grouped_integer(integer_part: str, tag: str) -> str:
    digits = integer_part.replace(",", "")
    if tag in _NO_FOUR_DIGIT_GROUPING and len(digits) == 4:
        return digits
    thousands, _decimal = SEPARATORS[tag]
    return integer_part.replace(",", thousands)


def plural_category(lang: str, count: Any) -> str:
    """Return the CLDR one/other plural category for ``count`` in ``lang``."""
    tag = _normalize_lang(lang)
    try:
        number = float(count)
    except (TypeError, ValueError, OverflowError):
        return "other"
    if isinstance(count, bool) or not math.isfinite(number):
        if isinstance(count, bool) and count:
            return "one"
        return "other"
    if number == 1:
        return "one"
    if tag in _FRENCH_SINGULAR_ZERO and number == 0:
        return "one"
    return "other"


def format_int(value: Any, lang: str = "en") -> str:
    """Format an integer with the language's thousands separator."""
    tag = _normalize_lang(lang)
    if isinstance(value, bool):
        return str(int(value))
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return str(value)
    absolute = abs(number)
    grouped = _format_grouped_integer(f"{absolute:,}", tag)
    sign = "-" if number < 0 else ""
    return f"{sign}{grouped}"


def format_decimal(value: Any, lang: str = "en", digits: int = 1) -> str:
    """Format a number with grouping, a fixed number of decimals and a decimal comma."""
    tag = _normalize_lang(lang)
    if isinstance(value, bool):
        return "?"
    try:
        number = float(value)
        places = max(0, int(digits))
    except (TypeError, ValueError, OverflowError):
        return "?"
    if not math.isfinite(number):
        return "?"
    raw = f"{abs(number):,.{places}f}"
    if "." in raw:
        integer_part, fraction = raw.split(".", 1)
    else:
        integer_part, fraction = raw, ""
    integer_part = _format_grouped_integer(integer_part, tag)
    _thousands, decimal_separator = SEPARATORS[tag]
    text = integer_part
    if fraction:
        text += decimal_separator + fraction
    if number < 0:
        text = "-" + text
    return text


def format_percent(value: Any, lang: str = "en", digits: int = 0) -> str:
    """Format a percentage with the language's spacing before the sign."""
    tag = _normalize_lang(lang)
    number = format_decimal(value, tag, digits=digits)
    if number == "?":
        return number
    suffix = "\u00a0%" if tag in _PERCENT_SPACE_LANGUAGES else "%"
    return number + suffix


def format_size(
    value: Any,
    lang: str = "en",
    *,
    units: Mapping[str, str] | None = None,
) -> str:
    """Format a byte count using IEC units; unknown or negative values become '?'."""
    if value is None or isinstance(value, bool):
        return "?"
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return "?"
    if not math.isfinite(number) or number < 0:
        return "?"
    tag = _normalize_lang(lang)
    labels = _unit_labels(units)
    index = 0
    while number >= 1024.0 and index < len(_SIZE_LEVELS) - 1:
        number /= 1024.0
        index += 1
    if index == 0:
        return f"{format_int(int(number), tag)} {labels[_SIZE_LEVELS[0]]}"
    return f"{format_decimal(number, tag, digits=1)} {labels[_SIZE_LEVELS[index]]}"


def format_mb(
    value: Any,
    lang: str = "en",
    *,
    units: Mapping[str, str] | None = None,
) -> str:
    """Format a size given in megabytes with grouping and the catalog unit."""
    if value is None or isinstance(value, bool):
        return "?"
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return "?"
    if not math.isfinite(number) or number < 0:
        return "?"
    tag = _normalize_lang(lang)
    labels = _unit_labels(units)
    if number.is_integer():
        amount = format_int(int(number), tag)
    else:
        amount = format_decimal(number, tag, digits=1)
    return f"{amount} {labels['mb']}"


def format_duration(seconds: Any, lang: str = "en") -> str:
    """Format a duration in seconds using short minute, hour and second marks."""
    if seconds is None or isinstance(seconds, bool):
        return "?"
    try:
        total = float(seconds)
    except (TypeError, ValueError, OverflowError):
        return "?"
    if not math.isfinite(total) or total < 0:
        return "?"
    tag = _normalize_lang(lang)
    whole = int(total)
    if whole < 60:
        return f"{format_int(whole, tag)} s"
    minutes, remainder = divmod(whole, 60)
    if minutes < 60:
        if remainder:
            return (
                f"{format_int(minutes, tag)} min "
                f"{format_int(remainder, tag)} s"
            )
        return f"{format_int(minutes, tag)} min"
    hours, minutes = divmod(minutes, 60)
    parts = [f"{format_int(hours, tag)} h"]
    if minutes:
        parts.append(f"{format_int(minutes, tag)} min")
    return " ".join(parts)


def format_speed(
    bytes_per_second: Any,
    lang: str = "en",
    *,
    units: Mapping[str, str] | None = None,
) -> str:
    """Format a transfer rate with the language's size units."""
    formatted = format_size(bytes_per_second, lang, units=units)
    if formatted == "?":
        return "?"
    return f"{formatted}/s"


def _parse_iso_moment(text: str) -> datetime | None:
    value = text.strip()
    if not value:
        return None
    if value.endswith(("Z", "z")):
        value = value[:-1] + "+00:00"
    elif (
        len(value) >= 5
        and value[-5] in ("+", "-")
        and value[-4:].isdigit()
    ):
        value = value[:-2] + ":" + value[-2:]
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _format_date_part(moment: datetime, tag: str) -> str:
    day = moment.day
    month = moment.month
    year = moment.year
    if tag == "en":
        return f"{month}/{day}/{year % 100:02d}"
    if tag in ("es", "it"):
        return f"{day:02d}/{month:02d}/{year % 100:02d}"
    if tag in ("fr", "pt-BR"):
        return f"{day:02d}/{month:02d}/{year:04d}"
    if tag == "de":
        return f"{day:02d}.{month:02d}.{year % 100:02d}"
    return f"{month}/{day}/{year % 100:02d}"


def format_date(timestamp: Any, lang: str = "en") -> str:
    """Format a stored ISO-8601 timestamp in local time per language."""
    if isinstance(timestamp, str):
        stripped = timestamp.strip()
    elif timestamp is None:
        stripped = ""
    else:
        stripped = str(timestamp).strip()
    if not stripped:
        return stripped
    parsed = _parse_iso_moment(stripped)
    if parsed is None:
        return stripped
    local = parsed.astimezone()
    tag = _normalize_lang(lang)
    return f"{_format_date_part(local, tag)} {format_time(local, tag)}"


def format_time(moment: Any, lang: str = "en") -> str:
    """Format a datetime, time or ISO-8601 moment as a localized clock time."""
    tag = _normalize_lang(lang)
    value = moment
    if isinstance(value, str):
        stripped = value.strip()
        parsed = _parse_iso_moment(stripped)
        if parsed is None:
            return stripped
        value = parsed.astimezone()
    elif isinstance(value, datetime):
        if value.tzinfo is not None:
            value = value.astimezone()
    elif isinstance(value, date):
        value = datetime.combine(value, time())
    elif not isinstance(value, time):
        if value is None:
            return ""
        return str(value).strip()
    hour = value.hour
    minute = value.minute
    if tag == "en":
        suffix = "AM" if hour < 12 else "PM"
        hour12 = hour % 12 or 12
        return f"{hour12}:{minute:02d}\u00a0{suffix}"
    return f"{hour:02d}:{minute:02d}"


__all__ = [
    "SEPARATORS",
    "format_date",
    "format_decimal",
    "format_duration",
    "format_int",
    "format_mb",
    "format_percent",
    "format_size",
    "format_speed",
    "format_time",
    "plural_category",
]
