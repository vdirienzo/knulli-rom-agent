"""App wiring tests for M4 history deletion and redownload actions."""

from __future__ import annotations

import hashlib
import json
from collections import deque
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import main as main_module
import tools as tools_module
import tools.download as download_module
import ui.sdl_ui as sdl_ui_module
from core.app import _close_modals
from core.models import DownloadRecord, DownloadResult
from core.state import StateStore
from core.worker import OperationResult
from ui.canvas import Canvas


class SyncRunner:
    def __init__(self) -> None:
        self.busy = False

    def run(self, kind, work, *, on_event=None, on_tick=None, on_render=None):
        cancel = SimpleNamespace(is_set=lambda: False, wait=lambda timeout: False)

        def emit(stage, payload=None):
            if on_event is not None:
                on_event(SimpleNamespace(op_id="sync", stage=stage, payload=payload or {}))

        try:
            value = work(emit, cancel)
        except BaseException as exc:
            return OperationResult("sync", "error", error=exc)
        return OperationResult("sync", "ok", value=value)

    def cancel(self):
        return None

    def wait(self, timeout_s=None):
        return None

    def close(self, timeout_s=2.0):
        return True


class FakeClient:
    def create_message(self, *args, **kwargs):
        return {
            "role": "assistant",
            "content": [{"type": "text", "text": "Done."}],
            "stop_reason": "end_turn",
        }


class FakeProvider:
    def search(self, query, system, region, max_results, cfg, cancel=None):
        return []


class FakeDownloadResponse:
    def __init__(self, body: bytes) -> None:
        self.status = 200
        self.headers = {
            "Content-Type": "application/octet-stream",
            "Content-Length": str(len(body)),
            "ETag": '"stored-metadata"',
        }
        self._body = body
        self._sent = False
        self.closed = False

    def read(self, size: int = -1) -> bytes:
        if self._sent:
            return b""
        self._sent = True
        return self._body

    def close(self) -> None:
        self.closed = True


class ScriptedBackend:
    def __init__(self, steps, *, observer=None) -> None:
        self.steps = deque(steps)
        self.observer = observer
        self.presented = 0
        self.closed = False

    def present(self, canvas: Canvas) -> None:
        self.presented += 1

    def poll_events(self, timeout_ms: int = 0) -> list[str]:
        if self.observer is not None:
            self.observer()
        if not self.steps:
            raise AssertionError("scripted backend ran out of actions")
        return [self.steps.popleft()]

    def close(self) -> None:
        self.closed = True


def _install_sdl(monkeypatch, *backends):
    instances: list[Any] = []
    real_ui = sdl_ui_module.SdlUI

    class PatchedSdlUI(real_ui):
        def __init__(self, *args, **kwargs):
            kwargs["backend"] = backends[len(instances)]
            super().__init__(*args, **kwargs)
            instances.append(self)

    monkeypatch.setattr(sdl_ui_module, "SdlUI", PatchedSdlUI)
    return SimpleNamespace(instances=instances)


def _sdl_args(tmp_path: Path, *extra: str) -> list[str]:
    return [
        "--lang",
        "en",
        "--ui",
        "sdl",
        "--roms-root",
        str(tmp_path / "roms"),
        "--state-dir",
        str(tmp_path / "state"),
        *extra,
    ]


def _run_args(tmp_path: Path) -> list[str]:
    return [
        "--lang",
        "en",
        "--roms-root",
        str(tmp_path / "roms"),
        "--state-dir",
        str(tmp_path / "state"),
    ]


def _deps(**overrides: Any) -> dict[str, Any]:
    deps: dict[str, Any] = {
        "client": FakeClient(),
        "search_provider": FakeProvider(),
        "runner": SyncRunner(),
        "net_probe": lambda url, timeout=4: True,
    }
    deps.update(overrides)
    return deps


def _history_record(
    title: str,
    *,
    system: str = "snes",
    source_url: str | None = None,
    timestamp: str = "2026-01-01T00:00:00Z",
    size_bytes: int = 1024,
    md5: str | None = None,
) -> DownloadRecord:
    slug = title.lower().replace(" ", "_")
    filename = f"{slug}.sfc"
    return DownloadRecord(
        timestamp=timestamp,
        system=system,
        title=title,
        filename=filename,
        path=f"/userdata/roms/{system}/{filename}",
        size_bytes=size_bytes,
        provider="archive_org",
        source_url=source_url or f"https://archive.org/download/item/{filename}",
        md5=md5,
        files=[f"/userdata/roms/{system}/{filename}"],
    )


