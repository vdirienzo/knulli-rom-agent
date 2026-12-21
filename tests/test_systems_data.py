"""Tests for data/systems.json, data/bios_requirements.json and core.systems."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from core.systems import (
    SystemInfo,
    SystemsDataError,
    default_systems_path,
    load_systems,
    normalize_system_name,
)


PROJECT_ROOT = Path(__file__).resolve().parent.parent
SYSTEMS_PATH = PROJECT_ROOT / "data" / "systems.json"
BIOS_PATH = PROJECT_ROOT / "data" / "bios_requirements.json"
FIXTURE_PATH = PROJECT_ROOT / "tests" / "fixtures" / "knulli_systems.txt"

REQUIRED_SYSTEMS = ("psx", "psp", "dreamcast", "fbneo", "mame", "neogeo", "segacd", "ports")
ARCADE_SYSTEMS = frozenset({"fbneo", "mame", "neogeo"})
PLACEHOLDER_SYSTEMS = frozenset({"amiga", "msx"})

EXPECTED_EXTENSIONS = {
    "psx": ["cue", "img", "mdf", "pbp", "toc", "cbn", "m3u", "ccd", "chd", "iso"],
    "psp": ["iso", "cso", "pbp", "chd"],
    "dreamcast": ["cdi", "cue", "gdi", "chd", "m3u"],
    "fbneo": ["zip", "7z"],
    "mame": ["zip", "7z"],
    # KNULLI lists .7z before .zip for neogeo; extension order follows the cfg.
    "neogeo": ["7z", "zip"],
    "ports": ["sh", "squashfs"],
}


def read_raw_systems() -> dict[str, Any]:
    return json.loads(SYSTEMS_PATH.read_text(encoding="utf-8"))


def read_raw_bios() -> dict[str, Any]:
    return json.loads(BIOS_PATH.read_text(encoding="utf-8"))


def write_json(path: Path, payload: Any) -> Path:
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def test_systems_document_structure_and_fixture_order() -> None:
    raw = read_raw_systems()
    assert raw["schema_version"] == 1
    assert set(raw) == {"schema_version", "systems"}
    entries = raw["systems"]
    assert isinstance(entries, list)
    assert len(entries) == 185

    fixture_names = [
        line.strip()
        for line in FIXTURE_PATH.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    assert len(fixture_names) == 185
    assert fixture_names == [entry["name"] for entry in entries]
    assert len(set(fixture_names)) == 185
    assert fixture_names[0] == "3do"
    assert fixture_names[-1] == "zxspectrum"


def test_load_systems_preserves_order_and_types() -> None:
    systems = load_systems(SYSTEMS_PATH)
    assert isinstance(systems, dict)
    assert len(systems) == 185
    names = list(systems)
    fixture_names = FIXTURE_PATH.read_text(encoding="utf-8").splitlines()
    assert names == fixture_names
    for name, info in systems.items():
        assert isinstance(info, SystemInfo)
        assert info.name == name
        for field in (
            "aliases",
            "extensions",
            "container_extensions",
            "playlist_extensions",
            "disc_descriptor_extensions",
            "companion_extensions",
        ):
            value = getattr(info, field)
            assert isinstance(value, list)
        for field in ("keep_packed", "downloadable", "disc_support", "bios_required"):
            assert isinstance(getattr(info, field), bool)
        assert info.bios_system is None or isinstance(info.bios_system, str)


def test_required_systems_and_no_megacd_system() -> None:
    systems = load_systems(SYSTEMS_PATH)
    for name in REQUIRED_SYSTEMS:
        assert name in systems
    assert "megacd" not in systems
    assert "neocd" not in systems
    assert "neogeocd" in systems
    assert "saturn" in systems


def test_verified_extension_lists() -> None:
    systems = load_systems(SYSTEMS_PATH)
    for name, expected in EXPECTED_EXTENSIONS.items():
        assert systems[name].extensions == expected, name

    segacd_extensions = systems["segacd"].extensions
    for extension in ("cue", "iso", "chd", "m3u"):
        assert extension in segacd_extensions
    assert systems["segacd"].playlist_extensions == ["m3u"]
    assert "cue" in systems["segacd"].disc_descriptor_extensions

    assert systems["fbneo"].container_extensions == ["zip", "7z"]
    assert systems["mame"].container_extensions == ["zip", "7z"]
    assert systems["neogeo"].container_extensions == ["7z", "zip"]
    assert systems["ports"].container_extensions == []


def test_every_system_has_aliases_and_normalized_extensions() -> None:
    systems = load_systems(SYSTEMS_PATH)
    for name, info in systems.items():
        assert info.aliases, name
        assert name in info.aliases, name
        assert len(info.aliases) == len({alias.casefold() for alias in info.aliases}), name
        for alias in info.aliases:
            assert isinstance(alias, str) and alias
            assert alias == alias.strip()
            assert "  " not in alias
            assert not any(ord(ch) < 32 or ord(ch) == 127 for ch in alias)

        for field in (
            "extensions",
            "container_extensions",
            "playlist_extensions",
            "disc_descriptor_extensions",
            "companion_extensions",
        ):
            values = getattr(info, field)
            assert len(values) == len(set(values)), (name, field)
            for extension in values:
                assert extension == extension.lower(), (name, field, extension)
                assert not extension.startswith("."), (name, field, extension)
                assert re.fullmatch(r"[a-z0-9][a-z0-9_+-]*", extension), (
                    name,
                    field,
                    extension,
                )
        if name not in PLACEHOLDER_SYSTEMS:
            assert info.extensions, name


def test_derived_extension_fields_and_conversions_are_coherent() -> None:
    systems = load_systems(SYSTEMS_PATH)
    for name, info in systems.items():
        assert info.container_extensions == [
            ext for ext in info.extensions if ext in {"zip", "7z"}
        ], name
        assert info.playlist_extensions == [
            ext for ext in info.extensions if ext == "m3u"
        ], name
        assert info.disc_descriptor_extensions == [
            ext for ext in info.extensions if ext in {"cue", "ccd", "chd", "pbp", "gdi"}
        ], name
        expected_companions = [
            ext for ext in info.extensions if ext in {"bin", "img", "sub", "raw"}
        ]
        if info.disc_descriptor_extensions:
            for companion in ("bin", "img", "sub", "raw"):
                if companion not in expected_companions:
                    expected_companions.append(companion)
        assert info.companion_extensions == expected_companions, name
        assert set(info.companion_extensions) <= {"bin", "img", "sub", "raw"}
        if info.disc_descriptor_extensions:
            assert set(info.companion_extensions) == {"bin", "img", "sub", "raw"}

    # Companion files are preserved even when KNULLI does not list them as a
    # standalone ROM extension.
    assert set(systems["segacd"].companion_extensions) == {"bin", "img", "sub", "raw"}
    assert set(systems["psx"].companion_extensions) == {"bin", "img", "sub", "raw"}
    assert set(systems["dreamcast"].companion_extensions) == {"bin", "img", "sub", "raw"}
    assert set(systems["saturn"].companion_extensions) == {"bin", "img", "sub", "raw"}
    assert "bin" in systems["megadrive"].companion_extensions


def test_downloadable_keep_packed_disc_support_and_bios_flags() -> None:
    systems = load_systems(SYSTEMS_PATH)
    raw_bios = read_raw_bios()
    bios_keys = set(raw_bios["systems"])

    for name, info in systems.items():
        assert info.downloadable is (name != "ports"), name
        assert info.keep_packed is (name in ARCADE_SYSTEMS), name
        if info.keep_packed:
            assert info.container_extensions
            assert set(info.extensions) <= {"zip", "7z"}
            assert info.downloadable is True
        assert info.disc_support is (
            bool(info.disc_descriptor_extensions)
            or bool(set(info.extensions) & {"iso", "chd", "cdi"})
        ), name
        assert info.bios_required is (name in bios_keys), name
        if info.bios_required:
            assert info.bios_system == name
            assert info.bios_system in systems
        else:
            assert info.bios_system is None

    for name in ("psx", "psp", "dreamcast", "segacd", "saturn"):
        assert systems[name].disc_support is True, name
    assert systems["ports"].downloadable is False
    for name in ("fbneo", "mame", "neogeo"):
        assert systems[name].keep_packed is True
        assert systems[name].downloadable is True
    for name in ("psx", "segacd", "saturn", "dreamcast", "neogeo", "neogeocd"):
        assert systems[name].bios_required is True, name
    for name in ("amiga500", "amiga1200", "amigacd32", "amigacdtv", "msx", "msx1", "msx2"):
        assert systems[name].bios_required is True, name
    for name in ("psp", "segacd", "ports", "snes", "megadrive"):
        assert name in systems
    assert systems["psp"].bios_required is False


def test_alias_resolution_including_spanish_names() -> None:
    systems = load_systems(SYSTEMS_PATH)
    assert normalize_system_name("segacd", systems) == "segacd"
    assert normalize_system_name("megacd", systems) == "segacd"
    assert normalize_system_name("Mega CD", systems) == "segacd"
    assert normalize_system_name("Mega-CD", systems) == "segacd"
    assert normalize_system_name("Sega CD", systems) == "segacd"
    assert normalize_system_name("MEGA CD", systems) == "segacd"
    assert normalize_system_name("  mega   cd  ", systems) == "segacd"
    assert normalize_system_name("megacd", systems) != "megacd"

    assert normalize_system_name("Mega Drive", systems) == "megadrive"
    assert normalize_system_name("Genesis", systems) == "megadrive"
    assert normalize_system_name("Sega Genesis", systems) == "megadrive"
    assert normalize_system_name("Super Nintendo", systems) == "snes"
    assert normalize_system_name("SNES", systems) == "snes"
    assert normalize_system_name("Super Famicom", systems) == "snes"
    assert normalize_system_name("PlayStation", systems) == "psx"
    assert normalize_system_name("PS1", systems) == "psx"
    assert normalize_system_name("PSX", systems) == "psx"
    assert normalize_system_name("Nintendo Entertainment System", systems) == "nes"
    assert normalize_system_name("NES", systems) == "nes"
    assert normalize_system_name("Famicom", systems) == "nes"
    assert normalize_system_name("Game Boy Advance", systems) == "gba"
    assert normalize_system_name("GBA", systems) == "gba"
    assert normalize_system_name("Dreamcast", systems) == "dreamcast"
    assert normalize_system_name("Neo Geo", systems) == "neogeo"

    # Accent folding and mixed case work for aliases and canonical names.
    assert normalize_system_name("Pokemon Mini", systems) == "pokemini"
    assert normalize_system_name("Sam Coupe", systems) == "samcoupe"
    assert normalize_system_name("snes-msu1", systems) == "snes-msu1"
    assert normalize_system_name("MSX2+", systems) == "msx2+"

    assert normalize_system_name("", systems) is None
    assert normalize_system_name("   ", systems) is None
    assert normalize_system_name("not a real system", systems) is None
    assert normalize_system_name("megacd_extra", systems) is None
    assert normalize_system_name(None, systems) is None  # type: ignore[arg-type]


def test_bios_requirements_manifest_is_safe_and_coherent() -> None:
    raw = read_raw_bios()
    assert raw["schema_version"] == 1
    assert set(raw) == {"schema_version", "source", "systems"}
    assert isinstance(raw["source"], str) and "/userdata/bios/readme.txt" in raw["source"]

    systems = load_systems(SYSTEMS_PATH)
    bios_systems = raw["systems"]
    assert isinstance(bios_systems, dict) and bios_systems
    required_by_systems = {info.name for info in systems.values() if info.bios_required}
    assert set(bios_systems) == required_by_systems
    for name in ("psx", "segacd", "saturn", "dreamcast", "neogeo", "neogeocd"):
        assert name in bios_systems
    assert "psp" not in bios_systems
    for key in bios_systems:
        assert key in systems

    md5_re = re.compile(r"^[0-9a-f]{32}$")
    member_re = re.compile(r"^[^/\\\x00-\x1f\x7f]+$")
    seen_system_paths: dict[str, set[str]] = {}
    for system_name, requirements in bios_systems.items():
        assert isinstance(requirements, list) and requirements, system_name
        seen_system_paths[system_name] = set()
        for requirement in requirements:
            assert isinstance(requirement, dict), system_name
            assert set(requirement) <= {"path", "member", "md5"}, system_name
            path = requirement.get("path")
            assert isinstance(path, str) and path, (system_name, requirement)
            assert not path.startswith("/"), (system_name, path)
            assert "\\" not in path, (system_name, path)
            assert not path.startswith("."), (system_name, path)
            assert not path.endswith("/"), (system_name, path)
            parts = path.split("/")
            assert all(part not in {"", ".", ".."} for part in parts), (system_name, path)
            assert all(
                not any(ord(ch) < 32 or ord(ch) == 127 for ch in part)
                for part in parts
            ), (system_name, path)
            assert path not in seen_system_paths[system_name], (system_name, path)
            seen_system_paths[system_name].add(path)
            if "member" in requirement:
                member = requirement["member"]
                assert isinstance(member, str) and member, (system_name, path)
                assert member_re.fullmatch(member), (system_name, path, member)
                assert member not in {".", ".."}, (system_name, path, member)
            if "md5" in requirement:
                md5 = requirement["md5"]
                assert isinstance(md5, str) and md5_re.fullmatch(md5), (
                    system_name,
                    path,
                    md5,
                )

    psx_paths = seen_system_paths["psx"]
    for filename in ("scph5500.bin", "scph5501.bin", "scph5502.bin"):
        assert filename in psx_paths
    assert seen_system_paths["segacd"] == {
        "bios_CD_E.bin",
        "bios_CD_U.bin",
        "bios_CD_J.bin",
    }
    assert seen_system_paths["dreamcast"] == {
        "dc/dc_boot.bin",
        "dc/dc_flash.bin",
    }
    assert "saturn_bios.bin" in seen_system_paths["saturn"]
    assert "neogeo.zip" in seen_system_paths["neogeo"]
    assert seen_system_paths["neogeocd"]
    assert all(path.startswith("neocd/") for path in seen_system_paths["neogeocd"])
    assert any(path.startswith("amiga/") for path in seen_system_paths["amiga500"])
    assert any(path.startswith("amiga/") for path in seen_system_paths["amiga1200"])
    assert any(path.startswith("amiga/") for path in seen_system_paths["amigacd32"])
    assert any(path.startswith("amiga/") for path in seen_system_paths["amigacdtv"])
    assert any(path.startswith("openmsx/") for path in seen_system_paths["msx2+"])
    assert any(path.startswith("openmsx/") for path in seen_system_paths["msxturbor"])


def test_default_load_uses_project_root_from_any_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    assert default_systems_path() == SYSTEMS_PATH
    systems = load_systems()
    assert len(systems) == 185
    assert "segacd" in systems


def test_default_load_honors_core_project_root_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import core

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    raw = read_raw_systems()
    raw["systems"] = raw["systems"][:1]
    write_json(data_dir / "systems.json", raw)
    monkeypatch.setattr(core, "PROJECT_ROOT", tmp_path, raising=False)
    systems = load_systems()
    assert list(systems) == ["3do"]


def test_load_systems_reads_file_fresh_each_call(tmp_path: Path) -> None:
    raw = read_raw_systems()
    target = tmp_path / "systems.json"
    first = write_json(target, raw)
    assert len(load_systems(first)) == 185
    raw["systems"] = raw["systems"][:2]
    first = write_json(target, raw)
    loaded = load_systems(first)
    assert list(loaded) == ["3do", "abuse"]


def minimal_document() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "systems": [
            {
                "name": "demo",
                "aliases": ["Demo"],
                "extensions": ["cue", "bin", "zip", "m3u"],
                "container_extensions": ["zip"],
                "playlist_extensions": ["m3u"],
                "disc_descriptor_extensions": ["cue"],
                "companion_extensions": ["bin", "img", "sub", "raw"],
                "keep_packed": False,
                "downloadable": True,
                "disc_support": True,
                "bios_required": False,
                "bios_system": None,
            }
        ],
    }


def test_minimal_valid_document_loads(tmp_path: Path) -> None:
    systems = load_systems(write_json(tmp_path / "systems.json", minimal_document()))
    assert list(systems) == ["demo"]
    info = systems["demo"]
    assert info.aliases == ["Demo"]
    assert info.extensions == ["cue", "bin", "zip", "m3u"]
    assert info.container_extensions == ["zip"]
    assert info.playlist_extensions == ["m3u"]
    assert info.disc_descriptor_extensions == ["cue"]
    assert info.companion_extensions == ["bin", "img", "sub", "raw"]
    assert info.disc_support is True
    assert info.bios_required is False and info.bios_system is None


def test_missing_file_and_invalid_json_raise_systems_data_error(tmp_path: Path) -> None:
    with pytest.raises(SystemsDataError):
        load_systems(tmp_path / "missing.json")
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not json", encoding="utf-8")
    with pytest.raises(SystemsDataError):
        load_systems(bad_json)
    not_object = write_json(tmp_path / "list.json", [])
    with pytest.raises(SystemsDataError):
        load_systems(not_object)


def _mutate(callback) -> dict[str, Any]:
    document = minimal_document()
    callback(document)
    return document


@pytest.mark.parametrize(
    "mutator",
    [
        lambda d: d.update(schema_version=2),
        lambda d: d.update(schema_version=True),
        lambda d: d.update(schema_version="1"),
        lambda d: d.update(extra=1),
        lambda d: d.update(systems=[]),
        lambda d: d.update(systems={}),
        lambda d: d["systems"][0].update(name="BadName"),
        lambda d: d["systems"][0].update(name="../evil"),
        lambda d: d["systems"][0].update(name="with space"),
        lambda d: d["systems"][0].update(aliases=[]),
        lambda d: d["systems"][0].update(aliases=["Demo", "demo"]),
        lambda d: d["systems"][0].update(aliases=[""]),
        lambda d: d["systems"][0].update(aliases=[" leading"]),
        lambda d: d["systems"][0].update(aliases=["Bad\x07Alias"]),
        lambda d: d["systems"][0].update(aliases="Demo"),
        lambda d: d["systems"][0].update(extensions=[".cue", "bin", "zip", "m3u"]),
        lambda d: d["systems"][0].update(extensions=["CUE", "bin", "zip", "m3u"]),
        lambda d: d["systems"][0].update(extensions=["cue", "cue", "bin", "zip", "m3u"]),
        lambda d: d["systems"][0].update(extensions=["cue", "b ad"]),
        lambda d: d["systems"][0].update(container_extensions=["7z"]),
        lambda d: d["systems"][0].update(playlist_extensions=[]),
        lambda d: d["systems"][0].update(disc_descriptor_extensions=[]),
        lambda d: d["systems"][0].update(companion_extensions=["bin"]),
        lambda d: d["systems"][0].update(companion_extensions=["bin", "img", "sub", "raw", "exe"]),
        lambda d: d["systems"][0].update(keep_packed=1),
        lambda d: d["systems"][0].update(downloadable="yes"),
        lambda d: d["systems"][0].update(disc_support=False),
        lambda d: d["systems"][0].update(bios_required=True),
        lambda d: d["systems"][0].update(bios_required="no"),
        lambda d: d["systems"][0].update(bios_system="demo"),
        lambda d: d["systems"][0].update(bios_required=True, bios_system="unknown"),
        lambda d: d["systems"][0].update(bios_required=True, bios_system="Bad Name"),
        lambda d: d["systems"][0].update(keep_packed=True),
        lambda d: d["systems"][0].update(unknown_field=1),
        lambda d: d["systems"][0].pop("extensions"),
        lambda d: d["systems"].append(dict(d["systems"][0])),
        lambda d: d["systems"].append("not an object"),
    ],
)
def test_invalid_schema_raises_systems_data_error(
    tmp_path: Path, mutator
) -> None:
    document = _mutate(mutator)
    target = write_json(tmp_path / "systems.json", document)
    with pytest.raises(SystemsDataError):
        load_systems(target)


def test_error_messages_are_clear_english(tmp_path: Path) -> None:
    document = minimal_document()
    document["schema_version"] = 99
    with pytest.raises(SystemsDataError) as excinfo:
        load_systems(write_json(tmp_path / "schema.json", document))
    assert "schema_version" in str(excinfo.value)

    document = minimal_document()
    document["systems"][0]["aliases"] = ["Demo", "demo"]
    with pytest.raises(SystemsDataError) as excinfo:
        load_systems(write_json(tmp_path / "alias.json", document))
    assert "duplicate alias" in str(excinfo.value).lower()

    document = minimal_document()
    document["systems"][0]["bios_required"] = True
    with pytest.raises(SystemsDataError) as excinfo:
        load_systems(write_json(tmp_path / "bios.json", document))
    assert "bios_system" in str(excinfo.value)


def test_second_system_with_bios_pointer_must_exist(tmp_path: Path) -> None:
    document = minimal_document()
    document["systems"][0].update(bios_required=True, bios_system="demo")
    systems = load_systems(write_json(tmp_path / "ok.json", document))
    assert systems["demo"].bios_system == "demo"
    document["systems"][0].update(bios_system="other")
    with pytest.raises(SystemsDataError):
        load_systems(write_json(tmp_path / "bad.json", document))
