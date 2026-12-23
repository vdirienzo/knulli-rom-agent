"""Atomic persistent state for download history and the learned user lexicon."""

from __future__ import annotations

import errno
import json
import logging
import os
import re
import stat as stat_module
import tempfile
import time
import unicodedata
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from core.models import DownloadRecord

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "data"
LOGGER = logging.getLogger(__name__)

HISTORY_SCHEMA_VERSION = 1
LEXICON_SCHEMA_VERSION = 1
_TOLERATED_DIR_FSYNC_ERRNOS = frozenset(
    {
        errno.EINVAL,
        errno.ENOTSUP,
        getattr(errno, "EOPNOTSUPP", errno.ENOTSUP),
        errno.EPERM,
    }
)


class StateSchemaError(ValueError):
    """Raised when a persisted state file does not match its schema."""


def _fold(text: str) -> str:
    decomposed = unicodedata.normalize("NFD", text)
    stripped = "".join(
        ch for ch in decomposed if unicodedata.category(ch) != "Mn"
    )
    return stripped.casefold()


def is_valid_lexicon_word(word: Any) -> bool:
    """Validate a learned-lexicon token: 2-24 letters/digits starting with a letter."""
    if not isinstance(word, str):
        return False
    if not 2 <= len(word) <= 24:
        return False
    if not word[0].isalpha():
        return False
    return all(ch.isalpha() or ch.isdecimal() for ch in word)


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key!r}")
        result[key] = value
    return result


def _reject_json_constant(value: str) -> Any:
    raise ValueError(f"invalid JSON constant: {value}")


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


