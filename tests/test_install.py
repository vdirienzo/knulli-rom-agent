"""Tests for scripts/install_knulli.sh using temporary directories and fakes."""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any, Iterable, Mapping

import pytest


REPO_ROOT = Path(__file__).resolve().parent.parent
INSTALL_SCRIPT = REPO_ROOT / "scripts" / "install_knulli.sh"

WHEEL_SPECS = (
    ("rich", "rich", "15.0.0", "rich-15.0.0-py3-none-any.whl", "rich"),
    ("pygments", "pygments", "2.21.0", "pygments-2.21.0-py3-none-any.whl", "pygments"),
    (
        "markdown-it-py",
        "markdown_it_py",
        "4.4.0",
        "markdown_it_py-4.4.0-py3-none-any.whl",
        "markdown_it",
    ),
    ("mdurl", "mdurl", "0.1.2", "mdurl-0.1.2-py3-none-any.whl", "mdurl"),
)


def _write_executable(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)


def _write_wheel(path: Path, display_name: str, dist_name: str, version: str, import_name: str) -> None:
    dist_info = f"{dist_name}-{version}.dist-info"
    members = {
        f"{import_name}/__init__.py": f'__version__ = "{version}"\n'.encode("utf-8"),
        f"{dist_info}/METADATA": (
            f"Metadata-Version: 2.1\nName: {display_name}\nVersion: {version}\n"
        ).encode("utf-8"),
        f"{dist_info}/WHEEL": (
            "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
        ).encode("utf-8"),
        f"{dist_info}/RECORD": b"",
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in members.items():
            archive.writestr(name, data)


def _build_wheels(wheel_dir: Path) -> None:
    wheel_dir.mkdir(parents=True, exist_ok=True)
    for display, dist, version, filename, import_name in WHEEL_SPECS:
        _write_wheel(wheel_dir / filename, display, dist, version, import_name)


def _write_synthetic_lock(wheel_dir: Path, lock_path: Path) -> None:
    packages: list[dict[str, str]] = []
    for display, _dist, version, filename, _import in WHEEL_SPECS:
        wheel_path = wheel_dir / filename
        digest = hashlib.sha256(wheel_path.read_bytes()).hexdigest()
        packages.append(
            {
                "name": display,
                "version": version,
                "filename": filename,
                "url": f"https://example.invalid/wheels/{filename}",
                "sha256": digest,
                "requires_python": ">=3.10",
            }
        )
    data = {"lock_version": 1, "python_min": "3.10", "packages": packages}
    lock_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _ignore_copy(_directory: str, names: list[str]) -> set[str]:
    ignored = set()
    for name in names:
        if name in {"__pycache__", ".pytest_cache", "vendor", ".git"}:
            ignored.add(name)
        elif name.endswith(".pyc"):
            ignored.add(name)
    return ignored


@pytest.fixture(scope="module")
def synthetic_project(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    base = tmp_path_factory.mktemp("synthetic")
    source = base / "project"
    wheels = base / "wheels"
    _build_wheels(wheels)
    shutil.copytree(REPO_ROOT, source, ignore=_ignore_copy)
    _write_synthetic_lock(wheels, source / "requirements.lock")
    (source / "tests" / "marker_excluded.txt").write_text("tests marker\n", encoding="utf-8")
    (source / "docs" / "marker_excluded.txt").write_text("docs marker\n", encoding="utf-8")
    (source / ".git").mkdir()
    (source / ".git" / "config").write_text("git marker\n", encoding="utf-8")
    (source / ".env").write_text("ANTHROPIC_API_KEY=test\n", encoding="utf-8")
    (source / "debug.log").write_text("log marker\n", encoding="utf-8")
    (source / ".state.marker").write_text("state marker\n", encoding="utf-8")
    (source / ".pytest_cache").mkdir()
    (source / ".pytest_cache" / "marker").write_text("cache marker\n", encoding="utf-8")
    (source / "vendor").mkdir()
    (source / "vendor" / "marker.txt").write_text("vendor marker\n", encoding="utf-8")
    pycache = source / "core" / "__pycache__"
    pycache.mkdir()
    (pycache / "marker.pyc").write_bytes(b"pyc")
    return source, wheels


FAKE_RSYNC_CODE = '''
import fnmatch
import json
import os
import shutil
import sys

args = sys.argv[1:]
log_path = os.environ.get("FAKE_RSYNC_LOG")
if log_path:
    with open(log_path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({"tool": "rsync", "argv": args}) + "\\n")

excludes = []
paths = []
index = 0
while index < len(args):
    item = args[index]
    if item == "--exclude":
        excludes.append(args[index + 1])
        index += 2
        continue
    if item.startswith("--exclude="):
        excludes.append(item[len("--exclude="):])
        index += 1
        continue
    if item.startswith("-"):
        index += 1
        continue
    paths.append(item)
    index += 1
if len(paths) < 2:
    sys.exit(2)
src = paths[-2].rstrip("/") or "/"
dst = paths[-1].rstrip("/") or "/"
if ":" in dst and not dst.startswith("/"):
    _host, rest = dst.split(":", 1)
    if rest:
        dst = rest


def excluded(relative):
    posix = relative.replace(os.sep, "/")
    parts = [part for part in posix.split("/") if part]
    for pattern in excludes:
        if "/" in pattern:
            if posix == pattern.lstrip("/") or posix.startswith(pattern.lstrip("/") + "/"):
                return True
        else:
            for part in parts:
                if fnmatch.fnmatch(part, pattern):
                    return True
    return False


if not os.path.isdir(src):
    sys.stderr.write("fake rsync: source is not a directory\\n")
    sys.exit(1)
os.makedirs(dst, exist_ok=True)
copied = set()
for root, dirs, files in os.walk(src):
    rel_root = os.path.relpath(root, src)
    if rel_root == ".":
        rel_root = ""
    kept_dirs = []
    for name in dirs:
        rel = os.path.join(rel_root, name) if rel_root else name
        if excluded(rel):
            continue
        os.makedirs(os.path.join(dst, rel), exist_ok=True)
        kept_dirs.append(name)
    dirs[:] = kept_dirs
    for name in files:
        rel = os.path.join(rel_root, name) if rel_root else name
        if excluded(rel):
            continue
        target_path = os.path.join(dst, rel)
        os.makedirs(os.path.dirname(target_path), exist_ok=True)
        shutil.copy2(os.path.join(root, name), target_path)
        copied.add(rel)
if "--delete" in args:
    for root, dirs, files in os.walk(dst, topdown=False):
        rel_root = os.path.relpath(root, dst)
        if rel_root == ".":
            rel_root = ""
        for name in files:
            rel = os.path.join(rel_root, name) if rel_root else name
            if rel in copied or excluded(rel):
                continue
            os.unlink(os.path.join(root, name))
        for name in dirs:
            rel = os.path.join(rel_root, name) if rel_root else name
            if excluded(rel):
                continue
            try:
                os.rmdir(os.path.join(root, name))
            except OSError:
                pass
'''

FAKE_SSH_CODE = '''
import json
import os
import subprocess
import sys

args = sys.argv[1:]
log_path = os.environ.get("FAKE_SSH_LOG")
if log_path:
    with open(log_path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({"tool": "ssh", "argv": args}) + "\\n")
if len(args) < 2:
    sys.exit(2)
command = " ".join(args[1:])
result = subprocess.run(["/bin/sh", "-c", command])
sys.exit(result.returncode)
'''


def _setup_fakes(
    tmp_path: Path,
    *,
    vaixterm: bool = True,
    restart: bool = True,
    python39: bool = False,
) -> Path:
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()
    python = sys.executable
    _write_executable(bin_dir / "rsync", f"#!{python}\n" + FAKE_RSYNC_CODE)
    _write_executable(bin_dir / "ssh", f"#!{python}\n" + FAKE_SSH_CODE)
    _write_executable(
        bin_dir / "df",
        "#!/bin/sh\n"
        "usage=${FAKE_DF_USAGE:-42}\n"
        "printf 'Filesystem 1024-blocks Used Available Capacity Mounted on\\n'\n"
        "printf '/dev/fake 1000000 500000 500000 %s%% /\\n' \"$usage\"\n",
    )
    if restart:
        _write_executable(
            bin_dir / "knulli-es-swissknife",
            "#!/bin/sh\n"
            "printf '%s\\n' \"$*\" >> \"${FAKE_RESTART_LOG:-/dev/null}\"\n"
            "exit 0\n",
        )
    if vaixterm:
        _write_executable(bin_dir / "vaixterm", "#!/bin/sh\nexit 0\n")
    if python39:
        _write_executable(
            bin_dir / "python3",
            "#!/bin/sh\n"
            "if [ \"${1:-}\" = \"-c\" ]; then\n"
            "  case \"${2:-}\" in\n"
            "    *version_info*) printf '3.9\\n'; exit 0 ;;\n"
            "  esac\n"
            "fi\n"
            f"exec {shlex.quote(python)} \"$@\"\n",
        )
    return bin_dir


def _make_env(
    subprocess_env: Mapping[str, str],
    bin_dir: Path,
    tmp_path: Path,
    *,
    df_usage: str = "42",
    extra: Mapping[str, str] | None = None,
) -> dict[str, str]:
    env = dict(subprocess_env)
    env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", os.defpath)
    env["FAKE_RSYNC_LOG"] = str(tmp_path / "rsync.log")
    env["FAKE_SSH_LOG"] = str(tmp_path / "ssh.log")
    env["FAKE_RESTART_LOG"] = str(tmp_path / "restart.log")
    env["FAKE_DF_USAGE"] = df_usage
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if extra:
        env.update(extra)
    return env


def _write_es_xml(path: Path, entries: Iterable[tuple[str, str] | str]) -> None:
    chunks: list[str] = []
    for entry in entries:
        if isinstance(entry, tuple):
            name, extension = entry
        else:
            name, extension = entry, ".sh .SH"
        chunks.append(
            f"<system><name>{name}</name><path>/userdata/roms/{name}</path>"
            f"<extension>{extension}</extension></system>"
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        '<?xml version="1.0"?>\n<systemList>' + "".join(chunks) + "</systemList>\n",
        encoding="utf-8",
    )


def _write_es_yaml(path: Path, entries: Iterable[tuple[str, str]]) -> None:
    lines = ["systems:"]
    for name, extension in entries:
        lines.append(f"  - name: {name}")
        lines.append(f"    path: /userdata/roms/{name}")
        lines.append(f'    extension: "{extension}"')
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _prepare_paths(
    tmp_path: Path,
    *,
    es_entries: Iterable[tuple[str, str] | str] = ("tools", "ports"),
    create_roms: bool = True,
) -> dict[str, Path]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    paths = {
        "target": tmp_path / "target",
        "state": tmp_path / "state",
        "roms": tmp_path / "roms",
        "es": tmp_path / "es_systems.cfg",
    }
    if create_roms:
        paths["roms"].mkdir(exist_ok=True)
    _write_es_xml(paths["es"], es_entries)
    return paths


def _run_install(
    script: Path,
    paths: Mapping[str, Path],
    *,
    extra: Iterable[str] = (),
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    args = [
        "--target",
        str(paths["target"]),
        "--state-dir",
        str(paths["state"]),
        "--roms-dir",
        str(paths["roms"]),
        "--es-systems",
        str(paths["es"]),
    ]
    args.extend(str(item) for item in extra)
    return subprocess.run(
        ["/bin/bash", str(script), *args],
        env=dict(env) if env is not None else None,
        cwd=str(cwd) if cwd is not None else None,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def _read_json_log(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _read_restart_log(path: Path) -> list[str]:
    if not path.is_file():
        return []
    return [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _assert_no_temp_files(directory: Path) -> None:
    leftovers = [
        entry.name
        for entry in directory.iterdir()
        if ".tmp" in entry.name or entry.name.startswith(".gamelist")
    ]
    assert not leftovers, leftovers


def _assert_launcher_content(launcher: Path, target: Path, state: Path) -> None:
    text = launcher.read_text(encoding="utf-8")
    assert f"APP_DIR={target}" in text
    assert f"STATE_DIR={state}" in text
    assert '# KnulliROM-Agent launcher. EmulationStation runs it with /bin/bash.' in text
    assert 'exec python3 "$APP_DIR/main.py" --ui sdl >>"$LOG" 2>&1' in text
    forbidden = ["--osk", "--keyboard", "--layout", "--keys", ".kb", ".keys"]
    for token in forbidden:
        assert token not in text
    syntax = subprocess.run(["bash", "-n", str(launcher)], capture_output=True, text=True)
    assert syntax.returncode == 0, syntax.stderr


def test_full_copy_includes_expected_files_and_excludes_development_files(
    tmp_path: Path,
    subprocess_env: Mapping[str, str],
    synthetic_project: tuple[Path, Path],
) -> None:
    source, _wheels = synthetic_project
    bin_dir = _setup_fakes(tmp_path)
    env = _make_env(subprocess_env, bin_dir, tmp_path)
    paths = _prepare_paths(tmp_path)
    target = paths["target"]
    target.mkdir()
    sentinel = "custom: keep-me\n"
    (target / "config.yaml").write_text(sentinel, encoding="utf-8")
    (target / "vendor").mkdir()
    (target / "vendor" / "keep.txt").write_text("existing vendor\n", encoding="utf-8")
    result = _run_install(
        source / "scripts" / "install_knulli.sh",
        paths,
        extra=("--skip-bootstrap", "--no-launcher", "--no-restart"),
        env=env,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    for relative in (
        "main.py",
        "core/config.py",
        "core/skills.py",
        "tools/archive.py",
        "ui/keyboard.py",
        "ui/sdl_ui.py",
        "ui/sdl_views.py",
        "i18n/es.json",
        "data/commands.json",
        "data/skills/rom-search/SKILL.md",
        "data/ui_font.bin",
        "data/knulli-rom-agent.png",
        "utils/text.py",
        "scripts/fetch_wheels.py",
        "scripts/bootstrap.sh",
        "scripts/fixtures/smoke_offline.txt",
        "requirements.txt",
        "requirements-dev.txt",
        "requirements.lock",
        "README.md",
        "config.yaml.new",
    ):
        assert (target / relative).is_file(), relative
    assert (target / "config.yaml").read_text(encoding="utf-8") == sentinel
    assert (target / "config.yaml.new").read_bytes() == (source / "config.yaml").read_bytes()
    assert (target / "requirements.lock").read_bytes() == (source / "requirements.lock").read_bytes()
    assert (target / "vendor" / "keep.txt").read_text(encoding="utf-8") == "existing vendor\n"
    assert "existing configuration preserved" in result.stdout
    for relative in (
        "tests",
        "docs",
        "PROMPT.md",
        "plan.md",
        "plan-gap-analysis.md",
        ".env",
        ".git",
        ".pytest_cache",
        "debug.log",
        ".state.marker",
    ):
        assert not (target / relative).exists(), relative
    assert not list(target.rglob("*.pyc"))
    assert not list(target.rglob("__pycache__"))
    assert not (target / "vendor" / "marker.txt").exists()
    assert (paths["state"] / "tmp").is_dir()
    rsync_calls = _read_json_log(tmp_path / "rsync.log")
    assert len(rsync_calls) == 1
    argv = rsync_calls[0]["argv"]
    for flag in (
        "--recursive",
        "--times",
        "--whole-file",
        "--no-perms",
        "--no-owner",
        "--no-group",
        "--delete",
    ):
        assert flag in argv
    for excluded in ("config.yaml", "vendor", ".env", "tests", "docs", "PROMPT.md"):
        assert f"--exclude={excluded}" in argv
    assert argv[-1] == str(target) + "/"


def test_first_install_copies_config_when_target_has_no_config(
    tmp_path: Path,
    subprocess_env: Mapping[str, str],
    synthetic_project: tuple[Path, Path],
) -> None:
    source, _wheels = synthetic_project
    bin_dir = _setup_fakes(tmp_path)
    env = _make_env(subprocess_env, bin_dir, tmp_path)
    paths = _prepare_paths(tmp_path)
    result = _run_install(
        source / "scripts" / "install_knulli.sh",
        paths,
        extra=("--skip-bootstrap", "--no-launcher", "--no-restart"),
        env=env,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    assert (paths["target"] / "config.yaml").read_bytes() == (source / "config.yaml").read_bytes()
    assert not (paths["target"] / "config.yaml.new").exists()
    assert not (paths["target"] / "vendor").exists()
    assert "bootstrap skipped" in result.stdout


def test_end_to_end_offline_bootstrap_launcher_gamelist_and_restart(
    tmp_path: Path,
    subprocess_env: Mapping[str, str],
    synthetic_project: tuple[Path, Path],
) -> None:
    source, wheels = synthetic_project
    bin_dir = _setup_fakes(tmp_path)
    env = _make_env(subprocess_env, bin_dir, tmp_path)
    paths = _prepare_paths(tmp_path, es_entries=("tools", "ports"))
    scripts_dir = paths["roms"] / "tools"
    scripts_dir.mkdir(parents=True)
    gamelist = scripts_dir / "gamelist.xml"
    gamelist.write_text(
        '<?xml version="1.0"?>\n<gameList>\n'
        "  <game><path>./Other.sh</path><name>Other</name></game>\n"
        "  <game><path>./KnulliROM-Agent.sh</path><name>OldName</name></game>\n"
        "</gameList>\n",
        encoding="utf-8",
    )
    result = _run_install(
        source / "scripts" / "install_knulli.sh",
        paths,
        extra=("--wheel-dir", str(wheels)),
        env=env,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    target = paths["target"]
    assert (target / "vendor" / "rich" / "__init__.py").is_file()
    assert (target / "vendor" / "pygments" / "__init__.py").is_file()
    assert (target / "vendor" / ".wheel-lock.json").is_file()
    assert (target / "config.yaml").read_bytes() == (source / "config.yaml").read_bytes()
    launcher = scripts_dir / "KnulliROM-Agent.sh"
    assert launcher.is_file()
    icon = scripts_dir / "images" / "knulli-rom-agent.png"
    assert icon.is_file()
    assert icon.read_bytes() == (source / "data" / "knulli-rom-agent.png").read_bytes()
    _assert_launcher_content(launcher, target, paths["state"])
    tree = ET.parse(gamelist)
    games = tree.getroot().findall("game")
    assert len(games) == 2
    entries = {
        (game.findtext("name"), game.findtext("path"))
        for game in games
    }
    assert ("Other", "./Other.sh") in entries
    assert ("KnulliROM-Agent", "./KnulliROM-Agent.sh") in entries
    agent_entry = next(game for game in games if game.findtext("name") == "KnulliROM-Agent")
    assert agent_entry.findtext("image") == "./images/knulli-rom-agent.png"
    assert agent_entry.findtext("desc")
    _assert_no_temp_files(scripts_dir)
    _assert_no_temp_files(scripts_dir / "images")
    restarts = _read_restart_log(tmp_path / "restart.log")
    assert restarts == ["--restart"]


def test_tools_preferred_over_ports_removes_old_ports_launcher(
    tmp_path: Path,
    subprocess_env: Mapping[str, str],
    synthetic_project: tuple[Path, Path],
) -> None:
    source, _wheels = synthetic_project
    bin_dir = _setup_fakes(tmp_path)
    env = _make_env(subprocess_env, bin_dir, tmp_path)
    paths = _prepare_paths(tmp_path, es_entries=("ports", "tools"))
    ports_dir = paths["roms"] / "ports"
    ports_dir.mkdir(parents=True)
    old_launcher = ports_dir / "KnulliROM-Agent.sh"
    old_launcher.write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")
    old_icon = ports_dir / "images" / "knulli-rom-agent.png"
    old_icon.parent.mkdir(parents=True)
    old_icon.write_bytes(b"old icon")
    result = _run_install(
        source / "scripts" / "install_knulli.sh",
        paths,
        extra=("--skip-bootstrap", "--no-restart"),
        env=env,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    tools_dir = paths["roms"] / "tools"
    assert (tools_dir / "KnulliROM-Agent.sh").is_file()
    assert not old_launcher.exists()
    assert not old_icon.exists()
    assert (tools_dir / "images" / "knulli-rom-agent.png").is_file()
    assert "removed old Ports launcher" in result.stdout
    assert "removed old Ports icon" in result.stdout
    assert (tools_dir / "gamelist.xml").is_file()
    assert not (ports_dir / "gamelist.xml").exists()
    _assert_launcher_content(tools_dir / "KnulliROM-Agent.sh", paths["target"], paths["state"])
    assert _read_restart_log(tmp_path / "restart.log") == []


def test_ports_fallback_updates_existing_gamelist(
    tmp_path: Path,
    subprocess_env: Mapping[str, str],
    synthetic_project: tuple[Path, Path],
) -> None:
    source, _wheels = synthetic_project
    bin_dir = _setup_fakes(tmp_path)
    env = _make_env(subprocess_env, bin_dir, tmp_path)
    paths = _prepare_paths(tmp_path, es_entries=(("ports", ".sh .SH"), ("snes", ".smc")))
    ports_dir = paths["roms"] / "ports"
    ports_dir.mkdir(parents=True)
    gamelist = ports_dir / "gamelist.xml"
    gamelist.write_text(
        '<?xml version="1.0"?>\n<gameList>'
        "<game><path>./Keep.sh</path><name>Keep</name></game>"
        "</gameList>\n",
        encoding="utf-8",
    )
    result = _run_install(
        source / "scripts" / "install_knulli.sh",
        paths,
        extra=("--skip-bootstrap", "--no-restart"),
        env=env,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    assert (ports_dir / "KnulliROM-Agent.sh").is_file()
    assert (ports_dir / "images" / "knulli-rom-agent.png").is_file()
    assert not (paths["roms"] / "tools").exists()
    games = ET.parse(gamelist).getroot().findall("game")
    names = [game.findtext("name") for game in games]
    assert "Keep" in names
    assert "KnulliROM-Agent" in names
    agent_entry = next(game for game in games if game.findtext("name") == "KnulliROM-Agent")
    assert agent_entry.findtext("image") == "./images/knulli-rom-agent.png"
    _assert_no_temp_files(ports_dir)
    assert _read_restart_log(tmp_path / "restart.log") == []


def test_yaml_es_systems_detection_prefers_tools_and_first_accepting_sh(
    tmp_path: Path,
    subprocess_env: Mapping[str, str],
    synthetic_project: tuple[Path, Path],
) -> None:
    source, _wheels = synthetic_project
    bin_dir = _setup_fakes(tmp_path)
    env = _make_env(subprocess_env, bin_dir, tmp_path)
    paths = _prepare_paths(tmp_path)
    _write_es_yaml(
        paths["es"],
        [("snes", ".smc"), ("ports", ".zip"), ("tools", ".sh .SH")],
    )
    result = _run_install(
        source / "scripts" / "install_knulli.sh",
        paths,
        extra=("--skip-bootstrap", "--no-restart"),
        env=env,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    assert (paths["roms"] / "tools" / "KnulliROM-Agent.sh").is_file()

    paths2 = _prepare_paths(tmp_path / "second")
    _write_es_yaml(paths2["es"], [("arcade", ".sh"), ("ports", ".zip")])
    result2 = _run_install(
        source / "scripts" / "install_knulli.sh",
        paths2,
        extra=("--skip-bootstrap", "--no-restart"),
        env=_make_env(subprocess_env, _setup_fakes(tmp_path / "second"), tmp_path / "second"),
    )
    assert result2.returncode == 0, result2.stderr + result2.stdout
    assert (paths2["roms"] / "arcade" / "KnulliROM-Agent.sh").is_file()


def test_scripts_dir_option_overrides_detection(
    tmp_path: Path,
    subprocess_env: Mapping[str, str],
    synthetic_project: tuple[Path, Path],
) -> None:
    source, _wheels = synthetic_project
    bin_dir = _setup_fakes(tmp_path)
    env = _make_env(subprocess_env, bin_dir, tmp_path)
    paths = _prepare_paths(tmp_path, es_entries=("ports",))
    custom_dir = tmp_path / "custom-scripts"
    result = _run_install(
        source / "scripts" / "install_knulli.sh",
        paths,
        extra=("--skip-bootstrap", "--no-restart", "--scripts-dir", str(custom_dir)),
        env=env,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    assert (custom_dir / "KnulliROM-Agent.sh").is_file()
    assert (custom_dir / "gamelist.xml").is_file()
    assert not (paths["roms"] / "ports").exists()


def test_launcher_is_installed_without_vaixterm_dependency(
    tmp_path: Path,
    subprocess_env: Mapping[str, str],
    synthetic_project: tuple[Path, Path],
) -> None:
    source, _wheels = synthetic_project
    bin_dir = _setup_fakes(tmp_path, vaixterm=False)
    env = _make_env(subprocess_env, bin_dir, tmp_path)
    paths = _prepare_paths(tmp_path)
    result = _run_install(
        source / "scripts" / "install_knulli.sh",
        paths,
        extra=("--skip-bootstrap",),
        env=env,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    launcher = paths["roms"] / "tools" / "KnulliROM-Agent.sh"
    assert launcher.is_file()
    assert "vaixterm" not in launcher.read_text(encoding="utf-8")
    assert (paths["roms"] / "tools" / "gamelist.xml").is_file()
    assert _read_restart_log(tmp_path / "restart.log") == ["--restart"]


def test_dry_run_prints_actions_and_writes_nothing(
    tmp_path: Path,
    subprocess_env: Mapping[str, str],
    synthetic_project: tuple[Path, Path],
) -> None:
    source, _wheels = synthetic_project
    bin_dir = _setup_fakes(tmp_path)
    env = _make_env(subprocess_env, bin_dir, tmp_path)
    paths = _prepare_paths(tmp_path)
    scripts_dir = paths["roms"] / "tools"
    scripts_dir.mkdir(parents=True)
    gamelist = scripts_dir / "gamelist.xml"
    sentinel = (
        '<?xml version="1.0"?>\n<gameList>'
        "<game><path>./Other.sh</path><name>Other</name></game></gameList>\n"
    )
    gamelist.write_text(sentinel, encoding="utf-8")
    result = _run_install(
        source / "scripts" / "install_knulli.sh",
        paths,
        extra=("--dry-run",),
        env=env,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    assert not paths["target"].exists()
    assert not paths["state"].exists()
    assert gamelist.read_text(encoding="utf-8") == sentinel
    assert _read_json_log(tmp_path / "rsync.log") == []
    assert _read_json_log(tmp_path / "ssh.log") == []
    assert _read_restart_log(tmp_path / "restart.log") == []
    assert "dry-run:" in result.stdout
    assert "synchronize" in result.stdout
    assert "bootstrap" in result.stdout
    assert "KnulliROM-Agent.sh" in result.stdout
    assert "icon" in result.stdout
    assert "knulli-rom-agent.png" in result.stdout
    assert not (scripts_dir / "images").exists()


def test_old_python_fails_with_clear_message_before_writes(
    tmp_path: Path,
    subprocess_env: Mapping[str, str],
    synthetic_project: tuple[Path, Path],
) -> None:
    source, _wheels = synthetic_project
    bin_dir = _setup_fakes(tmp_path, python39=True)
    env = _make_env(subprocess_env, bin_dir, tmp_path)
    paths = _prepare_paths(tmp_path)
    result = _run_install(
        source / "scripts" / "install_knulli.sh",
        paths,
        extra=("--dry-run",),
        env=env,
    )
    assert result.returncode != 0
    assert "Python 3.10" in result.stderr
    assert not paths["target"].exists()
    assert not paths["state"].exists()
    assert _read_json_log(tmp_path / "rsync.log") == []


def test_target_equal_to_source_skips_copy_and_leaves_source_unchanged(
    tmp_path: Path,
    subprocess_env: Mapping[str, str],
    synthetic_project: tuple[Path, Path],
) -> None:
    source, _wheels = synthetic_project
    bin_dir = _setup_fakes(tmp_path)
    env = _make_env(subprocess_env, bin_dir, tmp_path)
    paths = _prepare_paths(tmp_path)
    paths["target"] = source
    before = sorted(str(path.relative_to(source)) for path in source.rglob("*"))
    result = _run_install(
        source / "scripts" / "install_knulli.sh",
        paths,
        extra=("--skip-bootstrap", "--no-launcher", "--no-restart"),
        env=env,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    assert "same directory" in result.stdout
    assert _read_json_log(tmp_path / "rsync.log") == []
    assert not (source / "config.yaml.new").exists()
    after = sorted(str(path.relative_to(source)) for path in source.rglob("*"))
    assert after == before
    assert (paths["state"] / "tmp").is_dir()


def test_no_launcher_and_no_restart_flags(
    tmp_path: Path,
    subprocess_env: Mapping[str, str],
    synthetic_project: tuple[Path, Path],
) -> None:
    source, _wheels = synthetic_project
    bin_dir = _setup_fakes(tmp_path)
    env = _make_env(subprocess_env, bin_dir, tmp_path)
    paths = _prepare_paths(tmp_path)
    result = _run_install(
        source / "scripts" / "install_knulli.sh",
        paths,
        extra=("--skip-bootstrap", "--no-launcher", "--no-restart"),
        env=env,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    assert not (paths["roms"] / "tools").exists()
    assert not (paths["roms"] / "ports").exists()
    assert "launcher skipped" in result.stdout
    assert "restart skipped" in result.stdout
    assert _read_restart_log(tmp_path / "restart.log") == []

    paths2 = _prepare_paths(tmp_path / "second")
    result2 = _run_install(
        source / "scripts" / "install_knulli.sh",
        paths2,
        extra=("--skip-bootstrap", "--no-restart"),
        env=_make_env(subprocess_env, _setup_fakes(tmp_path / "second"), tmp_path / "second"),
    )
    assert result2.returncode == 0, result2.stderr + result2.stdout
    assert (paths2["roms"] / "tools" / "KnulliROM-Agent.sh").is_file()
    assert _read_restart_log(tmp_path / "second" / "restart.log") == []


def test_disk_usage_over_90_percent_prints_visible_warning_without_hardcoded_userdata(
    tmp_path: Path,
    subprocess_env: Mapping[str, str],
    synthetic_project: tuple[Path, Path],
) -> None:
    source, _wheels = synthetic_project
    bin_dir = _setup_fakes(tmp_path)
    env = _make_env(subprocess_env, bin_dir, tmp_path, df_usage="97")
    paths = _prepare_paths(tmp_path)
    result = _run_install(
        source / "scripts" / "install_knulli.sh",
        paths,
        extra=("--skip-bootstrap", "--no-launcher", "--no-restart"),
        env=env,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    assert "warning" in result.stdout.lower()
    assert "97%" in result.stdout
    assert "90%" in result.stdout
    assert str(paths["roms"]) in result.stdout
    assert "/userdata" not in result.stdout


def test_remote_host_prefixes_rsync_and_ssh(
    tmp_path: Path,
    subprocess_env: Mapping[str, str],
    synthetic_project: tuple[Path, Path],
) -> None:
    source, _wheels = synthetic_project
    bin_dir = _setup_fakes(tmp_path)
    env = _make_env(subprocess_env, bin_dir, tmp_path)
    paths = _prepare_paths(tmp_path)
    result = _run_install(
        source / "scripts" / "install_knulli.sh",
        paths,
        extra=("--host", "root@knulli", "--skip-bootstrap"),
        env=env,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    rsync_calls = _read_json_log(tmp_path / "rsync.log")
    assert len(rsync_calls) == 1
    assert rsync_calls[0]["argv"][-1] == f"root@knulli:{paths['target']}/"
    ssh_calls = _read_json_log(tmp_path / "ssh.log")
    assert ssh_calls
    for call in ssh_calls:
        assert call["argv"][0] == "root@knulli"
    commands = " ".join(" ".join(call["argv"][1:]) for call in ssh_calls)
    assert "main.py" in commands
    assert "knulli-es-swissknife" in commands
    assert (paths["roms"] / "tools" / "KnulliROM-Agent.sh").is_file()
    assert (paths["roms"] / "tools" / "gamelist.xml").is_file()
    restarts = _read_restart_log(tmp_path / "restart.log")
    assert restarts == ["--restart"]
    knife_calls = [
        " ".join(call["argv"])
        for call in ssh_calls
        if any("knulli-es-swissknife --restart" in arg for arg in call["argv"])
    ]
    assert knife_calls
    assert all("</dev/null >/dev/null 2>&1" in call for call in knife_calls)


def test_knulli_host_env_and_empty_host_override(
    tmp_path: Path,
    subprocess_env: Mapping[str, str],
    synthetic_project: tuple[Path, Path],
) -> None:
    source, _wheels = synthetic_project
    bin_dir = _setup_fakes(tmp_path)
    env = _make_env(subprocess_env, bin_dir, tmp_path, extra={"KNULLI_HOST": "root@knulli"})
    paths = _prepare_paths(tmp_path)
    result = _run_install(
        source / "scripts" / "install_knulli.sh",
        paths,
        extra=("--skip-bootstrap", "--no-launcher", "--no-restart"),
        env=env,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    rsync_calls = _read_json_log(tmp_path / "rsync.log")
    assert len(rsync_calls) == 1
    assert rsync_calls[0]["argv"][-1] == f"root@knulli:{paths['target']}/"

    second = tmp_path / "second"
    second.mkdir()
    paths2 = _prepare_paths(second)
    bin2 = _setup_fakes(second)
    env2 = _make_env(subprocess_env, bin2, second, extra={"KNULLI_HOST": "root@knulli"})
    result2 = _run_install(
        source / "scripts" / "install_knulli.sh",
        paths2,
        extra=("--skip-bootstrap", "--no-launcher", "--no-restart", "--host", ""),
        env=env2,
    )
    assert result2.returncode == 0, result2.stderr + result2.stdout
    rsync_calls2 = _read_json_log(second / "rsync.log")
    assert len(rsync_calls2) == 1
    assert rsync_calls2[0]["argv"][-1] == str(paths2["target"]) + "/"
    assert _read_json_log(second / "ssh.log") == []


def test_gamelist_failure_leaves_no_temporary_files(
    tmp_path: Path,
    subprocess_env: Mapping[str, str],
    synthetic_project: tuple[Path, Path],
) -> None:
    source, _wheels = synthetic_project
    bin_dir = _setup_fakes(tmp_path)
    env = _make_env(subprocess_env, bin_dir, tmp_path)
    paths = _prepare_paths(tmp_path)
    scripts_dir = paths["roms"] / "tools"
    scripts_dir.mkdir(parents=True)
    (scripts_dir / "gamelist.xml").mkdir()
    result = _run_install(
        source / "scripts" / "install_knulli.sh",
        paths,
        extra=("--skip-bootstrap",),
        env=env,
    )
    assert result.returncode != 0
    assert (scripts_dir / "KnulliROM-Agent.sh").is_file()
    _assert_no_temp_files(scripts_dir)
    _assert_no_temp_files(scripts_dir / "images")
    names = sorted(entry.name for entry in scripts_dir.iterdir())
    assert names == ["KnulliROM-Agent.sh", "gamelist.xml", "images"]
    assert (scripts_dir / "images" / "knulli-rom-agent.png").is_file()


def test_paths_with_spaces_are_handled_safely(
    tmp_path: Path,
    subprocess_env: Mapping[str, str],
    synthetic_project: tuple[Path, Path],
) -> None:
    source, _wheels = synthetic_project
    bin_dir = _setup_fakes(tmp_path)
    env = _make_env(subprocess_env, bin_dir, tmp_path)
    base = tmp_path / "space dir"
    base.mkdir()
    paths = {
        "target": base / "my target",
        "state": base / "my state",
        "roms": base / "my roms",
        "es": base / "my es systems.cfg",
    }
    paths["roms"].mkdir()
    _write_es_xml(paths["es"], ("tools", "ports"))
    result = _run_install(
        source / "scripts" / "install_knulli.sh",
        paths,
        extra=("--skip-bootstrap", "--no-restart"),
        env=env,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    assert (paths["target"] / "main.py").is_file()
    assert (paths["target"] / "config.yaml").is_file()
    assert (paths["state"] / "tmp").is_dir()
    launcher = paths["roms"] / "tools" / "KnulliROM-Agent.sh"
    assert launcher.is_file()
    text = launcher.read_text(encoding="utf-8")
    assert f"APP_DIR='{paths['target']}'" in text
    assert f"STATE_DIR='{paths['state']}'" in text
    syntax = subprocess.run(["bash", "-n", str(launcher)], capture_output=True, text=True)
    assert syntax.returncode == 0, syntax.stderr
    assert (paths["roms"] / "tools" / "gamelist.xml").is_file()
    assert (paths["roms"] / "tools" / "images" / "knulli-rom-agent.png").is_file()


def test_remote_mode_handles_paths_with_spaces(
    tmp_path: Path,
    subprocess_env: Mapping[str, str],
    synthetic_project: tuple[Path, Path],
) -> None:
    source, _wheels = synthetic_project
    bin_dir = _setup_fakes(tmp_path)
    env = _make_env(subprocess_env, bin_dir, tmp_path)
    base = tmp_path / "remote space"
    base.mkdir()
    paths = {
        "target": base / "target dir",
        "state": base / "state dir",
        "roms": base / "roms dir",
        "es": base / "es systems.cfg",
    }
    paths["roms"].mkdir()
    _write_es_xml(paths["es"], ("tools",))
    result = _run_install(
        source / "scripts" / "install_knulli.sh",
        paths,
        extra=("--host", "root@knulli", "--skip-bootstrap", "--no-restart"),
        env=env,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    assert (paths["target"] / "main.py").is_file()
    assert (paths["state"] / "tmp").is_dir()
    launcher = paths["roms"] / "tools" / "KnulliROM-Agent.sh"
    assert launcher.is_file()
    assert (paths["roms"] / "tools" / "gamelist.xml").is_file()
    _assert_no_temp_files(paths["roms"] / "tools")


def test_env_file_option_copies_explicit_env_and_dry_run_does_not(
    tmp_path: Path,
    subprocess_env: Mapping[str, str],
    synthetic_project: tuple[Path, Path],
) -> None:
    source, _wheels = synthetic_project
    bin_dir = _setup_fakes(tmp_path)
    env = _make_env(subprocess_env, bin_dir, tmp_path)
    paths = _prepare_paths(tmp_path)
    env_file = tmp_path / "local.env"
    env_file.write_text("ANTHROPIC_API_KEY=test-value\n", encoding="utf-8")
    result = _run_install(
        source / "scripts" / "install_knulli.sh",
        paths,
        extra=("--skip-bootstrap", "--no-launcher", "--no-restart", "--env-file", str(env_file)),
        env=env,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    installed_env = paths["target"] / ".env"
    assert installed_env.read_text(encoding="utf-8") == "ANTHROPIC_API_KEY=test-value\n"
    assert "environment file installed" in result.stdout
    assert "SMB/exFAT" in result.stderr

    dry_paths = _prepare_paths(tmp_path / "dry")
    dry_result = _run_install(
        source / "scripts" / "install_knulli.sh",
        dry_paths,
        extra=("--dry-run", "--env-file", str(env_file)),
        env=_make_env(subprocess_env, _setup_fakes(tmp_path / "dry"), tmp_path / "dry"),
    )
    assert dry_result.returncode == 0, dry_result.stderr + dry_result.stdout
    assert "environment file" in dry_result.stdout
    assert not dry_paths["target"].exists()

    missing_paths = _prepare_paths(tmp_path / "missing")
    missing_result = _run_install(
        source / "scripts" / "install_knulli.sh",
        missing_paths,
        extra=("--skip-bootstrap", "--no-launcher", "--no-restart", "--env-file", str(tmp_path / "absent.env")),
        env=_make_env(subprocess_env, _setup_fakes(tmp_path / "missing"), tmp_path / "missing"),
    )
    assert missing_result.returncode != 0
    assert "environment file not found" in missing_result.stderr
