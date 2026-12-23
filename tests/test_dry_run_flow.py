"""End-to-end app tests for dry-run, local flow, confirmation and rollback."""

from __future__ import annotations

import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import main as main_module
import tools.download as download_module
from core.models import DownloadResult, RomCandidate, SearchResult
from core.worker import OperationResult
from i18n import Translator

PROJECT_ROOT = Path(__file__).resolve().parent.parent
KEYWORDS = json.loads((PROJECT_ROOT / "data" / "keywords.json").read_text(encoding="utf-8"))


def _local_config(tmp_path: Path) -> Path:
    text = (PROJECT_ROOT / "config.yaml").read_text(encoding="utf-8")
    text = text.replace('api_key_env: "ANTHROPIC_API_KEY"', 'api_key_env: "KNULLI_TEST_NO_KEY"')
    path = tmp_path / "config-local.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def _yes_word() -> str:
    for word in KEYWORDS["confirm_yes"]:
        if isinstance(word, str) and len(word) > 1 and word.isalpha():
            return word
    return "yes"


class SyncRunner:
    def __init__(self) -> None:
        self.busy = False

    def run(self, kind, work, *, on_event=None, on_tick=None, on_render=None):
        cancel = SimpleNamespace(is_set=lambda: False, wait=lambda timeout: False)
        events = []

        def emit(stage, payload=None):
            events.append((stage, payload or {}))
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


class FakeProvider:
    def __init__(self, candidates):
        self.candidates = list(candidates)
        self.calls = []
        self.last_warnings = []
        self.last_cancelled = False

    def search(self, query, system, region, max_results, cfg, cancel=None):
        self.calls.append((query, system, region, max_results))
        return list(self.candidates[:max_results])


class FakeClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def create_message(self, system, messages, tools, **kwargs):
        self.calls.append({"messages": json.loads(json.dumps(messages)), "tools": tools})
        if not self.responses:
            return {"role": "assistant", "content": [{"type": "text", "text": "Done."}], "stop_reason": "end_turn"}
        return self.responses.pop(0)


def _candidate(index: int, *, system: str = "snes", title: str | None = None, filename: str | None = None) -> RomCandidate:
    title = title or f"Game {index} (USA)"
    filename = filename or f"game{index}.sfc"
    return RomCandidate(
        identifier=f"item-{index}",
        system=system,
        title=title,
        filename=filename,
        url=f"https://archive.org/download/item-{index}/{filename}",
        size_bytes=1024 * index,
        region="USA",
        regions=["USA"],
        revision=None,
        disc=None,
        provider="archive_org",
        ia_source="original",
        md5=None,
        sha1=None,
        downloads=10,
        is_archive=False,
        is_bundle=False,
        format="sfc",
        score=1.0,
    )


def _make_deps(keys: bytes, *, client=None, provider=None):
    import importlib

    console_module = importlib.import_module("rich.console")
    output = io.StringIO()
    console = console_module.Console(file=output, force_terminal=True, width=64, height=28, record=True)
    stdin = io.BytesIO(keys)
    return {
        "console": console,
        "stdin": stdin,
        "stdout": output,
        "runner": SyncRunner(),
        "client": client,
        "search_provider": provider,
    }, output


def test_dry_run_full_flow_with_fake_model_and_provider(tmp_path: Path) -> None:
    provider = FakeProvider(
        [
            _candidate(1, title="Super Mario World (USA)"),
            _candidate(2, title="Super Mario World (Europe)"),
            _candidate(3, title="Super Mario World (Japan)"),
        ]
    )
    tool_response = {
        "role": "assistant",
        "content": [
            {"type": "tool_use", "id": "tu_search", "name": "search_roms", "input": {"query": "Super Mario World", "system": "snes"}}
        ],
        "stop_reason": "tool_use",
    }
    final_response = {"role": "assistant", "content": [{"type": "text", "text": "Found options."}], "stop_reason": "end_turn"}
    client = FakeClient([tool_response, final_response])
    keys = (
        b"download Super Mario World\r"
        b"\x1b[B\r"
        + _yes_word().encode("utf-8")
        + b"\r/exit\r"
    )
    deps, output = _make_deps(keys, client=client, provider=provider)
    roms = tmp_path / "roms"
    state = tmp_path / "state"
    code = main_module.main(
        ["--dry-run", "--lang", "en", "--roms-root", str(roms), "--state-dir", str(state)],
        deps=deps,
    )
    text = output.getvalue()
    assert code == 0, text
    assert not roms.exists()
    assert not state.exists()
    assert list(tmp_path.iterdir()) == []
    assert len(provider.calls) == 1
    assert provider.calls[0][0] == "Super Mario World"
    assert provider.calls[0][1] == "snes"
    assert "Dry run:" in text
    assert "Super Mario World (Japan)" in text
    assert "game3.sfc" in text
    assert len(client.calls) >= 2


