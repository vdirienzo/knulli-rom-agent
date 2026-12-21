"""End-to-end tests for local mode without a working LLM."""

from __future__ import annotations

import io
import json
from pathlib import Path
from types import SimpleNamespace

import main as main_module
import tools.download as download_module
from core.llm import AnthropicError
from core.models import DownloadResult, ProvenanceRegistry, RomCandidate
from core.worker import OperationResult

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
    busy = False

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


class FakeProvider:
    def __init__(self, candidates):
        self.candidates = list(candidates)
        self.calls = []
        self.last_warnings = []
        self.last_cancelled = False

    def search(self, query, system, region, max_results, cfg, cancel=None):
        self.calls.append((query, system, region, max_results))
        return list(self.candidates[:max_results])


class FailingClient:
    def __init__(self, error):
        self.error = error
        self.calls = 0

    def create_message(self, system, messages, tools, **kwargs):
        self.calls += 1
        raise self.error


def _candidate(index: int, *, system: str = "snes", title: str | None = None, filename: str | None = None, region: str = "USA") -> RomCandidate:
    title = title or f"Game {index} (USA)"
    filename = filename or f"game{index}.sfc"
    return RomCandidate(
        identifier=f"item-{index}",
        system=system,
        title=title,
        filename=filename,
        url=f"https://archive.org/download/item-{index}/{filename}",
        size_bytes=1024 * index,
        region=region,
        regions=[region],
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
    return {
        "console": console,
        "stdin": io.BytesIO(keys),
        "stdout": output,
        "runner": SyncRunner(),
        "client": client,
        "search_provider": provider,
    }, output


def _install_fake_download(monkeypatch):
    downloads = []

    def fake_download(url, dest_path, cfg, **kwargs):
        dest = Path(dest_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        expected_size = int(kwargs.get("expected_size") or 32)
        dest.write_bytes(b"x" * expected_size)
        downloads.append((url, dest))
        return DownloadResult(
            status="done",
            path=str(dest),
            size_bytes=dest.stat().st_size,
            attempts=1,
            checksum_verified=True,
        )

    monkeypatch.setattr(download_module, "download", fake_download)
    return downloads


def test_no_key_runs_full_local_flow_with_shared_provenance(tmp_path: Path, monkeypatch) -> None:
    downloads = _install_fake_download(monkeypatch)
    provider = FakeProvider(
        [
            _candidate(1, system="psx", title="Metal Gear Solid (USA)", filename="mgs-usa.cue", region="USA"),
            _candidate(2, system="psx", title="Metal Gear Solid (Europe)", filename="mgs-eu.cue", region="Europe"),
        ]
    )
    keys = b"Bajame Metal Gear Solid\nla USA\n" + _yes_word().encode("utf-8") + b"\n/exit\n"
    deps, output = _make_deps(keys, provider=provider)
    provenance = ProvenanceRegistry("shared-session")
    deps["provenance"] = provenance
    roms = tmp_path / "roms"
    state = tmp_path / "state"
    code = main_module.main(
        ["--config", str(_local_config(tmp_path)), "--lang", "es", "--roms-root", str(roms), "--state-dir", str(state)],
        deps=deps,
    )
    text = output.getvalue()
    assert code == 0, text
    assert "No se encontró una API key" in text
    assert len(provider.calls) == 1
    assert len(downloads) == 1
    assert (roms / "psx" / "mgs-usa.cue").is_file()
    assert provenance.get_pending()
    history = json.loads((state / "history.json").read_text(encoding="utf-8"))
    assert history["records"][0]["filename"] == "mgs-usa.cue"


def test_endpoint_failure_falls_back_to_local_for_same_turn(tmp_path: Path, monkeypatch) -> None:
    downloads = _install_fake_download(monkeypatch)
    provider = FakeProvider(
        [
            _candidate(1, system="psx", title="Metal Gear Solid (Europe)", filename="mgs-eu.cue", region="Europe"),
            _candidate(2, system="psx", title="Metal Gear Solid (USA)", filename="mgs-usa.cue", region="USA"),
        ]
    )
    client = FailingClient(AnthropicError(503, "service unavailable", True, code="server_error"))
    keys = "Bajame Metal Gear Solid\nla más chica\n".encode("utf-8") + _yes_word().encode("utf-8") + b"\n/exit\n"
    deps, output = _make_deps(keys, client=client, provider=provider)
    roms = tmp_path / "roms"
    state = tmp_path / "state"
    code = main_module.main(
        ["--config", str(_local_config(tmp_path)), "--lang", "es", "--roms-root", str(roms), "--state-dir", str(state)],
        deps=deps,
    )
    text = output.getvalue()
    assert code == 0, text
    assert "El asistente no está disponible" in text
    assert len(provider.calls) == 1
    assert len(downloads) == 1
    saved = list((roms / "psx").glob("*.cue"))
    assert len(saved) == 1


def test_pasted_url_goes_through_same_validation_and_confirmation(tmp_path: Path, monkeypatch) -> None:
    downloads = _install_fake_download(monkeypatch)
    provider = FakeProvider([])
    url = "https://archive.org/download/thing/game.sfc"
    keys = f"Descargá {url} para snes\n".encode("utf-8") + _yes_word().encode("utf-8") + b"\n/exit\n"
    deps, output = _make_deps(keys, provider=provider)
    roms = tmp_path / "roms"
    state = tmp_path / "state"
    code = main_module.main(
        ["--config", str(_local_config(tmp_path)), "--lang", "es", "--roms-root", str(roms), "--state-dir", str(state)],
        deps=deps,
    )
    text = output.getvalue()
    assert code == 0, text
    assert len(downloads) == 1
    assert downloads[0][0] == url
    assert (roms / "snes" / "game.sfc").is_file()
    history = json.loads((state / "history.json").read_text(encoding="utf-8"))
    assert history["records"][0]["source_url"] == url


def test_pasted_disallowed_url_is_rejected_without_confirmation(tmp_path: Path, monkeypatch) -> None:
    downloads = _install_fake_download(monkeypatch)
    provider = FakeProvider([])
    url = "https://evil.example/game.sfc"
    keys = f"Descargá {url} para snes\n".encode("utf-8") + _yes_word().encode("utf-8") + b"\n/exit\n"
    deps, output = _make_deps(keys, provider=provider)
    roms = tmp_path / "roms"
    state = tmp_path / "state"
    code = main_module.main(
        ["--config", str(_local_config(tmp_path)), "--lang", "es", "--roms-root", str(roms), "--state-dir", str(state)],
        deps=deps,
    )
    text = output.getvalue()
    assert code == 0, text
    assert downloads == []
    assert not (roms / "snes").exists()
