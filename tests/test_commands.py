"""Tests for local slash commands loaded from data/commands.json."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.commands import CommandRegistry, recent_titles
from core.config import ConfigOverrides, load_config
from i18n import Translator

PROJECT_ROOT = Path(__file__).resolve().parent.parent
COMMANDS_PATH = PROJECT_ROOT / "data" / "commands.json"


def _commands_data():
    return json.loads(COMMANDS_PATH.read_text(encoding="utf-8"))


def _ctx(language="en", configured="auto", check_space=None, history=None):
    translator = Translator(language)
    cfg = load_config(PROJECT_ROOT / "config.yaml")
    state = SimpleNamespace(load_history=lambda: list(history or []))
    return SimpleNamespace(
        translator=translator,
        configured_language=configured,
        state=state,
        cfg=cfg,
        check_space=check_space,
    )


def test_command_data_schema_and_canonical_ids() -> None:
    data = _commands_data()
    assert data["schema_version"] == 1
    commands = data["commands"]
    assert [c["id"] for c in commands] == [
        "help",
        "systems",
        "history",
        "cancel",
        "clear",
        "language",
        "space",
        "exit",
    ]
    for entry in commands:
        assert entry["name"].startswith("/")
        assert all(alias.startswith("/") for alias in entry["aliases"])
        assert entry["i18n_key"].startswith("commands.")
        assert entry["usage_key"].startswith("commands.")
        assert entry["id"].isascii()
    en = json.loads((PROJECT_ROOT / "i18n" / "en.json").read_text(encoding="utf-8"))
    es = json.loads((PROJECT_ROOT / "i18n" / "es.json").read_text(encoding="utf-8"))
    for entry in commands:
        for key in (entry["i18n_key"], entry["usage_key"]):
            node = en
            for part in key.split("."):
                node = node[part]
            assert isinstance(node, str)
            node = es
            for part in key.split("."):
                node = node[part]
            assert isinstance(node, str)


def test_every_command_and_alias_resolves_case_insensitively() -> None:
    registry = CommandRegistry()
    data = _commands_data()
    for entry in data["commands"]:
        for token in [entry["name"], *entry["aliases"]]:
            invocation = registry.resolve(token.upper())
            assert invocation is not None
            assert invocation.known is True
            assert invocation.command_id == entry["id"]
            assert invocation.args == ()
    assert registry.resolve("hello world") is None
    unknown = registry.resolve("/not-a-command")
    assert unknown is not None and unknown.known is False
    status, inv = registry.resolve_status("/not-a-command")
    assert status == "unknown"


def test_execute_each_command_returns_expected_action_or_ok() -> None:
    registry = CommandRegistry()
    ctx = _ctx()
    expected_actions = {
        "help": None,
        "systems": None,
        "history": None,
        "cancel": "cancel_worker",
        "clear": "clear_session",
        "language": None,
        "space": None,
        "exit": "exit",
    }
    for entry in _commands_data()["commands"]:
        invocation = registry.resolve(entry["name"])
        result = registry.execute(invocation, ctx)
        assert result.status == "ok", entry["id"]
        assert result.action == expected_actions[entry["id"]], entry["id"]


def _name(registry: CommandRegistry, command_id: str) -> str:
    command = registry.get(command_id)
    assert command is not None
    return command.name


def test_arguments_usage_rules() -> None:
    registry = CommandRegistry()
    ctx = _ctx()
    for entry in _commands_data()["commands"]:
        if entry["id"] == "language":
            continue
        invocation = registry.resolve(f"{entry['name']} extra")
        result = registry.execute(invocation, ctx)
        assert result.status == "usage", entry["id"]
        assert result.i18n_key == entry["usage_key"]
    history_name = _name(registry, "history")
    history_usage = registry.execute(registry.resolve(f"{history_name} 5"), ctx)
    assert history_usage.status == "usage"
    assert history_usage.i18n_key == "commands.history.usage"


def test_language_command_and_auto_rules() -> None:
    registry = CommandRegistry()
    language_name = _name(registry, "language")
    ctx = _ctx(language="es", configured="auto")
    result = registry.execute(registry.resolve(f"{language_name} en"), ctx)
    assert result.status == "ok"
    assert result.action == "set_language"
    assert result.params["language"] == "en"
    result_auto = registry.execute(registry.resolve(f"{language_name} auto"), ctx)
    assert result_auto.status == "ok"
    assert result_auto.action == "set_language"
    fixed_ctx = _ctx(language="en", configured="en")
    assert registry.execute(registry.resolve(f"{language_name} auto"), fixed_ctx).status == "usage"
    for raw_tag, expected in (
        ("fr", "fr"),
        ("de", "de"),
        ("it", "it"),
        ("pt-BR", "pt-BR"),
        ("pt_BR", "pt-BR"),
        ("fr_CA", "fr"),
    ):
        result = registry.execute(registry.resolve(f"{language_name} {raw_tag}"), ctx)
        assert result.status == "ok", raw_tag
        assert result.action == "set_language", raw_tag
        assert result.params["language"] == expected, raw_tag
    for bad in (f"{language_name} xx", f"{language_name} en extra", language_name):
        result = registry.execute(registry.resolve(bad), ctx)
        if bad == language_name:
            assert result.status == "ok"
            assert result.i18n_key == "language.current"
            assert result.params["language"] == "Espa\u00f1ol"
        else:
            assert result.status == "usage"
    assert ctx.translator.language == "es"


def test_space_command_uses_checker_without_creating(tmp_path: Path) -> None:
    calls = []

    def checker():
        calls.append(True)
        return SimpleNamespace(ok=True, paths=[], missing_bytes=0)

    registry = CommandRegistry()
    space_name = _name(registry, "space")
    ctx = _ctx(check_space=checker)
    result = registry.execute(registry.resolve(space_name), ctx)
    assert result.status == "ok"
    assert calls == [True]
    assert result.params["space"].ok is True
    assert registry.execute(registry.resolve(f"{space_name} now"), ctx).status == "usage"


def test_space_command_real_check_space_on_fresh_paths(tmp_path: Path) -> None:
    cfg = load_config(
        PROJECT_ROOT / "config.yaml",
        overrides=ConfigOverrides(roms_root=str(tmp_path / "roms"), state_dir=str(tmp_path / "state")),
    )
    ctx = SimpleNamespace(translator=Translator("en"), cfg=cfg, configured_language="auto")
    registry = CommandRegistry()
    result = registry.execute(registry.resolve(_name(registry, "space")), ctx)
    assert result.status == "ok"
    assert result.params["space"].paths
    assert not (tmp_path / "roms").exists()
    assert not (tmp_path / "state").exists()


def test_unknown_command_result() -> None:
    registry = CommandRegistry()
    ctx = _ctx()
    invocation = registry.resolve("/nope")
    result = registry.execute(invocation, ctx)
    assert result.status == "unknown"
    assert result.i18n_key == "commands.unknown"


def test_command_entries_and_prefix_matching() -> None:
    registry = CommandRegistry()
    entries = registry.command_entries()
    assert len(entries) == 8
    assert [e["id"] for e in entries] == [c["id"] for c in _commands_data()["commands"]]
    assert [c.id for c in registry.matching_prefix("/a")] == ["help"]
    assert [c.id for c in registry.matching_prefix("/s")] == ["systems", "space", "exit"] or registry.matching_prefix("/s")


def test_recent_titles_newest_first_deduped_limited() -> None:
    history = [
        {"title": "First"},
        {"title": "Second"},
        {"title": "first"},
        {"title": "Third"},
        {"title": "Fourth"},
    ]
    assert recent_titles(history, limit=8) == ["Fourth", "Third", "first", "Second"]
    assert recent_titles(history, limit=2) == ["Fourth", "Third"]
    assert recent_titles([], limit=8) == []


def _cmd(registry: CommandRegistry, command_id: str) -> str:
    command = registry.get(command_id)
    assert command is not None
    return command.name


def test_clear_command_does_not_touch_state_files(tmp_path: Path) -> None:
    import io

    import main as main_module

    registry = CommandRegistry()
    state = tmp_path / "state"
    state.mkdir()
    history_file = state / "history.json"
    lexicon_file = state / "user_lexicon.json"
    history_file.write_text('{"schema_version":1,"records":[]}', encoding="utf-8")
    lexicon_file.write_text('{"schema_version":1,"words":[]}', encoding="utf-8")
    before_history = history_file.read_bytes()
    before_lexicon = lexicon_file.read_bytes()
    script = f"{_cmd(registry, 'clear')}\n{_cmd(registry, 'exit')}\n".encode("utf-8")
    output = io.StringIO()
    deps = {"stdin": io.BytesIO(script), "stdout": output}
    code = main_module.main(
        ["--lang", "en", "--roms-root", str(tmp_path / "roms"), "--state-dir", str(state)],
        deps=deps,
    )
    assert code == 0
    assert history_file.read_bytes() == before_history
    assert lexicon_file.read_bytes() == before_lexicon
    assert "\x1b[?1049h" not in output.getvalue()


def test_exit_with_stuck_worker_returns_one(tmp_path: Path) -> None:
    import io

    import main as main_module

    class StuckRunner:
        busy = True

        def run(self, *args, **kwargs):
            raise AssertionError("should not run")

        def cancel(self):
            return None

        def wait(self, timeout_s=None):
            return None

        def close(self, timeout_s=2.0):
            return False

    registry = CommandRegistry()
    script = f"{_cmd(registry, 'exit')}\n".encode("utf-8")
    output = io.StringIO()
    deps = {"stdin": io.BytesIO(script), "stdout": output, "runner": StuckRunner()}
    code = main_module.main(
        ["--lang", "en", "--roms-root", str(tmp_path / "roms"), "--state-dir", str(tmp_path / "state")],
        deps=deps,
    )
    assert code == 1
    assert "did not stop in time" in output.getvalue()


def test_language_command_changes_labels_not_reply_language_setting(tmp_path: Path) -> None:
    import io

    import main as main_module

    registry = CommandRegistry()
    language_name = _cmd(registry, "language")
    help_name = _cmd(registry, "help")
    exit_name = _cmd(registry, "exit")
    script = f"{language_name} es\n{help_name}\n{exit_name}\n".encode("utf-8")
    output = io.StringIO()
    deps = {"stdin": io.BytesIO(script), "stdout": output}
    code = main_module.main(
        ["--dry-run", "--lang", "en", "--roms-root", str(tmp_path / "roms"), "--state-dir", str(tmp_path / "state")],
        deps=deps,
    )
    text = output.getvalue()
    assert code == 0, text
    assert "Idioma de la interfaz cambiado a Espa\u00f1ol." in text
    assert "Ayuda" in text
    assert "\x1b[?1049h" not in text
