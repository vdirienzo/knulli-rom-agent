"""Rotating file logging with secret redaction (standard library only)."""

from __future__ import annotations

import logging
import os
import re
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Iterable

LOGGER_NAME = "knulli_rom_agent"
LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
REDACTED = "[redacted]"

_AUTH_HEADER_RE = re.compile(
    r"(?i)\b(authorization|proxy-authorization|x-api-key|api_key|api-key)\b"
    r"(\s*[:=]\s*)([^\r\n]+)"
)
_JSON_FIELD_RE = re.compile(
    r'(?i)("(?:api[_-]?key|authorization|x-api-key)"\s*:\s*")([^"]*)(")'
)
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")


def redact_secret(text: str, secret: str | None = None) -> str:
    """Redact a resolved secret and common credential headers/tokens."""
    if text is None:
        return ""
    if not isinstance(text, str):
        text = str(text)
    result = text
    if isinstance(secret, str) and secret:
        result = result.replace(secret, REDACTED)
    result = _AUTH_HEADER_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}", result)
    result = _JSON_FIELD_RE.sub(lambda m: f"{m.group(1)}{REDACTED}{m.group(3)}", result)
    result = _BEARER_RE.sub(f"Bearer {REDACTED}", result)
    return result


class RedactingFilter(logging.Filter):
    """Filter that redacts secrets and credentials from log records."""

    def __init__(self, secrets: Iterable[str] | str | None = None) -> None:
        super().__init__()
        if secrets is None:
            self.secrets: tuple[str, ...] = ()
        elif isinstance(secrets, str):
            self.secrets = (secrets,) if secrets else ()
        else:
            self.secrets = tuple(sorted({s for s in secrets if isinstance(s, str) and s}, key=len, reverse=True))

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            message = str(record.msg)
        for secret in self.secrets:
            message = message.replace(secret, REDACTED)
        message = redact_secret(message)
        record.msg = message
        record.args = ()
        return True


class RedactingFormatter(logging.Formatter):
    """Formatter that applies redaction as a final safety net."""

    def __init__(self, fmt: str = LOG_FORMAT, datefmt: str | None = None, secrets: Iterable[str] = ()) -> None:
        super().__init__(fmt=fmt, datefmt=datefmt)
        self.secrets = tuple(s for s in secrets if isinstance(s, str) and s)

    def format(self, record: logging.LogRecord) -> str:
        rendered = super().format(record)
        for secret in self.secrets:
            rendered = rendered.replace(secret, REDACTED)
        return redact_secret(rendered)


def configure_logging(
    state_dir: str | os.PathLike[str],
    *,
    level: int = logging.INFO,
    max_bytes: int = 1048576,
    backups: int = 2,
    secrets: Iterable[str] | str | None = (),
) -> logging.Logger:
    """Configure the single rotating file logger under state_dir."""
    directory = Path(state_dir)
    directory.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(level)
    logger.propagate = False
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass
    if isinstance(secrets, str):
        secret_tuple = (secrets,) if secrets else ()
    else:
        secret_tuple = tuple(s for s in secrets if isinstance(s, str) and s)
    handler = RotatingFileHandler(
        directory / "agent.log",
        maxBytes=int(max_bytes),
        backupCount=int(backups),
        encoding="utf-8",
        delay=True,
    )
    handler.setLevel(level)
    handler.setFormatter(RedactingFormatter(LOG_FORMAT, secrets=secret_tuple))
    handler.addFilter(RedactingFilter(secret_tuple))
    logger.addHandler(handler)
    return logger
