"""Data models shared by the agent, tools, UI and state layers."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

_URL_PATTERN = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
_FILE_TOKEN_RE = re.compile(r"^lf_[A-Za-z0-9_-]+$")
_TRAILING_URL_PUNCTUATION = ".,;:!?)]}"


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )


def _sha256_hex(value: Any) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def compute_target_fingerprint(
    system: str,
    url: str,
    filename: str,
    title: str,
    size_bytes: int | None,
    md5: str | None,
    sha1: str | None,
    source: str,
) -> str:
    """Return the canonical SHA256 fingerprint for a download target."""
    return _sha256_hex(
        [system, url, filename, title, size_bytes, md5, sha1, source]
    )


def compute_local_file_fingerprint(
    kind: str,
    system: str,
    filename: str,
    source: str,
    size_bytes: int | None,
) -> str:
    """Return the canonical SHA256 fingerprint for a local file request."""
    return _sha256_hex([kind, system, filename, source, size_bytes])


@dataclass
class RomCandidate:
    identifier: str
    system: str
    title: str
    filename: str
    url: str
    size_bytes: int | None
    region: str | None
    regions: list[str]
    revision: str | None
    disc: int | None
    provider: str
    ia_source: str | None
    md5: str | None
    sha1: str | None
    downloads: int | None
    is_archive: bool
    is_bundle: bool
    format: str | None
    score: float = 0.0
    dat_verified: bool = False
    dat_name: str | None = None


@dataclass
class SearchGroup:
    """Candidates belonging to one KNULLI system in grouped search."""

    system: str
    candidates: list[RomCandidate] = field(default_factory=list)
    total_found: int | None = None


@dataclass
class SearchResult:
    query: str
    system: str | None
    region: str | None
    provider: str
    candidates: list[RomCandidate]
    total_found: int | None = None
    truncated: bool = False
    warnings: list[str] = field(default_factory=list)
    created_at: str = ""
    groups: list[SearchGroup] = field(default_factory=list)


@dataclass
class DownloadRecord:
    timestamp: str
    system: str
    title: str
    filename: str
    path: str
    size_bytes: int
    provider: str
    source_url: str
    md5: str | None = None
    files: list[str] = field(default_factory=list)
    m3u_path: str | None = None
    checksum_verified: bool = False


@dataclass
class PathSpace:
    label: str
    path: str
    free_bytes: int
    required_bytes: int
    missing_bytes: int
    ok: bool


@dataclass
class SpaceCheck:
    ok: bool
    same_filesystem: bool
    download_bytes: int
    extract_bytes: int
    reserve_bytes: int
    required_bytes: int
    free_bytes: int
    missing_bytes: int
    paths: list[PathSpace] = field(default_factory=list)


@dataclass
class ValidationResult:
    ok: bool
    size_bytes: int
    format: str | None = None
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    md5_ok: bool | None = None
    sha1_ok: bool | None = None
    needs_confirmation: bool = False
    content_type: str | None = None


@dataclass
class CanonicalTarget:
    url: str
    system: str
    filename: str
    size_bytes: int | None
    title: str
    source: str
    candidate_index: int | None = None
    fingerprint: str = ""
    md5: str | None = None
    sha1: str | None = None

    def __post_init__(self) -> None:
        if not self.fingerprint:
            self.fingerprint = compute_target_fingerprint(
                self.system,
                self.url,
                self.filename,
                self.title,
                self.size_bytes,
                self.md5,
                self.sha1,
                self.source,
            )


@dataclass
class ConfirmationRequest:
    kind: str
    fingerprint: str
    system: str
    filename: str
    title: str
    source: str
    size_bytes: int | None
    dest_dir: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.kind not in ("download", "local_file"):
            raise ValueError(f"invalid confirmation kind: {self.kind!r}")
        if self.kind == "local_file":
            self.fingerprint = compute_local_file_fingerprint(
                self.kind,
                self.system,
                self.filename,
                self.source,
                self.size_bytes,
            )

    @classmethod
    def for_local_file(
        cls,
        *,
        system: str,
        filename: str,
        title: str,
        source: str,
        size_bytes: int | None,
        dest_dir: str = "",
        details: Mapping[str, Any] | None = None,
    ) -> "ConfirmationRequest":
        return cls(
            kind="local_file",
            fingerprint="",
            system=system,
            filename=filename,
            title=title,
            source=source,
            size_bytes=size_bytes,
            dest_dir=dest_dir,
            details=dict(details or {}),
        )


@dataclass
class BiosStatus:
    system: str
    bios_required: bool
    ok: bool
    required: list[str] = field(default_factory=list)
    present: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass
class DownloadPlan:
    target: CanonicalTarget
    system: str
    filename: str
    dest_dir: str | os.PathLike[str]
    url: str
    size_bytes: int | None
    space: SpaceCheck
    bios: BiosStatus
    expected_md5: str | None = None
    expected_sha1: str | None = None
    warnings: list[str] = field(default_factory=list)
    needs_confirmation: bool = False
    m3u_path: str | os.PathLike[str] | None = None

    @property
    def fingerprint(self) -> str:
        return self.target.fingerprint

    def confirmation_request(self) -> ConfirmationRequest:
        space_summary = {
            "ok": self.space.ok,
            "same_filesystem": self.space.same_filesystem,
            "download_bytes": self.space.download_bytes,
            "extract_bytes": self.space.extract_bytes,
            "reserve_bytes": self.space.reserve_bytes,
            "required_bytes": self.space.required_bytes,
            "free_bytes": self.space.free_bytes,
            "missing_bytes": self.space.missing_bytes,
        }
        bios_summary = {
            "system": self.bios.system,
            "bios_required": self.bios.bios_required,
            "ok": self.bios.ok,
            "required": list(self.bios.required),
            "present": list(self.bios.present),
            "missing": list(self.bios.missing),
            "warnings": list(self.bios.warnings),
        }
        details: dict[str, Any] = {
            "url": self.url,
            "provider": self.target.source,
            "target_fingerprint": self.target.fingerprint,
            "expected_md5": self.expected_md5,
            "expected_sha1": self.expected_sha1,
            "warnings": list(self.warnings),
            "needs_confirmation": self.needs_confirmation,
            "m3u_path": (
                os.fspath(self.m3u_path) if self.m3u_path is not None else None
            ),
            "space": space_summary,
            "bios": bios_summary,
            "space_ok": self.space.ok,
            "free_bytes": self.space.free_bytes,
            "required_bytes": self.space.required_bytes,
            "missing_bytes": self.space.missing_bytes,
            "bios_ok": self.bios.ok,
            "bios_missing": list(self.bios.missing),
        }
        return ConfirmationRequest(
            kind="download",
            fingerprint=self.fingerprint,
            system=self.system,
            filename=self.filename,
            title=self.target.title,
            source=self.url,
            size_bytes=self.size_bytes,
            dest_dir=os.fspath(self.dest_dir),
            details=details,
        )


@dataclass
class DownloadResult:
    status: str
    path: str | None = None
    size_bytes: int | None = None
    attempts: int = 0
    backend: str = "urllib"
    files: list[str] = field(default_factory=list)
    m3u_path: str | None = None
    checksum_verified: bool = False
    warnings: list[str] = field(default_factory=list)
    error: str | None = None
    hint: str | None = None
    system: str | None = None
    plan: DownloadPlan | None = None
    staging_dir: str | None = None
    kind: str = "single"
    keep_partial: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Return the public tool-facing payload without internal fields."""
        return {
            "status": self.status,
            "path": self.path,
            "files": list(self.files),
            "m3u_path": self.m3u_path,
            "size_bytes": self.size_bytes,
            "system": self.system,
            "checksum_verified": self.checksum_verified,
            "warnings": list(self.warnings),
            "error": self.error,
            "hint": self.hint,
        }


