"""Tests for rotating file logging and secret redaction."""

from __future__ import annotations

import logging
from pathlib import Path

from core.logging import (
    LOGGER_NAME,
    RedactingFilter,
    configure_logging,
    redact_secret,
)


def _close_logger() -> None:
    logger = logging.getLogger(LOGGER_NAME)
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass


def test_redact_secret_handles_values_and_headers() -> None:
    secret = "sk-sentinel-12345"
    text = (
        f"key={secret} Authorization: Bearer abc.def x-api-key: {secret} "
        "api_key=\"other\" Bearer zzz"
    )
    redacted = redact_secret(text, secret)
    assert secret not in redacted
    assert "abc.def" not in redacted
    assert "other" not in redacted
    assert "zzz" not in redacted
    assert "[redacted]" in redacted
    assert redact_secret("plain text", None) == "plain text"
    assert redact_secret("plain text", "") == "plain text"
    assert redact_secret("Authorization: Basic dXNlcjpwYXNz", None) == "Authorization: [redacted]"


def test_configure_logging_creates_file_only_when_used(tmp_path: Path) -> None:
    state = tmp_path / "state"
    assert not state.exists()
    logger = configure_logging(state, max_bytes=4096, backups=2)
    try:
        assert not (state / "agent.log").exists()
        logger.info("hello world")
        for handler in logger.handlers:
            handler.flush()
        assert (state / "agent.log").is_file()
        content = (state / "agent.log").read_text(encoding="utf-8")
        assert "hello world" in content
        assert "INFO" in content
        assert "knulli_rom_agent" in content
    finally:
        _close_logger()


def test_no_file_created_without_configure(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    logging.getLogger("unused.logger").warning("should not create files")
    assert list(tmp_path.iterdir()) == []


def test_redaction_filter_and_formatter(tmp_path: Path) -> None:
    secret = "super-secret-token"
    state = tmp_path / "state"
    logger = configure_logging(state, max_bytes=4096, backups=2, secrets=[secret])
    try:
        logger.info("using %s and Authorization: Bearer %s", secret, secret)
        logger.warning("header x-api-key: %s", secret)
        logger.error("body api_key=%s", secret)
        for handler in logger.handlers:
            handler.flush()
        content = (state / "agent.log").read_text(encoding="utf-8")
        assert secret not in content
        assert content.count("[redacted]") >= 3
    finally:
        _close_logger()


def test_redacting_filter_works_standalone() -> None:
    record = logging.LogRecord(
        "test", logging.INFO, __file__, 1, "token %s", ("secret-value",), None
    )
    flt = RedactingFilter(["secret-value"])
    assert flt.filter(record) is True
    assert "secret-value" not in record.getMessage()
    assert "[redacted]" in record.getMessage()


def test_rotation_keeps_backups(tmp_path: Path) -> None:
    state = tmp_path / "state"
    logger = configure_logging(state, max_bytes=256, backups=2, secrets=[])
    try:
        for index in range(80):
            logger.info("message %03d %s", index, "x" * 30)
        for handler in logger.handlers:
            handler.flush()
        files = sorted(p.name for p in state.iterdir() if p.name.startswith("agent.log"))
        assert "agent.log" in files
        assert "agent.log.1" in files
        assert "agent.log.2" in files
        assert "agent.log.3" not in files
        assert len(files) <= 3
    finally:
        _close_logger()


def test_configure_replaces_previous_handler(tmp_path: Path) -> None:
    first = configure_logging(tmp_path / "one", max_bytes=4096, backups=1)
    assert len(first.handlers) == 1
    second = configure_logging(tmp_path / "two", max_bytes=4096, backups=1)
    try:
        assert len(second.handlers) == 1
        second.info("second logger")
        for handler in second.handlers:
            handler.flush()
        assert (tmp_path / "two" / "agent.log").is_file()
        assert not (tmp_path / "one" / "agent.log").exists()
    finally:
        _close_logger()
