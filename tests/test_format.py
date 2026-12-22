"""Tests for the locale-aware formatting tables and helpers."""

from __future__ import annotations

import os
import time
from datetime import datetime

import pytest

from i18n.format import (
    SEPARATORS,
    format_date,
    format_decimal,
    format_duration,
    format_int,
    format_mb,
    format_percent,
    format_size,
    format_speed,
    format_time,
    plural_category,
)

LANGUAGES = ("en", "es", "fr", "de", "it", "pt-BR")


@pytest.fixture
def utc_timezone():
    previous = os.environ.get("TZ")
    os.environ["TZ"] = "UTC"
    if hasattr(time, "tzset"):
        time.tzset()
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = previous
        if hasattr(time, "tzset"):
            time.tzset()


def test_plural_one_follows_the_language():
    for lang in LANGUAGES:
        assert plural_category(lang, 1) == "one", lang
        assert plural_category(lang, 2) == "other", lang
    for lang in ("fr", "pt-BR"):
        assert plural_category(lang, 0) == "one", lang
    for lang in ("en", "es", "de", "it"):
        assert plural_category(lang, 0) == "other", lang


def test_separators_table_matches_the_design():
    assert SEPARATORS["en"] == (",", ".")
    assert SEPARATORS["es"] == (".", ",")
    assert SEPARATORS["fr"] == ("\u00a0", ",")
    assert SEPARATORS["de"] == (".", ",")
    assert SEPARATORS["it"] == (".", ",")
    assert SEPARATORS["pt-BR"] == (".", ",")


def test_format_int_grouping_per_language():
    assert format_int(1234567, "en") == "1,234,567"
    for lang in ("es", "de", "it", "pt-BR"):
        assert format_int(1234567, lang) == "1.234.567", lang
    assert format_int(1234567, "fr") == "1\u00a0234\u00a0567"


def test_four_digit_grouping_is_suppressed_in_spanish_and_italian():
    for lang in ("es", "it"):
        assert format_int(1000, lang) == "1000", lang
        assert format_int(10000, lang) == "10.000", lang
    assert format_int(1000, "en") == "1,000"
    assert format_int(1000, "de") == "1.000"
    assert format_int(1000, "pt-BR") == "1.000"
    assert format_int(1000, "fr") == "1\u00a0000"


def test_format_decimal_uses_language_separators():
    assert format_decimal(1.5, "en", digits=1) == "1.5"
    assert format_decimal(1.5, "es", digits=1) == "1,5"
    assert format_decimal(1234.5, "es", digits=1) == "1234,5"
    assert format_decimal(12345.67, "fr", digits=2) == "12\u00a0345,67"
    assert format_decimal(2048.5, "de", digits=1) == "2.048,5"


def test_format_percent_spacing():
    for lang in ("en", "it", "pt-BR"):
        assert format_percent(42, lang) == "42%", lang
    for lang in ("es", "fr", "de"):
        assert format_percent(42, lang) == "42\u00a0%", lang
    assert format_percent(93.5, "es", digits=1) == "93,5\u00a0%"
    assert format_percent(93.5, "en", digits=1) == "93.5%"


def test_format_size_units_and_decimals():
    assert format_size(512, "es") == "512 B"
    assert format_size(1536, "es") == "1,5 KiB"
    assert format_size(1536, "en") == "1.5 KiB"
    assert format_size(1536, "fr", units={"kib": "Kio"}) == "1,5 Kio"
    assert format_size(5 * 1024**4, "en") == "5.0 TiB"
    assert format_size(None, "es") == "?"
    assert format_size(-1, "es") == "?"


def test_format_mb_uses_grouping_and_catalog_unit():
    assert format_mb(2048, "de") == "2.048 MB"
    assert format_mb(2048, "fr", units={"mb": "Mo"}) == "2\u00a0048 Mo"
    assert format_mb(512, "es") == "512 MB"


def test_format_duration_and_speed():
    assert format_duration(45, "en") == "45 s"
    assert format_duration(125, "en") == "2 min 5 s"
    assert format_duration(60, "en") == "1 min"
    assert format_duration(3661, "en") == "1 h 1 min"
    assert format_duration(None, "en") == "?"
    assert format_speed(1536, "de") == "1,5 KiB/s"
    assert format_speed(1536, "fr", units={"kib": "Kio"}) == "1,5 Kio/s"
    assert format_speed(512, "en") == "512 B/s"
    assert format_speed(-5, "de") == "?"


def test_format_date_and_time_per_language(utc_timezone):
    timestamp = "2024-03-05T15:07:00Z"
    assert format_date(timestamp, "en") == "3/5/24 3:07\u00a0PM"
    assert format_date(timestamp, "es") == "05/03/24 15:07"
    assert format_date(timestamp, "it") == "05/03/24 15:07"
    assert format_date(timestamp, "fr") == "05/03/2024 15:07"
    assert format_date(timestamp, "pt-BR") == "05/03/2024 15:07"
    assert format_date(timestamp, "de") == "05.03.24 15:07"
    assert format_date("2024-03-05T17:07:00+02:00", "en") == (
        "3/5/24 3:07\u00a0PM"
    )
    assert format_date("2024-03-05T15:07:00", "fr") == "05/03/2024 15:07"

    assert format_time(datetime(2024, 3, 5, 15, 7), "en") == "3:07\u00a0PM"
    for lang in ("es", "de", "it", "fr", "pt-BR"):
        assert format_time(datetime(2024, 3, 5, 15, 7), lang) == "15:07", lang
    assert format_time(datetime(2024, 3, 5, 0, 7), "en") == "12:07\u00a0AM"
    assert format_time(datetime(2024, 3, 5, 12, 0), "en") == "12:00\u00a0PM"
    assert format_time(datetime(2024, 3, 5, 9, 5), "es") == "09:05"
    assert format_time("2024-03-05T15:07:00Z", "en") == "3:07\u00a0PM"

    assert format_date("", "en") == ""
    assert format_date("   ", "es") == ""
    assert format_date("  not-a-date  ", "de") == "not-a-date"