def _spy_download_rom(
    monkeypatch, calls: list[dict[str, Any]]
) -> None:
    real_build = tools_module.build_tool_registry

    def build(ctx: Any) -> dict[str, Any]:
        registry = real_build(ctx)
        real_download = registry["download_rom"]

        def download_rom(**kwargs: Any) -> Any:
            calls.append(dict(kwargs))
            return real_download(**kwargs)

        registry["download_rom"] = download_rom
        return registry

    monkeypatch.setattr(tools_module, "build_tool_registry", build)


class HistoryRedownloadUI:
    def __init__(
        self,
        records: list[Any],
        *,
        confirm_result: bool = True,
        prompts: list[Any] | None = None,
    ) -> None:
        self.pending = deque(records)
        self.confirm_result = confirm_result
        self.prompts = deque(prompts if prompts is not None else [None])
        self.transcripts: list[str] = []
        self.confirmations: list[Any] = []
        self.history_delete_fn: Any = None
        self.history_active = False
        self.history_menu: Any = None
        self.history_confirm = False
        self._dirty = False

    def print_transcript(self, text: Any) -> None:
        self.transcripts.append(str(text))

    def run_prompt(self) -> Any:
        if self.prompts:
            return self.prompts.popleft()
        return None

    def take_history_redownload(self) -> Any:
        if self.pending:
            return self.pending.popleft()
        return None

    def confirm(self, details: Any) -> bool:
        self.confirmations.append(details)
        return self.confirm_result


def test_sdl_history_panel_delete_flow_confirms_and_updates_state(
    tmp_path: Path, monkeypatch
) -> None:
    state_dir = tmp_path / "state"
    roms_root = tmp_path / "roms"
    store = StateStore(state_dir)
    store.append_download(
        _history_record("Older", timestamp="2026-01-01T00:00:00Z")
    )
    store.append_download(
        _history_record("Newer", timestamp="2026-01-02T00:00:00Z")
    )
    rom_file = roms_root / "snes" / "newer.sfc"
    rom_file.parent.mkdir(parents=True)
    rom_bytes = b"\x00rom-data\xff"
    rom_file.write_bytes(rom_bytes)
    states: list[dict[str, Any]] = []
    records: Any = None

    def observe() -> None:
        if records is None or not records.instances:
            return
        current = records.instances[0]
        states.append(
            {
                "history_active": current.history_active,
                "history_status": current.history_status,
                "titles": [
                    getattr(record, "title", None)
                    for record in current.history_records
                ],
                "index": current.history_index,
            }
        )

    backend = ScriptedBackend(
        [
            "down",
            "down",
            "right",
            "east",
            "east",
            "down",
            "east",
            "right",
            "east",
            "south",
            "quit",
        ],
        observer=observe,
    )
    records = _install_sdl(monkeypatch, backend)
    code = main_module.main(_sdl_args(tmp_path), deps=_deps())
    assert code == 0
    assert backend.closed is True
    assert any(
        state["history_active"]
        and state["titles"] == ["Newer", "Older"]
        and state["index"] == 0
        for state in states
    )
    assert any(
        state["history_active"]
        and state["history_status"] == "history.done_delete"
        and state["titles"] == ["Older"]
        for state in states
    )
    payload = json.loads((state_dir / "history.json").read_text(encoding="utf-8"))
    assert [item["title"] for item in payload["records"]] == ["Older"]
    assert rom_file.read_bytes() == rom_bytes
    ui = records.instances[0]
    assert ui.history_active is False
    assert ui._quit_requested is True


@pytest.mark.parametrize(
    ("source_url", "system"),
    [
        ("https://evil.example/download/blocked.sfc", "snes"),
        ("https://archive.org/download/item/blocked.sfc", "not_a_system"),
    ],
)
def test_sdl_history_panel_redownload_invalid_entry_prints_error(
    tmp_path: Path, monkeypatch, source_url: str, system: str
) -> None:
    state_dir = tmp_path / "state"
    store = StateStore(state_dir)
    store.append_download(
        _history_record("Blocked", system=system, source_url=source_url)
    )
    calls: list[dict[str, Any]] = []
    _spy_download_rom(monkeypatch, calls)
    pipeline_calls: list[Any] = []
    monkeypatch.setattr(
        download_module,
        "download_rom_pipeline",
        lambda *args, **kwargs: pipeline_calls.append(True),
    )
    backend = ScriptedBackend(
        [
            "down",
            "down",
            "right",
            "east",
            "east",
            "east",
            "quit",
        ]
    )
    records = _install_sdl(monkeypatch, backend)
    code = main_module.main(_sdl_args(tmp_path), deps=_deps())
    assert code == 0
    ui = records.instances[0]
    assert ui.history_active is False
    assert ui._pending_history_redownload is None
    expected = ui.translator.t("history.error_redownload")
    assert any(text == expected for _kind, text in ui.transcript)
    assert calls == []
    assert pipeline_calls == []