@dataclass
class DownloadProgress:
    phase: str
    downloaded_bytes: int
    total_bytes: int | None
    speed_bps: float
    eta_s: float | None


@dataclass
class ExtractLimits:
    max_entries: int = 200
    max_file_bytes: int = 1024 ** 3
    max_total_bytes: int = 2 * 1024 ** 3
    max_ratio: int = 100
    max_7z_mb: int = 128


@dataclass
class ExtractResult:
    staging_dir: str
    files: list[str] = field(default_factory=list)
    primary: str | None = None
    kind: str = "single"
    total_bytes: int = 0
    warnings: list[str] = field(default_factory=list)


@dataclass
class DiscGroup:
    base_name: str
    discs: list[str] = field(default_factory=list)
    gaps: list[int] = field(default_factory=list)


@dataclass
class Detection:
    system: str | None
    confidence: float
    alternatives: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class Intent:
    action: str
    title: str | None = None
    system: str | None = None
    region: str | None = None


@dataclass
class ApprovalToken:
    token_id: str
    fingerprint: str
    candidate_index: int | None
    url: str
    system: str
    filename: str
    size_bytes: int | None
    title: str
    approved_at: float
    consumed: bool = False

    def mark_consumed(self) -> bool:
        """Mark the token consumed; return True only on the first call."""
        if self.consumed:
            return False
        self.consumed = True
        return True


