"""Tests for strict config parsing, schema validation, dotenv and key resolution."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest

from core import config as config_module
from core.config import (
    ApiKey,
    AppConfig,
    ConfigError,
    ConfigOverrides,
    LLMConfig,
    load_config,
    load_dotenv,
    parse_yaml,
    resolve_api_key,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
FIXTURES = PROJECT_ROOT / "tests" / "fixtures" / "yaml_cases.json"


def _write_config(tmp_path: Path, text: str, name: str = "config.yaml") -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def _minimal_config() -> str:
    return "llm:\n  model: \"MiniMax-M4\"\n"


def test_yaml_cases_match_expected_values() -> None:
    cases = json.loads(FIXTURES.read_text(encoding="utf-8"))
    assert cases
    for text, expected in cases.items():
        assert parse_yaml(text) == expected, repr(text[:80])


def test_yaml_matches_pyyaml_when_available() -> None:
    yaml = pytest.importorskip("yaml")
    cases = json.loads(FIXTURES.read_text(encoding="utf-8"))
    for text, expected in cases.items():
        if not text.strip() or text.lstrip().startswith("#"):
            continue
        parsed = yaml.safe_load(text) or {}
        assert parsed == expected, repr(text[:80])


@pytest.mark.parametrize(
    "text",
    [
        "a:\n\tb: 1\n",
        "a: \"unterminated\n",
        "a: 'unterminated\n",
        "a: 1\na: 2\n",
        "a: [1, 2]\n",
        "a: {b: 1}\n",
        "a: &anchor 1\n",
        "a: *alias\n",
        "a: !tag x\n",
        "a: |\n  text\n",
        "a: >\n  text\n",
        "---\na: 1\n",
        "...\n",
        "a:\n   b: 1\n",
        "a:\n  - name: x\n",
        "a: b: c\n",
        "a: 1\n  b: 2\n",
        "\ufeffa: 1\n",
        "a: \"x\"#comment\n",
        "Bad_Key: 1\n",
        "a:1\n",
    ],
)
def test_yaml_rejects_unsupported_or_invalid(text: str) -> None:
    with pytest.raises(ConfigError) as excinfo:
        parse_yaml(text, "sample.yaml")
    error = excinfo.value
    assert error.source == "sample.yaml"
    assert error.line >= 1
    assert error.col >= 1


def test_yaml_duplicate_key_reports_first_line() -> None:
    with pytest.raises(ConfigError) as excinfo:
        parse_yaml("a: 1\nb: 2\na: 3\n", "dup.yaml")
    error = excinfo.value
    assert error.line == 3
    assert "line 1" in error.message


def test_yaml_crlf_and_quoted_values() -> None:
    parsed = parse_yaml("a: \"x # y\"\r\nb: 'it''s'\r\nc: plain#glued # comment\r\n")
    assert parsed == {"a": "x # y", "b": "it's", "c": "plain#glued"}


def test_ui_language_accepts_all_supported_tags() -> None:
    for tag in ("auto", "en", "es", "fr", "de", "it", "pt-BR"):
        cfg = _load_text(f'ui:\n  language: "{tag}"\n')
        assert cfg.ui.language == tag


def test_language_override_accepts_supported_tags_only() -> None:
    base = load_config(PROJECT_ROOT / "config.yaml")
    for tag in ("en", "es", "fr", "de", "it", "pt-BR"):
        cfg = config_module.apply_overrides(base, ConfigOverrides(lang=tag))
        assert cfg.ui.language == tag
    with pytest.raises(ConfigError):
        config_module.apply_overrides(base, ConfigOverrides(lang="xx"))
    with pytest.raises(ConfigError):
        config_module.apply_overrides(base, ConfigOverrides(lang="auto"))


def test_defaults_and_required_values() -> None:
    cfg = load_config(PROJECT_ROOT / "config.yaml")
    assert isinstance(cfg, AppConfig)
    assert cfg.llm.thinking == "adaptive"
    assert cfg.llm.max_tokens == 8192
    assert cfg.llm.read_timeout_s == 10
    assert cfg.llm.timeout_s == 60
    assert cfg.llm.effort == "low"
    assert cfg.llm.anthropic_version == "2023-06-01"
    assert cfg.ui.language == "auto"
    assert cfg.ui.preferred_regions == ("USA", "World", "Europe")
    assert str(cfg.paths.state_dir) == "/userdata/system/knulli-rom-agent"
    assert cfg.paths.effective_temp_dir == cfg.paths.state_dir / "tmp"
    assert cfg.paths.log_file == cfg.paths.state_dir / "agent.log"
    assert cfg.download.min_free_reserve_mb == 1024
    assert cfg.download.extract.max_7z_mb == 128
    assert cfg.search.max_candidates == 50
    assert cfg.search.metadata_workers == 4
    assert cfg.search.dats_enabled is True
    assert cfg.search.dats_refresh_days == 30
    assert cfg.state.history_limit == 200


def test_load_config_independent_of_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    cfg = load_config()
    assert cfg.llm.model == "MiniMax-M4"


def test_missing_config_file_errors(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as excinfo:
        load_config(tmp_path / "missing.yaml")
    assert excinfo.value.missing_file


def test_overrides_recalculate_paths(tmp_path: Path) -> None:
    cfg = load_config(
        PROJECT_ROOT / "config.yaml",
        overrides=ConfigOverrides(
            roms_root=str(tmp_path / "roms"),
            state_dir=str(tmp_path / "state"),
            lang="en",
            color="never",
            no_predictor=True,
        ),
    )
    assert cfg.paths.roms_root == tmp_path / "roms"
    assert cfg.paths.state_dir == tmp_path / "state"
    assert cfg.paths.effective_temp_dir == tmp_path / "state" / "tmp"
    assert cfg.paths.log_file == tmp_path / "state" / "agent.log"
    assert cfg.ui.language == "en"
    assert cfg.ui.color == "never"
    assert cfg.input.predictor is False


def test_apply_overrides_matches_load_config_with_overrides(tmp_path: Path) -> None:
    path = _write_config(
        tmp_path,
        "ui:\n"
        '  language: "en"\n'
        "  max_results: 5\n"
        "  preferred_regions:\n"
        '    - "Japan"\n'
        '    - "USA"\n'
        "  large_file_mb: 1024\n"
        '  color: "always"\n'
        "input:\n"
        "  predictor: true\n"
        "  max_suggestions: 3\n"
        "search:\n"
        "  dats_enabled: false\n"
        "paths:\n"
        '  roms_root: "/roms"\n'
        '  state_dir: "/state"\n',
    )
    overrides = ConfigOverrides(
        roms_root=str(tmp_path / "roms"),
        state_dir=str(tmp_path / "state"),
        lang="es",
        color="never",
        no_predictor=True,
    )
    base = load_config(path)
    combined = config_module.apply_overrides(base, overrides)
    assert combined == load_config(path, overrides=overrides)
    assert combined.ui.language == "es"
    assert combined.ui.color == "never"
    assert combined.input.predictor is False
    assert combined.paths.roms_root == tmp_path / "roms"
    assert combined.paths.state_dir == tmp_path / "state"
    # What the overrides do not name keeps the value of the file.
    assert combined.ui.max_results == 5
    assert combined.ui.preferred_regions == ("Japan", "USA")
    assert combined.ui.large_file_mb == 1024
    assert combined.input.max_suggestions == 3
    assert combined.search.dats_enabled is False
    # The configuration the overrides are applied to is untouched.
    assert base.ui.language == "en"
    assert base.ui.color == "always"
    assert base.input.predictor is True
    assert base.paths.roms_root == Path("/roms")
    assert base.paths.state_dir == Path("/state")
    # Overrides that name nothing change nothing.
    assert config_module.apply_overrides(base, ConfigOverrides()) == base


def test_explicit_temp_dir_outside_state_fails(tmp_path: Path) -> None:
    path = _write_config(
        tmp_path,
        f"paths:\n  roms_root: \"/roms\"\n  state_dir: \"/state\"\n  temp_dir: \"{tmp_path / 'other'}\"\n",
    )
    with pytest.raises(ConfigError) as excinfo:
        load_config(path)
    assert "paths.temp_dir" in str(excinfo.value)


def test_nested_state_and_roms_roots_fail(tmp_path: Path) -> None:
    path = _write_config(
        tmp_path,
        "paths:\n  roms_root: \"/userdata\"\n  state_dir: \"/userdata/state\"\n",
    )
    with pytest.raises(ConfigError):
        load_config(path)
    path2 = _write_config(
        tmp_path,
        "paths:\n  roms_root: \"/roms/inside\"\n  state_dir: \"/roms\"\n",
        "config2.yaml",
    )
    with pytest.raises(ConfigError):
        load_config(path2)


def _load_text(text: str, name: str = "config.yaml"):
    import tempfile

    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / name
        path.write_text(text, encoding="utf-8")
        return load_config(path)


def test_retired_and_unknown_keys_are_rejected_without_values() -> None:
    cases = [
        "download:\n  use_aria2c: true\n",
        "search:\n  web_search:\n    enabled: true\n",
        "search:\n  providers:\n    - archive\n",
        "ui:\n  confirmation: false\n",
        "download:\n  min_free_reserve_mb: 64\n  mystery: secretvalue\n",
    ]
    for text in cases:
        with pytest.raises(ConfigError) as excinfo:
            _load_text(text)
        error = excinfo.value
        assert "secretvalue" not in str(error)
        assert "config_error" in str(error)


@pytest.mark.parametrize(
    "text",
    [
        "llm:\n  max_tokens: 1023\n",
        "llm:\n  max_tokens: 16385\n",
        "llm:\n  max_tokens: true\n",
        "llm:\n  thinking: maybe\n",
        "llm:\n  effort: extreme\n",
        "llm:\n  read_timeout_s: 4\n",
        "llm:\n  read_timeout_s: 21\n",
        "llm:\n  timeout_s: 0\n",
        "llm:\n  timeout_s: 301\n",
        "llm:\n  retries: 6\n",
        "llm:\n  base_url: \"http://example.org\"\n",
        "llm:\n  base_url: \"https://user:pass@example.org\"\n",
        "llm:\n  api_key_env: \"bad-name\"\n",
        "ui:\n  language: \"xx\"\n",
        "ui:\n  max_results: 9\n",
        "ui:\n  preferred_regions:\n    - USA\n    - usa\n",
        "ui:\n  color: \"sometimes\"\n",
        "download:\n  allowed_hosts:\n    - \"*.archive.org\"\n    - \"*.archive.org\"\n",
        "download:\n  allowed_hosts:\n    - \"http://archive.org\"\n",
        "download:\n  free_space_factor: 3.1\n",
        "download:\n  min_free_reserve_mb: 8193\n",
        "search:\n  query_max_chars: 31\n",
        "search:\n  metadata_workers: 0\n",
        "search:\n  metadata_workers: 9\n",
        "search:\n  metadata_workers: true\n",
        "search:\n  metadata_workers: \"4\"\n",
        "search:\n  dats_enabled: \"true\"\n",
        "search:\n  dats_enabled: 1\n",
        "search:\n  dats_refresh_days: 0\n",
        "search:\n  dats_refresh_days: 366\n",
        "search:\n  dats_refresh_days: false\n",
        "state:\n  log_backups: 11\n",
        "input:\n  predictor: \"true\"\n",
        "paths:\n  roms_root: \"relative/path\"\n",
    ],
)
def test_schema_rejects_invalid_values(text: str) -> None:
    with pytest.raises(ConfigError) as excinfo:
        _load_text(text)
    error = excinfo.value
    assert error.line >= 1 and error.col >= 1
    assert "config_error" in str(error)


def test_nullable_thinking_and_effort_are_valid() -> None:
    cfg = _load_text("llm:\n  thinking: null\n  effort: null\n")
    assert cfg.llm.thinking is None
    assert cfg.llm.effort is None


def test_search_dat_and_worker_settings_accept_boundaries() -> None:
    cfg = _load_text(
        "search:\n"
        "  metadata_workers: 8\n"
        "  dats_enabled: false\n"
        "  dats_refresh_days: 365\n"
    )
    assert cfg.search.metadata_workers == 8
    assert cfg.search.dats_enabled is False
    assert cfg.search.dats_refresh_days == 365
    minimum = _load_text(
        "search:\n  metadata_workers: 1\n  dats_refresh_days: 1\n",
        "minimum.yaml",
    )
    assert minimum.search.metadata_workers == 1
    assert minimum.search.dats_refresh_days == 1
    assert minimum.search.dats_enabled is True


def test_secret_never_in_errors_or_repr() -> None:
    import tempfile

    sentinel = "sk-super-secret-sentinel"
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "config.yaml"
        path.write_text(f"llm:\n  api_key: \"{sentinel}\"\n  max_tokens: 1\n", encoding="utf-8")
        with pytest.raises(ConfigError) as excinfo:
            load_config(path)
        assert sentinel not in str(excinfo.value)
        assert sentinel not in repr(excinfo.value)
    key = ApiKey(sentinel)
    assert key.reveal() == sentinel
    assert sentinel not in repr(key)
    assert sentinel not in str(key)
    assert "<redacted>" in repr(key)
    llm = LLMConfig(api_key=sentinel)
    assert sentinel not in repr(llm)


def test_dotenv_parser(tmp_path: Path) -> None:
    path = tmp_path / ".env"
    path.write_text(
        "# comment\n"
        "export ANTHROPIC_API_KEY='value # literal'\n"
        "DOUBLE=\"a\\\\b\\\"c\" # tail\n"
        "PLAIN = hello world # comment\n"
        "NOEXPAND=$HOME\n"
        "EMPTY=\n",
        encoding="utf-8",
    )
    values = load_dotenv(path)
    assert values["ANTHROPIC_API_KEY"] == "value # literal"
    assert values["DOUBLE"] == 'a\\b"c'
    assert values["PLAIN"] == "hello world"
    assert values["NOEXPAND"] == "$HOME"
    assert values["EMPTY"] == ""


def test_dotenv_duplicate_and_controls(tmp_path: Path) -> None:
    path = tmp_path / ".env"
    path.write_text("A=1\nA=2\n", encoding="utf-8")
    with pytest.raises(ConfigError) as excinfo:
        load_dotenv(path)
    assert ":2:" in str(excinfo.value)
    # Build a config with a control character inside the quoted string.
    cfg_path = _write_config(tmp_path, "llm:\n  api_key: \"bad\\u0001key\"\n", "c.yaml")
    with pytest.raises(ConfigError):
        load_config(cfg_path)


def test_api_key_precedence_and_warnings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config_dir = tmp_path / "cfg"
    config_dir.mkdir()
    project_dir = tmp_path / "proj"
    project_dir.mkdir()
    cfg_path = config_dir / "config.yaml"
    cfg_path.write_text("llm:\n  api_key: \"from-config\"\n  api_key_env: \"TEST_KEY\"\n", encoding="utf-8")
    cfg = load_config(cfg_path, project_root=project_dir)
    (project_dir / ".env").write_text("TEST_KEY=from-project-dotenv\n", encoding="utf-8")
    (config_dir / ".env").write_text("TEST_KEY=from-local-dotenv\n", encoding="utf-8")
    resolved = resolve_api_key(cfg, env={"TEST_KEY": "from-env"}, project_root=project_dir, config_path=cfg_path)
    assert resolved.key is not None and resolved.key.reveal() == "from-env"
    assert resolved.source == "env:TEST_KEY"
    assert resolved.warnings == []
    resolved = resolve_api_key(cfg, env={}, project_root=project_dir, config_path=cfg_path)
    assert resolved.key is not None and resolved.key.reveal() == "from-local-dotenv"
    assert resolved.source.startswith("dotenv:")
    assert any(w.code == "key_from_dotenv" for w in resolved.warnings)
    (config_dir / ".env").unlink()
    resolved = resolve_api_key(cfg, env={}, project_root=project_dir, config_path=cfg_path)
    assert resolved.key is not None and resolved.key.reveal() == "from-project-dotenv"
    (project_dir / ".env").unlink()
    resolved = resolve_api_key(cfg, env={}, project_root=project_dir, config_path=cfg_path)
    assert resolved.key is not None and resolved.key.reveal() == "from-config"
    assert resolved.source.startswith("config:")
    assert any(w.code == "key_from_config" for w in resolved.warnings)
    # Permissions warning when group/other readable bits are set.
    os.chmod(cfg_path, 0o644)
    resolved = resolve_api_key(cfg, env={}, project_root=project_dir, config_path=cfg_path)
    assert any(w.code == "key_file_permissions" for w in resolved.warnings)
    cfg_missing = load_config(_write_config(tmp_path, "llm:\n  api_key_env: \"ABSENT_KEY\"\n", "m.yaml"))
    resolved_missing = resolve_api_key(cfg_missing, env={}, project_root=tmp_path, config_path=tmp_path / "m.yaml")
    assert resolved_missing.key is None
    assert resolved_missing.source == "missing"


def test_lockfile_and_requirements_consistency() -> None:
    lock = json.loads((PROJECT_ROOT / "requirements.lock").read_text(encoding="utf-8"))
    assert lock["lock_version"] == 1
    assert lock["python_min"] == "3.10"
    req_lines = [
        line.strip()
        for line in (PROJECT_ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    ]
    req_pins = dict(line.split("==", 1) for line in req_lines)
    lock_pins = {pkg["name"]: pkg["version"] for pkg in lock["packages"]}
    assert req_pins == lock_pins
    assert len(lock["packages"]) == 4
    for pkg in lock["packages"]:
        assert pkg["filename"].endswith("-py3-none-any.whl")
        assert re.fullmatch(r"[0-9a-f]{64}", pkg["sha256"])
        assert pkg["url"].startswith("https://")
        assert pkg["requires_python"]


def test_default_max_results_is_eight() -> None:
    cfg = load_config(PROJECT_ROOT / "config.yaml", project_root=PROJECT_ROOT)
    assert cfg.ui.max_results == 8