def test_sdl_history_panel_redownload_cancel_records_nothing(
    tmp_path: Path, monkeypatch
) -> None:
    state_dir = tmp_path / "state"
    store = StateStore(state_dir)
    url = "https://archive.org/download/item/game.sfc"
    store.append_download(_history_record("Game", system="snes", source_url=url))
    history_path = state_dir / "history.json"
    raw_before = history_path.read_bytes()
    calls: list[dict[str, Any]] = []
    _spy_download_rom(monkeypatch, calls)
    pipeline_calls: list[Any] = []
    monkeypatch.setattr(
        download_module,
        "download_rom_pipeline",
        lambda *args, **kwargs: pipeline_calls.append(True),
    )
    confirmations: list[dict[str, Any]] = []
    records: Any = None

    def observe() -> None:
        if records is None or not records.instances:
            return
        current = records.instances[0]
        if current.confirm_active and current.confirmation is not None:
            details = current.confirmation
            confirmations.append(
                {
                    "source": getattr(details, "source", None),
                    "system": getattr(details, "system", None),
                    "filename": getattr(details, "filename", None),
                }
            )

    backend = ScriptedBackend(
        [
            "down",
            "down",
            "right",
            "east",
            "east",
            "east",
            "south",
            "quit",
        ],
        observer=observe,
    )
    records = _install_sdl(monkeypatch, backend)
    code = main_module.main(_sdl_args(tmp_path), deps=_deps())
    assert code == 0
    ui = records.instances[0]
    assert ui.history_active is False
    assert ui._pending_history_redownload is None
    assert calls == [
        {
            "url": url,
            "system": "snes",
            "title": "Game",
            "filename": "game.sfc",
            "size_bytes": 1024,
        }
    ]
    assert confirmations == [
        {"source": url, "system": "snes", "filename": "game.sfc"}
    ]
    assert pipeline_calls == []
    assert history_path.read_bytes() == raw_before
    assert any(
        "confirmation was cancelled" in text for _kind, text in ui.transcript
    )


def test_sdl_app_wires_history_delete_callback_and_leaves_rom_files(
    tmp_path: Path, monkeypatch
) -> None:
    state_dir = tmp_path / "state"
    roms_root = tmp_path / "roms"
    store = StateStore(state_dir)
    store.append_download(
        _history_record("Older", timestamp="2026-01-01T00:00:00Z")
    )
    store.append_download(
        _history_record("Newer", timestamp="2026-01-02T00:00:00Z")
    )
    rom_file = roms_root / "snes" / "newer.sfc"
    rom_file.parent.mkdir(parents=True)
    rom_file.write_bytes(b"rom-data")

    records = _install_sdl(monkeypatch, ScriptedBackend(["quit"]))
    code = main_module.main(_sdl_args(tmp_path), deps=_deps())
    assert code == 0
    ui = records.instances[0]
    assert callable(ui.history_records_fn)
    assert callable(ui.history_delete_fn)
    assert {
        record.title for record in ui.history_records_fn()
    } == {"Older", "Newer"}

    assert ui.history_delete_fn(0) is True
    assert [
        record.title for record in ui.history_records_fn()
    ] == ["Older"]
    assert ui.history_delete_fn(5) is False
    assert ui.history_delete_fn(-1) is False
    assert rom_file.read_bytes() == b"rom-data"
    payload = json.loads((state_dir / "history.json").read_text(encoding="utf-8"))
    assert [item["title"] for item in payload["records"]] == ["Older"]


