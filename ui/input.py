"""Keyboard input decoding and terminal session management.

This module is standard-library only.  It provides:

* ``Key``: immutable key token produced by the decoder.
* ``KeyDecoder``: pure incremental byte-to-key state machine.
* ``KeyReader``: select-driven reader over an fd or binary stream.
* ``TerminalSession``: context manager owning termios, signal handlers and
  the non-blocking self-pipe used to wake ``select`` on signals.
* ``is_tty``: small helper reporting whether a stream/fd is a terminal.
"""

from __future__ import annotations

import errno
import io
import os
import select
import signal
import termios
import time
import unicodedata
from collections import deque
from dataclasses import dataclass
from typing import Callable, ClassVar


KEY_NAMES = frozenset(
    {
        "up",
        "down",
        "left",
        "right",
        "tab",
        "shift_tab",
        "enter",
        "backspace",
        "esc",
        "ctrl_c",
        "page_up",
        "page_down",
        "char",
    }
)


@dataclass(frozen=True)
class Key:
    """A decoded key token.

    Printable characters use ``name="char"`` and store the decoded text in
    ``char``.  The space bar is ``Key("char", " ")`` and is not a separate
    key name.
    """

    name: str
    char: str | None = None

    def __post_init__(self) -> None:
        if self.name not in KEY_NAMES:
            raise ValueError(f"Unknown key name: {self.name!r}")
        if self.name == "char":
            if not isinstance(self.char, str) or not self.char:
                raise ValueError("A char key requires a non-empty char value")
        elif self.char is not None:
            raise ValueError("Only char keys may carry a char value")


class Wakeup:
    """Sentinel returned when the wakeup fd becomes readable."""

    __slots__ = ()
    _instance: ClassVar[Wakeup | None] = None

    def __new__(cls) -> Wakeup:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "Wakeup"


class Eof:
    """Sentinel returned when the input stream reaches end of file."""

    __slots__ = ()
    _instance: ClassVar[Eof | None] = None

    def __new__(cls) -> Eof:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "Eof"


WAKEUP = Wakeup()
EOF = Eof()

KEY_UP = Key("up")
KEY_DOWN = Key("down")
KEY_LEFT = Key("left")
KEY_RIGHT = Key("right")
KEY_TAB = Key("tab")
KEY_SHIFT_TAB = Key("shift_tab")
KEY_ENTER = Key("enter")
KEY_BACKSPACE = Key("backspace")
KEY_ESC = Key("esc")
KEY_CTRL_C = Key("ctrl_c")
KEY_PAGE_UP = Key("page_up")
KEY_PAGE_DOWN = Key("page_down")
KEY_SPACE = Key("char", " ")


_CSI_KEYS: dict[bytes, Key] = {
    b"\x1b[A": KEY_UP,
    b"\x1b[B": KEY_DOWN,
    b"\x1b[C": KEY_RIGHT,
    b"\x1b[D": KEY_LEFT,
    b"\x1b[Z": KEY_SHIFT_TAB,
}

_SS3_KEYS: dict[bytes, Key] = {
    b"\x1bOA": KEY_UP,
    b"\x1bOB": KEY_DOWN,
    b"\x1bOC": KEY_RIGHT,
    b"\x1bOD": KEY_LEFT,
}