class StateStore:
    """Manage history.json and user_lexicon.json with atomic writes."""

    def __init__(
        self,
        state_dir: str | os.PathLike[str],
        *,
        history_limit: int = 200,
        lexicon_limit: int = 2000,
        max_file_bytes: int = 1048576,
        read_only: bool = False,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.state_dir = Path(state_dir)
        self.history_path = self.state_dir / "history.json"
        self.lexicon_path = self.state_dir / "user_lexicon.json"
        self.history_limit = max(0, int(history_limit))
        self.lexicon_limit = max(0, int(lexicon_limit))
        self.max_file_bytes = int(max_file_bytes)
        self.read_only = bool(read_only)
        self.clock = clock
        self.warnings: list[str] = []

    def _warn(self, message: str) -> None:
        self.warnings.append(message)
        LOGGER.warning("%s", message)

    def _quarantine(self, path: Path, reason: str) -> Path | None:
        stamp = int(self.clock())
        base_name = f"{path.name}.corrupt-{stamp}"
        target = path.with_name(base_name)
        counter = 1
        while os.path.lexists(target):
            target = path.with_name(f"{base_name}-{counter}")
            counter += 1
        try:
            os.replace(path, target)
        except OSError as exc:
            self._warn(
                f"Could not quarantine state file {path.name}: {exc}"
            )
            return None
        self._warn(
            f"Quarantined invalid state file {path.name} to {target.name} ({reason})"
        )
        return target

    def _corrupt(self, path: Path, reason: str) -> None:
        if self.read_only:
            self._warn(
                f"Ignoring invalid state file {path.name} in read-only mode ({reason})"
            )
            return
        self._quarantine(path, reason)

    def _load_validated(
        self,
        path: Path,
        validator: Callable[[Any], None],
        *,
        quarantine: bool = True,
    ) -> Any:
        def invalid(reason: str) -> None:
            if quarantine:
                self._corrupt(path, reason)

        try:
            stat_result = os.stat(path)
        except FileNotFoundError:
            return None
        except OSError as exc:
            if quarantine:
                self._warn(f"Could not stat state file {path.name}: {exc}")
            return None
        if not stat_module.S_ISREG(stat_result.st_mode):
            if quarantine:
                self._warn(f"State path is not a regular file: {path.name}")
            return None
        if stat_result.st_size > self.max_file_bytes:
            invalid(
                f"file size {stat_result.st_size} exceeds {self.max_file_bytes} bytes"
            )
            return None
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            return None
        except OSError as exc:
            if quarantine:
                self._warn(f"Could not read state file {path.name}: {exc}")
            return None
        if len(raw) > self.max_file_bytes:
            invalid("file exceeds max_file_bytes")
            return None
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            invalid(f"invalid UTF-8: {exc.reason}")
            return None
        try:
            data = json.loads(
                text,
                object_pairs_hook=_reject_duplicate_keys,
                parse_constant=_reject_json_constant,
            )
        except (json.JSONDecodeError, ValueError) as exc:
            invalid(f"invalid JSON: {exc}")
            return None
        try:
            validator(data)
        except StateSchemaError as exc:
            invalid(f"invalid schema: {exc}")
            return None
        except (ValueError, TypeError) as exc:
            invalid(f"invalid schema: {exc}")
            return None
        return data

    def _fsync_directory(self, directory: Path) -> None:
        flags = os.O_RDONLY
        if hasattr(os, "O_DIRECTORY"):
            flags |= os.O_DIRECTORY
        try:
            dir_fd = os.open(directory, flags)
        except OSError as exc:
            LOGGER.debug("Could not open directory for fsync: %s", exc)
            return
        try:
            os.fsync(dir_fd)
        except OSError as exc:
            if exc.errno in _TOLERATED_DIR_FSYNC_ERRNOS:
                LOGGER.debug("Directory fsync unsupported: %s", exc)
            else:
                LOGGER.debug("Directory fsync failed: %s", exc)
        finally:
            try:
                os.close(dir_fd)
            except OSError:
                pass

    def _atomic_write(self, path: Path, payload: Mapping[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        data = (
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        ).encode("utf-8")
        fd, temp_name = tempfile.mkstemp(
            dir=str(path.parent),
            prefix=".state.",
            suffix=".tmp",
        )
        temp_path: Path | None = Path(temp_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                try:
                    os.fsync(handle.fileno())
                except OSError as exc:
                    if exc.errno not in _TOLERATED_DIR_FSYNC_ERRNOS:
                        raise
                    LOGGER.debug("File fsync unsupported: %s", exc)
            os.replace(temp_path, path)
            temp_path = None
        finally:
            if temp_path is not None:
                try:
                    temp_path.unlink()
                except OSError:
                    pass
        self._fsync_directory(path.parent)

    # History -------------------------------------------------------------

    def _validate_history(self, data: Any) -> None:
        if not isinstance(data, dict):
            raise StateSchemaError("root must be an object")
        version = data.get("schema_version")
        if not _is_int(version) or version != HISTORY_SCHEMA_VERSION:
            raise StateSchemaError("unsupported history schema_version")
        records = data.get("records")
        if not isinstance(records, list):
            raise StateSchemaError("records must be a list")
        for index, item in enumerate(records):
            self._validate_history_item(item, index)

    def _validate_history_item(self, item: Any, index: int = 0) -> None:
        if not isinstance(item, dict):
            raise StateSchemaError(f"record {index} must be an object")
        timestamp = item.get("timestamp")
        if not (
            isinstance(timestamp, str)
            or (
                isinstance(timestamp, (int, float))
                and not isinstance(timestamp, bool)
            )
        ):
            raise StateSchemaError(f"record {index} has invalid timestamp")
        for field_name in (
            "system",
            "title",
            "filename",
            "path",
            "provider",
            "source_url",
        ):
            if field_name not in item or not isinstance(item[field_name], str):
                raise StateSchemaError(
                    f"record {index} field {field_name} must be a string"
                )
        size_bytes = item.get("size_bytes")
        if not _is_int(size_bytes) or size_bytes < 0:
            raise StateSchemaError(
                f"record {index} field size_bytes must be a non-negative integer"
            )
        md5 = item.get("md5")
        if md5 is not None and not isinstance(md5, str):
            raise StateSchemaError(f"record {index} field md5 must be a string or null")
        files = item.get("files", [])
        if not isinstance(files, list) or any(
            not isinstance(entry, str) for entry in files
        ):
            raise StateSchemaError(
                f"record {index} field files must be a list of strings"
            )
        m3u_path = item.get("m3u_path")
        if m3u_path is not None and not isinstance(m3u_path, str):
            raise StateSchemaError(
                f"record {index} field m3u_path must be a string or null"
            )
        checksum_verified = item.get("checksum_verified", False)
        if not isinstance(checksum_verified, bool):
            raise StateSchemaError(
                f"record {index} field checksum_verified must be a boolean"
            )

    @staticmethod
    def _to_path_string(value: Any) -> str:
        if isinstance(value, os.PathLike):
            return os.fspath(value)
        return value

    def _record_to_dict(self, record: DownloadRecord | Mapping[str, Any]) -> dict[str, Any]:
        if isinstance(record, Mapping):
            if "timestamp" not in record:
                raise StateSchemaError("record is missing timestamp")
            item = {
                "timestamp": record.get("timestamp"),
                "system": record.get("system"),
                "title": record.get("title"),
                "filename": record.get("filename"),
                "path": self._to_path_string(record.get("path")),
                "size_bytes": record.get("size_bytes"),
                "provider": record.get("provider"),
                "source_url": record.get("source_url"),
                "md5": record.get("md5"),
                "files": list(record.get("files", []) or []),
                "m3u_path": self._to_path_string(record.get("m3u_path")),
                "checksum_verified": record.get("checksum_verified", False),
            }
        elif isinstance(record, DownloadRecord):
            item = {
                "timestamp": record.timestamp,
                "system": record.system,
                "title": record.title,
                "filename": record.filename,
                "path": self._to_path_string(record.path),
                "size_bytes": record.size_bytes,
                "provider": record.provider,
                "source_url": record.source_url,
                "md5": record.md5,
                "files": [
                    self._to_path_string(entry) for entry in (record.files or [])
                ],
                "m3u_path": self._to_path_string(record.m3u_path),
                "checksum_verified": bool(record.checksum_verified),
            }
        else:
            raise TypeError("record must be a DownloadRecord or mapping")
        self._validate_history_item(item)
        return item

    @staticmethod
    def _item_to_record(item: Mapping[str, Any]) -> DownloadRecord:
        return DownloadRecord(
            timestamp=item["timestamp"],
            system=item["system"],
            title=item["title"],
            filename=item["filename"],
            path=item["path"],
            size_bytes=item["size_bytes"],
            provider=item["provider"],
            source_url=item["source_url"],
            md5=item.get("md5"),
            files=list(item.get("files", [])),
            m3u_path=item.get("m3u_path"),
            checksum_verified=bool(item.get("checksum_verified", False)),
        )

    def _load_history_items(self, *, quarantine: bool = True) -> list[dict[str, Any]]:
        data = self._load_validated(
            self.history_path,
            self._validate_history,
            quarantine=quarantine,
        )
        if data is None:
            return []
        records = [dict(item) for item in data["records"]]
        if self.history_limit == 0:
            return []
        if len(records) > self.history_limit:
            records = records[-self.history_limit :]
        return records

    def load_history(self) -> list[DownloadRecord]:
        """Return stored download records in chronological append order."""
        return [self._item_to_record(item) for item in self._load_history_items()]

    def append_download(self, record: DownloadRecord | Mapping[str, Any]) -> None:
        item = self._record_to_dict(record)
        if self.read_only:
            return
        records = self._load_history_items()
        records.append(item)
        if self.history_limit == 0:
            records = []
        elif len(records) > self.history_limit:
            records = records[-self.history_limit :]
        payload = {
            "schema_version": HISTORY_SCHEMA_VERSION,
            "records": records,
        }
        self._atomic_write(self.history_path, payload)

    def clear_history(self) -> None:
        """Remove every stored history record, preserving the file schema."""
        if self.read_only:
            return
        if not self.history_path.exists():
            return
        payload = {
            "schema_version": HISTORY_SCHEMA_VERSION,
            "records": [],
        }
        self._atomic_write(self.history_path, payload)

    def delete_history_entry(self, index: int) -> bool:
        """Delete a record by its newest-first display index.

        Returns True only when a record was removed. ROM files are never touched.
        """
        if self.read_only:
            return False
        if (
            not isinstance(index, int)
            or isinstance(index, bool)
            or index < 0
        ):
            return False
        if not self.history_path.exists():
            return False
        records = self._load_history_items(quarantine=False)
        if index >= len(records):
            return False
        del records[len(records) - 1 - index]
        payload = {
            "schema_version": HISTORY_SCHEMA_VERSION,
            "records": records,
        }
        self._atomic_write(self.history_path, payload)
        return True

    # Learned lexicon -----------------------------------------------------

    def _validate_lexicon(self, data: Any) -> None:
        if not isinstance(data, dict):
            raise StateSchemaError("root must be an object")
        version = data.get("schema_version")
        if not _is_int(version) or version != LEXICON_SCHEMA_VERSION:
            raise StateSchemaError("unsupported user_lexicon schema_version")
        words = data.get("words")
        if not isinstance(words, list):
            raise StateSchemaError("words must be a list")
        for index, entry in enumerate(words):
            if not isinstance(entry, dict):
                raise StateSchemaError(f"word entry {index} must be an object")
            word = entry.get("word")
            if not isinstance(word, str) or not word:
                raise StateSchemaError(
                    f"word entry {index} field word must be a non-empty string"
                )
            count = entry.get("count")
            if not _is_int(count) or count < 1:
                raise StateSchemaError(
                    f"word entry {index} field count must be a positive integer"
                )
            last_seen = entry.get("last_seen")
            if not _is_int(last_seen):
                raise StateSchemaError(
                    f"word entry {index} field last_seen must be an integer"
                )

    def _load_lexicon_entries(self) -> list[dict[str, Any]]:
        data = self._load_validated(self.lexicon_path, self._validate_lexicon)
        if data is None:
            return []
        entries = [
            {
                "word": item["word"],
                "count": int(item["count"]),
                "last_seen": int(item["last_seen"]),
            }
            for item in data["words"]
        ]
        if self.lexicon_limit == 0:
            return []
        if len(entries) > self.lexicon_limit:
            entries = self._ordered_entries(entries)[: self.lexicon_limit]
        return entries

    @staticmethod
    def _ordered_entries(entries: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
        return sorted(
            entries,
            key=lambda entry: (
                -int(entry["count"]),
                -int(entry["last_seen"]),
                _fold(entry["word"]),
            ),
        )

    def load_user_lexicon(self) -> list[dict[str, Any]]:
        """Return learned words as copies of {word, count, last_seen} entries."""
        return [dict(entry) for entry in self._load_lexicon_entries()]

    @staticmethod
    def _load_exclusions() -> set[str]:
        exclusions: set[str] = set()
        data_dir = Path(DATA_DIR)
        keywords_path = data_dir / "keywords.json"
        try:
            payload = json.loads(keywords_path.read_text(encoding="utf-8"))
            if isinstance(payload, dict):
                tags = payload.get("release_tags", [])
                if isinstance(tags, list):
                    for tag in tags:
                        if not isinstance(tag, str) or not tag.strip():
                            continue
                        folded = _fold(tag.strip())
                        exclusions.add(folded)
                        for part in re.split(r"[\s,/+]+", folded):
                            if part:
                                exclusions.add(part)
        except (OSError, ValueError, TypeError):
            pass
        systems_path = data_dir / "systems.json"
        try:
            payload = json.loads(systems_path.read_text(encoding="utf-8"))
            systems_obj: Any = payload
            if isinstance(payload, dict):
                systems_obj = payload.get("systems", payload)

            def add_name(value: Any) -> None:
                if not isinstance(value, str) or not value.strip():
                    return
                folded = _fold(value.strip())
                if folded:
                    exclusions.add(folded)

            if isinstance(systems_obj, Mapping):
                for key, value in systems_obj.items():
                    if isinstance(key, str):
                        add_name(key)
                    if isinstance(value, Mapping):
                        add_name(value.get("name"))
                        add_name(value.get("id"))
                        aliases = value.get("aliases")
                        if isinstance(aliases, list):
                            for alias in aliases:
                                add_name(alias)
                    elif isinstance(value, str):
                        add_name(value)
            elif isinstance(systems_obj, list):
                for value in systems_obj:
                    if isinstance(value, Mapping):
                        add_name(value.get("name"))
                        add_name(value.get("id"))
                        aliases = value.get("aliases")
                        if isinstance(aliases, list):
                            for alias in aliases:
                                add_name(alias)
                    elif isinstance(value, str):
                        add_name(value)
        except (OSError, ValueError, TypeError):
            pass
        return exclusions

    def add_user_words(
        self, words: Iterable[str] | Mapping[str, int] | str
    ) -> None:
        items: list[tuple[Any, Any]] = []
        if isinstance(words, str):
            items.append((words, 1))
        elif isinstance(words, Mapping):
            items.extend(words.items())
        else:
            try:
                for word in words:
                    items.append((word, 1))
            except TypeError:
                return
        exclusions = self._load_exclusions()
        now = int(self.clock())
        entries = self._load_lexicon_entries()
        by_fold: dict[str, dict[str, Any]] = {}
        for entry in entries:
            folded = _fold(entry["word"])
            if folded in by_fold:
                existing = by_fold[folded]
                existing["count"] = int(existing["count"]) + int(entry["count"])
                existing["last_seen"] = max(
                    int(existing["last_seen"]), int(entry["last_seen"])
                )
            else:
                by_fold[folded] = {
                    "word": entry["word"],
                    "count": int(entry["count"]),
                    "last_seen": int(entry["last_seen"]),
                }
        for word, count in items:
            if not is_valid_lexicon_word(word):
                continue
            if not _is_int(count) or count < 1:
                continue
            folded = _fold(word)
            if folded in exclusions:
                continue
            existing = by_fold.get(folded)
            if existing is None:
                by_fold[folded] = {
                    "word": word,
                    "count": int(count),
                    "last_seen": now,
                }
            else:
                existing["count"] = int(existing["count"]) + int(count)
                existing["last_seen"] = now
        ordered = self._ordered_entries(by_fold.values())
        if self.lexicon_limit == 0:
            ordered = []
        else:
            ordered = ordered[: self.lexicon_limit]
        if self.read_only:
            return
        payload = {
            "schema_version": LEXICON_SCHEMA_VERSION,
            "words": ordered,
        }
        self._atomic_write(self.lexicon_path, payload)

    def clear_lexicon(self) -> None:
        """Remove every learned word, preserving the file schema."""
        if self.read_only:
            return
        if not self.lexicon_path.exists():
            return
        payload = {
            "schema_version": LEXICON_SCHEMA_VERSION,
            "words": [],
        }
        self._atomic_write(self.lexicon_path, payload)


__all__ = [
    "DATA_DIR",
    "HISTORY_SCHEMA_VERSION",
    "LEXICON_SCHEMA_VERSION",
    "StateSchemaError",
    "StateStore",
    "is_valid_lexicon_word",
]