def test_history_delete_callback_refuses_in_dry_run_read_only_store(
    tmp_path: Path, monkeypatch
) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    record = _history_record("Kept")
    raw = json.dumps(
        {
            "schema_version": 1,
            "records": [
                {
                    "timestamp": record.timestamp,
                    "system": record.system,
                    "title": record.title,
                    "filename": record.filename,
                    "path": record.path,
                    "size_bytes": record.size_bytes,
                    "provider": record.provider,
                    "source_url": record.source_url,
                    "md5": record.md5,
                    "files": list(record.files),
                    "m3u_path": record.m3u_path,
                    "checksum_verified": record.checksum_verified,
                }
            ],
        }
    ).encode("utf-8")
    history_path = state_dir / "history.json"
    history_path.write_bytes(raw)

    records = _install_sdl(monkeypatch, ScriptedBackend(["quit"]))
    code = main_module.main(_sdl_args(tmp_path, "--dry-run"), deps=_deps())
    assert code == 0
    ui = records.instances[0]
    assert callable(ui.history_delete_fn)
    assert ui.history_delete_fn(0) is False
    assert history_path.read_bytes() == raw


def test_close_modals_closes_history_panel_with_fallback() -> None:
    closed: list[bool] = []

    class PanelUI:
        history_active = True
        history_menu = {"index": 0}
        history_confirm = True

        def close_history(self) -> None:
            closed.append(True)
            self.history_active = False

    panel = PanelUI()
    _close_modals(panel)
    assert closed == [True]
    assert panel.history_active is False

    class FallbackUI:
        history_active = True
        history_records = ["Newer"]
        history_index = 2
        history_scroll = 1
        history_menu = {"index": 0}
        history_confirm = True
        history_confirm_index = 1
        history_status = "history.done_delete"
        _pending_history_redownload = {"source_url": "https://archive.org/item"}
        _dirty = False

    fallback = FallbackUI()
    _close_modals(fallback)
    assert fallback.history_active is False
    assert fallback.history_records == []
    assert fallback.history_index == 0
    assert fallback.history_scroll == 0
    assert fallback.history_menu is None
    assert fallback.history_confirm is False
    assert fallback.history_confirm_index == 0
    assert fallback.history_status == ""
    assert fallback._pending_history_redownload is None
    assert fallback._dirty is True

    class InactiveUI:
        history_active = False

        def __init__(self) -> None:
            self.closed = False

        def close_history(self) -> None:
            self.closed = True

    inactive = InactiveUI()
    _close_modals(inactive)
    assert inactive.closed is False


@pytest.mark.parametrize("as_object", [False, True])
def test_history_redownload_runs_download_tool_after_confirmation(
    tmp_path: Path, monkeypatch, as_object: bool
) -> None:
    url = "https://archive.org/download/item/game.sfc"
    md5 = "0123456789abcdef0123456789abcdef"
    fields = {
        "source_url": url,
        "system": "SNES",
        "title": "Stored Game",
        "filename": "game.sfc",
        "size_bytes": 16,
        "md5": md5,
    }
    record: Any = SimpleNamespace(**fields) if as_object else dict(fields)
    ui = HistoryRedownloadUI([record], confirm_result=True)
    tool_calls: list[dict[str, Any]] = []
    _spy_download_rom(monkeypatch, tool_calls)
    pipeline_calls: list[tuple[Any, dict[str, Any]]] = []

    def fake_pipeline(target, **kwargs):
        pipeline_calls.append((target, kwargs))
        return DownloadResult(
            status="done",
            path=str(tmp_path / "roms" / "snes" / "game.sfc"),
            files=[str(tmp_path / "roms" / "snes" / "game.sfc")],
            size_bytes=16,
            system="snes",
        )

    monkeypatch.setattr(download_module, "download_rom_pipeline", fake_pipeline)
    code = main_module.main(_run_args(tmp_path), deps=_deps(ui=ui))
    assert code == 0
    assert callable(ui.history_delete_fn)
    assert tool_calls == [
        {
            "url": url,
            "system": "snes",
            "title": "Stored Game",
            "filename": "game.sfc",
            "size_bytes": 16,
            "md5": md5,
        }
    ]
    assert len(ui.confirmations) == 1
    confirmation = ui.confirmations[0]
    assert confirmation.system == "snes"
    assert confirmation.title == "Stored Game"
    assert confirmation.source == url
    assert confirmation.filename == "game.sfc"
    assert confirmation.size_bytes == 16
    assert confirmation.details["expected_md5"] == md5
    assert len(pipeline_calls) == 1
    target, kwargs = pipeline_calls[0]
    assert target.url == url
    assert target.system == "snes"
    assert target.title == "Stored Game"
    assert target.size_bytes == 16
    assert target.md5 == md5
    assert kwargs["approval"] is not None
    assert kwargs["turn_id"]
    assert kwargs["provenance"].get_user_urls(kwargs["turn_id"]) == [url]
    assert any("Saved" in text for text in ui.transcripts)


