"""Tests for the catalog validator in scripts/check_i18n.py."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest


REPO_ROOT = Path(__file__).resolve().parent.parent
CHECK_SCRIPT = REPO_ROOT / "scripts" / "check_i18n.py"

EN_CATALOG: dict[str, Any] = {
    "canvas": {"home": {"settings": "Settings"}},
    "settings": {
        "title": "Settings",
        "language_auto": "Auto",
        "large_file_value": "{size} MB",
    },
    "units": {"kib": "KiB"},
    "progress": {"percent": "{percent}"},
    "download": {
        "success_files": {
            "one": "Saved {count} file to {path}.",
            "other": "Saved {count} files to {path}.",
        }
    },
}

ES_CATALOG: dict[str, Any] = {
    "canvas": {"home": {"settings": "Ajustes"}},
    "settings": {
        "title": "Ajustes",
        "language_auto": "Auto",
        "large_file_value": "{size} MB",
    },
    "units": {"kib": "KiB"},
    "progress": {"percent": "{percent}"},
    "download": {
        "success_files": {
            "one": "Se guard\u00f3 {count} archivo en {path}.",
            "other": "Se guardaron {count} archivos en {path}.",
        }
    },
}


@pytest.fixture(scope="module")
def check_i18n() -> ModuleType:
    assert CHECK_SCRIPT.is_file(), f"missing validator script: {CHECK_SCRIPT}"
    spec = importlib.util.spec_from_file_location(
        "check_i18n_under_test", CHECK_SCRIPT
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _catalog(source: dict[str, Any]) -> dict[str, Any]:
    return json.loads(json.dumps(source))


def _write_catalog(root: Path, tag: str, payload: Any) -> Path:
    path = root / "i18n" / f"{tag}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(payload, str):
        path.write_text(payload, encoding="utf-8")
    else:
        text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        path.write_text(text, encoding="utf-8")
    return path


def _make_root(
    root: Path,
    *,
    en: Any = None,
    es: Any = None,
) -> Path:
    _write_catalog(root, "en", EN_CATALOG if en is None else en)
    _write_catalog(root, "es", ES_CATALOG if es is None else es)
    return root


def _checkers() -> dict[str, Any]:
    return {
        "glyph_checker": lambda ch, size: True,
        "width_measurer": lambda text, font="normal": len(text) * 10,
    }


def _validate(
    check_i18n: ModuleType,
    root: Path,
    *,
    langs: list[str] | None = None,
    **overrides: Any,
) -> list[str]:
    options = _checkers()
    options.update(overrides)
    selected = ["en", "es"] if langs is None else langs
    return check_i18n.validate(root, langs=selected, **options)


def test_clean_pair_passes(check_i18n: ModuleType, tmp_path: Path) -> None:
    root = _make_root(tmp_path)
    assert _validate(check_i18n, root) == []


def test_missing_key_fails(check_i18n: ModuleType, tmp_path: Path) -> None:
    es = _catalog(ES_CATALOG)
    del es["settings"]["title"]
    root = _make_root(tmp_path, es=es)
    failures = _validate(check_i18n, root)
    assert any(
        line.startswith("i18n/es.json: settings.title:") and "missing key" in line
        for line in failures
    ), failures


def test_extra_key_fails(check_i18n: ModuleType, tmp_path: Path) -> None:
    es = _catalog(ES_CATALOG)
    es["settings"]["unexpected"] = "Ajustes extra"
    root = _make_root(tmp_path, es=es)
    failures = _validate(check_i18n, root)
    assert any(
        line.startswith("i18n/es.json: settings.unexpected:") and "extra key" in line
        for line in failures
    ), failures


def test_wrong_placeholder_fails(check_i18n: ModuleType, tmp_path: Path) -> None:
    es = _catalog(ES_CATALOG)
    es["download"]["success_files"]["one"] = (
        "Se guard\u00f3 {total} archivo en {path}."
    )
    root = _make_root(tmp_path, es=es)
    failures = _validate(check_i18n, root)
    assert any(
        line.startswith("i18n/es.json: download.success_files.one:")
        and "placeholder mismatch" in line
        for line in failures
    ), failures


def test_empty_value_fails(check_i18n: ModuleType, tmp_path: Path) -> None:
    es = _catalog(ES_CATALOG)
    es["settings"]["title"] = "   "
    root = _make_root(tmp_path, es=es)
    failures = _validate(check_i18n, root)
    assert any(
        line.startswith("i18n/es.json: settings.title:") and "empty value" in line
        for line in failures
    ), failures


def test_forbidden_character_fails(check_i18n: ModuleType, tmp_path: Path) -> None:
    es = _catalog(ES_CATALOG)
    es["canvas"]["home"]["settings"] = "Ajustes" + chr(0x202F)
    root = _make_root(tmp_path, es=es)
    failures = _validate(check_i18n, root)
    assert any(
        line.startswith("i18n/es.json: canvas.home.settings:")
        and "forbidden character U+202F" in line
        for line in failures
    ), failures


def test_forbidden_control_character_fails(
    check_i18n: ModuleType, tmp_path: Path
) -> None:
    es = _catalog(ES_CATALOG)
    es["settings"]["title"] = "Ajustes" + chr(0x0A)
    root = _make_root(tmp_path, es=es)
    failures = _validate(check_i18n, root)
    assert any(
        line.startswith("i18n/es.json: settings.title:")
        and "control character U+000A" in line
        for line in failures
    ), failures


def test_emoji_fails(check_i18n: ModuleType, tmp_path: Path) -> None:
    es = _catalog(ES_CATALOG)
    es["settings"]["title"] = "Ajustes " + chr(0x1F600)
    root = _make_root(tmp_path, es=es)
    failures = _validate(check_i18n, root)
    assert any(
        line.startswith("i18n/es.json: settings.title:")
        and "emoji" in line
        and "U+1F600" in line
        for line in failures
    ), failures


def test_decomposed_accent_fails_nfc(check_i18n: ModuleType, tmp_path: Path) -> None:
    es = _catalog(ES_CATALOG)
    es["settings"]["title"] = "Ajust" + "e" + chr(0x0301) + "s"
    root = _make_root(tmp_path, es=es)
    failures = _validate(check_i18n, root)
    assert any(
        line.startswith("i18n/es.json: settings.title:") and "NFC" in line
        for line in failures
    ), failures


def test_orphan_plural_key_fails(check_i18n: ModuleType, tmp_path: Path) -> None:
    es = _catalog(ES_CATALOG)
    del es["download"]["success_files"]["other"]
    root_one = _make_root(tmp_path / "one", es=es)
    failures = _validate(check_i18n, root_one)
    assert any(
        line.startswith("i18n/es.json: download.success_files.one:")
        and "plural" in line
        and ".other" in line
        for line in failures
    ), failures

    es = _catalog(ES_CATALOG)
    del es["download"]["success_files"]["one"]
    root_other = _make_root(tmp_path / "other", es=es)
    failures = _validate(check_i18n, root_other)
    assert any(
        line.startswith("i18n/es.json: download.success_files.other:")
        and "plural" in line
        and ".one" in line
        for line in failures
    ), failures


def test_missing_glyph_at_one_size_fails(
    check_i18n: ModuleType, tmp_path: Path
) -> None:
    root = _make_root(tmp_path)
    failures = _validate(
        check_i18n,
        root,
        glyph_checker=lambda ch, size: not (ch == "\u00f3" and size == "small"),
    )
    assert any(
        line.startswith("i18n/es.json: download.success_files.one:")
        and "missing glyph" in line
        and "U+00F3" in line
        and "small" in line
        for line in failures
    ), failures


def test_identical_to_english_fails(check_i18n: ModuleType, tmp_path: Path) -> None:
    es = _catalog(ES_CATALOG)
    es["settings"]["title"] = "Settings"
    root = _make_root(tmp_path, es=es)
    failures = _validate(check_i18n, root)
    assert any(
        line.startswith("i18n/es.json: settings.title:")
        and "identical to English" in line
        for line in failures
    ), failures


def test_width_overflow_fails(check_i18n: ModuleType, tmp_path: Path) -> None:
    es = _catalog(ES_CATALOG)
    es["canvas"]["home"]["settings"] = "Configuraciones"
    root = _make_root(tmp_path, es=es)
    failures = _validate(check_i18n, root)
    assert any(
        line.startswith("i18n/es.json: canvas.home.settings:")
        and "width" in line
        and "150" in line
        and "123" in line
        for line in failures
    ), failures


def test_stray_brace_fails(check_i18n: ModuleType, tmp_path: Path) -> None:
    es = _catalog(ES_CATALOG)
    es["settings"]["title"] = "Ajustes {count"
    root = _make_root(tmp_path, es=es)
    failures = _validate(check_i18n, root)
    assert any(
        line.startswith("i18n/es.json: settings.title:")
        and "stray brace" in line
        for line in failures
    ), failures


def test_bom_and_invalid_utf8_fail(check_i18n: ModuleType, tmp_path: Path) -> None:
    root = _make_root(tmp_path / "bom")
    path = root / "i18n" / "es.json"
    path.write_bytes(b"\xef\xbb\xbf" + path.read_bytes())
    failures = _validate(check_i18n, root)
    assert any("BOM" in line for line in failures), failures

    root_bad = _make_root(tmp_path / "utf8")
    (root_bad / "i18n" / "es.json").write_bytes(
        b'{"settings": {"title": "\xff"}}'
    )
    failures = _validate(check_i18n, root_bad)
    assert any("invalid UTF-8" in line for line in failures), failures


def test_require_all_reports_missing_catalog(
    check_i18n: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _make_root(tmp_path)
    monkeypatch.setattr(check_i18n, "SUPPORTED_LANGUAGES", ("en", "es", "fr"))
    assert check_i18n.validate(root, **_checkers()) == []
    failures = check_i18n.validate(root, require_all=True, **_checkers())
    assert any(
        line.startswith("i18n/fr.json:") and "missing file" in line
        for line in failures
    ), failures


def test_cli_exit_codes_and_failure_lines(
    check_i18n: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _make_root(tmp_path)
    assert check_i18n.main(["--root", str(root), "--lang", "en", "--lang", "es"]) == 0
    assert capsys.readouterr().out == ""

    es = _catalog(ES_CATALOG)
    del es["settings"]["title"]
    root_bad = _make_root(tmp_path / "bad", es=es)
    assert check_i18n.main(["--root", str(root_bad), "--lang", "es"]) == 1
    output = capsys.readouterr().out
    lines = [line for line in output.splitlines() if line]
    assert lines
    assert any(
        line.startswith("i18n/es.json: settings.title:") and "missing key" in line
        for line in lines
    ), lines
