"""Documentation contract tests for the README file and prompt sections."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

import main as main_module
from core.commands import CommandRegistry


REPO_ROOT = Path(__file__).resolve().parent.parent
README = REPO_ROOT / "README.md"
PROMPT = REPO_ROOT / "PROMPT.md"
PLAN = REPO_ROOT / "plan.md"
DOCS_PLAN = REPO_ROOT / "docs" / "plan.md"
INSTALL_SCRIPT = REPO_ROOT / "scripts" / "install_knulli.sh"

PLACEHOLDER_RE = re.compile(r"\bTO[D]O\b|\bTB[D]\b|\bFIX[M]E\b|\{\{[^}]+\}\}")
INSTALLER_OPTIONS = {
    "--host",
    "--target",
    "--state-dir",
    "--roms-dir",
    "--es-systems",
    "--scripts-dir",
    "--wheel-dir",
    "--env-file",
    "--skip-bootstrap",
    "--no-launcher",
    "--no-restart",
    "--dry-run",
}


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _section(text: str, heading: str) -> str:
    lines = text.splitlines()
    start = None
    for index, line in enumerate(lines):
        if line.strip() == heading:
            start = index + 1
            break
    assert start is not None, heading
    collected: list[str] = []
    for line in lines[start:]:
        if line.startswith("## "):
            break
        collected.append(line)
    return "\n".join(collected)


def _subsection(text: str, heading: str) -> str:
    lines = text.splitlines()
    start = None
    for index, line in enumerate(lines):
        if line.strip() == heading:
            start = index + 1
            break
    assert start is not None, heading
    collected: list[str] = []
    for line in lines[start:]:
        if line.startswith("## ") or line.startswith("### "):
            break
        collected.append(line)
    return "\n".join(collected)


def _markdown_bash_blocks(text: str) -> list[str]:
    return re.findall(r"```bash\n(.*?)```", text, re.DOTALL)


def _command_names() -> tuple[list[dict[str, object]], set[str]]:
    data = json.loads(_read(REPO_ROOT / "data" / "commands.json"))
    registry = CommandRegistry(path=REPO_ROOT / "data" / "commands.json")
    loaded = registry.entries()
    assert len(loaded) == len(data["commands"])
    tokens: set[str] = set()
    for entry, command in zip(data["commands"], loaded):
        assert command.id == entry["id"]
        assert command.name == entry["name"]
        assert list(command.aliases) == list(entry["aliases"])
        tokens.add(command.name)
        tokens.update(command.aliases)
    return data["commands"], tokens


def _launcher_template_from_installer() -> str:
    script = _read(INSTALL_SCRIPT)
    match = re.search(
        r"LAUNCHER_TEMPLATE=\$\(cat <<'EOF'\n(.*?)\nEOF\n\)",
        script,
        re.DOTALL,
    )
    assert match is not None, "launcher template heredoc not found"
    return match.group(1)


def _launcher_block_from_readme(text: str) -> str:
    for block in _markdown_bash_blocks(text):
        if "# KnulliROM-Agent launcher. EmulationStation runs it with /bin/bash." in block:
            return block.rstrip("\n")
    raise AssertionError("launcher block not found")


def test_required_documentation_files_exist() -> None:
    for path in (README, PROMPT, PLAN, DOCS_PLAN):
        assert path.is_file(), path
    assert not (REPO_ROOT / "README.en.md").exists(), (
        "README.en.md must not exist; README.md is the only README"
    )


def test_documentation_has_no_placeholder_markers() -> None:
    files = [README, PROMPT]
    files.extend(sorted((REPO_ROOT / "docs").rglob("*.md")))
    violations: list[str] = []
    for path in files:
        for lineno, line in enumerate(_read(path).splitlines(), 1):
            match = PLACEHOLDER_RE.search(line)
            if match:
                violations.append(f"{path.relative_to(REPO_ROOT)}:{lineno}: {match.group(0)}")
    assert not violations, "\n".join(violations)


def test_readme_flags_match_cli_parser() -> None:
    parser = main_module.build_parser()
    parser_flags: set[str] = set()
    for action in parser._actions:
        for option in action.option_strings:
            if option.startswith("--") or option == "-h":
                parser_flags.add(option)
    assert "--help" in parser_flags
    assert "--dry-run" in parser_flags
    section = _section(_read(README), "## CLI flags (`main.py`)")
    found = set(re.findall(r"--[a-z][a-z0-9-]*", section))
    if re.search(r"(?<![\w-])-h(?![\w-])", section):
        found.add("-h")
    assert found == parser_flags, f"README.md: {sorted(found ^ parser_flags)}"


def test_readme_commands_and_aliases_match_data_and_registry() -> None:
    entries, tokens = _command_names()
    assert len(entries) == 8
    section = _section(_read(README), "## Quick commands")
    mentioned = set(re.findall(r"(?<![\w/])/[a-z][a-z0-9-]*", section))
    missing = tokens - mentioned
    assert not missing, f"README.md missing commands: {sorted(missing)}"
    extra = mentioned - tokens
    assert not extra, f"README.md extra slash commands: {sorted(extra)}"


def test_readme_keyboard_controls_and_cancel_keys_documented() -> None:
    text = _read(README)
    for token in ("D-pad", "Start", "Select", "East (A)", "North (X)", "South (B)", "West (Y)"):
        assert token in text, token
    assert "Unused" in text
    for token in ("Esc", "Ctrl+C", "Confirm", "Cancel"):
        assert token in text, token
    assert "never with East (A)" in text
    assert "East (A)" in text
    for layer in ("Letters", "Accents", "Symbols", "Commands/Recents", "Close"):
        assert layer in text, layer
    assert "5-layer" in text
    assert "OSK" in text
    for forbidden in ("--osk", "--keyboard", "--layout", "--keys"):
        assert forbidden not in text


def test_device_checklists_have_expected_results_for_each_item() -> None:
    section = _section(_read(README), "## Verify on device")
    assert "Expected result" in section
    assert "Status" in section
    items: list[tuple[int, str, str]] = []
    for line in section.splitlines():
        if not line.startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if not cells or not cells[0].isdigit():
            continue
        assert len(cells) >= 4, line
        items.append((int(cells[0]), cells[1], cells[2]))
    assert len(items) >= 14, f"README.md: only {len(items)} checklist items"
    assert [number for number, _check, _expected in items] == list(range(1, len(items) + 1))
    for number, check, expected in items:
        assert check, f"README.md: empty check {number}"
        assert len(expected) >= 20, f"README.md: expected result missing for {number}"


def test_readme_attribution_python_eol_and_third_party_licenses() -> None:
    text = _read(README)
    for token in (
        "CC-BY-SA 4.0",
        "525f9b560de45753a5ea01069454e72e9aa541c6",
        "5351ff405b1126ef555791dd4d9798a48e3e9a501a9fc481a9da957752cfb458",
        "dcff3ad4316192f4dc4ff7d26e637c6ff314ef1ca0f3f720c5649018a71056c0",
        "CC0-1.0",
        "Rich",
        "MIT",
        "Pygments",
        "BSD-2-Clause",
        "markdown-it-py",
        "mdurl",
        "FrequencyWords",
    ):
        assert token in text, f"README.md: missing {token}"
    assert "October 2026" in text
    assert "3.10, 3.12 and 3.14" in text


def test_readme_is_english_with_expected_sections() -> None:
    text = _read(README)
    assert not (REPO_ROOT / "README.en.md").exists(), (
        "README.en.md must not exist; README.md is the only README"
    )
    for heading in (
        "## Installation",
        "## Configuration",
        "## Languages",
        "## Troubleshooting",
        "## Uninstallation",
        "## Legal notice and attribution",
        "## Verify on device",
    ):
        assert heading in text, heading


def test_readme_covers_install_config_and_security_contracts() -> None:
    text = _read(README)
    for token in (
        "scripts/install_knulli.sh",
        "--host",
        "KNULLI_HOST",
        "--wheel-dir",
        "pip download",
        "--only-binary=:all:",
        "KnulliROM-Agent.sh",
        "knulli-es-swissknife --restart",
        "config.yaml.new",
        "download.use_aria2c",
        "search.web_search",
        "search.providers",
        "adaptive",
        "max_tokens",
        "read_timeout_s",
        "min_free_reserve_mb",
        "ANTHROPIC_API_KEY",
        ".env",
        "chmod",
        "exFAT",
        "SMB",
        "vaixterm",
        "launch.log",
        "agent.log",
        "device_smoke.sh",
        "knulli-rom-agent.png",
        "settings.json",
        "--no-settings",
        "--preview",
        "KNULLI_ROM_AGENT_SETTINGS",
        "KNULLI_ROM_AGENT_INPUT_LOG",
        "cyberpunk",
        "game_boy",
        "pt-BR",
        "fr",
        "de",
        "it",
        "LANGUAGE",
        "LC_ALL",
        "LC_MESSAGES",
        "LANG",
        "POSIX",
        "Espa&ntilde;ol",
        "Français",
        "Deutsch",
        "Italiano",
        "Português (Brasil)",
        "python3 scripts/check_i18n.py --require-all",
        "idle",
        "battery",
        "diagnostics",
        "diagnostics-",
    ):
        assert token in text, f"README.md: missing {token}"


def test_readme_languages_section_documents_six_languages_and_contracts() -> None:
    text = _read(README)
    section = _section(text, "## Languages")
    commands = json.loads(_read(REPO_ROOT / "data" / "commands.json"))["commands"]
    spanish_language_command = next(
        entry["name"] for entry in commands if entry["id"] == "language"
    )
    for tag in ("en", "es", "fr", "de", "it", "pt-BR"):
        assert f"`{tag}`" in section, tag
    for endonym in (
        "English",
        "Espa&ntilde;ol",
        "Français",
        "Deutsch",
        "Italiano",
        "Português (Brasil)",
    ):
        assert endonym in section, endonym
    for token in (
        "--lang",
        "--settings",
        "/lang",
        spanish_language_command,
        "auto",
        "LANGUAGE",
        "LC_ALL",
        "LC_MESSAGES",
        "LANG",
        "C",
        "POSIX",
        "Kio",
        "Mio",
        "Gio",
        "Tio",
        "Mo",
        "no-break space",
        "24-hour",
        "12-hour",
        "numeric",
        "NFC",
        "U+202F",
        "native review",
        "python3 scripts/check_i18n.py --require-all",
    ):
        assert token in section, token
    assert "/language" not in text


def test_readme_settings_menu_section_documents_rows_controls_and_precedence() -> None:
    section = _section(_read(README), "## Settings menu")
    for action in ("Search", "History", "Exit", "Settings"):
        assert action in section, action
    rows = (
        "Language",
        "Theme",
        "Results per search",
        "Preferred region",
        "Autocomplete",
        "DAT verification",
        "Large file warning",
        "Show battery",
        "Show clock",
        "Idle exit",
        "Run diagnostics",
        "Export report",
        "Clear download history",
        "Clear learned words",
        "Discard partial downloads",
        "Restore defaults",
    )
    cursor = 0
    for row in rows:
        position = section.find(row, cursor)
        assert position >= 0, row
        cursor = position + len(row)
    for token in (
        "ten value rows",
        "six actions",
        "Cancel",
        "16 rows",
        "settings.report_cancelled",
    ):
        assert token in section, token
    for control in ("D-pad", "Left/Right", "East (A)", "South (B)", "L1/R1"):
        assert control in section, control
    chain = re.search(
        r"defaults\s*<\s*`?config\.yaml`?\s*<\s*`?settings\.json`?\s*<\s*CLI flags",
        section,
    )
    assert chain is not None, "precedence chain missing"
    assert "--dry-run" in section
    assert "--no-settings" in section
    assert "read-only" in section.lower()


def test_readme_documents_m3_chips_idle_diagnostics_maintenance_and_input_log() -> None:
    text = _read(README)
    settings = _section(text, "## Settings menu")
    for token in (
        "Show battery",
        "Show clock",
        "Idle exit",
        "Never",
        "5 min",
        "10 min",
        "30 min",
        "Run diagnostics",
        "Export report",
        "Clear download history",
        "Clear learned words",
        "Discard partial downloads",
        "Cancel",
        "user_lexicon.json",
        "history.json",
        ".part",
        ".meta",
        "diagnostics-<UTC>.txt",
        "settings.report_cancelled",
    ):
        assert token in settings, f"README.md Settings menu: missing {token}"
    for token in (
        "KNULLI_ROM_AGENT_INPUT_LOG",
        "input.log",
        "diagnostics-<UTC>.txt",
        "256 KiB",
        "***REDACTED***",
        "/sys/class/power_supply",
        "Battery",
        "lime",
        "red at 15",
        "amber",
        "30 s",
        "20 s",
        "Exiting in {seconds} s. Press any button to stay.",
        "logged only as `char`",
        "all six settings actions",
        "settings.status_read_only_action",
        "no per-value provenance",
    ):
        assert token in text, f"README.md: missing {token}"
    canvas = _subsection(text, "### Canvas UI controls (console default)")
    for token in (
        "ten value rows",
        "six actions",
        "battery",
        "clock",
        "idle",
        "diagnostics",
        "report export",
    ):
        assert token in canvas, f"README.md Canvas UI controls: missing {token}"
    configuration = _section(text, "## Configuration")
    for token in (
        "KNULLI_ROM_AGENT_INPUT_LOG",
        "show_battery",
        "show_clock",
        "idle_timeout",
    ):
        assert token in configuration, f"README.md Configuration: missing {token}"
    status = _section(text, "## Status of this version")
    for token in ("battery", "clock", "idle", "diagnostics", "input.log"):
        assert token in status, f"README.md Status: missing {token}"


def test_readme_documents_m4_resumable_downloads_and_history_actions() -> None:
    text = _read(README)
    status = _section(text, "## Status of this version")
    for token in (
        "Resumable downloads",
        "deterministic",
        ".part",
        ".meta",
        "Download again",
        "Delete from history",
        "read-only",
    ):
        assert token in status, f"README.md Status: missing {token}"
    canvas = _subsection(text, "### Canvas UI controls (console default)")
    for token in (
        "history action menu",
        "Download again",
        "Delete from history",
        "**Cancel** (`history.action_cancel`)",
        "history.action_redownload",
        "history.action_delete",
        "history.action_cancel",
        "history.confirm_delete",
        "history.done_delete",
        "history.error_redownload",
        "Delete this entry from the history?",
        "Entry deleted.",
        "This entry cannot be downloaded again.",
        "resume.available",
        "A partial download exists ({percent}). It will be resumed.",
        "subtracts",
        "sends `Range: bytes=<offset>-` and `If-Range` only for a strong `ETag`",
        "a mismatched or missing validator or a stored weak ETag discards the partial and restarts from zero once",
        "HTTP 408/429/500/502/503/504 after retries",
        "read-only",
    ):
        assert token in canvas, f"README.md Canvas UI controls: missing {token}"
    tools = _section(text, "## Tools, downloads, systems and BIOS")
    for token in (
        "Resumable downloads",
        "partial_base_path",
        "sha256(url + NUL + destination)[:16]",
        "sending `Range: bytes=<offset>-`",
        "with `If-Range: <validator>` only for a strong `ETag` (not `W/`) or `Last-Modified` when no `ETag` is stored",
        "a 206 with the matching validator appends",
        "a changed or missing validator, weak ETag or missing stored validator discards the partial and restarts from zero once",
        "a 200 restarts from zero and resets the stored validator",
        "A partial whose metadata URL or expected size is missing or does not match is discarded and started fresh",
        "when the part is not larger than the known size",
        "a 200 restarts from zero",
        "a coherent 416 whose total matches the bytes on disk validates size, hashes and magic and completes",
        "an incoherent 416 deletes both files",
        "Cancellations and transient failures (network/timeout, HTTP 408/429/500/502/503/504 after retries, incomplete body, stall) keep `.part` + `.meta` with `bytes_written` synced",
        "cleanup_stale_partials",
        "cleanup_max_age_h",
        "resume:NN",
        "Discard partial downloads",
        "settings.confirm_discard",
        "settings.done_discard",
        "terminal and integrity failures",
        "checksum mismatch",
        "size mismatch",
        "empty file",
        "too large",
        "never deletes ROM files",
        "--dry-run",
        "History actions",
        "history.json",
        "history.error_redownload",
        "normal confirmation",
        "provenance",
        "approval gate",
        "terminal UI",
        "read-only",
    ):
        assert token in tools, f"README.md Tools/downloads: missing {token}"
    configuration = _section(text, "## Configuration")
    for token in (
        "cleanup_max_age_h",
        "sha256(url + NUL + destination)[:16]",
        "partial data lives in `paths.temp_dir`",
        ".part",
        ".meta",
        "Discard partial downloads",
    ):
        assert token in configuration, f"README.md Configuration: missing {token}"
    settings = _section(text, "## Settings menu")
    for token in (
        "settings.confirm_discard",
        "settings.done_discard",
        "Discard all partial downloads?",
        "Partial downloads discarded.",
        "never deletes ROM files",
    ):
        assert token in settings, f"README.md Settings menu: missing {token}"
    device = _section(text, "## Verify on device")
    rows: dict[int, str] = {}
    for line in device.splitlines():
        if not line.startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if cells and cells[0].isdigit():
            rows[int(cells[0])] = " | ".join(cells[1:])
    assert 4 in rows
    assert "keep download `.part` + `.meta` for resume" in rows[4]
    assert "remove extraction staging" in rows[4]
    assert "leave no destination files" in rows[4]
    assert 18 in rows
    assert "keeps the partial for resume" in rows[18]
    assert "Partial (2026-12-21)" in rows[18]
    assert "pending on device" in rows[18]
    assert "see row 33" in rows[18]
    assert (
        33 in rows
        and "Resum" in rows[33]
        and "resume.available" in rows[33]
        and "Pending" in rows[33]
    )
    assert (
        34 in rows
        and "History actions" in rows[34]
        and "history.error_redownload" in rows[34]
        and "Pending" in rows[34]
    )
    for stale in (
        "deletes `.part` files and staging",
        "Read-only from the in-memory history",
        "removes `.part` and staging files",
        "408/429/5xx",
    ):
        assert stale not in text, f"README.md: stale behavior documented: {stale}"


def test_icon_source_exists_and_installer_uses_it() -> None:
    icon = REPO_ROOT / "data" / "knulli-rom-agent.png"
    assert icon.is_file()
    assert icon.stat().st_size > 1000
    script = _read(INSTALL_SCRIPT)
    assert "data/knulli-rom-agent.png" in script
    assert "./images/knulli-rom-agent.png" in script
    text = _read(README)
    assert "knulli-rom-agent.png" in text
    assert "images/" in text


def test_installer_options_and_launcher_match_script() -> None:
    script = _read(INSTALL_SCRIPT)
    for option in INSTALLER_OPTIONS:
        assert option in script, option
    assert "KNULLI_HOST" in script
    text = _read(README)
    section = _subsection(text, "### Installer options")
    documented: set[str] = set()
    for line in section.splitlines():
        if not line.startswith("|"):
            continue
        first_cell = line.strip().strip("|").split("|")[0]
        documented.update(re.findall(r"--[a-z][a-z0-9-]*", first_cell))
    assert documented == INSTALLER_OPTIONS, f"README.md: {sorted(documented ^ INSTALLER_OPTIONS)}"
    install_section = _section(text, "## Installation")
    for line in install_section.splitlines():
        stripped = line.strip().strip("`")
        if not re.match(r"^(?:sh\s+)?\S*install_knulli\.sh(?:\s|$)", stripped):
            continue
        for option in re.findall(r"--[a-z][a-z0-9-]*", stripped):
            assert option in INSTALLER_OPTIONS, f"README.md: {option}"
    for default in (
        "/userdata/knulli-rom-agent",
        "/userdata/system/knulli-rom-agent",
        "/userdata/roms",
        "/usr/share/emulationstation/es_systems.cfg",
    ):
        assert default in section
    launcher_block = _launcher_block_from_readme(text)
    expected = (
        _launcher_template_from_installer()
        .replace("@APP_DIR@", "/userdata/knulli-rom-agent")
        .replace("@STATE_DIR@", "/userdata/system/knulli-rom-agent")
        .rstrip("\n")
    )
    assert launcher_block == expected


def test_readme_screenshots_exist_and_are_png() -> None:
    text = _read(README)
    paths = re.findall(r"!\[[^\]]*\]\(([^)]+)\)", text)
    assert len(paths) >= 4, "README.md: screenshot images are missing"
    for relative in paths:
        assert relative.startswith("docs/screenshots/"), relative
        image_path = REPO_ROOT / relative
        assert image_path.is_file(), relative
        raw = image_path.read_bytes()
        assert raw[:8] == b"\x89PNG\r\n\x1a\n", relative
        assert len(raw) > 5000, relative


def test_prompt_sections_one_to_twenty() -> None:
    prompt = _read(PROMPT)
    numbers = [int(number) for number in re.findall(r"^## (\d+)\.", prompt, re.MULTILINE)]
    assert numbers == list(range(1, 21))


def test_docs_plan_matches_root_plan_bytes() -> None:
    assert DOCS_PLAN.read_bytes() == PLAN.read_bytes()


def test_no_nested_agent_folder_assets_or_vendored_wheels() -> None:
    assert not (REPO_ROOT / "knulli-rom-agent").exists()
    assert not (REPO_ROOT / "assets").exists()
    assert not (REPO_ROOT / "vendor").exists()
