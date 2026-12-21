"""Tests for read-only BIOS requirement checks."""

from __future__ import annotations

import hashlib
import json
import os
import zipfile
from pathlib import Path

import pytest

from core.models import BiosStatus
from core.systems import load_systems
from tools import bios
from tools.bios import check_bios, load_bios_requirements


@pytest.fixture()
def systems():
    return load_systems()


def _manifest(entries: dict[str, list[dict]]) -> dict:
    return {"schema_version": 1, "source": "test", "systems": entries}


def _md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def _make_zip(path: Path, members: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    return path


def test_check_bios_not_required_system(tmp_path: Path, systems) -> None:
    result = check_bios("fbneo", systems, bios_root=tmp_path)
    assert isinstance(result, BiosStatus)
    assert result.system == "fbneo"
    assert result.bios_required is False
    assert result.ok is True
    assert result.missing == []


def test_load_bios_requirements_valid_and_invalid(tmp_path: Path) -> None:
    valid_path = tmp_path / "bios.json"
    valid_data = _manifest({"psx": [{"path": "scph5501.bin", "md5": "0" * 32}]})
    valid_path.write_text(json.dumps(valid_data), encoding="utf-8")
    loaded = load_bios_requirements(valid_path)
    assert loaded == valid_data
    assert loaded["schema_version"] == 1
    assert loaded["systems"]["psx"][0]["path"] == "scph5501.bin"

    bad_version = tmp_path / "bad-version.json"
    bad_version.write_text(json.dumps({"schema_version": 2, "systems": {}}), encoding="utf-8")
    with pytest.raises(ValueError):
        load_bios_requirements(bad_version)

    bad_systems = tmp_path / "bad-systems.json"
    bad_systems.write_text(json.dumps({"schema_version": 1, "systems": []}), encoding="utf-8")
    with pytest.raises(ValueError):
        load_bios_requirements(bad_systems)

    bad_entry = tmp_path / "bad-entry.json"
    bad_entry.write_text(
        json.dumps({"schema_version": 1, "systems": {"psx": [{"md5": "0" * 32}]}}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError):
        load_bios_requirements(bad_entry)

    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError):
        load_bios_requirements(bad_json)


def test_load_bios_requirements_default_manifest() -> None:
    default_path = Path(__file__).resolve().parent.parent / "data" / "bios_requirements.json"
    if not default_path.exists():
        pytest.skip("default BIOS manifest is not present")
    data = load_bios_requirements()
    assert data["schema_version"] == 1
    assert isinstance(data["systems"], dict)
    assert isinstance(data.get("source"), str) and data["source"]


def test_check_bios_present_and_missing(tmp_path: Path, systems) -> None:
    payload = b"bios payload"
    manifest = _manifest({"psx": [{"path": "scph5501.bin", "md5": _md5(payload)}]})
    root = tmp_path / "bios"
    root.mkdir()
    (root / "scph5501.bin").write_bytes(payload)
    result = check_bios("psx", systems, bios_root=root, requirements=manifest)
    assert isinstance(result, BiosStatus)
    assert result.bios_required is True
    assert result.ok is True
    assert result.required == ["scph5501.bin"]
    assert result.present == ["scph5501.bin"]
    assert result.missing == []
    assert result.warnings == []

    (root / "scph5501.bin").unlink()
    missing = check_bios("psx", systems, bios_root=root, requirements=manifest)
    assert missing.ok is False
    assert missing.required == ["scph5501.bin"]
    assert missing.present == []
    assert missing.missing == ["scph5501.bin"]

    empty = root / "scph5501.bin"
    empty.write_bytes(b"")
    zero = check_bios("psx", systems, bios_root=root, requirements=manifest)
    assert zero.ok is False
    assert zero.missing == ["scph5501.bin"]
    empty.unlink()
    empty.mkdir()
    directory_case = check_bios("psx", systems, bios_root=root, requirements=manifest)
    assert directory_case.ok is False
    assert directory_case.missing == ["scph5501.bin"]
    nonexistent_root = check_bios("psx", systems, bios_root=tmp_path / "missing-bios", requirements=manifest)
    assert nonexistent_root.ok is False
    assert nonexistent_root.missing == ["scph5501.bin"]


def test_check_bios_dreamcast_subfolder(tmp_path: Path, systems) -> None:
    payload = b"dreamcast boot"
    manifest = _manifest({"dreamcast": [{"path": "dc/dc_boot.bin", "md5": _md5(payload)}]})
    root = tmp_path / "bios"
    root.mkdir()
    (root / "dc_boot.bin").write_bytes(payload)
    wrong_place = check_bios("dreamcast", systems, bios_root=root, requirements=manifest)
    assert wrong_place.ok is False
    assert wrong_place.missing == ["dc/dc_boot.bin"]
    (root / "dc").mkdir()
    (root / "dc" / "dc_boot.bin").write_bytes(payload)
    result = check_bios("dreamcast", systems, bios_root=root, requirements=manifest)
    assert result.ok is True
    assert result.present == ["dc/dc_boot.bin"]
    assert result.missing == []


def test_check_bios_zip_member(tmp_path: Path, systems) -> None:
    member_data = b"neo geo bios member"
    manifest = _manifest(
        {"neogeo": [{"path": "neogeo.zip", "member": "sp-s2.sp1", "md5": _md5(member_data)}]}
    )
    root = tmp_path / "bios"
    root.mkdir()
    _make_zip(root / "neogeo.zip", {"sp-s2.sp1": member_data})
    result = check_bios("neogeo", systems, bios_root=root, requirements=manifest)
    assert result.ok is True
    assert result.present == ["neogeo.zip"]
    assert result.missing == []
    assert result.warnings == []

    root2 = tmp_path / "bios-missing-member"
    root2.mkdir()
    _make_zip(root2 / "neogeo.zip", {"other.bin": member_data})
    missing = check_bios("neogeo", systems, bios_root=root2, requirements=manifest)
    assert missing.ok is False
    assert missing.missing == ["neogeo.zip"]

    root3 = tmp_path / "bios-corrupt"
    root3.mkdir()
    (root3 / "neogeo.zip").write_bytes(b"not a zip archive")
    corrupt = check_bios("neogeo", systems, bios_root=root3, requirements=manifest)
    assert corrupt.ok is False
    assert corrupt.missing == ["neogeo.zip"]

    root4 = tmp_path / "bios-nested-member"
    root4.mkdir()
    _make_zip(root4 / "neogeo.zip", {"roms/sp-s2.sp1": member_data})
    nested_manifest = _manifest(
        {"neogeo": [{"path": "neogeo.zip", "member": "roms/sp-s2.sp1", "md5": _md5(member_data)}]}
    )
    nested = check_bios("neogeo", systems, bios_root=root4, requirements=nested_manifest)
    assert nested.ok is True
    assert nested.present == ["neogeo.zip"]

    root5 = tmp_path / "bios-unsafe-member"
    root5.mkdir()
    _make_zip(root5 / "neogeo.zip", {"sp-s2.sp1": member_data})
    unsafe_manifest = _manifest(
        {"neogeo": [{"path": "neogeo.zip", "member": "../sp-s2.sp1"}]}
    )
    unsafe = check_bios("neogeo", systems, bios_root=root5, requirements=unsafe_manifest)
    assert unsafe.ok is False
    assert unsafe.missing == ["neogeo.zip"]
    assert any(warning.startswith("unsafe_member:") for warning in unsafe.warnings)


def test_check_bios_md5_mismatch_is_warning_not_missing(tmp_path: Path, systems) -> None:
    manifest = _manifest({"psx": [{"path": "scph1001.bin", "md5": "0" * 32}]})
    root = tmp_path / "bios"
    root.mkdir()
    (root / "scph1001.bin").write_bytes(b"wrong content")
    result = check_bios("psx", systems, bios_root=root, requirements=manifest)
    assert result.ok is True
    assert result.present == ["scph1001.bin"]
    assert result.missing == []
    assert any(warning.startswith("md5_mismatch:") for warning in result.warnings)

    member_manifest = _manifest(
        {"neogeo": [{"path": "neogeo.zip", "member": "sp-s2.sp1", "md5": "f" * 32}]}
    )
    _make_zip(root / "neogeo.zip", {"sp-s2.sp1": b"member data"})
    member_result = check_bios("neogeo", systems, bios_root=root, requirements=member_manifest)
    assert member_result.ok is True
    assert member_result.present == ["neogeo.zip"]
    assert any(warning.startswith("md5_mismatch:") for warning in member_result.warnings)


def test_check_bios_readme_absent_is_not_error(tmp_path: Path, systems) -> None:
    payload = b"playstation bios"
    manifest = _manifest({"psx": [{"path": "scph1001.bin", "md5": _md5(payload)}]})
    root = tmp_path / "bios"
    root.mkdir()
    assert not (root / "readme.txt").exists()
    (root / "scph1001.bin").write_bytes(payload)
    result = check_bios("psx", systems, bios_root=root, requirements=manifest)
    assert result.ok is True
    assert result.warnings == []
    assert result.missing == []


def test_check_bios_unsafe_manifest_paths_never_escape(tmp_path: Path, systems) -> None:
    root = tmp_path / "bios"
    root.mkdir()
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"outside secret")
    (root / "good.bin").write_bytes(b"good")
    manifest = _manifest(
        {
            "psx": [
                {"path": "../outside.bin"},
                {"path": str(outside)},
                {"path": "C:\\Windows\\bios.bin"},
                {"path": "dc\\..\\evil.bin"},
                {"path": ""},
                {"path": "dir:stream.bin"},
                {"path": "good.bin"},
                {"path": "dc/./bad.bin"},
            ]
        }
    )
    result = check_bios("psx", systems, bios_root=root, requirements=manifest)
    assert result.ok is False
    assert "good.bin" in result.present
    assert "good.bin" in result.required
    for bad in ("../outside.bin", str(outside), "C:\\Windows\\bios.bin", "dc\\..\\evil.bin", "", "dir:stream.bin", "dc/./bad.bin"):
        assert bad in result.missing
        assert bad not in result.present
    assert any(warning.startswith("unsafe_requirement:") for warning in result.warnings)
    try:
        link = root / "link.bin"
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        link = None
    if link is not None:
        link_manifest = _manifest({"psx": [{"path": "link.bin"}]})
        linked = check_bios("psx", systems, bios_root=root, requirements=link_manifest)
        assert linked.ok is False
        assert linked.missing == ["link.bin"]
        assert any(warning.startswith("path_escape:") for warning in linked.warnings)