def test_local_flow_without_llm_downloads_once_and_confirms_once(tmp_path: Path, monkeypatch) -> None:
    from ui.terminal_ui import TerminalUI

    provider = FakeProvider(
        [
            _candidate(1, system="psx", title="Metal Gear Solid (USA) (Disc 1)", filename="mgs1.cue"),
            _candidate(2, system="psx", title="Metal Gear Solid (Europe) (Disc 1)", filename="mgs2.cue"),
        ]
    )
    downloads = []

    def fake_download(url, dest_path, cfg, **kwargs):
        dest = Path(dest_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        expected_size = kwargs.get("expected_size") or 16
        dest.write_bytes(b"x" * int(expected_size))
        downloads.append((url, dest))
        return DownloadResult(
            status="done",
            path=str(dest),
            size_bytes=dest.stat().st_size,
            attempts=1,
            checksum_verified=True,
        )

    monkeypatch.setattr(download_module, "download", fake_download)
    keys = (
        b"Bajame Metal Gear Solid\n"
        b"la segunda\n"
        + _yes_word().encode("utf-8")
        + b"\n/exit\n"
    )
    deps, output = _make_deps(keys, provider=provider)
    confirm_calls = []
    original_confirm = TerminalUI.confirm

    def counting_confirm(self, details):
        confirm_calls.append(details)
        return original_confirm(self, details)

    monkeypatch.setattr(TerminalUI, "confirm", counting_confirm)
    roms = tmp_path / "roms"
    state = tmp_path / "state"
    code = main_module.main(
        ["--config", str(_local_config(tmp_path)), "--lang", "en", "--roms-root", str(roms), "--state-dir", str(state)],
        deps=deps,
    )
    text = output.getvalue()
    assert code == 0, text
    assert len(confirm_calls) == 1
    assert len(downloads) == 1
    saved = roms / "psx" / "mgs1.cue"
    assert saved.is_file()
    assert (state / "history.json").is_file()
    assert (state / "agent.log").is_file()
    tmp_dir = state / "tmp"
    assert not any(tmp_dir.iterdir()) if tmp_dir.exists() else True
    history = json.loads((state / "history.json").read_text(encoding="utf-8"))
    assert history["records"][0]["filename"] == "mgs1.cue"


def test_cancel_during_slow_download_with_backspace_key(tmp_path: Path, monkeypatch) -> None:
    import threading
    import time

    provider = FakeProvider([_candidate(1, title="Slow Game", filename="slow.sfc")])
    started = threading.Event()
    cancelled = threading.Event()

    def slow_download(url, dest_path, cfg, **kwargs):
        cancel = kwargs.get("cancel")
        started.set()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if cancel is not None and cancel.is_set():
                cancelled.set()
                return DownloadResult(status="cancelled", error="cancelled", hint="The download was cancelled.")
            time.sleep(0.01)
        return DownloadResult(status="failed", error="download_failed", hint="timeout")

    monkeypatch.setattr(download_module, "download", slow_download)
    keys = (
        b"Bajame Slow Game para snes\n"
        b"\r"
        + _yes_word().encode("utf-8")
        + b"\r"
        + b"\x7f"
        + b"/exit\n"
    )
    deps, output = _make_deps(keys, provider=provider)
    deps.pop("runner", None)
    roms = tmp_path / "roms"
    state = tmp_path / "state"
    code = main_module.main(
        ["--config", str(_local_config(tmp_path)), "--lang", "en", "--roms-root", str(roms), "--state-dir", str(state)],
        deps=deps,
    )
    text = output.getvalue()
    assert code == 0, text
    assert started.is_set()
    assert cancelled.is_set()
    assert not (roms / "snes" / "slow.sfc").exists()
    assert not list((roms / "snes").glob(".knulli-staging-*")) if (roms / "snes").exists() else True


def test_local_file_token_flow_moves_file_once(tmp_path: Path) -> None:
    source = tmp_path / "local.sfc"
    source.write_bytes(b"local-rom-data")

    class DynamicClient:
        def __init__(self):
            self.step = 0
            self.tool_payloads = []

        def create_message(self, system, messages, tools, **kwargs):
            self.step += 1
            if self.step == 1:
                return {
                    "role": "assistant",
                    "content": [
                        {"type": "tool_use", "id": "tu_pending", "name": "get_pending_candidates", "input": {}}
                    ],
                    "stop_reason": "tool_use",
                }
            if self.step == 2:
                last_user = messages[-1]
                result_blocks = last_user["content"]
                payload = json.loads(result_blocks[0]["content"])
                self.tool_payloads.append(payload)
                token = payload["local_files"][0]["file_token"]
                return {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "tu_save",
                            "name": "save_to_roms_folder",
                            "input": {"file_token": token, "system": "snes"},
                        }
                    ],
                    "stop_reason": "tool_use",
                }
            if self.step == 3:
                last_user = messages[-1]
                payload = json.loads(last_user["content"][0]["content"])
                self.tool_payloads.append(payload)
                return {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "Saved."}],
                    "stop_reason": "end_turn",
                }
            return {
                "role": "assistant",
                "content": [{"type": "text", "text": "Done."}],
                "stop_reason": "end_turn",
            }

    client = DynamicClient()
    keys = f"save {source}\n".encode("utf-8") + b"/exit\n"
    deps, output = _make_deps(keys, client=client, provider=FakeProvider([]))
    roms = tmp_path / "roms"
    state = tmp_path / "state"
    code = main_module.main(
        ["--lang", "en", "--roms-root", str(roms), "--state-dir", str(state)],
        deps=deps,
    )
    text = output.getvalue()
    assert code == 0, text
    assert not source.exists()
    saved = roms / "snes" / "local.sfc"
    assert saved.is_file()
    assert client.tool_payloads[0]["local_files"]
    assert "path" not in client.tool_payloads[0]["local_files"][0]
    assert str(source) not in json.dumps(client.tool_payloads[0])
    assert client.tool_payloads[1]["status"] == "done"
    history = json.loads((state / "history.json").read_text(encoding="utf-8"))
    assert history["records"][0]["provider"] == "local"


