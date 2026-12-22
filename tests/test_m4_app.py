"""App wiring tests for M4 history deletion and redownload actions."""

from __future__ import annotations

import json
from collections import deque
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import main as main_module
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


class ScriptedBackend:
    def __init__(self, steps) -> None:
        self.steps = deque(steps)
        self.presented = 0
        self.closed = False

    def present(self, canvas: Canvas) -> None:
        self.presented += 1

    def poll_events(self, timeout_ms: int = 0) -> list[str]:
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
) -> DownloadRecord:
    slug = title.lower().replace(" ", "_")
    filename = f"{slug}.sfc"
    return DownloadRecord(
        timestamp=timestamp,
        system=system,
        title=title,
        filename=filename,
        path=f"/userdata/roms/{system}/{filename}",
        size_bytes=1024,
        provider="archive_org",
        source_url=source_url or f"https://archive.org/download/item/{filename}",
        files=[f"/userdata/roms/{system}/{filename}"],
    )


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
        history_menu = {"index": 0}
        history_confirm = True
        _dirty = False

    fallback = FallbackUI()
    _close_modals(fallback)
    assert fallback.history_active is False
    assert fallback.history_menu is None
    assert fallback.history_confirm is False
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
    record: Any = (
        SimpleNamespace(source_url=url, system="SNES")
        if as_object
        else {"source_url": url, "system": "SNES"}
    )
    ui = HistoryRedownloadUI([record], confirm_result=True)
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
    assert len(ui.confirmations) == 1
    confirmation = ui.confirmations[0]
    assert confirmation.system == "snes"
    assert confirmation.source == url
    assert confirmation.filename == "game.sfc"
    assert len(pipeline_calls) == 1
    target, kwargs = pipeline_calls[0]
    assert target.url == url
    assert target.system == "snes"
    assert kwargs["approval"] is not None
    assert kwargs["turn_id"]
    assert kwargs["provenance"].get_user_urls(kwargs["turn_id"]) == [url]
    assert any("Saved" in text for text in ui.transcripts)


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
