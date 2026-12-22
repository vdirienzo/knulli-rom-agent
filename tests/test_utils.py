"""Focused tests for utils.text string and filename helpers."""

from __future__ import annotations

import sys

import pytest

from utils.text import (
    UnsafeFilenameError,
    casefold_key,
    human_size,
    normalize,
    reconfigure_utf8_stdio,
    sanitize_filename,
    sanitize_untrusted,
    tokenize,
)


def test_normalize_folds_accents_case_and_whitespace() -> None:
    assert normalize("  Caf\u00e9\t\u00c9COLE  ") == "cafe ecole"
    assert normalize("e\u0301") == "e"
    assert normalize("Stra\u00dfe") == "strasse"
    assert normalize("  a\n\tb  ") == "a b"
    assert normalize("") == ""


def test_tokenize_keeps_unicode_letters_and_digits() -> None:
    assert tokenize("Super_Mario 64! Caf\u00e9, 2D") == [
        "super",
        "mario",
        "64",
        "cafe",
        "2d",
    ]
    assert tokenize("... ---") == []
    assert tokenize("Same text") == tokenize("Same text")


def test_human_size_formats_known_and_unknown_values() -> None:
    assert human_size(None) == "?"
    assert human_size(-1) == "?"
    assert human_size(0) == "0 B"
    assert human_size(1023) == "1,023 B"
    assert human_size(1024) == "1.0 KiB"
    assert human_size(1536) == "1.5 KiB"
    assert human_size(1024**2) == "1.0 MiB"
    assert human_size(1024**3) == "1.0 GiB"
    assert human_size(1536 * 1024**2) == "1.5 GiB"


def test_sanitize_filename_basic_and_nfkc() -> None:
    assert sanitize_filename("Game (USA).zip") == "Game (USA).zip"
    assert sanitize_filename("\uff21\uff22\uff23.txt") == "ABC.txt"
    assert sanitize_filename("a\uff0fb") == "a_b"


def test_sanitize_filename_removes_controls_bidi_and_zero_width() -> None:
    assert sanitize_filename("a\x01\x07b\x7fc\u0085d") == "abcd"
    assert sanitize_filename("a\u202eb\u200bc\u200dd\ufeffe") == "abcde"
    with pytest.raises(UnsafeFilenameError):
        sanitize_filename("\x00evil")
    with pytest.raises(UnsafeFilenameError):
        sanitize_filename("evil\x00.txt")


def test_sanitize_filename_replaces_invalid_characters_and_trims() -> None:
    assert sanitize_filename('a\\b/c:d*e?f"g<h>i|j') == "a_b_c_d_e_f_g_h_i_j"
    assert sanitize_filename("  ..name...  ") == "name"
    assert sanitize_filename(" .hidden. ") == "hidden"


@pytest.mark.parametrize("bad", ["", "   ", ".", "..", " . . "])
def test_sanitize_filename_rejects_empty_names(bad: str) -> None:
    with pytest.raises(UnsafeFilenameError):
        sanitize_filename(bad)


@pytest.mark.parametrize(
    "reserved",
    [
        "CON",
        "con",
        "Con",
        "PRN",
        "AUX",
        "NUL",
        "COM1",
        "com9",
        "LPT1",
        "lpt9",
        "CON.txt",
        "NUL.tar.gz",
        "com3.bin",
        " con .txt ",
        "CON.",
    ],
)
def test_sanitize_filename_rejects_windows_reserved_names(reserved: str) -> None:
    with pytest.raises(UnsafeFilenameError):
        sanitize_filename(reserved)


@pytest.mark.parametrize(
    "allowed",
    ["console.txt", "com10.bin", "lpt0.txt", "COM0.zip", "CONSOLE"],
)
def test_sanitize_filename_allows_non_reserved_lookalikes(allowed: str) -> None:
    assert sanitize_filename(allowed) == allowed


def test_sanitize_filename_truncates_stem_and_keeps_extension() -> None:
    result = sanitize_filename("a" * 300 + ".zip")
    assert len(result.encode("utf-8")) <= 255
    assert result.endswith(".zip")
    assert result == "a" * 251 + ".zip"

    multibyte = sanitize_filename("\u00f1" * 200 + ".bin")
    assert len(multibyte.encode("utf-8")) <= 255
    assert multibyte.endswith(".bin")
    assert "\ufffd" not in multibyte
    assert multibyte[:-4] == "\u00f1" * 125

    small = sanitize_filename("abcdefghij.txt", max_bytes=8)
    assert small == "abcd.txt"
    assert len(small.encode("utf-8")) <= 8

    tight = sanitize_filename("abcdef.txt", max_bytes=4)
    assert len(tight.encode("utf-8")) <= 4
    assert tight == "abcd"