def test_eof_in_confirmation_does_not_download(tmp_path: Path, monkeypatch) -> None:
    provider = FakeProvider([_candidate(1)])
    keys = b"download Game 1\n\r"
    deps, output = _make_deps(keys, provider=provider)
    roms = tmp_path / "roms"
    state = tmp_path / "state"
    code = main_module.main(
        ["--config", str(_local_config(tmp_path)), "--dry-run", "--lang", "en", "--roms-root", str(roms), "--state-dir", str(state)],
        deps=deps,
    )
    assert code == 0
    assert not roms.exists()
    assert not state.exists()
    assert "Dry run:" not in output.getvalue()


def test_dry_run_settings_menu_writes_nothing(tmp_path: Path, monkeypatch) -> None:
    from collections import deque

    import ui.sdl_ui as sdl_ui_module
    from ui.sdl_ui import SdlUI

    class Backend:
        def __init__(self, actions) -> None:
            self.queue = deque(actions)

        def present(self, canvas) -> None:
            return None

        def poll_events(self, timeout_ms: int = 0) -> list[str]:
            return [self.queue.popleft()]

        def close(self) -> None:
            return None

    actions = [
        "down",
        "down",
        "right",
        "right",
        "right",
        "east",
        "down",
        "right",
        "south",
        "quit",
    ]
    backend = Backend(actions)
    instances = []
    real_ui = sdl_ui_module.SdlUI

    class PatchedSdlUI(real_ui):
        def __init__(self, *args, **kwargs):
            kwargs["backend"] = backend
            super().__init__(*args, **kwargs)
            instances.append(self)

    monkeypatch.setattr(sdl_ui_module, "SdlUI", PatchedSdlUI)
    deps, _output = _make_deps(b"", client=FakeClient([]), provider=FakeProvider([]))
    roms = tmp_path / "roms"
    state = tmp_path / "state"
    code = main_module.main(
        [
            "--dry-run",
            "--lang",
            "en",
            "--ui",
            "sdl",
            "--roms-root",
            str(roms),
            "--state-dir",
            str(state),
        ],
        deps=deps,
    )
    assert code == 0
    assert instances and instances[0].theme_name == "matrix"
    assert not state.exists()
    assert not roms.exists()
    assert list(tmp_path.iterdir()) == []
