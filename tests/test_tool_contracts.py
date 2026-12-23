"""Contract tests for the nine tools, provenance and the confirmation gate."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.config import ConfigOverrides, load_config
from core.models import (
    ConfirmationRequest,
    DownloadPlan,
    DownloadRecord,
    DownloadResult,
    ProvenanceRegistry,
    SearchGroup,
    SearchResult,
    ToolContext,
)
from core.state import StateStore
from core.systems import load_systems
from i18n import Translator
from tools import build_tool_registry, tool_schemas, validate_tool_arguments

PROJECT_ROOT = Path(__file__).resolve().parent.parent
EXPECTED_TOOLS = [
    "detect_system",
    "search_roms",
    "get_pending_candidates",
    "select_candidate",
    "download_rom",
    "save_to_roms_folder",
    "list_systems",
    "get_download_history",
    "check_disk_space",
]


class FakeRunner:
    def __init__(self) -> None:
        self.events = []

    def run(self, kind, work, **kwargs):
        from core.worker import OperationResult

        cancel = SimpleNamespace(is_set=lambda: False, wait=lambda timeout: False)

        def emit(stage, payload=None):
            event_payload = dict(payload or {})
            self.events.append((stage, event_payload))
            on_event = kwargs.get("on_event")
            if callable(on_event):
                try:
                    on_event(SimpleNamespace(op_id="op", stage=stage, payload=event_payload))
                except Exception:
                    pass

        try:
            value = work(emit, cancel)
        except BaseException as exc:
            return OperationResult("op", "error", error=exc)
        return OperationResult("op", "ok", value=value)


class FakeUI:
    def __init__(self, answers=None):
        self.answers = list(answers if answers is not None else [True])
        self.requests = []

    def confirm(self, details):
        self.requests.append(details)
        if not self.answers:
            return False
        return bool(self.answers.pop(0))


def _setup(tmp_path: Path, *, confirm_answers=None, dry_run=False, read_only=False):
    cfg = load_config(
        PROJECT_ROOT / "config.yaml",
        overrides=ConfigOverrides(
            roms_root=str(tmp_path / "roms"),
            state_dir=str(tmp_path / "state"),
        ),
    )
    cfg = replace(
        cfg,
        paths=replace(cfg.paths, bios_root=tmp_path / "bios"),
        download=replace(cfg.download, min_free_reserve_mb=0),
    )
    systems = load_systems()
    state = StateStore(tmp_path / "state", read_only=read_only)
    provenance = ProvenanceRegistry("session-1")
    ui = FakeUI(confirm_answers)
    ctx = ToolContext(
        cfg=cfg,
        systems=systems,
        state=state,
        ui=ui,
        runner=FakeRunner(),
        dry_run=dry_run,
        provenance=provenance,
    )
    ctx.turn_id = "turn-1"
    ctx.keywords = json.loads((PROJECT_ROOT / "data" / "keywords.json").read_text(encoding="utf-8"))
    registry = build_tool_registry(ctx)
    return ctx, registry, ui


def _candidate(index=1, *, title="Super Mario World (USA)", filename="Super Mario World (USA).sfc", system="snes", url=None, size=1024, md5="abc", sha1=None, bundle=False):
    from core.models import RomCandidate

    return RomCandidate(
        identifier=f"item-{index}",
        system=system,
        title=title,
        filename=filename,
        url=url or f"https://archive.org/download/item-{index}/{filename}",
        size_bytes=size,
        region="USA",
        regions=["USA"],
        revision=None,
        disc=None,
        provider="archive_org",
        ia_source="original",
        md5=md5,
        sha1=sha1,
        downloads=10,
        is_archive=filename.lower().endswith(".zip"),
        is_bundle=bundle,
        format=filename.rsplit(".", 1)[-1],
        score=1.0,
    )


def test_schemas_exact_names_order_and_strictness() -> None:
    schemas = tool_schemas()
    assert [s["name"] for s in schemas] == EXPECTED_TOOLS
    assert "web_search" not in [s["name"] for s in schemas]
    for schema in schemas:
        assert schema["description"]
        input_schema = schema["input_schema"]
        assert input_schema["type"] == "object"
        assert input_schema["additionalProperties"] is False
        assert isinstance(input_schema["required"], list)
        assert "confirmed" not in input_schema["properties"]
    by_name = {s["name"]: s for s in schemas}
    assert by_name["select_candidate"]["input_schema"]["properties"]["index"] == {"type": "integer", "minimum": 1}
    assert by_name["download_rom"]["input_schema"]["properties"]["candidate_index"]["minimum"] == 1
    download_props = by_name["download_rom"]["input_schema"]["properties"]
    for key in ("title", "size_bytes", "md5", "sha1"):
        assert key in download_props
    assert download_props["size_bytes"]["minimum"] == 0
    token_schema = by_name["save_to_roms_folder"]["input_schema"]["properties"]["file_token"]
    assert token_schema["pattern"] == "^lf_[A-Za-z0-9_-]+$"
    assert by_name["get_download_history"]["input_schema"]["properties"]["limit"]["default"] == 10


def test_local_validation_rejects_bad_arguments_bool_safe() -> None:
    for bad in (0, -1, True, False, "1", 1.5, None):
        normalized, error = validate_tool_arguments("select_candidate", {"index": bad})
        assert normalized is None
        assert error == {"error": "invalid_arguments", "hint": "index must be an integer >= 1."}
    normalized, error = validate_tool_arguments("select_candidate", {"index": 1})
    assert error is None and normalized == {"index": 1}
    _, error = validate_tool_arguments("select_candidate", {"index": 1, "extra": 2})
    assert error["error"] == "invalid_arguments"
    _, error = validate_tool_arguments("save_to_roms_folder", {"file_token": "../etc/passwd", "system": "snes"})
    assert error["error"] == "invalid_arguments"
    _, error = validate_tool_arguments("download_rom", {"candidate_index": False})
    assert error["error"] == "invalid_arguments"
    normalized, error = validate_tool_arguments("get_download_history", {})
    assert error is None and normalized == {"limit": 10}
    normalized, error = validate_tool_arguments("download_rom", {})
    assert error is None and normalized == {}


def test_detect_and_list_systems_and_disk_space(tmp_path: Path) -> None:
    ctx, registry, _ = _setup(tmp_path)
    detection = registry["detect_system"](game_name="Super Mario World")
    assert detection["system"] == "snes"
    listing = registry["list_systems"]()
    names = [item["name"] for item in listing["systems"]]
    assert names == sorted(names)
    assert listing["count"] == len(names)
    ports = next(item for item in listing["systems"] if item["name"] == "ports")
    assert ports["downloadable"] is False
    space = registry["check_disk_space"](system="snes", size_bytes=1000)
    assert "ok" in space and "paths" in space
    assert all("ok" in path for path in space["paths"])
    assert not (tmp_path / "roms").exists()
    err = registry["check_disk_space"](system="nope")
    assert err["error"] == "unknown_system"


def test_search_roms_pending_and_cancel(tmp_path: Path, monkeypatch) -> None:
    import tools.search as search_module

    ctx, registry, _ = _setup(tmp_path)
    candidates = [_candidate(1), _candidate(2, title="Other (Europe)", filename="Other (Europe).sfc", url="https://archive.org/download/item-2/Other%20%28Europe%29.sfc")]
    result = SearchResult(
        query="mario",
        system="snes",
        region=None,
        provider="archive_org",
        candidates=candidates,
        truncated=False,
        warnings=[],
    )
    calls = []
    received: dict[str, object] = {}

    def fake_search(
        query,
        system,
        region,
        cfg,
        systems,
        provider=None,
        *,
        max_results=None,
        cancel=None,
        dat_store=None,
        progress=None,
    ):
        calls.append((query, system, region, max_results))
        received["dat_store"] = dat_store
        received["progress"] = progress
        assert callable(progress)
        progress(1, 4)
        progress(3, 0)
        progress(9, 4)
        progress(-2, 4)
        return result

    monkeypatch.setattr(search_module, "search_roms", fake_search)
    sentinel_store = object()
    ctx.dat_store = sentinel_store
    response = registry["search_roms"](query="mario", system="snes")
    assert response["provider"] == "archive_org"
    assert response["count"] == min(ctx.cfg.ui.max_results, len(candidates))
    assert all("url" not in c for c in response["candidates"])
    assert response["candidates"][0]["index"] == 1
    assert len(ctx.provenance.get_pending()) == 2
    pending = registry["get_pending_candidates"]()
    assert pending["count"] == 2
    assert pending["local_files"] == []
    assert calls[0][3] == ctx.cfg.search.max_candidates
    assert received["dat_store"] is sentinel_store
    assert callable(received["progress"])
    events = list(ctx.runner.events)
    assert events[0] == ("search", {"stage": "search", "query": "mario"})
    progress_payloads = [payload for stage, payload in events if stage == "search" and "done" in payload]
    assert progress_payloads == [
        {"stage": "search", "done": 1, "total": 4, "percent": 25},
        {"stage": "search", "done": 3, "total": 0, "percent": 0},
        {"stage": "search", "done": 9, "total": 4, "percent": 100},
        {"stage": "search", "done": -2, "total": 4, "percent": 0},
    ]

    cancelled = SearchResult(query="mario", system="snes", region=None, provider="archive_org", candidates=[], warnings=["cancelled"])
    monkeypatch.setattr(search_module, "search_roms", lambda *a, **k: cancelled)
    response = registry["search_roms"](query="mario")
    assert response == {"error": "cancelled", "hint": "The search was cancelled. Ask the user what to do next."}
    assert len(ctx.provenance.get_pending()) == 2


def test_search_roms_all_systems_handler_groups_and_limits(
    tmp_path: Path, monkeypatch
) -> None:
    import tools.search as search_module

    ctx, registry, _ = _setup(tmp_path)
    snes = _candidate(1, system="snes", title="Game (USA)", filename="Game (USA).sfc")
    c64 = _candidate(
        2,
        system="c64",
        title="Game (Europe)",
        filename="Game (Europe).d64",
        url="https://archive.org/download/item-2/Game%20%28Europe%29.d64",
    )
    c64.format = "d64"
    result = SearchResult(
        query="game",
        system=None,
        region=None,
        provider="archive_org",
        candidates=[snes, c64],
        total_found=2,
        warnings=[],
        groups=[
            SearchGroup(system="snes", candidates=[snes], total_found=1),
            SearchGroup(system="c64", candidates=[c64], total_found=1),
        ],
    )
    calls: dict[str, object] = {}

    def grouped_search(
        query,
        system,
        region,
        cfg,
        systems,
        provider=None,
        *,
        max_results=None,
        cancel=None,
        dat_store=None,
        progress=None,
        all_systems=False,
    ):
        calls.update(
            query=query,
            system=system,
            max_results=max_results,
            all_systems=all_systems,
        )
        return result

    monkeypatch.setattr(search_module, "search_roms", grouped_search)
    response = registry["search_roms"](
        query="game", system=None, all_systems=True
    )
    assert calls == {
        "query": "game",
        "system": None,
        "max_results": ctx.cfg.ui.max_results,
        "all_systems": True,
    }
    assert response["all_systems"] is True
    assert response["system"] is None
    assert response["groups"] == [
        {"system": "snes", "count": 1, "total_found": 1},
        {"system": "c64", "count": 1, "total_found": 1},
    ]
    assert [candidate["system"] for candidate in response["candidates"]] == [
        "snes",
        "c64",
    ]
    assert all("url" not in candidate for candidate in response["candidates"])
    pending = registry["get_pending_candidates"]()
    assert [candidate["system"] for candidate in pending["candidates"]] == [
        "snes",
        "c64",
    ]

    invalid = registry["search_roms"](
        query="game", system="snes", all_systems=True
    )
    assert invalid["error"] == "invalid_arguments"


def test_search_roms_handler_keeps_legacy_search_signature_compatible(tmp_path: Path, monkeypatch) -> None:
    import tools.search as search_module

    ctx, registry, _ = _setup(tmp_path)
    result = SearchResult(
        query="mario",
        system="snes",
        region=None,
        provider="archive_org",
        candidates=[_candidate(1)],
        truncated=False,
        warnings=[],
    )
    calls = []

    def legacy_search(query, system, region, cfg, systems, provider=None, *, max_results=None, cancel=None):
        calls.append((query, system, region, max_results))
        return result

    monkeypatch.setattr(search_module, "search_roms", legacy_search)
    response = registry["search_roms"](query="mario", system="snes")
    assert "error" not in response
    assert response["count"] == 1
    assert calls == [("mario", "snes", None, ctx.cfg.search.max_candidates)]


def test_format_options_copies_dat_verification_fields() -> None:
    from core.app import _format_options
    from ui.options import Option

    verified = _candidate(1)
    verified.dat_verified = True
    verified.dat_name = "Super Mario World (USA)"
    option = _format_options([verified], 3, Option)[0]
    assert option.dat_verified is True
    assert option.dat_name == "Super Mario World (USA)"
    plain = _candidate(2)
    fallback_plain = _format_options([plain], 3, Option)[0]
    assert fallback_plain.dat_verified is False
    assert fallback_plain.dat_name == ""

    class RejectingOption:
        def __init__(self, **kwargs):
            raise TypeError("fallback")

    fallback = _format_options([verified], 1, RejectingOption)[0]
    assert fallback.dat_verified is True
    assert fallback.dat_name == "Super Mario World (USA)"


class _MinimalUI:
    def __init__(self) -> None:
        self.transcripts: list[str] = []

    def print_transcript(self, text: str) -> None:
        self.transcripts.append(text)

    def run_prompt(self):
        return None


def _runtime_cfg(tmp_path: Path):
    cfg = load_config(
        PROJECT_ROOT / "config.yaml",
        overrides=ConfigOverrides(
            roms_root=str(tmp_path / "roms"),
            state_dir=str(tmp_path / "state"),
        ),
    )
    return replace(cfg, paths=replace(cfg.paths, bios_root=tmp_path / "bios"))


def test_runtime_wires_dat_store_and_reusable_provider_in_dry_run(tmp_path: Path, monkeypatch) -> None:
    import core.app as app_module
    import tools as tools_module
    from tools.dats import DatStore
    from tools.search import ArchiveOrgProvider

    cfg = _runtime_cfg(tmp_path)
    cfg = replace(cfg, search=replace(cfg.search, dats_enabled=False, dats_refresh_days=7))
    captured: dict[str, object] = {}
    real_build = tools_module.build_tool_registry

    def spy(ctx):
        captured["ctx"] = ctx
        registry = real_build(ctx)
        captured["registry"] = registry
        return registry

    monkeypatch.setattr(tools_module, "build_tool_registry", spy)
    http_calls: list[str] = []

    def fake_http_get_json(url, **kwargs):
        http_calls.append(url)
        return {"response": {"docs": [], "rows": 50, "numFound": 0}}

    deps = {
        "ui": _MinimalUI(),
        "client": object(),
        "runner": FakeRunner(),
        "http_get_json": fake_http_get_json,
    }
    code = app_module.run_app(cfg, deps, dry_run=True)
    assert code == 0
    assert not (tmp_path / "state").exists()
    assert not (tmp_path / "roms").exists()
    assert not (tmp_path / "bios").exists()
    ctx = captured["ctx"]
    store = ctx.dat_store
    assert isinstance(store, DatStore)
    assert store.state_dir == cfg.paths.state_dir
    assert store.enabled is False
    assert store.refresh_days == 7
    assert store.read_only is True
    provider = ctx.search_provider
    assert isinstance(provider, ArchiveOrgProvider)
    assert http_calls == []

    registry = captured["registry"]
    first = registry["search_roms"](query="mario", system="snes")
    second = registry["search_roms"](query="mario", system="snes")
    assert "error" not in first and "error" not in second
    assert ctx.search_provider is provider
    assert len(http_calls) == 2
    assert all(url == "https://archive.org/advancedsearch.php" for url in http_calls)
    assert not (tmp_path / "state").exists()


def test_runtime_keeps_injected_provider_and_dat_store(tmp_path: Path, monkeypatch) -> None:
    import core.app as app_module
    import tools as tools_module

    cfg = _runtime_cfg(tmp_path)
    captured: dict[str, object] = {}
    real_build = tools_module.build_tool_registry

    def spy(ctx):
        captured["ctx"] = ctx
        return real_build(ctx)

    monkeypatch.setattr(tools_module, "build_tool_registry", spy)
    fake_provider = object()
    sentinel_store = object()

    def fail_http_get_json(*args, **kwargs):
        raise AssertionError("injected provider must be used")

    deps = {
        "ui": _MinimalUI(),
        "client": object(),
        "runner": FakeRunner(),
        "search_provider": fake_provider,
        "dat_store": sentinel_store,
        "http_get_json": fail_http_get_json,
    }
    code = app_module.run_app(cfg, deps, dry_run=True)
    assert code == 0
    ctx = captured["ctx"]
    assert ctx.search_provider is fake_provider
    assert ctx.dat_store is sentinel_store
    assert not (tmp_path / "state").exists()
    assert not (tmp_path / "roms").exists()


def test_runtime_default_provider_construction_does_no_network(tmp_path: Path, monkeypatch) -> None:
    import core.app as app_module
    import tools as tools_module
    from tools.search import ArchiveOrgProvider

    cfg = _runtime_cfg(tmp_path)
    captured: dict[str, object] = {}
    real_build = tools_module.build_tool_registry

    def spy(ctx):
        captured["ctx"] = ctx
        return real_build(ctx)

    monkeypatch.setattr(tools_module, "build_tool_registry", spy)
    deps = {
        "ui": _MinimalUI(),
        "client": object(),
        "runner": FakeRunner(),
    }
    code = app_module.run_app(cfg, deps, dry_run=True)
    assert code == 0
    ctx = captured["ctx"]
    assert isinstance(ctx.search_provider, ArchiveOrgProvider)
    assert ctx.search_provider._http_get_json is not None
    assert ctx.dat_store.read_only is True
    assert not (tmp_path / "state").exists()
    assert not (tmp_path / "roms").exists()


def test_select_candidate_confirms_without_download_and_reuses_approval(tmp_path: Path, monkeypatch) -> None:
    import tools.download as download_module

    ctx, registry, ui = _setup(tmp_path, confirm_answers=[True])
    ctx.provenance.set_candidates("mario", "snes", [_candidate(1), _candidate(2)])
    assert registry["select_candidate"](index=0)["error"] == "invalid_arguments"
    assert registry["select_candidate"](index=999)["error"] == "candidate_not_found"
    result = registry["select_candidate"](index=1)
    assert result["status"] == "confirmed"
    assert "token" not in json.dumps(result).lower()
    assert len(ui.requests) == 1
    request = ui.requests[0]
    assert isinstance(request, ConfirmationRequest)
    assert request.kind == "download"
    token = ctx.provenance.get_approval(request.fingerprint)
    assert token is not None

    captured = {}

    def fake_pipeline(target, *, approval, **kwargs):
        captured["target"] = target
        captured["approval"] = approval
        if approval is not None:
            ctx.provenance.consume_approval(approval.token_id)
        return DownloadResult(status="done", path=str(tmp_path / "roms" / "snes" / target.filename), files=[target.filename], size_bytes=target.size_bytes, system=target.system, checksum_verified=True, plan=kwargs.get("plan"))

    monkeypatch.setattr(download_module, "download_rom_pipeline", fake_pipeline)
    done = registry["download_rom"](candidate_index=1, system="psx", filename="evil.psx")
    assert done["status"] == "done"
    assert captured["target"].system == "snes"
    assert captured["target"].filename == "Super Mario World (USA).sfc"
    assert captured["approval"] is token
    assert len(ui.requests) == 1
    # Token consumed: next call asks again and gets cancelled.
    ui.answers.append(False)
    cancelled = registry["download_rom"](candidate_index=1)
    assert cancelled["error"] == "confirmation_cancelled"
    assert len(ui.requests) == 2
    # Rejected fingerprint is not asked again in the same turn.
    again = registry["download_rom"](candidate_index=1)
    assert again["error"] == "confirmation_cancelled"
    assert len(ui.requests) == 2


def test_select_candidate_cancel_marks_rejected(tmp_path: Path) -> None:
    ctx, registry, ui = _setup(tmp_path, confirm_answers=[False])
    ctx.provenance.set_candidates("mario", "snes", [_candidate(1)])
    result = registry["select_candidate"](index=1)
    assert result == {"status": "cancelled", "index": 1}
    assert len(ui.requests) == 1
    fingerprint = ui.requests[0].fingerprint
    assert ctx.provenance.is_rejected(fingerprint, "turn-1")
    assert registry["download_rom"](candidate_index=1)["error"] == "confirmation_cancelled"
    assert len(ui.requests) == 1


def test_download_rom_selector_rules_and_url_provenance(tmp_path: Path, monkeypatch) -> None:
    import tools.download as download_module

    ctx, registry, ui = _setup(tmp_path, confirm_answers=[True, True])
    assert registry["download_rom"]()["error"] == "invalid_arguments"
    assert registry["download_rom"](candidate_index=1, url="https://archive.org/download/a/b.zip")["error"] == "invalid_arguments"
    ctx.provenance.set_candidates("mario", "snes", [_candidate(1)])
    assert registry["download_rom"](candidate_index=999)["error"] == "candidate_not_found"
    assert registry["download_rom"](candidate_index=0)["error"] == "invalid_arguments"
    captured = []

    def fake_pipeline(target, *, approval, **kwargs):
        captured.append(target)
        if approval is not None:
            ctx.provenance.consume_approval(approval.token_id)
        return DownloadResult(status="done", path="/tmp/x", files=[target.filename], size_bytes=1, system=target.system)

    monkeypatch.setattr(download_module, "download_rom_pipeline", fake_pipeline)
    url = "https://archive.org/download/thing/game.sfc"
    assert registry["download_rom"](url=url, system="snes")["error"] == "url_not_from_user"
    ctx.provenance.register_user_input("turn-1", f"please download {url}")
    denied = registry["download_rom"](url="http://archive.org/download/thing/game.sfc", system="snes")
    assert denied["error"] == "url_not_from_user"
    ctx.provenance.register_user_input("turn-1", "http://archive.org/download/thing/game.sfc")
    assert registry["download_rom"](url="http://archive.org/download/thing/game.sfc", system="snes")["error"] == "url_not_allowed"
    ctx.provenance.register_user_input("turn-1", "https://evil.example/game.sfc")
    assert registry["download_rom"](url="https://evil.example/game.sfc", system="snes")["error"] == "url_not_allowed"
    ok = registry["download_rom"](url=url, system="snes", filename="custom.sfc")
    assert ok["status"] == "done"
    assert captured[-1].url == url
    assert captured[-1].system == "snes"
    assert captured[-1].filename == "custom.sfc"
    assert captured[-1].source == "user_url"


def test_download_rom_url_filename_must_keep_url_extension(tmp_path: Path, monkeypatch) -> None:
    import tools.download as download_module

    ctx, registry, ui = _setup(tmp_path, confirm_answers=[True])
    captured = []

    def fake_pipeline(target, *, approval, **kwargs):
        captured.append(target)
        if approval is not None:
            ctx.provenance.consume_approval(approval.token_id)
        return DownloadResult(
            status="done",
            path="/tmp/x",
            files=[target.filename],
            size_bytes=1,
            system=target.system,
        )

    monkeypatch.setattr(download_module, "download_rom_pipeline", fake_pipeline)
    url = "https://archive.org/download/thing/game.exe"
    ctx.provenance.register_user_input("turn-1", url)
    spoofed = registry["download_rom"](url=url, system="snes", filename="game.sfc")
    assert spoofed["error"] == "invalid_arguments"
    missing = registry["download_rom"](url=url, system="snes", filename="game")
    assert missing["error"] == "invalid_arguments"
    other = registry["download_rom"](url=url, system="snes", filename="game.zip")
    assert other["error"] == "invalid_arguments"
    assert captured == []
    assert ui.requests == []


def test_download_rom_dry_run_returns_plan_without_writes(tmp_path: Path) -> None:
    ctx, registry, ui = _setup(tmp_path, confirm_answers=[True], dry_run=True)
    ctx.provenance.set_candidates("mario", "snes", [_candidate(1)])
    result = registry["download_rom"](candidate_index=1)
    assert result["status"] == "dry_run"
    assert result["system"] == "snes"
    assert result["path"].endswith("Super Mario World (USA).sfc")
    assert "staging_dir" not in result
    assert not (tmp_path / "roms").exists()
    assert not (tmp_path / "state").exists()
    assert len(ui.requests) == 1


def test_save_to_roms_folder_tokens_and_confirmation(tmp_path: Path) -> None:
    ctx, registry, ui = _setup(tmp_path, confirm_answers=[True, True])
    assert registry["save_to_roms_folder"](file_token="lf_unknown", system="snes")["error"] == "not_available"
    source = tmp_path / "local.sfc"
    source.write_bytes(b"rom-data")
    token = ctx.provenance.register_local_file(source, "turn-1")
    assert token and token.startswith("lf_")
    pending = registry["get_pending_candidates"]()
    assert pending["local_files"] == [{"file_token": token, "filename": "local.sfc", "size_bytes": 8}]
    assert str(source) not in json.dumps(pending)
    assert registry["save_to_roms_folder"](file_token="../../local.sfc", system="snes")["error"] == "invalid_arguments"
    assert registry["save_to_roms_folder"](file_token="lf_unknown", system="snes")["error"] == "invalid_file_token"
    assert registry["save_to_roms_folder"](file_token=token, system="nope")["error"] == "unknown_system"
    # Unknown system consumed the token? Register a fresh token for the real move.
    token2 = ctx.provenance.register_local_file(source, "turn-1")
    assert token2 and token2 != token
    result = registry["save_to_roms_folder"](file_token=token2, system="snes")
    assert result["status"] == "done"
    assert Path(result["path"]).is_file()
    assert Path(result["path"]).parent == (tmp_path / "roms" / "snes").resolve()
    assert len(ui.requests) == 0
    reused = registry["save_to_roms_folder"](file_token=token2, system="snes")
    assert reused["error"] == "invalid_file_token"
    history = ctx.state.load_history()
    assert len(history) == 1
    assert history[0].provider == "local"


def test_save_to_roms_folder_collision_uses_local_file_confirmation(tmp_path: Path) -> None:
    ctx, registry, ui = _setup(tmp_path, confirm_answers=[True])
    roms_snes = tmp_path / "roms" / "snes"
    roms_snes.mkdir(parents=True)
    (roms_snes / "Game.sfc").write_bytes(b"old")
    source = tmp_path / "Game.sfc"
    source.write_bytes(b"new-data")
    token = ctx.provenance.register_local_file(source, "turn-1")
    result = registry["save_to_roms_folder"](file_token=token, system="snes")
    assert result["status"] == "done"
    assert (roms_snes / "Game.sfc").read_bytes() == b"old"
    assert Path(result["path"]).name != "Game.sfc"
    assert len(ui.requests) == 1
    request = ui.requests[0]
    assert isinstance(request, ConfirmationRequest)
    assert request.kind == "local_file"


def test_save_to_roms_folder_other_session_and_expired(tmp_path: Path) -> None:
    now = [1000.0]
    ctx, registry, ui = _setup(tmp_path)
    ctx.provenance = ProvenanceRegistry("session-1", clock=lambda: now[0])
    ctx.provenance.current_turn_id = "turn-1"
    registry = build_tool_registry(ctx)
    source = tmp_path / "game.sfc"
    source.write_bytes(b"data")
    token = ctx.provenance.register_local_file(source, "turn-1")
    other_source = tmp_path / "other.sfc"
    other_source.write_bytes(b"other")
    other = ProvenanceRegistry("session-2")
    other.register_local_file(other_source, "turn-1")
    assert other.consume_file_token(token, "session-2") is None
    assert ctx.provenance.consume_file_token(token, "other-session") is None
    now[0] += 1000.0
    assert registry["save_to_roms_folder"](file_token=token, system="snes")["error"] == "invalid_file_token"


def test_get_download_history_order_and_limit(tmp_path: Path) -> None:
    ctx, registry, _ = _setup(tmp_path)
    for i in range(3):
        ctx.state.append_download(
            DownloadRecord(
                timestamp=f"2026-01-0{i + 1}T00:00:00+00:00",
                system="snes",
                title=f"Game {i}",
                filename=f"game{i}.sfc",
                path=f"/roms/snes/game{i}.sfc",
                size_bytes=10,
                provider="archive_org",
                source_url="https://archive.org/x",
            )
        )
    result = registry["get_download_history"](limit=2)
    assert result["count"] == 2
    assert [r["title"] for r in result["records"]] == ["Game 2", "Game 1"]
    assert registry["get_download_history"](limit=0)["error"] == "invalid_arguments"
    assert registry["get_download_history"](limit=51)["error"] == "invalid_arguments"


def test_download_rom_url_accepts_and_validates_stored_metadata(
    tmp_path: Path, monkeypatch
) -> None:
    import tools.download as download_module

    ctx, registry, ui = _setup(tmp_path, confirm_answers=[True])
    url = "https://archive.org/download/item/custom.sfc"
    ctx.provenance.register_user_input("turn-1", f"download {url}")
    captured: list[Any] = []

    def fake_pipeline(target, *, approval, **kwargs):
        captured.append(target)
        if approval is not None:
            ctx.provenance.consume_approval(approval.token_id)
        return DownloadResult(
            status="done",
            path="/tmp/custom.sfc",
            files=[target.filename],
            size_bytes=target.size_bytes,
            system=target.system,
            checksum_verified=True,
        )

    monkeypatch.setattr(download_module, "download_rom_pipeline", fake_pipeline)
    md5 = "0123456789ABCDEF" * 2
    sha1 = "ABCDEF0123" * 4
    result = registry["download_rom"](
        url=url,
        system="snes",
        title="Stored Title",
        filename="custom.sfc",
        size_bytes=1234,
        md5=md5,
        sha1=sha1,
    )
    assert result["status"] == "done"
    assert len(captured) == 1
    target = captured[0]
    assert target.title == "Stored Title"
    assert target.filename == "custom.sfc"
    assert target.size_bytes == 1234
    assert target.md5 == md5.lower()
    assert target.sha1 == sha1.lower()
    assert len(ui.requests) == 1
    confirmation = ui.requests[0]
    assert confirmation.title == "Stored Title"
    assert confirmation.size_bytes == 1234
    assert confirmation.details["expected_md5"] == md5.lower()
    assert confirmation.details["expected_sha1"] == sha1.lower()

    bad_arguments = [
        {"md5": "not-hex"},
        {"md5": "0" * 31},
        {"sha1": "x" * 40},
        {"sha1": "0" * 39},
        {"size_bytes": -1},
        {"size_bytes": True},
        {"title": "T" * 301},
        {"filename": "f" * 257},
    ]
    for extra in bad_arguments:
        response = registry["download_rom"](url=url, system="snes", **extra)
        assert response["error"] == "invalid_arguments", extra


def test_all_errors_are_english_json_shapes(tmp_path: Path) -> None:
    ctx, registry, _ = _setup(tmp_path)
    errors = [
        registry["select_candidate"](index=0),
        registry["select_candidate"](index=99),
        registry["download_rom"](),
        registry["save_to_roms_folder"](file_token="lf_x", system="snes"),
        registry["check_disk_space"](system="bad"),
    ]
    for error in errors:
        assert set(error) == {"error", "hint"}
        assert isinstance(error["error"], str) and isinstance(error["hint"], str)
        assert error["hint"].isascii()
