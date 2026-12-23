"""Agent tool schemas, local validation, registry and handlers."""

from __future__ import annotations

import inspect
import json
import os
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import unquote, urlsplit

from core.models import (
    CanonicalTarget,
    ConfirmationRequest,
    DownloadRecord,
    ToolContext,
)
from core.systems import normalize_system_name
from tools.filesystem import (
    UnsafePathError,
    ensure_system_dir,
    find_existing,
    move_into_roms,
    resolve_rom_path,
    validate_local_source,
    validate_rom_file,
)
from utils.http import validate_https_url
from utils.text import sanitize_filename, sanitize_untrusted

_FILE_TOKEN_RE = re.compile(r"^lf_[A-Za-z0-9_-]+$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def _schema(name: str, description: str, properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {
        "name": name,
        "description": description,
        "input_schema": {
            "type": "object",
            "properties": properties,
            "required": list(required or []),
            "additionalProperties": False,
        },
    }


def tool_schemas() -> list[dict[str, Any]]:
    """Return the exact nine tool schemas in contract order."""
    return [
        _schema(
            "detect_system",
            "Detect the most likely KNULLI system from a game title using local rules.",
            {"game_name": {"type": "string", "minLength": 1, "maxLength": 200}},
            ["game_name"],
        ),
        _schema(
            "search_roms",
            "Search Internet Archive for ROM candidates. Pass a canonical KNULLI system for one console, or pass system=null with all_systems=true to search every console and return candidates grouped by system.",
            {
                "query": {"type": "string", "minLength": 1, "maxLength": 200},
                "system": {"type": ["string", "null"], "maxLength": 40},
                "region": {"type": ["string", "null"], "maxLength": 40},
                "all_systems": {"type": "boolean"},
            },
            ["query"],
        ),
        _schema(
            "get_pending_candidates",
            "Return the pending search candidates and local file tokens for this turn.",
            {},
            [],
        ),
        _schema(
            "select_candidate",
            "Select a pending candidate by 1-based index and open the confirmation gate.",
            {"index": {"type": "integer", "minimum": 1}},
            ["index"],
        ),
        _schema(
            "download_rom",
            "Download and store a pending candidate or a URL typed by the user, optionally with stored history metadata.",
            {
                "candidate_index": {"type": ["integer", "null"], "minimum": 1},
                "url": {"type": ["string", "null"], "minLength": 8, "maxLength": 2048},
                "system": {"type": ["string", "null"], "maxLength": 40},
                "filename": {"type": ["string", "null"], "maxLength": 255},
                "title": {"type": ["string", "null"], "maxLength": 300},
                "size_bytes": {"type": ["integer", "null"], "minimum": 0},
                "md5": {
                    "type": ["string", "null"],
                    "maxLength": 32,
                    "pattern": "^[0-9A-Fa-f]{32}$",
                },
                "sha1": {
                    "type": ["string", "null"],
                    "maxLength": 40,
                    "pattern": "^[0-9A-Fa-f]{40}$",
                },
            },
            [],
        ),
        _schema(
            "save_to_roms_folder",
            "Move a local file explicitly provided by the user into a system ROM folder using its file_token.",
            {
                "file_token": {"type": "string", "minLength": 1, "maxLength": 128, "pattern": "^lf_[A-Za-z0-9_-]+$"},
                "system": {"type": "string", "minLength": 1, "maxLength": 40},
                "filename": {"type": ["string", "null"], "maxLength": 255},
            },
            ["file_token", "system"],
        ),
        _schema(
            "list_systems",
            "List known KNULLI systems with extensions and download/BIOS capabilities.",
            {},
            [],
        ),
        _schema(
            "get_download_history",
            "Return recent completed downloads, newest first.",
            {"limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10}},
            [],
        ),
        _schema(
            "check_disk_space",
            "Check free space and reserve requirements for a system without writing anything.",
            {
                "system": {"type": "string", "minLength": 1, "maxLength": 40},
                "size_bytes": {"type": ["integer", "null"], "minimum": 0},
            },
            ["system"],
        ),
    ]


_SCHEMA_BY_NAME: dict[str, dict[str, Any]] = {schema["name"]: schema for schema in tool_schemas()}
_ORDERED_TOOL_NAMES = [schema["name"] for schema in tool_schemas()]


def _error(code: str, hint: str) -> dict[str, str]:
    return {"error": code, "hint": hint}


def _filename_extension(name: str) -> str | None:
    if not isinstance(name, str) or not name:
        return None
    base = name.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    if "." not in base:
        return None
    stem, extension = base.rsplit(".", 1)
    if not stem or not extension:
        return None
    return extension.casefold()


def _invalid(hint: str) -> tuple[None, dict[str, str]]:
    return None, _error("invalid_arguments", hint)


def _validate_value(field: str, value: Any, prop: Mapping[str, Any]) -> tuple[Any, dict[str, str] | None]:
    types = prop.get("type")
    if isinstance(types, list):
        if value is None:
            if "null" in types:
                return None, None
            return None, _error("invalid_arguments", f"{field} must not be null.")
        expected = [t for t in types if t != "null"]
        expected_type = expected[0] if expected else "string"
    else:
        expected_type = types
    if expected_type == "integer":
        if isinstance(value, bool) or not isinstance(value, int):
            if "minimum" in prop and prop["minimum"] == 1:
                return None, _error("invalid_arguments", f"{field} must be an integer >= 1.")
            return None, _error("invalid_arguments", f"{field} must be an integer.")
        minimum = prop.get("minimum")
        if minimum is not None and value < minimum:
            if minimum == 1:
                return None, _error("invalid_arguments", f"{field} must be an integer >= 1.")
            return None, _error("invalid_arguments", f"{field} must be an integer >= {minimum}.")
        maximum = prop.get("maximum")
        if maximum is not None and value > maximum:
            return None, _error("invalid_arguments", f"{field} must be an integer <= {maximum}.")
        return value, None
    if expected_type == "string":
        if not isinstance(value, str):
            return None, _error("invalid_arguments", f"{field} must be a string.")
        min_len = prop.get("minLength")
        if min_len is not None and len(value) < min_len:
            return None, _error("invalid_arguments", f"{field} must be at least {min_len} characters.")
        max_len = prop.get("maxLength")
        if max_len is not None and len(value) > max_len:
            return None, _error("invalid_arguments", f"{field} must be at most {max_len} characters.")
        pattern = prop.get("pattern")
        if pattern is not None and not re.fullmatch(pattern, value):
            return None, _error("invalid_arguments", f"{field} must match {pattern}.")
        return value, None
    if expected_type == "boolean":
        if not isinstance(value, bool):
            return None, _error("invalid_arguments", f"{field} must be true or false.")
        return value, None
    return None, _error("invalid_arguments", f"{field} has an unsupported type.")


def validate_tool_arguments(
    name: str, arguments: Any
) -> tuple[dict[str, Any] | None, dict[str, str] | None]:
    """Validate tool arguments against the local schema (strict, bool-safe)."""
    schema = _SCHEMA_BY_NAME.get(name)
    if schema is None:
        return None, _error("unknown_tool", "Use one of the available tools.")
    if not isinstance(arguments, dict):
        return _invalid("arguments must be a JSON object.")
    input_schema = schema["input_schema"]
    properties: Mapping[str, Any] = input_schema["properties"]
    required: list[str] = input_schema["required"]
    for key in arguments:
        if key not in properties:
            return _invalid(f"unexpected field: {key}.")
    for field in required:
        if field not in arguments:
            return _invalid(f"missing required field: {field}.")
    normalized: dict[str, Any] = {}
    for key, value in arguments.items():
        checked, err = _validate_value(key, value, properties[key])
        if err is not None:
            return None, err
        normalized[key] = checked
    if name == "get_download_history" and "limit" not in normalized:
        normalized["limit"] = 10
    return normalized, None


def _turn_id(ctx: Any) -> str:
    turn_id = getattr(ctx, "turn_id", "")
    if not turn_id:
        turn_id = getattr(getattr(ctx, "provenance", None), "current_turn_id", "")
    return str(turn_id or "")


def _system_lookup(ctx: Any, system: Any) -> tuple[str | None, dict[str, Any] | None]:
    if not isinstance(system, str) or not system.strip():
        return None, _error("invalid_arguments", "system must be a non-empty string.")
    systems = getattr(ctx, "systems", {}) or {}
    if system in systems:
        return system, None
    normalized = normalize_system_name(system, systems)
    if normalized is None:
        return None, _error("unknown_system", "Use list_systems to see valid systems.")
    return normalized, None


def _candidate_summary(index: int, candidate: Any) -> dict[str, Any]:
    system = getattr(candidate, "system", None)
    return {
        "index": index,
        "system": sanitize_untrusted(system, max_len=40) if isinstance(system, str) and system else None,
        "title": sanitize_untrusted(getattr(candidate, "title", ""), max_len=300),
        "filename": sanitize_untrusted(getattr(candidate, "filename", ""), max_len=300),
        "region": getattr(candidate, "region", None),
        "regions": list(getattr(candidate, "regions", []) or []),
        "revision": getattr(candidate, "revision", None),
        "disc": getattr(candidate, "disc", None),
        "size_bytes": getattr(candidate, "size_bytes", None),
        "format": getattr(candidate, "format", None),
        "is_archive": bool(getattr(candidate, "is_archive", False)),
        "is_bundle": bool(getattr(candidate, "is_bundle", False)),
        "provider": getattr(candidate, "provider", "archive_org"),
    }


def _pending_payload(ctx: Any, *, limit: int | None = None) -> dict[str, Any]:
    provenance = ctx.provenance
    pending = provenance.get_pending()
    if limit is not None:
        pending = pending[:limit]
    candidates = [_candidate_summary(index + 1, candidate) for index, candidate in enumerate(pending)]
    turn_id = _turn_id(ctx)
    local_entries = provenance.local_files(turn_id) if turn_id else []
    local_files = [
        {
            "file_token": entry.file_token,
            "filename": sanitize_untrusted(entry.filename, max_len=300),
            "size_bytes": entry.size_bytes,
        }
        for entry in local_entries
    ]
    return {
        "count": len(candidates),
        "query": getattr(provenance, "pending_query", None),
        "system": getattr(provenance, "pending_system", None),
        "provider": getattr(provenance, "pending_provider", None) or "archive_org",
        "truncated": bool(getattr(provenance, "pending_truncated", False)),
        "warnings": list(getattr(provenance, "pending_warnings", []) or []),
        "candidates": candidates,
        "local_files": local_files,
    }


def _runner_call(ctx: Any, kind: str, work: Callable[[Callable[[str, dict], None], Any], Any]) -> tuple[bool, Any, str]:
    """Run blocking work through ctx.runner when available, else synchronously."""
    runner = getattr(ctx, "runner", None)
    if runner is None:
        try:
            value = work(lambda stage, payload=None: None, threading.Event())
            return True, value, ""
        except Exception as exc:
            return False, None, type(exc).__name__
    if hasattr(runner, "run"):
        try:
            result = runner.run(kind, work)
        except Exception as exc:
            return False, None, type(exc).__name__
        status = getattr(result, "status", None)
        if status == "ok":
            return True, getattr(result, "value", None), ""
        if status == "cancelled":
            return False, None, "cancelled"
        err = getattr(result, "error", None)
        return False, None, type(err).__name__ if err is not None else "error"
    if callable(runner):
        try:
            value = runner(work)
            if hasattr(value, "status"):
                if value.status == "ok":
                    return True, value.value, ""
                if value.status == "cancelled":
                    return False, None, "cancelled"
                return False, None, "error"
            return True, value, ""
        except Exception as exc:
            return False, None, type(exc).__name__
    try:
        value = work(lambda stage, payload=None: None, threading.Event())
        return True, value, ""
    except Exception as exc:
        return False, None, type(exc).__name__


def _make_run_blocking(ctx: Any, kind: str) -> Callable[[Callable[..., Any]], Any]:
    def run_blocking(work: Callable[..., Any]) -> Any:
        runner = getattr(ctx, "runner", None)
        if runner is None:
            return work(lambda stage, payload=None: None, threading.Event())
        if hasattr(runner, "run"):
            result = runner.run(kind, work)
            if getattr(result, "status", None) == "ok":
                return result.value
            if getattr(result, "status", None) == "cancelled":
                from core.worker import OperationCancelled

                raise OperationCancelled("operation cancelled")
            err = getattr(result, "error", None)
            if isinstance(err, BaseException):
                raise err
            raise RuntimeError("worker operation failed")
        if callable(runner):
            return runner(work)
        return work(lambda stage, payload=None: None, threading.Event())

    return run_blocking


def _handle_detect_system(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    from tools.system_detector import detect_system

    detection = detect_system(args["game_name"], ctx.systems)
    return {
        "system": detection.system,
        "confidence": detection.confidence,
        "alternatives": list(detection.alternatives),
    }


def _handle_search_roms(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    from tools.search import search_roms as run_search

    query = args["query"]
    system = args.get("system")
    region = args.get("region")
    all_systems = bool(args.get("all_systems", False))
    if all_systems and system is not None:
        return _error(
            "invalid_arguments",
            "all_systems requires system to be null.",
        )
    if system is not None:
        if not isinstance(system, str) or not system:
            return _error("invalid_arguments", "system must be a non-empty string or null.")
        normalized, err = _system_lookup(ctx, system)
        if err is not None:
            return err
        system = normalized
        info = ctx.systems.get(system) if isinstance(ctx.systems, Mapping) else None
        if info is not None and not getattr(info, "downloadable", True):
            return _error("unknown_system", "This system is not available for downloads.")
    if region is not None and not isinstance(region, str):
        return _error("invalid_arguments", "region must be a string or null.")
    cfg = ctx.cfg
    provider = getattr(ctx, "search_provider", None)
    max_candidates = int(getattr(cfg.search, "max_candidates", 50))
    summary_limit = int(getattr(cfg.ui, "max_results", 8))
    search_limit = summary_limit if all_systems else max_candidates
    cancelled = {"flag": False}

    def work(emit: Callable[[str, dict], None], cancel: Any) -> Any:
        emit("search", {"stage": "search", "query": query})

        def progress(done: Any, total: Any) -> None:
            try:
                done_int = int(done)
            except (TypeError, ValueError):
                done_int = 0
            try:
                total_int = int(total)
            except (TypeError, ValueError):
                total_int = 0
            if total_int <= 0:
                percent = 0
            else:
                percent = max(0, min(100, int(done_int * 100 / total_int)))
            emit(
                "search",
                {
                    "stage": "search",
                    "done": done_int,
                    "total": total_int,
                    "percent": percent,
                },
            )

        kwargs: dict[str, Any] = {
            "provider": provider,
            "max_results": search_limit,
            "cancel": cancel,
        }
        try:
            signature = inspect.signature(run_search)
        except (TypeError, ValueError):
            signature = None
        if signature is not None:
            parameters = signature.parameters
            accepts_var_kw = any(
                parameter.kind == inspect.Parameter.VAR_KEYWORD
                for parameter in parameters.values()
            )
            if "dat_store" in parameters or accepts_var_kw:
                kwargs["dat_store"] = getattr(ctx, "dat_store", None)
            if "progress" in parameters or accepts_var_kw:
                kwargs["progress"] = progress
            if all_systems and (
                "all_systems" in parameters or accepts_var_kw
            ):
                kwargs["all_systems"] = True
        result = run_search(
            query,
            system,
            region,
            cfg,
            ctx.systems,
            **kwargs,
        )
        if cancel is not None and hasattr(cancel, "is_set") and cancel.is_set():
            cancelled["flag"] = True
        return result

    ok, result, failure = _runner_call(ctx, "search", work)
    if not ok:
        if failure == "cancelled":
            return _error("cancelled", "The search was cancelled. Ask the user what to do next.")
        return _error("network_error", "The search failed. Try again or paste a direct link.")
    if result is None:
        return _error("network_error", "The search returned no result. Try again or paste a direct link.")
    candidates = list(getattr(result, "candidates", []) or [])
    warnings = list(getattr(result, "warnings", []) or [])
    if cancelled["flag"] or "cancelled" in warnings:
        return _error("cancelled", "The search was cancelled. Ask the user what to do next.")
    ctx.provenance.set_candidates(
        query,
        getattr(result, "system", system),
        candidates[:max_candidates],
        provider=getattr(result, "provider", "archive_org"),
        total_found=getattr(result, "total_found", None),
        truncated=bool(getattr(result, "truncated", False)),
        warnings=warnings,
    )
    shown = [_candidate_summary(index + 1, candidate) for index, candidate in enumerate(candidates[:summary_limit])]
    groups_payload = []
    raw_groups = getattr(result, "groups", None)
    if isinstance(raw_groups, (list, tuple)):
        for group in raw_groups:
            group_system = getattr(group, "system", None)
            group_candidates = getattr(group, "candidates", None)
            if not isinstance(group_system, str) or not group_system:
                continue
            count = (
                len(group_candidates)
                if isinstance(group_candidates, (list, tuple))
                else 0
            )
            if count <= 0:
                continue
            groups_payload.append(
                {
                    "system": group_system,
                    "count": count,
                    "total_found": getattr(group, "total_found", None),
                }
            )
    return {
        "query": query,
        "system": getattr(result, "system", system),
        "region": getattr(result, "region", region),
        "provider": getattr(result, "provider", "archive_org"),
        "count": len(shown),
        "all_systems": all_systems,
        "groups": groups_payload,
        "truncated": bool(getattr(result, "truncated", False) or len(candidates) > len(shown)),
        "warnings": warnings,
        "candidates": shown,
    }


def _handle_get_pending_candidates(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    return _pending_payload(ctx)


def _candidate_target(candidate: Any, index: int) -> CanonicalTarget:
    return CanonicalTarget(
        url=candidate.url,
        system=candidate.system,
        filename=candidate.filename,
        size_bytes=candidate.size_bytes,
        title=candidate.title,
        source=getattr(candidate, "provider", "archive_org") or "archive_org",
        candidate_index=index,
        md5=candidate.md5,
        sha1=candidate.sha1,
    )


def _handle_select_candidate(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    from tools.download import ensure_approval, prepare_download

    index = args["index"]
    pending = ctx.provenance.get_pending()
    if index > len(pending):
        return _error("candidate_not_found", "Use get_pending_candidates to see valid 1-based indices.")
    candidate = pending[index - 1]
    target = _candidate_target(candidate, index)
    try:
        plan = prepare_download(
            target,
            cfg=ctx.cfg,
            systems=ctx.systems,
            state_store=ctx.state,
            dry_run=bool(getattr(ctx, "dry_run", False)),
        )
    except Exception:
        return _error("internal_error", "Could not prepare the selected candidate.")
    token = ensure_approval(
        plan,
        ui=ctx.ui,
        provenance=ctx.provenance,
        turn_id=_turn_id(ctx),
        keywords=getattr(ctx, "keywords", None),
    )
    if token is None:
        return {"status": "cancelled", "index": index}
    return {
        "status": "confirmed",
        "index": index,
        "title": sanitize_untrusted(target.title, max_len=300),
        "system": target.system,
        "filename": target.filename,
        "size_bytes": target.size_bytes,
        "region": getattr(candidate, "region", None),
    }


def _download_result_payload(result: Any) -> dict[str, Any]:
    status = getattr(result, "status", "failed")
    path = getattr(result, "path", None)
    files = list(getattr(result, "files", []) or [])
    m3u_path = getattr(result, "m3u_path", None)
    size_bytes = getattr(result, "size_bytes", None)
    system = getattr(result, "system", None)
    checksum_verified = bool(getattr(result, "checksum_verified", False))
    warnings = list(getattr(result, "warnings", []) or [])
    payload: dict[str, Any] = {
        "status": status,
        "path": path,
        "files": files,
        "m3u_path": m3u_path,
        "size_bytes": size_bytes,
        "system": system,
        "checksum_verified": checksum_verified,
        "warnings": warnings,
    }
    if status == "dry_run":
        plan = getattr(result, "plan", None)
        if plan is not None:
            payload["dest_dir"] = os.fspath(getattr(plan, "dest_dir", ""))
            payload["filename"] = getattr(plan, "filename", None)
            payload["space_ok"] = bool(getattr(getattr(plan, "space", None), "ok", False))
            payload["bios_ok"] = bool(getattr(getattr(plan, "bios", None), "ok", True))
            payload["bios_missing"] = list(getattr(getattr(plan, "bios", None), "missing", []) or [])
        payload["error"] = None
        payload["hint"] = None
        return payload
    if status in ("failed", "cancelled"):
        error_code = getattr(result, "error", None) or ("cancelled" if status == "cancelled" else "download_failed")
        hint = getattr(result, "hint", None) or (
            "The operation was cancelled. Ask the user what to do next."
            if status == "cancelled"
            else "Try again, choose another option or paste a different link."
        )
        payload["error"] = error_code
        payload["hint"] = hint
        return payload
    payload["error"] = None
    payload["hint"] = None
    return payload


def _handle_download_rom(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    from tools.download import (
        download_rom_pipeline,
        ensure_approval,
        prepare_download,
    )

    candidate_index = args.get("candidate_index")
    url_arg = args.get("url")
    if (candidate_index is None) == (url_arg is None):
        return _error("invalid_arguments", "Provide exactly one of candidate_index or url.")
    turn_id = _turn_id(ctx)
    if candidate_index is not None:
        pending = ctx.provenance.get_pending()
        if candidate_index > len(pending):
            return _error("candidate_not_found", "Use get_pending_candidates to see valid 1-based indices.")
        candidate = pending[candidate_index - 1]
        target = _candidate_target(candidate, candidate_index)
    else:
        url = url_arg.strip() if isinstance(url_arg, str) else ""
        user_urls = ctx.provenance.get_user_urls(turn_id)
        if url not in user_urls:
            return _error("url_not_from_user", "Use a URL that the user typed literally in this turn.")
        try:
            validated_url = validate_https_url(url, ctx.cfg.download.allowed_hosts)
        except Exception:
            return _error("url_not_allowed", "The URL scheme or host is not allowed.")
        system_arg = args.get("system")
        if not isinstance(system_arg, str) or not system_arg:
            return _error("invalid_arguments", "system is required when downloading by url.")
        system, sys_err = _system_lookup(ctx, system_arg)
        if sys_err is not None:
            return sys_err
        info = ctx.systems.get(system) if isinstance(ctx.systems, Mapping) else None
        if info is not None and not getattr(info, "downloadable", True):
            return _error("unknown_system", "This system is not available for downloads.")
        hint_name = args.get("filename")
        url_basename = unquote(os.path.basename(urlsplit(validated_url).path))
        raw_name = hint_name if isinstance(hint_name, str) and hint_name.strip() else url_basename
        try:
            filename = sanitize_filename(raw_name)
        except Exception:
            return _error("invalid_arguments", "filename could not be derived from the URL.")
        url_extension = _filename_extension(url_basename)
        if url_extension is not None and _filename_extension(filename) != url_extension:
            return _error(
                "invalid_arguments",
                "filename must keep the file extension from the URL.",
            )
        title = filename.rsplit(".", 1)[0] if "." in filename else filename
        title_arg = args.get("title")
        if isinstance(title_arg, str) and title_arg.strip():
            cleaned_title = sanitize_untrusted(title_arg, max_len=300)
            if cleaned_title:
                title = cleaned_title
        size_arg = args.get("size_bytes")
        size_bytes = (
            size_arg
            if isinstance(size_arg, int)
            and not isinstance(size_arg, bool)
            and size_arg >= 0
            else None
        )
        md5_arg = args.get("md5")
        md5 = (
            md5_arg.strip().lower()
            if isinstance(md5_arg, str) and md5_arg.strip()
            else None
        )
        sha1_arg = args.get("sha1")
        sha1 = (
            sha1_arg.strip().lower()
            if isinstance(sha1_arg, str) and sha1_arg.strip()
            else None
        )
        target = CanonicalTarget(
            url=validated_url,
            system=system or "",
            filename=filename,
            size_bytes=size_bytes,
            title=title,
            source="user_url",
            candidate_index=None,
            md5=md5,
            sha1=sha1,
        )
    try:
        plan = prepare_download(
            target,
            cfg=ctx.cfg,
            systems=ctx.systems,
            state_store=ctx.state,
            dry_run=bool(getattr(ctx, "dry_run", False)),
        )
    except Exception:
        return _error("internal_error", "Could not prepare the download.")
    token = ensure_approval(
        plan,
        ui=ctx.ui,
        provenance=ctx.provenance,
        turn_id=turn_id,
        keywords=getattr(ctx, "keywords", None),
    )
    if token is None:
        return _error("confirmation_cancelled", "The user did not confirm this download.")
    try:
        result = download_rom_pipeline(
            target,
            approval=token,
            cfg=ctx.cfg,
            systems=ctx.systems,
            state_store=ctx.state,
            provenance=ctx.provenance,
            ui=ctx.ui,
            turn_id=turn_id,
            run_blocking=getattr(ctx, "runner", None),
            dry_run=bool(getattr(ctx, "dry_run", False)),
            keywords=getattr(ctx, "keywords", None),
        )
    except Exception:
        return _error("download_failed", "The download failed. Try again or paste another link.")
    return _download_result_payload(result)


def _handle_save_to_roms_folder(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    from tools.download import ensure_approval

    provenance = ctx.provenance
    token = args["file_token"]
    if not provenance.has_any_local_files():
        return _error("not_available", "The user has not provided a local file in this session.")
    entry = provenance.consume_file_token(token, provenance.session_id)
    if entry is None:
        return _error("invalid_file_token", "The file token is unknown, expired, already used or from another session.")
    system, sys_err = _system_lookup(ctx, args["system"])
    if sys_err is not None:
        return sys_err
    try:
        source = validate_local_source(entry.path)
    except Exception:
        return _error("invalid_file_token", "The registered local file is no longer a regular file.")
    hint_name = args.get("filename")
    raw_name = hint_name if isinstance(hint_name, str) and hint_name.strip() else entry.filename
    try:
        filename = sanitize_filename(raw_name)
    except Exception:
        return _error("invalid_arguments", "filename is not valid.")
    dest_dir = Path(ctx.cfg.paths.roms_root) / (system or "")
    try:
        resolve_rom_path(ctx.cfg.paths.roms_root, system or "", filename)
    except UnsafePathError:
        return _error("invalid_arguments", "filename is not safe.")
    validation = validate_rom_file(source, system or "", systems=ctx.systems)
    if validation.errors and validation.errors != ["unknown_system"]:
        if any(err in ("empty_file", "not_regular_file", "file_not_found") for err in validation.errors):
            return _error("not_available", "The local file is empty or no longer available.")
    if bool(getattr(ctx, "dry_run", False)):
        planned = dest_dir / filename
        return {
            "status": "dry_run",
            "path": str(planned),
            "system": system,
            "filename": filename,
            "size_bytes": entry.size_bytes,
            "error": None,
            "hint": None,
        }
    collision = find_existing(dest_dir, filename) is not None
    needs_confirmation = collision or validation.needs_confirmation
    if needs_confirmation:
        details: dict[str, Any] = {
            "collision": collision,
            "unknown_extension": validation.needs_confirmation,
            "warnings": list(validation.warnings),
        }
        request = ConfirmationRequest.for_local_file(
            system=system or "",
            filename=filename,
            title=filename,
            source=entry.path,
            size_bytes=entry.size_bytes,
            dest_dir=str(dest_dir),
            details=details,
        )
        approval = ensure_approval(
            request,
            ui=ctx.ui,
            provenance=provenance,
            turn_id=_turn_id(ctx),
            keywords=getattr(ctx, "keywords", None),
        )
        if approval is None:
            return {
                "status": "cancelled",
                "path": None,
                "system": system,
                "filename": filename,
                "size_bytes": entry.size_bytes,
                "error": "confirmation_cancelled",
                "hint": "The user did not confirm saving this local file.",
            }
    try:
        ensure_system_dir(ctx.cfg.paths.roms_root, system or "", ctx.systems)
        final_path = move_into_roms(source, dest_dir, filename, overwrite=False, op_id=uuid.uuid4().hex[:8])
    except Exception:
        return {
            "status": "failed",
            "path": None,
            "system": system,
            "filename": filename,
            "size_bytes": entry.size_bytes,
            "error": "download_failed",
            "hint": "The local file could not be moved into the ROMs folder.",
        }
    record = DownloadRecord(
        timestamp=datetime.now(timezone.utc).isoformat(),
        system=system or "",
        title=filename,
        filename=final_path.name,
        path=str(final_path),
        size_bytes=int(entry.size_bytes),
        provider="local",
        source_url=entry.path,
        md5=None,
        files=[str(final_path)],
        m3u_path=None,
        checksum_verified=False,
    )
    try:
        ctx.state.append_download(record)
    except Exception:
        pass
    return {
        "status": "done",
        "path": str(final_path),
        "system": system,
        "filename": final_path.name,
        "size_bytes": int(entry.size_bytes),
        "error": None,
        "hint": None,
    }


def _handle_list_systems(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    systems = ctx.systems
    names = sorted(systems.keys())
    items = []
    for name in names:
        info = systems[name]
        items.append(
            {
                "name": name,
                "aliases": list(getattr(info, "aliases", []) or []),
                "extensions": list(getattr(info, "extensions", []) or []),
                "keep_packed": bool(getattr(info, "keep_packed", False)),
                "downloadable": bool(getattr(info, "downloadable", True)),
                "bios_required": bool(getattr(info, "bios_required", False)),
            }
        )
    return {"count": len(items), "systems": items}


def _handle_get_download_history(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    limit = int(args.get("limit", 10))
    records = list(ctx.state.load_history())
    selected = list(reversed(records))[:limit]
    items = []
    for record in selected:
        items.append(
            {
                "timestamp": getattr(record, "timestamp", ""),
                "system": getattr(record, "system", ""),
                "title": sanitize_untrusted(getattr(record, "title", ""), max_len=300),
                "filename": sanitize_untrusted(getattr(record, "filename", ""), max_len=300),
                "path": getattr(record, "path", ""),
                "size_bytes": getattr(record, "size_bytes", 0),
                "provider": getattr(record, "provider", ""),
                "source_url": getattr(record, "source_url", ""),
                "md5": getattr(record, "md5", None),
                "files": list(getattr(record, "files", []) or []),
                "m3u_path": getattr(record, "m3u_path", None),
                "checksum_verified": bool(getattr(record, "checksum_verified", False)),
            }
        )
    return {"count": len(items), "records": items}


def _handle_check_disk_space(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    from tools.download import check_space

    system, err = _system_lookup(ctx, args["system"])
    if err is not None:
        return err
    size_bytes = args.get("size_bytes")
    if size_bytes is None:
        size_bytes = 0
    try:
        space = check_space(
            ctx.cfg.paths.effective_temp_dir,
            Path(ctx.cfg.paths.roms_root) / (system or ""),
            int(size_bytes),
            0,
            ctx.cfg.download,
        )
    except Exception:
        return _error("internal_error", "Could not check disk space.")
    return {
        "ok": bool(space.ok),
        "free_bytes": int(space.free_bytes),
        "required_bytes": int(space.required_bytes),
        "missing_bytes": int(space.missing_bytes),
        "same_filesystem": bool(space.same_filesystem),
        "paths": [
            {
                "label": p.label,
                "path": p.path,
                "free_bytes": int(p.free_bytes),
                "required_bytes": int(p.required_bytes),
                "missing_bytes": int(p.missing_bytes),
                "ok": bool(p.ok),
            }
            for p in space.paths
        ],
    }


def build_tool_registry(ctx: ToolContext) -> dict[str, Callable[..., dict[str, Any]]]:
    """Build the nine tool handlers bound to one ToolContext."""
    handlers: dict[str, Callable[[Any, dict[str, Any]], dict[str, Any]]] = {
        "detect_system": _handle_detect_system,
        "search_roms": _handle_search_roms,
        "get_pending_candidates": _handle_get_pending_candidates,
        "select_candidate": _handle_select_candidate,
        "download_rom": _handle_download_rom,
        "save_to_roms_folder": _handle_save_to_roms_folder,
        "list_systems": _handle_list_systems,
        "get_download_history": _handle_get_download_history,
        "check_disk_space": _handle_check_disk_space,
    }
    registry: dict[str, Callable[..., dict[str, Any]]] = {}
    for name in _ORDERED_TOOL_NAMES:
        fn = handlers[name]

        def make_wrapper(tool_name: str, handler: Callable[[Any, dict[str, Any]], dict[str, Any]]) -> Callable[..., dict[str, Any]]:
            def wrapper(*args: Any, **kwargs: Any) -> dict[str, Any]:
                raw: dict[str, Any] = {}
                if args:
                    if len(args) == 1 and isinstance(args[0], dict):
                        raw.update(args[0])
                    else:
                        return _error("invalid_arguments", "arguments must be a JSON object.")
                raw.update(kwargs)
                normalized, error = validate_tool_arguments(tool_name, raw)
                if error is not None:
                    return error
                try:
                    return handler(ctx, normalized or {})
                except Exception:
                    return _error("internal_error", "The tool failed. Try again or use a local command.")
            return wrapper

        registry[name] = make_wrapper(name, fn)
    return registry


__all__ = [
    "build_tool_registry",
    "tool_schemas",
    "validate_tool_arguments",
]
