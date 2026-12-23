"""Tests for the catalog validator in scripts/check_i18n.py."""

from __future__ import annotations

import importlib.util
import json
import shutil
import struct
import zlib
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest


REPO_ROOT = Path(__file__).resolve().parent.parent
CHECK_SCRIPT = REPO_ROOT / "scripts" / "check_i18n.py"
FONT_SOURCE = REPO_ROOT / "data" / "ui_font.bin"
_FONT_MAGIC = b"KRF2"
_FONT_HEADER = struct.Struct("<HHHHI")
_GLYPH_HEADER = struct.Struct("<IHhhHHH")

EN_CATALOG: dict[str, Any] = {
    "canvas": {"home": {"settings": "Settings"}},
    "settings": {
        "title": "Settings",
        "language": "Language",
        "language_auto": "Auto",
        "large_file_value": "{size} MB",
    },
    "hints": {"settings_move": "Move"},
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
        "language": "Idioma",
        "language_auto": "Auto",
        "large_file_value": "{size} MB",
    },
    "hints": {"settings_move": "Mover"},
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


def _install_real_font(root: Path) -> Path:
    target = root / "data" / "ui_font.bin"
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(FONT_SOURCE, target)
    return target


def _rewrite_font_container(
    source: Path,
    target: Path,
    *,
    remove_glyph: tuple[str, int] | None = None,
    override_advance: tuple[str, int] | None = None,
) -> None:
    data = source.read_bytes()
    assert data[:4] == _FONT_MAGIC
    payload = zlib.decompress(data[4:])
    position = 1
    face_count = payload[0]
    headers: list[tuple[str, int, int, int, int, int]] = []
    for _ in range(face_count):
        name_len = payload[position]
        position += 1
        name = payload[position : position + name_len].decode("utf-8")
        position += name_len
        px, ascent, line_height, glyph_count, glyph_offset = (
            _FONT_HEADER.unpack_from(payload, position)
        )
        position += _FONT_HEADER.size
        headers.append(
            (name, px, ascent, line_height, glyph_count, glyph_offset)
        )

    faces: list[tuple[str, int, int, int, list[bytes]]] = []
    for name, px, ascent, line_height, glyph_count, glyph_offset in headers:
        position = glyph_offset
        records: list[bytes] = []
        for _ in range(glyph_count):
            (
                codepoint,
                advance,
                xoff,
                yoff,
                width,
                height,
                pixel_count,
            ) = _GLYPH_HEADER.unpack_from(payload, position)
            pixel_start = position + _GLYPH_HEADER.size
            pixel_end = pixel_start + pixel_count * 3
            pixels = payload[pixel_start:pixel_end]
            position = pixel_end
            if remove_glyph == (name, codepoint):
                continue
            if override_advance is not None and name == override_advance[0]:
                advance = override_advance[1]
            header = _GLYPH_HEADER.pack(
                codepoint,
                advance,
                xoff,
                yoff,
                width,
                height,
                pixel_count,
            )
            records.append(header + pixels)
        faces.append((name, px, ascent, line_height, records))

    header_size = 1 + sum(
        1 + len(name.encode("utf-8")) + _FONT_HEADER.size
        for name, _px, _ascent, _line_height, _records in faces
    )
    offsets: list[int] = []
    offset = header_size
    for _name, _px, _ascent, _line_height, records in faces:
        offsets.append(offset)
        offset += sum(len(record) for record in records)
    output = bytearray([len(faces)])
    for (name, px, ascent, line_height, records), glyph_offset in zip(
        faces, offsets
    ):
        encoded_name = name.encode("utf-8")
        output.append(len(encoded_name))
        output.extend(encoded_name)
        output.extend(
            _FONT_HEADER.pack(
                px,
                ascent,
                line_height,
                len(records),
                glyph_offset,
            )
        )
    for _name, _px, _ascent, _line_height, records in faces:
        for record in records:
            output.extend(record)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(_FONT_MAGIC + zlib.compress(bytes(output), 9))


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


def test_identical_to_english_allowed_for_m3_shared_keys(
    check_i18n: ModuleType, tmp_path: Path
) -> None:
    en = _catalog(EN_CATALOG)
    es = _catalog(ES_CATALOG)
    for catalog in (en, es):
        catalog["settings"]["idle_minutes"] = "{minutes} min"
        catalog["diagnostics"] = {
            "status": {"ok": "OK"},
            "check": {"network": "Internet Archive"},
            "detail": {
                "ok": "OK",
                "language": "{language} ({source})",
                "battery": "{percent}% {status}",
            },
        }
    root = _make_root(tmp_path, en=en, es=es)
    assert _validate(check_i18n, root) == []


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


def test_settings_label_width_overflow_fails(
    check_i18n: ModuleType, tmp_path: Path
) -> None:
    es = _catalog(ES_CATALOG)
    es["settings"]["language"] = "A" * 31
    root = _make_root(tmp_path, es=es)
    failures = _validate(check_i18n, root)
    assert any(
        line.startswith("i18n/es.json: settings.language:")
        and "width 310 px exceeds budget 300 px" in line
        for line in failures
    ), failures