class KeyDecoder:
    """Incremental decoder from raw terminal bytes to queued ``Key`` values.

    The decoder is pure with respect to the terminal: feed it bytes with
    ``feed`` and drain decoded keys with ``next_key``.  A lone ESC is held
    until ``esc_timeout_s`` elapses (measured with the injected ``clock``)
    before it becomes ``Key("esc")``.  Complete UTF-8 sequences split across
    several ``feed`` calls are reassembled; invalid bytes are discarded.
    Unknown CSI/SS3 sequences are consumed completely and ignored.
    """

    def __init__(
        self,
        esc_timeout_s: float = 0.08,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if esc_timeout_s < 0:
            raise ValueError("esc_timeout_s must be non-negative")
        self.esc_timeout_s = float(esc_timeout_s)
        self._clock = clock
        self._buf = bytearray()
        self._keys: deque[Key] = deque()
        self._esc_since: float | None = None

    def feed(self, data: bytes) -> list[Key]:
        """Consume raw bytes and return the keys newly produced by this call."""
        if isinstance(data, str):
            raise TypeError("KeyDecoder.feed expects bytes, not str")
        payload = bytes(data)
        now = self._clock()
        before = len(self._keys)
        self._expire_escape(now)
        if payload:
            self._buf.extend(payload)
        self._process(now)
        if len(self._buf) == 1 and self._buf[0] == 0x1B and self._esc_since is None:
            self._esc_since = now
        return list(self._keys)[before:]

    def next_key(self, now: float | None = None) -> Key | None:
        """Return the next queued key, flushing an expired lone ESC first."""
        current = self._clock() if now is None else float(now)
        self._expire_escape(current)
        if self._keys:
            return self._keys.popleft()
        return None

    def flush_timeout(self, now: float | None = None) -> Key | None:
        """Emit ``esc`` if a lone ESC has exceeded the timeout.

        The emitted key is queued and also returned for convenience.
        """
        current = self._clock() if now is None else float(now)
        return self._expire_escape(current)

    def end_of_stream(self) -> None:
        """Finalize decoding at EOF.

        A lone ESC is kept pending so its normal timeout still applies; any
        other partial sequence is discarded.
        """
        if len(self._buf) == 1 and self._buf[0] == 0x1B:
            return
        self._buf.clear()
        self._esc_since = None

    def has_pending(self) -> bool:
        """Return True if keys are queued or an incomplete sequence is buffered."""
        return bool(self._keys) or bool(self._buf)

    @property
    def escape_deadline(self) -> float | None:
        """Absolute clock time at which a pending lone ESC expires."""
        if (
            len(self._buf) == 1
            and self._buf[0] == 0x1B
            and self._esc_since is not None
        ):
            return self._esc_since + self.esc_timeout_s
        return None

    def _expire_escape(self, now: float) -> Key | None:
        if (
            len(self._buf) == 1
            and self._buf[0] == 0x1B
            and self._esc_since is not None
            and now - self._esc_since >= self.esc_timeout_s
        ):
            del self._buf[:1]
            self._esc_since = None
            self._keys.append(KEY_ESC)
            return KEY_ESC
        return None

    def _process(self, now: float) -> None:
        buf = self._buf
        while buf:
            byte = buf[0]
            if byte == 0x1B:
                if len(buf) == 1:
                    if self._esc_since is None:
                        self._esc_since = now
                    return
                self._esc_since = None
                second = buf[1]
                if second == 0x5B:  # '['
                    index = 2
                    final: int | None = None
                    malformed = False
                    while index < len(buf):
                        candidate = buf[index]
                        if 0x20 <= candidate <= 0x3F:
                            index += 1
                            continue
                        if 0x40 <= candidate <= 0x7E:
                            final = candidate
                            break
                        malformed = True
                        break
                    if malformed:
                        del buf[:2]
                        continue
                    if final is None:
                        return
                    sequence = bytes(buf[: index + 1])
                    del buf[: index + 1]
                    key = _CSI_KEYS.get(sequence)
                    if key is not None:
                        self._keys.append(key)
                    continue
                if second == 0x4F:  # 'O'
                    if len(buf) < 3:
                        return
                    third = buf[2]
                    if 0x40 <= third <= 0x7E:
                        sequence = bytes(buf[:3])
                        del buf[:3]
                        key = _SS3_KEYS.get(sequence)
                        if key is not None:
                            self._keys.append(key)
                    else:
                        del buf[:2]
                    continue
                # ESC followed by an unrelated byte: emit ESC and reprocess.
                self._keys.append(KEY_ESC)
                del buf[:1]
                continue
            if byte == 0x09:
                del buf[:1]
                self._keys.append(KEY_TAB)
            elif byte in (0x0D, 0x0A):
                del buf[:1]
                self._keys.append(KEY_ENTER)
            elif byte == 0x03:
                del buf[:1]
                self._keys.append(KEY_CTRL_C)
            elif byte == 0x20:
                del buf[:1]
                self._keys.append(KEY_SPACE)
            elif byte in (0x7F, 0x08):
                del buf[:1]
                self._keys.append(KEY_BACKSPACE)
            elif byte < 0x20:
                del buf[:1]
            elif byte < 0x80:
                del buf[:1]
                self._keys.append(Key("char", chr(byte)))
            else:
                if not self._consume_utf8(buf):
                    return

    def _consume_utf8(self, buf: bytearray) -> bool:
        lead = buf[0]
        if lead < 0xC2 or lead > 0xF4:
            del buf[:1]
            return True
        if lead <= 0xDF:
            needed = 2
        elif lead <= 0xEF:
            needed = 3
        else:
            needed = 4
        available = len(buf)
        for index in range(1, min(available, needed)):
            if not 0x80 <= buf[index] <= 0xBF:
                del buf[:1]
                return True
        if available < needed:
            return False
        candidate = bytes(buf[:needed])
        try:
            text = candidate.decode("utf-8")
        except UnicodeDecodeError:
            del buf[:1]
            return True
        del buf[:needed]
        if len(text) == 1 and unicodedata.category(text) != "Cc":
            self._keys.append(Key("char", text))
        return True


def _drain_fd(fd: int, limit: int = 64) -> int:
    """Read and discard currently available bytes from a wakeup fd."""
    total = 0
    for _ in range(limit):
        try:
            readable, _, _ = select.select([fd], [], [], 0)
        except (OSError, ValueError):
            break
        if not readable:
            break
        try:
            chunk = os.read(fd, 64)
        except (BlockingIOError, InterruptedError):
            continue
        except OSError:
            break
        if not chunk:
            break
        total += len(chunk)
    return total


def is_tty(stream: object) -> bool:
    """Return True if ``stream`` (fd or file object) refers to a terminal."""
    if stream is None:
        return False
    fd: int | None = None
    if isinstance(stream, int) and not isinstance(stream, bool):
        fd = stream
    else:
        fileno = getattr(stream, "fileno", None)
        if callable(fileno):
            try:
                candidate = fileno()
            except (AttributeError, OSError, ValueError, io.UnsupportedOperation):
                candidate = None
            if isinstance(candidate, int) and not isinstance(candidate, bool):
                fd = candidate
    if fd is None:
        isatty = getattr(stream, "isatty", None)
        if callable(isatty):
            try:
                return bool(isatty())
            except (OSError, ValueError):
                return False
        return False
    try:
        return os.isatty(fd)
    except (OSError, ValueError):
        return False


class KeyReader:
    """Read key events from an fd or binary stream without blocking forever.

    ``stream_or_fd`` may be an integer fd, a binary stream with ``fileno`` or
    an in-memory stream such as ``io.BytesIO``.  ``wait`` polls the input and
    an optional wakeup fd with ``select``; ``poll_key`` is the shortcut
    without a wakeup fd.  Return values are ``Key``, ``Wakeup``, ``Eof`` or
    ``None`` on timeout.
    """

    def __init__(
        self,
        stream_or_fd: object,
        *,
        esc_timeout_s: float = 0.08,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._clock = clock
        self._decoder = KeyDecoder(esc_timeout_s, clock)
        self._fd: int | None = None
        self._stream: object | None = None
        if isinstance(stream_or_fd, int) and not isinstance(stream_or_fd, bool):
            self._fd = stream_or_fd
        else:
            candidate = stream_or_fd
            if isinstance(candidate, io.TextIOBase) and hasattr(candidate, "buffer"):
                candidate = candidate.buffer
            self._stream = candidate
            fileno = getattr(candidate, "fileno", None)
            if callable(fileno):
                try:
                    fd_value = fileno()
                except (AttributeError, OSError, ValueError, io.UnsupportedOperation):
                    fd_value = None
                if (
                    isinstance(fd_value, int)
                    and not isinstance(fd_value, bool)
                    and fd_value >= 0
                ):
                    self._fd = fd_value
        self._eof = False

    def poll_key(self, timeout_s: float = 0.0) -> Key | Wakeup | Eof | None:
        """Read a key or event without a wakeup fd."""
        return self.wait(timeout_s, wake_fd=None)

    def wait(
        self,
        timeout_s: float | None,
        wake_fd: int | None = None,
    ) -> Key | Wakeup | Eof | None:
        """Wait up to ``timeout_s`` for a key, wakeup or EOF."""
        start = self._clock()
        deadline = (
            None
            if timeout_s is None
            else start + max(0.0, float(timeout_s))
        )
        while True:
            now = self._clock()
            key = self._decoder.next_key(now)
            if key is not None:
                return key
            if self._eof:
                escape_deadline = self._decoder.escape_deadline
                if escape_deadline is not None:
                    if deadline is not None and now >= deadline:
                        return None
                    target = (
                        escape_deadline
                        if deadline is None
                        else min(deadline, escape_deadline)
                    )
                    wait_s = max(0.0, target - now)
                    if wait_s <= 0.0:
                        continue
                    if self._fd is not None:
                        if wake_fd is not None:
                            readable, _, _ = select.select(
                                [wake_fd], [], [], wait_s
                            )
                            if readable:
                                _drain_fd(wake_fd)
                                return WAKEUP
                        elif self._clock is time.monotonic:
                            select.select([], [], [], wait_s)
                        else:
                            return None
                    elif self._clock is time.monotonic:
                        select.select([], [], [], wait_s)
                    else:
                        return None
                    if self._clock() > now:
                        continue
                    return None
                return EOF
            deadline_reached = deadline is not None and now >= deadline
            if deadline_reached:
                wait_s: float | None = 0.0
            else:
                wait_s = (
                    None if deadline is None else max(0.0, deadline - now)
                )
                escape_deadline = self._decoder.escape_deadline
                if escape_deadline is not None:
                    remaining = max(0.0, escape_deadline - now)
                    wait_s = (
                        remaining
                        if wait_s is None
                        else min(wait_s, remaining)
                    )
            if self._fd is None:
                data = self._read_stream()
                if data is None:
                    return None
                if not data:
                    self._mark_eof()
                    continue
                self._decoder.feed(data)
                continue
            read_fds = [self._fd]
            if wake_fd is not None and wake_fd != self._fd:
                read_fds.append(wake_fd)
            try:
                readable, _, _ = select.select(read_fds, [], [], wait_s)
            except InterruptedError:
                continue
            except OSError as exc:
                if exc.errno == errno.EINTR:
                    continue
                raise
            if wake_fd is not None and wake_fd != self._fd and wake_fd in readable:
                _drain_fd(wake_fd)
                return WAKEUP
            if self._fd in readable:
                try:
                    data = os.read(self._fd, 64)
                except (InterruptedError, BlockingIOError):
                    continue
                if not data:
                    self._mark_eof()
                    continue
                self._decoder.feed(data)
                continue
            # Nothing was readable within the waited time.
            if deadline_reached or wait_s == 0.0:
                return None
            if self._clock() > now:
                continue
            return None

    def has_pending(self) -> bool:
        """Return True if a key or partial sequence is buffered."""
        return self._decoder.has_pending()

    @property
    def eof(self) -> bool:
        """Whether the input stream has reached end of file."""
        return bool(self._eof)

    def feed(self, data: bytes) -> list[Key]:
        """Feed bytes directly to the decoder (useful in scripted tests)."""
        return self._decoder.feed(data)

    def _read_stream(self) -> bytes | None:
        stream = self._stream
        if stream is None:
            return b""
        read = getattr(stream, "read", None)
        if not callable(read):
            return b""
        try:
            data = read(64)
        except (BlockingIOError, InterruptedError):
            return None
        except ValueError:
            return b""
        if data is None:
            return None
        if isinstance(data, str):
            return data.encode("utf-8")
        return bytes(data)

    def _mark_eof(self) -> None:
        if not self._eof:
            self._decoder.end_of_stream()
            self._eof = True


class TerminalError(Exception):
    """Raised when the terminal cannot be configured or restored."""


class TerminalSession:
    """Context manager owning termios, signals and the self-pipe.

    For non-TTY fds the session is a no-op: no termios change, no signal
    handlers and no self-pipe are installed.  For real terminals the original
    termios state and signal handlers are restored on every exit path.
    """

    def __init__(self, fd: int = 0) -> None:
        if not isinstance(fd, int) or isinstance(fd, bool):
            fileno = getattr(fd, "fileno", None)
            if callable(fileno):
                try:
                    fd = fileno()
                except (OSError, ValueError, io.UnsupportedOperation) as exc:
                    raise TerminalError(
                        f"Failed to resolve terminal fd: {exc}"
                    ) from exc
            else:
                raise TerminalError("TerminalSession requires a file descriptor")
        self.fd = int(fd)
        self.is_tty = is_tty(self.fd)
        self._active = False
        self._opened = False
        self._original_termios: list[object] | None = None
        self._wake_r: int | None = None
        self._wake_w: int | None = None
        self._saved_handlers: dict[int, object] = {}
        self._previous_wakeup_fd: int | None = None
        self._resized = False
        self._shutdown = False

    @property
    def wake_fd(self) -> int | None:
        """Read end of the self-pipe, or None outside an active TTY session."""
        return self._wake_r

    @property
    def resized(self) -> bool:
        return self._resized

    @property
    def shutdown(self) -> bool:
        return self._shutdown

    def consume_resize(self) -> bool:
        """Return and clear the pending SIGWINCH flag."""
        flag = self._resized
        self._resized = False
        return flag

    def consume_shutdown(self) -> bool:
        """Return and clear the pending shutdown-signal flag."""
        flag = self._shutdown
        self._shutdown = False
        return flag

    def __enter__(self) -> TerminalSession:
        self.open()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> bool:
        self.close()
        return False

    def open(self) -> TerminalSession:
        if self._opened:
            return self
        self.is_tty = is_tty(self.fd)
        if not self.is_tty:
            self._opened = True
            self._active = True
            return self
        try:
            original = termios.tcgetattr(self.fd)
        except (termios.error, OSError) as exc:
            raise TerminalError(
                f"Failed to read terminal attributes: {exc}"
            ) from exc
        self._original_termios = original
        try:
            self._apply_termios(original)
        except (termios.error, OSError) as exc:
            try:
                termios.tcsetattr(self.fd, termios.TCSANOW, original)
            except (termios.error, OSError):
                pass
            self._original_termios = None
            raise TerminalError(
                f"Failed to configure terminal mode: {exc}"
            ) from exc
        try:
            self._install_signals()
        except Exception as exc:
            self._restore_termios_best_effort()
            self._restore_signals_best_effort()
            self._restore_wakeup_fd_best_effort()
            self._close_pipe()
            if isinstance(exc, TerminalError):
                raise
            raise TerminalError(
                f"Failed to install terminal signal handling: {exc}"
            ) from exc
        self._opened = True
        self._active = True
        return self

    def close(self) -> None:
        if not self._opened and not self._active:
            self._close_pipe()
            return
        errors: list[str] = []
        if self._original_termios is not None:
            try:
                termios.tcsetattr(
                    self.fd, termios.TCSANOW, self._original_termios
                )
            except (termios.error, OSError) as exc:
                errors.append(f"restore termios: {exc}")
            finally:
                self._original_termios = None
        for signum, previous in list(self._saved_handlers.items()):
            try:
                signal.signal(signum, previous)  # type: ignore[arg-type]
            except (OSError, ValueError) as exc:
                errors.append(f"restore signal {signum}: {exc}")
        self._saved_handlers.clear()
        if self._previous_wakeup_fd is not None:
            target = (
                self._previous_wakeup_fd
                if self._previous_wakeup_fd >= 0
                else -1
            )
            try:
                signal.set_wakeup_fd(target)
            except (OSError, ValueError) as exc:
                errors.append(f"restore wakeup fd: {exc}")
            self._previous_wakeup_fd = None
        self._close_pipe()
        self._active = False
        self._opened = False
        self.is_tty = is_tty(self.fd)
        if errors:
            raise TerminalError(
                "Failed to restore terminal: " + "; ".join(errors)
            )

    def wait(
        self,
        timeout_s: float | None,
        reader: KeyReader | None = None,
    ) -> Key | Wakeup | Eof | None:
        """Wait for an input event or a signal wakeup.

        When a reader is supplied the call delegates to
        ``reader.wait(timeout_s, wake_fd=self.wake_fd)``.  Without a reader
        it only watches the self-pipe and returns ``Wakeup`` or ``None``.
        """
        if reader is not None:
            if self._wake_r is not None:
                return reader.wait(timeout_s, wake_fd=self._wake_r)
            return reader.wait(timeout_s)
        if self._wake_r is None:
            return None
        try:
            readable, _, _ = select.select([self._wake_r], [], [], timeout_s)
        except InterruptedError:
            return None
        if not readable:
            return None
        _drain_fd(self._wake_r)
        return WAKEUP

    def drain_wakeup(self) -> int:
        """Drain all pending bytes from the self-pipe."""
        if self._wake_r is None:
            return 0
        return _drain_fd(self._wake_r)

    def _apply_termios(self, original: list[object]) -> None:
        attrs = list(original)
        lflag = int(attrs[3])
        lflag &= ~(
            termios.ECHO
            | termios.ICANON
            | termios.ISIG
            | termios.IEXTEN
        )
        attrs[3] = lflag
        iflag = int(attrs[0])
        iflag &= ~(
            termios.IXON
            | termios.ICRNL
            | termios.INLCR
            | termios.IGNCR
        )
        attrs[0] = iflag
        cc = list(attrs[6])  # type: ignore[arg-type]
        cc[termios.VMIN] = 1
        cc[termios.VTIME] = 0
        attrs[6] = cc
        termios.tcsetattr(self.fd, termios.TCSANOW, attrs)

    def _install_signals(self) -> None:
        read_fd, write_fd = os.pipe()
        try:
            os.set_blocking(read_fd, False)
            os.set_blocking(write_fd, False)
        except OSError:
            pass
        self._wake_r = read_fd
        self._wake_w = write_fd
        try:
            previous = signal.set_wakeup_fd(
                write_fd, warn_on_full_buffer=False
            )
        except TypeError:
            previous = signal.set_wakeup_fd(write_fd)
        except ValueError as exc:
            self._close_pipe()
            raise TerminalError(
                f"Failed to install wakeup fd: {exc}"
            ) from exc
        self._previous_wakeup_fd = previous
        handlers: dict[int, object] = {
            signal.SIGWINCH: self._on_winch,
            signal.SIGINT: self._on_shutdown_signal,
            signal.SIGTERM: self._on_shutdown_signal,
            signal.SIGHUP: self._on_shutdown_signal,
        }
        ignored = (signal.SIGTSTP, signal.SIGQUIT)
        try:
            for signum, handler in handlers.items():
                previous_handler = signal.getsignal(signum)
                signal.signal(signum, handler)  # type: ignore[arg-type]
                self._saved_handlers[signum] = previous_handler
            for signum in ignored:
                previous_handler = signal.getsignal(signum)
                signal.signal(signum, signal.SIG_IGN)
                self._saved_handlers[signum] = previous_handler
        except ValueError as exc:
            raise TerminalError(
                f"Terminal signals require the main thread: {exc}"
            ) from exc
        except Exception:
            raise

    def _write_wakeup(self, signum: int) -> None:
        fd = self._wake_w
        if fd is None:
            return
        try:
            os.write(fd, bytes((signum & 0xFF,)))
        except (BlockingIOError, InterruptedError, OSError):
            pass

    def _on_winch(self, signum: int, frame: object) -> None:
        self._resized = True
        self._write_wakeup(signum)

    def _on_shutdown_signal(self, signum: int, frame: object) -> None:
        self._shutdown = True
        self._write_wakeup(signum)

    def _restore_termios_best_effort(self) -> None:
        original = self._original_termios
        if original is None:
            return
        try:
            termios.tcsetattr(self.fd, termios.TCSANOW, original)
        except (termios.error, OSError):
            pass
        finally:
            self._original_termios = None

    def _restore_signals_best_effort(self) -> None:
        for signum, previous in list(self._saved_handlers.items()):
            try:
                signal.signal(signum, previous)  # type: ignore[arg-type]
            except (OSError, ValueError):
                pass
        self._saved_handlers.clear()

    def _restore_wakeup_fd_best_effort(self) -> None:
        if self._previous_wakeup_fd is None:
            return
        target = (
            self._previous_wakeup_fd
            if self._previous_wakeup_fd >= 0
            else -1
        )
        try:
            signal.set_wakeup_fd(target)
        except (OSError, ValueError):
            pass
        self._previous_wakeup_fd = None

    def _close_pipe(self) -> None:
        for attr in ("_wake_r", "_wake_w"):
            fd = getattr(self, attr)
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
                setattr(self, attr, None)


__all__ = [
    "EOF",
    "Eof",
    "KEY_BACKSPACE",
    "KEY_CTRL_C",
    "KEY_DOWN",
    "KEY_ENTER",
    "KEY_ESC",
    "KEY_LEFT",
    "KEY_PAGE_DOWN",
    "KEY_PAGE_UP",
    "KEY_RIGHT",
    "KEY_SHIFT_TAB",
    "KEY_SPACE",
    "KEY_TAB",
    "KEY_UP",
    "Key",
    "KeyDecoder",
    "KeyReader",
    "TerminalError",
    "TerminalSession",
    "WAKEUP",
    "Wakeup",
    "is_tty",
]
