"""Opt-in diagnostic log for raw SDL events and resolved UI actions.

The log is enabled by setting ``KNULLI_ROM_AGENT_INPUT_LOG`` to a truthy
value. It never records typed characters: character actions are reduced to the
word ``char`` before they reach the log.
"""

from __future__ import annotations

import os
import sys
import unicodedata
from collections.abc import Mapping

ENV_VAR = "KNULLI_ROM_AGENT_INPUT_LOG"
MAX_LINE_LENGTH = 200
_TRUTHY_VALUES = frozenset({"1", "true", "yes", "on"})
_path: str | os.PathLike[str] | None = None


def enabled(env: Mapping[str, str] | None = None) -> bool:
    """Return whether the input log is enabled in ``env`` or the process env."""
    source = os.environ if env is None else env
    value = source.get(ENV_VAR)
    if value is None:
        return False
    return str(value).strip().lower() in _TRUTHY_VALUES


def configure(path: str | os.PathLike[str] | None) -> None:
    """Select the log destination; ``None`` writes to stderr."""
    global _path
    _path = None if path is None else os.fspath(path)


def _sanitize(line: str) -> str:
    if not isinstance(line, str):
        line = "" if line is None else str(line)
    kept: list[str] = []
    for char in line:
        code = ord(char)
        if code < 0x20 or code == 0x7F or 0x80 <= code <= 0x9F:
            continue
        if unicodedata.category(char) in ("Cc", "Cf", "Cs", "Zl", "Zp"):
            continue
        kept.append(char)
    return "".join(kept)[:MAX_LINE_LENGTH]


def log(line: str) -> None:
    """Append one sanitized line when enabled; never raise on write errors."""
    if not enabled():
        return
    try:
        payload = _sanitize(line) + "\n"
        target = _path
        if target is None:
            stream = sys.stderr
            if stream is None:
                return
            stream.write(payload)
            flush = getattr(stream, "flush", None)
            if callable(flush):
                flush()
            return
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(payload)
    except Exception:
        return