def test_settings_hint_width_overflow_fails(
    check_i18n: ModuleType, tmp_path: Path
) -> None:
    es = _catalog(ES_CATALOG)
    es["hints"]["settings_move"] = "A" * 62
    root = _make_root(tmp_path, es=es)
    failures = _validate(check_i18n, root)
    assert any(
        line.startswith("i18n/es.json: hints.settings_move:")
        and "width 620 px exceeds budget 612 px" in line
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


def test_supported_languages_fallback_when_file_absent(
    check_i18n: ModuleType, tmp_path: Path
) -> None:
    root = _make_root(tmp_path)
    failures = check_i18n.validate(root, require_all=True, **_checkers())
    for tag in ("fr", "de", "it", "pt-BR"):
        assert any(
            line.startswith(f"i18n/{tag}.json:")
            and "missing file" in line
            for line in failures
        ), (tag, failures)


def test_supported_languages_read_from_root(
    check_i18n: ModuleType, tmp_path: Path
) -> None:
    root = _make_root(tmp_path)
    (root / "i18n" / "languages.json").write_text(
        json.dumps(
            {"en": "English", "es": "Espa\u00f1ol", "fr": "Fran\u00e7ais"},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    assert check_i18n.validate(root, **_checkers()) == []
    failures = check_i18n.validate(root, require_all=True, **_checkers())
    assert any(
        line.startswith("i18n/fr.json:") and "missing file" in line
        for line in failures
    ), failures
    assert not any("i18n/de.json" in line for line in failures), failures


def test_duplicate_json_key_reports_dotted_path(
    check_i18n: ModuleType, tmp_path: Path
) -> None:
    root = _make_root(tmp_path)
    path = root / "i18n" / "es.json"
    text = path.read_text(encoding="utf-8")
    marker = '"title": "Ajustes",'
    assert marker in text
    path.write_text(
        text.replace(marker, marker + '\n    "title": "Ajustes 2",', 1),
        encoding="utf-8",
    )
    failures = _validate(check_i18n, root)
    assert any(
        line.startswith("i18n/es.json: settings.title:")
        and "duplicate JSON key" in line
        for line in failures
    ), failures


def test_root_redirects_default_glyph_checker(
    check_i18n: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = _make_root(tmp_path)
    _rewrite_font_container(
        FONT_SOURCE,
        root / "data" / "ui_font.bin",
        remove_glyph=("small", 0x00F3),
    )
    code = check_i18n.main(
        ["--root", str(root), "--lang", "en", "--lang", "es"]
    )
    assert code == 1
    lines = [line for line in capsys.readouterr().out.splitlines() if line]
    assert any(
        line.startswith("i18n/es.json: download.success_files.one:")
        and "missing glyph U+00F3" in line
        and "small" in line
        for line in lines
    ), lines


def test_root_redirects_default_width_measurer(
    check_i18n: ModuleType, tmp_path: Path
) -> None:
    root = _make_root(tmp_path)
    _rewrite_font_container(
        FONT_SOURCE,
        root / "data" / "ui_font.bin",
        override_advance=("normal", 100),
    )
    failures = check_i18n.validate(root, langs=["en", "es"])
    assert any(
        line.startswith("i18n/es.json: canvas.home.settings:")
        and "exceeds budget 123" in line
        for line in failures
    ), failures


def test_real_font_missing_glyph_fails_default_checker(
    check_i18n: ModuleType, tmp_path: Path
) -> None:
    root = _make_root(tmp_path)
    es = _catalog(ES_CATALOG)
    es["settings"]["title"] = "Ajustes " + chr(0x2020)
    _write_catalog(root, "es", es)
    _install_real_font(root)
    failures = check_i18n.validate(root, langs=["en", "es"])
    assert any(
        line.startswith("i18n/es.json: settings.title:")
        and "missing glyph U+2020" in line
        and "small, normal, bold, title, huge" in line
        for line in failures
    ), failures


def test_cli_exit_codes_and_failure_lines(
    check_i18n: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _make_root(tmp_path)
    _install_real_font(root)
    assert check_i18n.main(["--root", str(root), "--lang", "en", "--lang", "es"]) == 0
    assert capsys.readouterr().out == ""

    es = _catalog(ES_CATALOG)
    del es["settings"]["title"]
    root_bad = _make_root(tmp_path / "bad", es=es)
    _install_real_font(root_bad)
    assert check_i18n.main(["--root", str(root_bad), "--lang", "es"]) == 1
    output = capsys.readouterr().out
    lines = [line for line in output.splitlines() if line]
    assert lines
    assert any(
        line.startswith("i18n/es.json: settings.title:") and "missing key" in line
        for line in lines
    ), lines