def test_check_bios_never_raises_on_edge_cases(tmp_path: Path, systems, monkeypatch) -> None:
    unknown_system = check_bios("unknown_system_xyz", systems, bios_root=tmp_path)
    assert isinstance(unknown_system, BiosStatus)
    assert unknown_system.ok is True
    assert unknown_system.bios_required is False

    not_a_dir = tmp_path / "not_a_dir"
    not_a_dir.write_bytes(b"file")
    manifest = _manifest({"psx": [{"path": "scph5501.bin"}]})
    weird_root = check_bios("psx", systems, bios_root=not_a_dir, requirements=manifest)
    assert isinstance(weird_root, BiosStatus)
    assert weird_root.ok is False

    malformed_entries = check_bios(
        "psx",
        systems,
        bios_root=tmp_path,
        requirements={"systems": {"psx": "not-a-list"}},
    )
    assert isinstance(malformed_entries, BiosStatus)
    assert malformed_entries.ok is True
    assert "no_requirements" in malformed_entries.warnings

    mixed_entries = check_bios(
        "psx",
        systems,
        bios_root=tmp_path,
        requirements={"systems": {"psx": [123, {"path": "missing.bin"}]}},
    )
    assert isinstance(mixed_entries, BiosStatus)
    assert mixed_entries.ok is False
    assert any("invalid_requirement_entry" in warning for warning in mixed_entries.warnings)

    def exploding_loader(*_args, **_kwargs):
        raise RuntimeError("simulated manifest failure")

    monkeypatch.setattr(bios, "load_bios_requirements", exploding_loader)
    failed = check_bios("psx", systems, bios_root=tmp_path)
    assert isinstance(failed, BiosStatus)
    assert failed.ok is True
    assert "bios_check_error" in failed.warnings


def test_check_bios_default_manifest_for_dreamcast(tmp_path: Path, systems) -> None:
    default_path = Path(__file__).resolve().parent.parent / "data" / "bios_requirements.json"
    if not default_path.exists():
        pytest.skip("default BIOS manifest is not present")
    root = tmp_path / "bios"
    root.mkdir()
    (root / "dc").mkdir()
    (root / "dc" / "dc_boot.bin").write_bytes(b"fake boot")
    (root / "dc" / "dc_flash.bin").write_bytes(b"fake flash")
    result = check_bios("dreamcast", systems, bios_root=root)
    assert result.bios_required is True
    assert result.ok is True
    assert set(result.present) == {"dc/dc_boot.bin", "dc/dc_flash.bin"}
    assert result.missing == []
    assert any(warning.startswith("md5_mismatch:") for warning in result.warnings)
