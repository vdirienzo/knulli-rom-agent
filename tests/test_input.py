"""Tests for ui/input.py: key decoding, reader and terminal session."""

from __future__ import annotations

import io
import os
import pty
import select
import signal
import subprocess
import sys
import termios
import time
from pathlib import Path

import pytest

from ui.input import (
    EOF,
    KEY_BACKSPACE,
    KEY_CTRL_C,
    KEY_DOWN,
    KEY_ENTER,
    KEY_ESC,
    KEY_LEFT,
    KEY_RIGHT,
    KEY_SHIFT_TAB,
    KEY_SPACE,
    KEY_TAB,
    KEY_UP,
    Eof,
    Key,
    KeyDecoder,
    KeyReader,
    TerminalError,
    TerminalSession,
    WAKEUP,
    Wakeup,
    is_tty,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _drain(decoder: KeyDecoder, now: float | None = None) -> list[Key]:
    keys: list[Key] = []
    while True:
        key = decoder.next_key(now)
        if key is None:
            break
        keys.append(key)
    return keys


def _decode(data: bytes, **kwargs: object) -> list[Key]:
    decoder = KeyDecoder(**kwargs)  # type: ignore[arg-type]
    decoder.feed(data)
    return _drain(decoder)


def _termios_state(fd: int) -> tuple[object, ...]:
    attrs = termios.tcgetattr(fd)
    return (
        attrs[0],
        attrs[1],
        attrs[2],
        attrs[3],
        attrs[4],
        attrs[5],
        list(attrs[6]),
    )


def _read_until(fd: int, marker: bytes, timeout: float = 5.0) -> bytes:
    data = bytearray()
    deadline = time.monotonic() + timeout
    while marker not in data:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        readable, _, _ = select.select([fd], [], [], remaining)
        if not readable:
            break
        chunk = os.read(fd, 1024)
        if not chunk:
            break
        data.extend(chunk)
    return bytes(data)


def test_key_equality_hash_and_space() -> None:
    assert Key("up") == Key("up")
    assert hash(Key("up")) == hash(Key("up"))
    assert Key("up") != Key("down")
    assert Key("up") != Key("char", "a")
    space = Key("char", " ")
    assert space.name == "char"
    assert space.char == " "
    assert space == KEY_SPACE
    assert Key(name="char", char="a") == Key("char", "a")
    assert {Key("tab"): 1}[Key("tab")] == 1


def test_key_validation_and_sentinels() -> None:
    with pytest.raises(ValueError):
        Key("space")
    with pytest.raises(ValueError):
        Key("char")
    with pytest.raises(ValueError):
        Key("up", "x")
    assert Wakeup() is Wakeup()
    assert Eof() is Eof()
    assert Wakeup() is WAKEUP
    assert Eof() is EOF
    assert repr(Wakeup()) == "Wakeup"
    assert repr(Eof()) == "Eof"


@pytest.mark.parametrize("prefix", [b"\x1b[", b"\x1bO"])
def test_arrow_sequences_both_forms(prefix: bytes) -> None:
    data = (
        prefix
        + b"A"
        + prefix
        + b"B"
        + prefix
        + b"C"
        + prefix
        + b"D"
    )
    assert _decode(data) == [KEY_UP, KEY_DOWN, KEY_RIGHT, KEY_LEFT]


def test_arrow_sequence_split_across_feeds() -> None:
    decoder = KeyDecoder()
    produced: list[Key] = []
    for byte in b"\x1b[A":
        produced.extend(decoder.feed(bytes([byte])))
    assert produced == [KEY_UP]
    assert decoder.next_key() == KEY_UP
    assert decoder.next_key() is None


def test_tab_shift_tab_enter_space_backspace_and_ctrl_c() -> None:
    assert _decode(b"\x09") == [KEY_TAB]
    assert _decode(b"\x1b[Z") == [KEY_SHIFT_TAB]
    assert _decode(b"\x0d") == [KEY_ENTER]
    assert _decode(b"\x0a") == [KEY_ENTER]
    assert _decode(b"\x20") == [Key("char", " ")]
    assert _decode(b"\x7f") == [KEY_BACKSPACE]
    assert _decode(b"\x08") == [KEY_BACKSPACE]
    assert _decode(b"\x03") == [KEY_CTRL_C]
    assert _decode(b"a b\t") == [
        Key("char", "a"),
        Key("char", " "),
        Key("char", "b"),
        KEY_TAB,
    ]


def test_other_c0_controls_are_ignored() -> None:
    controls = bytes(
        value
        for value in range(0x20)
        if value not in (0x03, 0x08, 0x09, 0x0A, 0x0D, 0x1B)
    )
    assert _decode(controls + b"z") == [Key("char", "z")]


def test_unknown_csi_and_ss3_sequences_are_consumed() -> None:
    data = (
        b"\x1b[1;5C"
        b"\x1b[?25h"
        b"\x1b[99~"
        b"\x1b["
        b"2J"
        b"\x1bOX"
        b"\x1bOZ"
        b"\x1b[<0;1;1M"
        b"a"
    )
    assert _decode(data) == [Key("char", "a")]


def test_unknown_sequence_split_across_feeds() -> None:
    decoder = KeyDecoder()
    assert decoder.feed(b"\x1b[1;") == []
    assert decoder.feed(b"5C") == []
    assert decoder.feed(b"q") == [Key("char", "q")]
    assert decoder.next_key() == Key("char", "q")
    assert decoder.next_key() is None


def test_escape_followed_by_non_sequence_byte() -> None:
    decoder = KeyDecoder()
    produced = decoder.feed(b"\x1bq")
    assert produced == [KEY_ESC, Key("char", "q")]
    assert decoder.feed(b"\x1b\x1b") == [KEY_ESC]
    assert decoder.has_pending()


def test_utf8_multibyte_and_multiple_codepoints() -> None:
    decoded = _decode("ñá€".encode("utf-8"))
    assert decoded == [
        Key("char", "ñ"),
        Key("char", "á"),
        Key("char", "€"),
    ]
    assert _decode("mañana".encode("utf-8")) == [
        Key("char", char) for char in "mañana"
    ]


def test_utf8_split_across_every_byte() -> None:
    decoder = KeyDecoder()
    produced: list[Key] = []
    for byte in "ñá€".encode("utf-8"):
        produced.extend(decoder.feed(bytes([byte])))
    assert produced == [
        Key("char", "ñ"),
        Key("char", "á"),
        Key("char", "€"),
    ]
    assert decoder.has_pending()
    assert _drain(decoder) == produced
    assert not decoder.has_pending()


def test_utf8_split_after_lead_byte_waits() -> None:
    decoder = KeyDecoder()
    assert decoder.feed(b"\xc3") == []
    assert decoder.has_pending()
    assert decoder.feed(b"\xb1") == [Key("char", "ñ")]
    assert decoder.next_key() == Key("char", "ñ")
    assert not decoder.has_pending()


def test_invalid_utf8_is_discarded_without_breaking_state() -> None:
    decoder = KeyDecoder()
    assert decoder.feed(b"\xff\xfe") == []
    assert decoder.feed(b"\xc3(") == [Key("char", "(")]
    assert decoder.feed(b"\xe2\x28\xa1") == [Key("char", "(")]
    assert decoder.feed(b"\xed\xa0\x80") == []
    assert decoder.feed(b"\xc0\xaf") == []
    assert decoder.feed(b"\x80") == []
    data = b"a\xff" + "é".encode("utf-8") + b"\xc3(" + b"b"
    assert decoder.feed(data) == [
        Key("char", "a"),
        Key("char", "é"),
        Key("char", "("),
        Key("char", "b"),
    ]


def test_escape_timeout_with_fake_clock(fake_clock: object) -> None:
    clock = fake_clock
    decoder = KeyDecoder(esc_timeout_s=0.08, clock=clock)  # type: ignore[arg-type]
    assert decoder.feed(b"\x1b") == []
    assert decoder.next_key() is None
    clock.advance(0.079)  # type: ignore[attr-defined]
    assert decoder.next_key() is None
    clock.advance(0.002)  # type: ignore[attr-defined]
    assert decoder.next_key() == KEY_ESC
    assert decoder.next_key() is None


def test_escape_timeout_flush_method_and_window_configurable(
    fake_clock: object,
) -> None:
    clock = fake_clock
    decoder = KeyDecoder(esc_timeout_s=0.05, clock=clock)  # type: ignore[arg-type]
    decoder.feed(b"\x1b")
    assert decoder.flush_timeout(0.049) is None
    flushed = decoder.flush_timeout(0.05)
    assert flushed == KEY_ESC
    assert decoder.next_key(0.05) == KEY_ESC
    assert decoder.next_key(0.05) is None


def test_escape_sequence_completed_before_timeout_is_not_esc(
    fake_clock: object,
) -> None:
    clock = fake_clock
    decoder = KeyDecoder(esc_timeout_s=0.08, clock=clock)  # type: ignore[arg-type]
    assert decoder.feed(b"\x1b") == []
    clock.advance(0.079)  # type: ignore[attr-defined]
    assert decoder.feed(b"[A") == [KEY_UP]
    assert decoder.next_key(0.079) == KEY_UP
    assert decoder.next_key(0.2) is None


def test_escape_timeout_then_next_byte_reprocessed(fake_clock: object) -> None:
    clock = fake_clock
    decoder = KeyDecoder(esc_timeout_s=0.08, clock=clock)  # type: ignore[arg-type]
    decoder.feed(b"\x1b")
    clock.advance(0.08)  # type: ignore[attr-defined]
    produced = decoder.feed(b"q")
    assert produced == [KEY_ESC, Key("char", "q")]


def test_has_pending_tracks_queue_and_partial_state(fake_clock: object) -> None:
    clock = fake_clock
    decoder = KeyDecoder(clock=clock)  # type: ignore[arg-type]
    assert not decoder.has_pending()
    assert decoder.feed(b"\xc3") == []
    assert decoder.has_pending()
    assert decoder.feed(b"\xb1") == [Key("char", "ñ")]
    assert decoder.has_pending()
    assert decoder.next_key() == Key("char", "ñ")
    assert not decoder.has_pending()
    assert decoder.feed(b"\x1b") == []
    assert decoder.has_pending()
    clock.advance(0.08)  # type: ignore[attr-defined]
    assert decoder.next_key() == KEY_ESC
    assert not decoder.has_pending()


def test_end_of_stream_discards_partial_sequences(fake_clock: object) -> None:
    clock = fake_clock
    decoder = KeyDecoder(clock=clock)  # type: ignore[arg-type]
    decoder.feed(b"\xc3")
    decoder.end_of_stream()
    assert decoder.next_key() is None
    decoder.feed(b"\x1b[")
    decoder.end_of_stream()
    assert decoder.next_key() is None
    decoder2 = KeyDecoder(esc_timeout_s=0.08, clock=clock)  # type: ignore[arg-type]
    decoder2.feed(b"\x1b")
    decoder2.end_of_stream()
    assert decoder2.next_key() is None
    clock.advance(0.08)  # type: ignore[attr-defined]
    assert decoder2.next_key() == KEY_ESC


def test_reader_bytesio_scripted_lines_with_accents_and_eof() -> None:
    data = "hola\nmañana\n".encode("utf-8")
    reader = KeyReader(io.BytesIO(data))
    events: list[object] = []
    for _ in range(200):
        event = reader.poll_key(0)
        events.append(event)
        if isinstance(event, Eof):
            break
    else:
        pytest.fail("reader did not reach EOF")
    expected = [Key("char", char) for char in "hola"] + [KEY_ENTER]
    expected += [Key("char", char) for char in "mañana"] + [KEY_ENTER]
    assert events[:-1] == expected
    assert events[-1] is EOF
    assert reader.poll_key(0) is EOF


def test_reader_missing_final_newline_yields_eof_after_chars() -> None:
    reader = KeyReader(io.BytesIO("fin".encode("utf-8")))
    events: list[object] = []
    for _ in range(20):
        event = reader.poll_key(0)
        events.append(event)
        if isinstance(event, Eof):
            break
    assert events == [Key("char", "f"), Key("char", "i"), Key("char", "n"), EOF]


class _ChunkStream:
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = list(chunks)
        self.read_calls = 0

    def read(self, size: int = -1) -> bytes:
        self.read_calls += 1
        if self._chunks:
            return self._chunks.pop(0)
        return b""


def test_reader_chunked_stream_reassembles_split_sequences() -> None:
    stream = _ChunkStream([b"\xc3", b"\xb1", b"\x1b[", b"A", b"", b""])
    reader = KeyReader(stream)
    collected: list[object] = []
    for _ in range(20):
        event = reader.poll_key(0)
        collected.append(event)
        if isinstance(event, Eof):
            break
    assert collected == [Key("char", "ñ"), KEY_UP, EOF]
    assert stream.read_calls >= 4


def test_reader_escape_timeout_with_fake_clock_and_stream(
    fake_clock: object,
) -> None:
    clock = fake_clock
    reader = KeyReader(
        io.BytesIO(b"\x1b"),
        esc_timeout_s=0.08,
        clock=clock,  # type: ignore[arg-type]
    )
    assert reader.poll_key(0) is None
    clock.advance(0.079)  # type: ignore[attr-defined]
    assert reader.poll_key(0) is None
    clock.advance(0.002)  # type: ignore[attr-defined]
    assert reader.poll_key(0) == KEY_ESC
    assert reader.poll_key(0) is EOF


def test_reader_pipe_reads_bytes_until_eof() -> None:
    read_fd, write_fd = os.pipe()
    try:
        reader = KeyReader(read_fd)
        assert reader.poll_key(0) is None
        os.write(write_fd, "café\n".encode("utf-8"))
        os.close(write_fd)
        write_fd = -1
        events: list[object] = []
        for _ in range(50):
            event = reader.poll_key(0.1)
            if event is None:
                continue
            events.append(event)
            if isinstance(event, Eof):
                break
        assert events == [
            Key("char", "c"),
            Key("char", "a"),
            Key("char", "f"),
            Key("char", "é"),
            KEY_ENTER,
            EOF,
        ], events
        assert reader.poll_key(0) is EOF
    finally:
        if write_fd >= 0:
            os.close(write_fd)
        os.close(read_fd)


def test_reader_stalled_escape_in_pipe_times_out_with_fake_clock(
    fake_clock: object,
) -> None:
    clock = fake_clock
    read_fd, write_fd = os.pipe()
    try:
        reader = KeyReader(
            read_fd,
            esc_timeout_s=0.08,
            clock=clock,  # type: ignore[arg-type]
        )
        os.write(write_fd, b"\x1b")
        assert reader.poll_key(0.1) is None
        clock.advance(0.08)  # type: ignore[attr-defined]
        assert reader.poll_key(0) == KEY_ESC
    finally:
        os.close(write_fd)
        os.close(read_fd)


def test_reader_wait_with_wake_fd_returns_and_drains_wakeup() -> None:
    read_fd, write_fd = os.pipe()
    wake_r, wake_w = os.pipe()
    try:
        reader = KeyReader(read_fd)
        os.write(wake_w, b"x")
        event = reader.wait(0.5, wake_fd=wake_r)
        assert isinstance(event, Wakeup)
        assert event is WAKEUP
        assert reader.wait(0, wake_fd=wake_r) is None
    finally:
        for fd in (read_fd, write_fd, wake_r, wake_w):
            os.close(fd)


def test_non_tty_session_is_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    read_fd, write_fd = os.pipe()
    before_winch = signal.getsignal(signal.SIGWINCH)
    before_tstp = signal.getsignal(signal.SIGTSTP)
    try:
        with TerminalSession(read_fd) as session:
            assert session.is_tty is False
            assert session.wake_fd is None
            assert session.resized is False
            assert session.shutdown is False
            assert session.consume_resize() is False
            assert session.consume_shutdown() is False
            assert signal.getsignal(signal.SIGWINCH) is before_winch
            assert signal.getsignal(signal.SIGTSTP) is before_tstp
            reader = KeyReader(read_fd)
            assert session.wait(0, reader) is None
        assert is_tty(read_fd) is False
        assert is_tty(io.BytesIO()) is False
        assert is_tty(None) is False
    finally:
        os.close(read_fd)
        os.close(write_fd)


def test_pty_session_modes_ctrl_c_resize_and_restore() -> None:
    master_fd, slave_fd = pty.openpty()
    try:
        before_termios = _termios_state(slave_fd)
        signals = (
            signal.SIGWINCH,
            signal.SIGINT,
            signal.SIGTERM,
            signal.SIGHUP,
            signal.SIGTSTP,
            signal.SIGQUIT,
        )
        before_signals = {signum: signal.getsignal(signum) for signum in signals}
        assert is_tty(slave_fd) is True
        with TerminalSession(slave_fd) as session:
            assert session.is_tty is True
            assert session.fd == slave_fd
            assert isinstance(session.wake_fd, int)
            attrs = termios.tcgetattr(slave_fd)
            iflag, _oflag, _cflag, lflag, _ispeed, _ospeed, cc = attrs
            assert not (
                lflag
                & (
                    termios.ECHO
                    | termios.ICANON
                    | termios.ISIG
                    | termios.IEXTEN
                )
            )
            assert not (
                iflag
                & (
                    termios.IXON
                    | termios.ICRNL
                    | termios.INLCR
                    | termios.IGNCR
                )
            )
            assert cc[termios.VMIN] == 1
            assert cc[termios.VTIME] == 0
            assert signal.getsignal(signal.SIGTSTP) == signal.SIG_IGN
            assert signal.getsignal(signal.SIGQUIT) == signal.SIG_IGN
            for signum in (
                signal.SIGWINCH,
                signal.SIGINT,
                signal.SIGTERM,
                signal.SIGHUP,
            ):
                assert signal.getsignal(signum) != before_signals[signum]

            reader = KeyReader(slave_fd)
            os.write(master_fd, b"\x03")
            assert reader.poll_key(1.0) == KEY_CTRL_C
            assert session.shutdown is False
            assert session.resized is False
            assert session.consume_shutdown() is False

            os.write(master_fd, b"\x1b[A")
            assert reader.poll_key(1.0) == KEY_UP

            os.kill(os.getpid(), signal.SIGWINCH)
            assert isinstance(reader.wait(1.0, wake_fd=session.wake_fd), Wakeup)
            assert session.consume_resize() is True
            assert session.consume_resize() is False

            os.kill(os.getpid(), signal.SIGWINCH)
            assert isinstance(session.wait(1.0), Wakeup)
            assert session.consume_resize() is True

            assert session.wait(0) is None
            assert session.consume_shutdown() is False
        assert _termios_state(slave_fd) == before_termios
        for signum, previous in before_signals.items():
            assert signal.getsignal(signum) == previous
    finally:
        os.close(master_fd)
        os.close(slave_fd)


def test_pty_session_restores_after_exception() -> None:
    master_fd, slave_fd = pty.openpty()
    try:
        before_termios = _termios_state(slave_fd)
        before_winch = signal.getsignal(signal.SIGWINCH)
        before_tstp = signal.getsignal(signal.SIGTSTP)
        with pytest.raises(RuntimeError, match="boom"):
            with TerminalSession(slave_fd):
                attrs = termios.tcgetattr(slave_fd)
                assert attrs[3] & termios.ISIG == 0
                raise RuntimeError("boom")
        assert _termios_state(slave_fd) == before_termios
        assert signal.getsignal(signal.SIGWINCH) == before_winch
        assert signal.getsignal(signal.SIGTSTP) == before_tstp
    finally:
        os.close(master_fd)
        os.close(slave_fd)


def test_pty_tcgetattr_failure_raises_terminal_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    master_fd, slave_fd = pty.openpty()
    try:
        def fail_getattr(*_args: object, **_kwargs: object) -> object:
            raise termios.error("get failed")

        monkeypatch.setattr(termios, "tcgetattr", fail_getattr)
        with pytest.raises(TerminalError, match="terminal"):
            with TerminalSession(slave_fd):
                pass
    finally:
        monkeypatch.undo()
        os.close(master_fd)
        os.close(slave_fd)


def test_pty_tcsetattr_failure_raises_terminal_error_and_leaves_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    master_fd, slave_fd = pty.openpty()
    try:
        before_termios = _termios_state(slave_fd)
        before_winch = signal.getsignal(signal.SIGWINCH)

        def fail_setattr(*_args: object, **_kwargs: object) -> object:
            raise termios.error("set failed")

        monkeypatch.setattr(termios, "tcsetattr", fail_setattr)
        with pytest.raises(TerminalError, match="terminal"):
            with TerminalSession(slave_fd):
                pass
        monkeypatch.undo()
        assert _termios_state(slave_fd) == before_termios
        assert signal.getsignal(signal.SIGWINCH) == before_winch
    finally:
        monkeypatch.undo()
        os.close(master_fd)
        os.close(slave_fd)


CHILD_SCRIPT = r"""
import os
import sys
from ui.input import Eof, KeyReader, TerminalSession, Wakeup


def main():
    with TerminalSession(0) as session:
        reader = KeyReader(0)
        os.write(2, b"READY\n")
        while True:
            event = reader.wait(5.0, wake_fd=session.wake_fd)
            if session.consume_shutdown():
                break
            if isinstance(event, Wakeup):
                continue
            if event is None or isinstance(event, Eof):
                break
    os.write(2, b"DONE\n")
    return 0


sys.exit(main())
"""


def test_pty_subprocess_sigterm_restores_termios(
    subprocess_env: dict[str, str],
) -> None:
    master_fd, slave_fd = pty.openpty()
    process: subprocess.Popen[bytes] | None = None
    try:
        original = _termios_state(slave_fd)
        process = subprocess.Popen(
            [sys.executable, "-c", CHILD_SCRIPT],
            stdin=slave_fd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(REPO_ROOT),
            env=dict(subprocess_env),
        )
        assert process.stderr is not None
        error_fd = process.stderr.fileno()
        ready = _read_until(error_fd, b"READY\n", timeout=5.0)
        assert b"READY" in ready, ready
        active_attrs = termios.tcgetattr(slave_fd)
        assert active_attrs[3] & termios.ISIG == 0
        process.send_signal(signal.SIGTERM)
        returncode = process.wait(timeout=5.0)
        assert returncode == 0
        tail = bytearray()
        while True:
            chunk = os.read(error_fd, 4096)
            if not chunk:
                break
            tail.extend(chunk)
        assert b"DONE" in tail
        assert _termios_state(slave_fd) == original
    finally:
        if process is not None and process.poll() is None:
            process.kill()
            try:
                process.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                pass
        if process is not None:
            for stream in (process.stdout, process.stderr):
                if stream is not None:
                    stream.close()
        os.close(master_fd)
        os.close(slave_fd)