def test_sanitize_filename_validates_inputs() -> None:
    with pytest.raises(UnsafeFilenameError):
        sanitize_filename("name.txt", max_bytes=0)
    with pytest.raises(UnsafeFilenameError):
        sanitize_filename("name.txt", max_bytes=-5)
    with pytest.raises(UnsafeFilenameError):
        sanitize_filename(123)  # type: ignore[arg-type]


def test_casefold_key_uses_casefold() -> None:
    assert casefold_key("Stra\u00dfe") == "strasse"
    assert casefold_key("FILE.ZIP") == "file.zip"


def test_sanitize_untrusted_handles_non_strings_and_empty() -> None:
    assert sanitize_untrusted(None) == ""  # type: ignore[arg-type]
    assert sanitize_untrusted(123) == ""  # type: ignore[arg-type]
    assert sanitize_untrusted(b"bytes") == ""  # type: ignore[arg-type]
    assert sanitize_untrusted(["x"]) == ""  # type: ignore[arg-type]
    assert sanitize_untrusted("") == ""


def test_sanitize_untrusted_strips_ansi_osc_and_ss3() -> None:
    assert sanitize_untrusted("\x1b[31mred\x1b[0m") == "red"
    assert sanitize_untrusted("a\x1b]0;title\x07b") == "ab"
    assert sanitize_untrusted("\x1b]8;;https://example.com\x1b\\click\x1b]8;;\x1b\\") == "click"
    assert sanitize_untrusted("a\x1bOPb") == "ab"
    assert sanitize_untrusted("a\x9b31mb") == "ab"


def test_sanitize_untrusted_removes_controls_and_normalizes_whitespace() -> None:
    assert sanitize_untrusted("a\x00\x07b\x7fc\x80\x9fd") == "abcd"
    assert sanitize_untrusted("a\r\nb\tc") == "a b c"
    assert sanitize_untrusted("  a   b  ") == "a b"
    assert sanitize_untrusted("safe\u202etxt\u2066\u200b\u200e\ufeff") == "safetxt"
    assert sanitize_untrusted("Caf\u00e9 \u65e5\u672c") == "Caf\u00e9 \u65e5\u672c"


def test_sanitize_untrusted_truncates_bounded() -> None:
    long_text = "x" * 500
    result = sanitize_untrusted(long_text, max_len=20)
    assert len(result) == 20
    assert result.endswith("...")
    assert result == "x" * 17 + "..."

    assert sanitize_untrusted("abc", max_len=3) == "abc"
    assert sanitize_untrusted("abcdef", max_len=4) == "a..."
    assert sanitize_untrusted("abcdef", max_len=3) == "..."
    assert sanitize_untrusted("abcdef", max_len=2) == ".."
    assert sanitize_untrusted("abcdef", max_len=1) == "."
    assert sanitize_untrusted("abcdef", max_len=0) == ""
    assert sanitize_untrusted("abcdef", max_len=-1) == ""
    assert len(sanitize_untrusted(long_text, max_len="10")) <= 10  # type: ignore[arg-type]
    assert len(sanitize_untrusted(long_text, max_len=None)) == 300  # type: ignore[arg-type]
    assert len(sanitize_untrusted("a b c d e", max_len=5)) <= 5


class _FakeStream:
    def __init__(self, *, closed: bool = False, raise_on_reconfigure: bool = False) -> None:
        self.calls: list[dict[str, str]] = []
        self.writes = 0
        self.flushes = 0
        self.closed = closed
        self._raise = raise_on_reconfigure

    def reconfigure(self, **kwargs: str) -> None:
        self.calls.append(kwargs)
        if self._raise:
            raise OSError("cannot reconfigure")


def test_reconfigure_utf8_stdio_uses_reconfigure_without_writing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out = _FakeStream()
    err = _FakeStream()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    reconfigure_utf8_stdio()
    assert len(out.calls) == 1
    assert out.calls[0]["encoding"] == "utf-8"
    assert out.calls[0]["errors"] in ("replace", "backslashreplace")
    assert err.calls == out.calls
    assert out.writes == 0 and out.flushes == 0 and err.writes == 0 and err.flushes == 0


def test_reconfigure_utf8_stdio_tolerates_missing_and_failing_streams(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    closed = _FakeStream(closed=True, raise_on_reconfigure=True)
    raising = _FakeStream(raise_on_reconfigure=True)
    monkeypatch.setattr(sys, "stdout", closed)
    monkeypatch.setattr(sys, "stderr", raising)
    reconfigure_utf8_stdio()
    assert closed.calls == []
    assert len(raising.calls) == 1

    class _NoMethod:
        pass

    monkeypatch.setattr(sys, "stdout", _NoMethod())
    monkeypatch.setattr(sys, "stderr", None)
    reconfigure_utf8_stdio()


def test_text_module_imports_without_rich(no_rich: object) -> None:
    result = no_rich.run(  # type: ignore[attr-defined]
        [sys.executable, "-c", "import utils.text; print('ok')"]
    )
    assert result.returncode == 0
    assert result.stdout.strip() == "ok"