def test_history_redownload_metadata_flows_through_real_pipeline(
    tmp_path: Path, monkeypatch
) -> None:
    payload = b"SNESROMDATA" * 100
    md5 = hashlib.md5(payload).hexdigest()
    url = "https://archive.org/download/item/stored_game.sfc"
    record = _history_record(
        "Stored Game",
        system="snes",
        source_url=url,
        size_bytes=len(payload),
        md5=md5,
    )
    ui = HistoryRedownloadUI([record], confirm_result=True)
    tool_calls: list[dict[str, Any]] = []
    _spy_download_rom(monkeypatch, tool_calls)
    open_calls: list[tuple[str, dict[str, Any]]] = []

    def fake_open_stream(url_arg: str, **kwargs: Any) -> FakeDownloadResponse:
        open_calls.append((url_arg, kwargs))
        return FakeDownloadResponse(payload)

    monkeypatch.setattr(download_module, "open_stream", fake_open_stream)
    code = main_module.main(_run_args(tmp_path), deps=_deps(ui=ui))
    assert code == 0
    assert tool_calls == [
        {
            "url": url,
            "system": "snes",
            "title": "Stored Game",
            "filename": "stored_game.sfc",
            "size_bytes": len(payload),
            "md5": md5,
        }
    ]
    assert len(ui.confirmations) == 1
    confirmation = ui.confirmations[0]
    assert confirmation.title == "Stored Game"
    assert confirmation.filename == "stored_game.sfc"
    assert confirmation.size_bytes == len(payload)
    assert confirmation.details["expected_md5"] == md5
    assert len(open_calls) == 1
    assert open_calls[0][0] == url
    final_path = tmp_path / "roms" / "snes" / "stored_game.sfc"
    assert final_path.read_bytes() == payload
    history = StateStore(tmp_path / "state").load_history()
    assert len(history) == 1
    assert history[0].system == "snes"
    assert history[0].title == "Stored Game"
    assert history[0].filename == "stored_game.sfc"
    assert history[0].size_bytes == len(payload)
    assert history[0].md5 == md5
    assert history[0].checksum_verified is True


def test_history_redownload_cancelled_confirmation_records_nothing(
    tmp_path: Path, monkeypatch
) -> None:
    state_dir = tmp_path / "state"
    store = StateStore(state_dir)
    store.append_download(_history_record("Existing"))
    history_path = state_dir / "history.json"
    raw_before = history_path.read_bytes()
    ui = HistoryRedownloadUI(
        [
            {
                "source_url": "https://archive.org/download/item/game.sfc",
                "system": "snes",
            }
        ],
        confirm_result=False,
    )
    pipeline_calls: list[Any] = []

    def fake_pipeline(*args, **kwargs):
        pipeline_calls.append(True)
        return DownloadResult(status="done", path="/unused", files=[], system="snes")

    monkeypatch.setattr(download_module, "download_rom_pipeline", fake_pipeline)
    code = main_module.main(_run_args(tmp_path), deps=_deps(ui=ui))
    assert code == 0
    assert len(ui.confirmations) == 1
    assert pipeline_calls == []
    assert history_path.read_bytes() == raw_before
    assert any("confirmation was cancelled" in text for text in ui.transcripts)


@pytest.mark.parametrize(
    "record",
    [
        {"source_url": "", "system": "snes"},
        {"system": "snes"},
        {"source_url": "http://archive.org/download/item/game.sfc", "system": "snes"},
        {"source_url": "https://evil.example/game.sfc", "system": "snes"},
        {
            "source_url": "https://archive.org/download/item/game.sfc",
            "system": "ports",
        },
        {
            "source_url": "https://archive.org/download/item/game.sfc",
            "system": "not_a_system",
        },
        SimpleNamespace(source_url="https://archive.org/download/item/game.sfc", system=""),
    ],
)
def test_history_redownload_invalid_or_blocked_entry_prints_error(
    tmp_path: Path, monkeypatch, record: Any
) -> None:
    ui = HistoryRedownloadUI([record], confirm_result=True)
    pipeline_calls: list[Any] = []

    def fake_pipeline(*args, **kwargs):
        pipeline_calls.append(True)
        return DownloadResult(status="done", path="/unused", files=[], system="snes")

    monkeypatch.setattr(download_module, "download_rom_pipeline", fake_pipeline)
    code = main_module.main(_run_args(tmp_path), deps=_deps(ui=ui))
    assert code == 0
    assert ui.confirmations == []
    assert pipeline_calls == []
    assert ui.transcripts == ["This entry cannot be downloaded again."]
