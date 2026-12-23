"""Local slash command registry loaded from data/commands.json."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping

import i18n
from utils.text import normalize


def _project_root() -> Path:
    try:
        from core import PROJECT_ROOT

        return Path(PROJECT_ROOT)
    except Exception:
        return Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class Command:
    id: str
    name: str
    aliases: tuple[str, ...]
    i18n_key: str
    usage_key: str


@dataclass(frozen=True)
class CommandInvocation:
    command_id: str
    args: tuple[str, ...] = ()
    raw: str = ""
    known: bool = True


@dataclass(frozen=True)
class CommandResult:
    status: str
    i18n_key: str = ""
    params: dict[str, Any] = field(default_factory=dict)
    action: str | None = None
    command_id: str = ""


class CommandDataError(ValueError):
    """Raised when data/commands.json is missing or malformed."""


def _load_commands(path: Path | None = None) -> list[Command]:
    source = path if path is not None else _project_root() / "data" / "commands.json"
    try:
        with open(source, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        raise CommandDataError("cannot load command data") from exc
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        raise CommandDataError("invalid command data schema")
    raw_commands = data.get("commands")
    if not isinstance(raw_commands, list) or not raw_commands:
        raise CommandDataError("invalid command list")
    commands: list[Command] = []
    seen_ids: set[str] = set()
    seen_names: set[str] = set()
    for item in raw_commands:
        if not isinstance(item, dict):
            raise CommandDataError("invalid command entry")
        command_id = item.get("id")
        name = item.get("name")
        aliases = item.get("aliases", [])
        i18n_key = item.get("i18n_key")
        usage_key = item.get("usage_key")
        if not isinstance(command_id, str) or not re.match(r"^[a-z][a-z0-9_]*$", command_id):
            raise CommandDataError("invalid command id")
        if not isinstance(name, str) or not name.startswith("/"):
            raise CommandDataError("invalid command name")
        if not isinstance(aliases, list) or not all(isinstance(a, str) and a.startswith("/") for a in aliases):
            raise CommandDataError("invalid command aliases")
        if not isinstance(i18n_key, str) or not i18n_key or not isinstance(usage_key, str) or not usage_key:
            raise CommandDataError("invalid command i18n keys")
        if command_id in seen_ids:
            raise CommandDataError("duplicate command id")
        seen_ids.add(command_id)
        names = [name, *aliases]
        for entry in names:
            folded = entry.casefold()
            if folded in seen_names:
                raise CommandDataError("duplicate command name")
            seen_names.add(folded)
        commands.append(Command(command_id, name, tuple(aliases), i18n_key, usage_key))
    return commands


class CommandRegistry:
    """Resolve and execute local slash commands without any network or model."""

    def __init__(self, commands: Iterable[Command] | None = None, *, path: Path | None = None) -> None:
        self.commands: tuple[Command, ...] = tuple(commands) if commands is not None else tuple(_load_commands(path))
        self._by_id: dict[str, Command] = {cmd.id: cmd for cmd in self.commands}
        self._lookup: dict[str, Command] = {}
        for cmd in self.commands:
            self._lookup[cmd.name.casefold()] = cmd
            for alias in cmd.aliases:
                self._lookup[alias.casefold()] = cmd

    def entries(self) -> list[Command]:
        return list(self.commands)

    def get(self, command_id: str) -> Command | None:
        return self._by_id.get(command_id)

    def resolve(self, text: str) -> CommandInvocation | None:
        if not isinstance(text, str):
            return None
        stripped = text.strip()
        if not stripped.startswith("/"):
            return None
        parts = stripped.split()
        token = parts[0].casefold()
        args = tuple(parts[1:])
        command = self._lookup.get(token)
        if command is None:
            return CommandInvocation(command_id="", args=args, raw=stripped, known=False)
        return CommandInvocation(command_id=command.id, args=args, raw=stripped, known=True)

    def resolve_status(self, text: str) -> tuple[str, CommandInvocation | None]:
        invocation = self.resolve(text)
        if invocation is None:
            return "not_command", None
        if not invocation.known:
            return "unknown", invocation
        return "known", invocation

    def matching_prefix(self, prefix: str) -> list[Command]:
        if not isinstance(prefix, str):
            return []
        folded = normalize(prefix.strip().split()[0] if prefix.strip() else "")
        if not folded.startswith("/"):
            return []
        matches: list[Command] = []
        for cmd in self.commands:
            names = [cmd.name, *cmd.aliases]
            if any(normalize(name).startswith(folded) for name in names):
                matches.append(cmd)
        return matches

    def command_entries(self) -> list[dict[str, Any]]:
        return [
            {
                "id": cmd.id,
                "name": cmd.name,
                "aliases": list(cmd.aliases),
                "i18n_key": cmd.i18n_key,
                "usage_key": cmd.usage_key,
            }
            for cmd in self.commands
        ]

    def execute(self, invocation: CommandInvocation, ctx: Any) -> CommandResult:
        if not invocation.known:
            return CommandResult(status="unknown", i18n_key="commands.unknown", command_id="")
        command = self._by_id.get(invocation.command_id)
        if command is None:
            return CommandResult(status="unknown", i18n_key="commands.unknown", command_id=invocation.command_id)
        args = list(invocation.args)
        if command.id == "language":
            return self._execute_language(command, args, ctx)
        if args:
            return CommandResult(
                status="usage",
                i18n_key=command.usage_key,
                params={"command": command.name},
                command_id=command.id,
            )
        if command.id == "help":
            return CommandResult(
                status="ok",
                i18n_key="help.body",
                params={"command": command.name},
                command_id=command.id,
            )
        if command.id == "systems":
            return CommandResult(
                status="ok",
                i18n_key="systems.title",
                params={"command": command.name},
                command_id=command.id,
            )
        if command.id == "history":
            return CommandResult(
                status="ok",
                i18n_key="history.title",
                params={"command": command.name},
                command_id=command.id,
            )
        if command.id == "cancel":
            return CommandResult(
                status="ok",
                i18n_key="commands.cancel.label",
                params={"command": command.name},
                action="cancel_worker",
                command_id=command.id,
            )
        if command.id == "clear":
            return CommandResult(
                status="ok",
                i18n_key="commands.clear.label",
                params={"command": command.name},
                action="clear_session",
                command_id=command.id,
            )
        if command.id == "space":
            return self._execute_space(command, ctx)
        if command.id == "exit":
            return CommandResult(
                status="ok",
                i18n_key="commands.exit.label",
                params={"command": command.name},
                action="exit",
                command_id=command.id,
            )
        return CommandResult(status="unknown", i18n_key="commands.unknown", command_id=command.id)

    def _execute_language(self, command: Command, args: list[str], ctx: Any) -> CommandResult:
        translator = getattr(ctx, "translator", None)
        current = getattr(translator, "language", None) if translator is not None else getattr(ctx, "language", "en")
        if not isinstance(current, str) or not current:
            current = str(getattr(ctx, "language", "en") or "en")
        if not args:
            return CommandResult(
                status="ok",
                i18n_key="language.current",
                params={
                    "language": i18n.LANGUAGE_NAMES.get(current, current),
                    "command": command.name,
                },
                command_id=command.id,
            )
        if len(args) != 1:
            return CommandResult(status="usage", i18n_key=command.usage_key, command_id=command.id)
        raw_target = args[0].strip()
        if raw_target.casefold() == "auto":
            target = "auto"
        else:
            normalized = i18n.normalize_language_tag(raw_target)
            if normalized is None:
                return CommandResult(
                    status="usage", i18n_key=command.usage_key, command_id=command.id
                )
            target = normalized
        if target == "auto":
            setting = getattr(ctx, "configured_language", "auto")
            if setting != "auto":
                return CommandResult(status="usage", i18n_key=command.usage_key, command_id=command.id)
            return CommandResult(
                status="ok",
                i18n_key="language.auto",
                params={"language": target, "command": command.name},
                action="set_language",
                command_id=command.id,
            )
        return CommandResult(
            status="ok",
            i18n_key="language.changed",
            params={"language": target, "command": command.name},
            action="set_language",
            command_id=command.id,
        )

    def _execute_space(self, command: Command, ctx: Any) -> CommandResult:
        try:
            checker = getattr(ctx, "check_space", None)
            if checker is None:
                from tools.download import check_space

                cfg = getattr(ctx, "cfg", None)
                paths = getattr(cfg, "paths", None)
                download_cfg = getattr(cfg, "download", None)
                if cfg is None or paths is None or download_cfg is None:
                    return CommandResult(status="usage", i18n_key=command.usage_key, command_id=command.id)
                result = check_space(
                    paths.effective_temp_dir,
                    paths.roms_root,
                    0,
                    0,
                    download_cfg,
                )
            else:
                result = checker()
            return CommandResult(
                status="ok",
                i18n_key="space.title",
                params={
                    "space": result,
                    "command": command.name,
                    "temp_dir": str(getattr(getattr(getattr(ctx, "cfg", None), "paths", None), "effective_temp_dir", "")),
                    "roms_root": str(getattr(getattr(getattr(ctx, "cfg", None), "paths", None), "roms_root", "")),
                },
                command_id=command.id,
            )
        except Exception:
            return CommandResult(status="usage", i18n_key=command.usage_key, command_id=command.id)


def command_entries(path: Path | None = None) -> list[dict[str, Any]]:
    return CommandRegistry(path=path).command_entries()


def recent_titles(history: Iterable[Any], limit: int = 8) -> list[str]:
    """Return newest unique download titles, newest first, without duplicates."""
    if limit <= 0:
        return []
    titles: list[str] = []
    seen: set[str] = set()
    records = list(history)
    for record in reversed(records):
        title = record.get("title") if isinstance(record, Mapping) else getattr(record, "title", None)
        if not isinstance(title, str):
            continue
        title = title.strip()
        if not title:
            continue
        key = title.casefold()
        if key in seen:
            continue
        seen.add(key)
        titles.append(title)
        if len(titles) >= limit:
            break
    return titles