@dataclass
class LocalFileEntry:
    file_token: str
    path: str
    filename: str
    size_bytes: int
    session_id: str
    turn_id: str
    issued_at: float
    expires_at: float
    used: bool = False


class ProvenanceRegistry:
    """In-memory session provenance for candidates, URLs, files and approvals."""

    def __init__(
        self,
        session_id: str,
        *,
        clock: Callable[[], float] = time.time,
        local_file_ttl_s: float = 600,
        max_candidates: int = 50,
    ) -> None:
        self.session_id = session_id
        self.clock = clock
        self.local_file_ttl_s = local_file_ttl_s
        self.max_candidates = max(0, int(max_candidates))
        self.pending_query: str | None = None
        self.pending_system: str | None = None
        self.pending_provider: str | None = None
        self.pending_truncated: bool = False
        self.pending_warnings: list[str] = []
        self.pending_total_found: int | None = None
        self.current_turn_id: str = ""
        self._pending: list[RomCandidate] = []
        self._user_urls: dict[str, list[str]] = {}
        self._local_files: dict[str, LocalFileEntry] = {}
        self._approvals: dict[str, ApprovalToken] = {}
        self._rejected: dict[str, set[str]] = {}

    def set_candidates(
        self,
        query: str,
        system: str | None,
        candidates: Iterable[RomCandidate],
        *,
        provider: str | None = None,
        total_found: int | None = None,
        truncated: bool | None = None,
        warnings: Iterable[str] | None = None,
    ) -> None:
        items = list(candidates)
        self.pending_query = query
        self.pending_system = system
        self.pending_provider = provider
        if self.pending_provider is None and items:
            self.pending_provider = getattr(items[0], "provider", None)
        self.pending_truncated = bool(
            truncated if truncated is not None else len(items) > self.max_candidates
        )
        self.pending_warnings = list(warnings or [])
        self.pending_total_found = total_found
        self._pending = items[: self.max_candidates]

    def clear_pending(self) -> None:
        self._pending = []
        self.pending_query = None
        self.pending_system = None
        self.pending_provider = None
        self.pending_truncated = False
        self.pending_warnings = []
        self.pending_total_found = None

    def get_pending(self) -> list[RomCandidate]:
        return list(self._pending)

    def register_user_input(self, turn_id: str, text: str) -> list[str]:
        if not isinstance(text, str):
            return []
        urls: list[str] = []
        for match in _URL_PATTERN.finditer(text):
            candidate = match.group(0).rstrip(_TRAILING_URL_PUNCTUATION)
            if candidate and candidate not in urls:
                urls.append(candidate)
        self.register_user_urls(turn_id, urls)
        return urls

    def register_user_urls(self, turn_id: str, urls: Iterable[str]) -> None:
        self.current_turn_id = turn_id
        bucket = self._user_urls.setdefault(turn_id, [])
        for url in urls:
            if not isinstance(url, str):
                continue
            cleaned = url.strip()
            if not cleaned:
                continue
            lowered = cleaned.lower()
            if not (lowered.startswith("http://") or lowered.startswith("https://")):
                continue
            if cleaned not in bucket:
                bucket.append(cleaned)

    def get_user_urls(self, turn_id: str) -> list[str]:
        return list(self._user_urls.get(turn_id, []))

    def register_local_file(
        self, path: str | os.PathLike[str], turn_id: str
    ) -> str | None:
        try:
            path_str = os.fspath(path)
        except TypeError:
            return None
        if not isinstance(path_str, str) or not path_str:
            return None
        try:
            stat_result = os.lstat(path_str)
        except OSError:
            return None
        import stat as stat_module

        if not stat_module.S_ISREG(stat_result.st_mode):
            return None
        if stat_module.S_ISLNK(stat_result.st_mode):
            return None
        filename = os.path.basename(path_str)
        if not filename:
            return None
        self.current_turn_id = turn_id
        token = self._new_file_token()
        issued_at = float(self.clock())
        entry = LocalFileEntry(
            file_token=token,
            path=path_str,
            filename=filename,
            size_bytes=int(stat_result.st_size),
            session_id=self.session_id,
            turn_id=turn_id,
            issued_at=issued_at,
            expires_at=issued_at + float(self.local_file_ttl_s),
            used=False,
        )
        self._local_files[token] = entry
        return token

    def _new_file_token(self) -> str:
        while True:
            token = "lf_" + secrets.token_urlsafe(18)
            if _FILE_TOKEN_RE.match(token) and token not in self._local_files:
                return token

    def local_files(self, turn_id: str) -> list[LocalFileEntry]:
        now = float(self.clock())
        return [
            entry
            for entry in self._local_files.values()
            if entry.turn_id == turn_id
            and entry.session_id == self.session_id
            and not entry.used
            and now < entry.expires_at
        ]

    def has_any_local_files(self) -> bool:
        return bool(self._local_files)

    def consume_file_token(
        self,
        token: str,
        session_id: str,
        now: float | None = None,
    ) -> LocalFileEntry | None:
        if not isinstance(token, str):
            return None
        entry = self._local_files.get(token)
        if entry is None:
            return None
        if session_id != self.session_id or entry.session_id != session_id:
            return None
        if entry.used:
            return None
        current = float(self.clock()) if now is None else float(now)
        if current >= entry.expires_at:
            return None
        entry.used = True
        return entry

    def issue_approval(
        self, target: CanonicalTarget | ConfirmationRequest
    ) -> ApprovalToken:
        if isinstance(target, ConfirmationRequest):
            fingerprint = target.fingerprint
            candidate_index = None
            url = ""
            system = target.system
            filename = target.filename
            size_bytes = target.size_bytes
            title = target.title
        elif isinstance(target, CanonicalTarget):
            fingerprint = target.fingerprint
            candidate_index = target.candidate_index
            url = target.url
            system = target.system
            filename = target.filename
            size_bytes = target.size_bytes
            title = target.title
        else:
            raise TypeError(
                "target must be a CanonicalTarget or ConfirmationRequest"
            )
        token_id = self._new_approval_id()
        token = ApprovalToken(
            token_id=token_id,
            fingerprint=fingerprint,
            candidate_index=candidate_index,
            url=url,
            system=system,
            filename=filename,
            size_bytes=size_bytes,
            title=title,
            approved_at=float(self.clock()),
            consumed=False,
        )
        self._approvals[token_id] = token
        return token

    def _new_approval_id(self) -> str:
        while True:
            token_id = "ap_" + secrets.token_urlsafe(18)
            if token_id not in self._approvals:
                return token_id

    def get_approval(self, fingerprint: str) -> ApprovalToken | None:
        for token in reversed(list(self._approvals.values())):
            if token.fingerprint == fingerprint and not token.consumed:
                return token
        return None

    def consume_approval(self, token_id: str) -> bool:
        token = self._approvals.get(token_id)
        if token is None:
            return False
        return token.mark_consumed()

    def reject(self, fingerprint: str, turn_id: str) -> None:
        self._rejected.setdefault(turn_id, set()).add(fingerprint)

    def is_rejected(self, fingerprint: str, turn_id: str) -> bool:
        return fingerprint in self._rejected.get(turn_id, set())

    def clear_rejections(self, turn_id: str | None = None) -> None:
        if turn_id is None:
            self._rejected.clear()
            return
        self._rejected.pop(turn_id, None)

    def clear_turn(self, turn_id: str) -> None:
        self._user_urls.pop(turn_id, None)
        for token, entry in list(self._local_files.items()):
            if entry.turn_id == turn_id:
                entry.used = True
                del self._local_files[token]
        self._rejected.pop(turn_id, None)
        if self.current_turn_id == turn_id:
            self.current_turn_id = ""

    def reset(self) -> None:
        self.clear_pending()
        self._user_urls.clear()
        self._local_files.clear()
        self._approvals.clear()
        self._rejected.clear()
        self.current_turn_id = ""


@dataclass
class ToolContext:
    cfg: Any
    systems: Any
    state: Any
    ui: Any
    runner: Any
    dry_run: bool
    provenance: ProvenanceRegistry
    dat_store: Any = None


__all__ = [
    "ApprovalToken",
    "BiosStatus",
    "CanonicalTarget",
    "ConfirmationRequest",
    "Detection",
    "DiscGroup",
    "DownloadPlan",
    "DownloadProgress",
    "DownloadRecord",
    "DownloadResult",
    "ExtractLimits",
    "ExtractResult",
    "Intent",
    "LocalFileEntry",
    "PathSpace",
    "ProvenanceRegistry",
    "RomCandidate",
    "SearchGroup",
    "SearchResult",
    "SpaceCheck",
    "ToolContext",
    "ValidationResult",
    "compute_local_file_fingerprint",
    "compute_target_fingerprint",
]
