"""Tests for archive extraction, limits, disc grouping, m3u and cleanup."""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path

import pytest

from core.models import ExtractLimits
from core.systems import load_systems
from tools.archive import (
    ArchiveError,
    ArchiveTooLarge,
    ArchiveUnsupported,
    UnsafeArchive,
    cleanup_staging_dirs,
    disc_base_name,
    estimate_extract_bytes,
    extract_archive,
    find_seven_zip,
    group_disc_sets,
    write_m3u,
)
from tools.filesystem import DestinationExistsError, UnsafePathError


@pytest.fixture()
def systems():
    return load_systems()


def _write_zip(path: Path, files: dict[str, bytes], *, compression: int = zipfile.ZIP_STORED) -> Path:
    with zipfile.ZipFile(path, "w", compression=compression) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return path


def _patch_zip_flags(path: Path, *, flags: int | None = None, method: int | None = None) -> Path:
    data = bytearray(path.read_bytes())
    if flags is not None:
        index = 0
        while True:
            index = data.find(b"PK\x03\x04", index)
            if index < 0:
                break
            value = int.from_bytes(data[index + 6:index + 8], "little") | flags
            data[index + 6:index + 8] = value.to_bytes(2, "little")
            index += 4
        index = 0
        while True:
            index = data.find(b"PK\x01\x02", index)
            if index < 0:
                break
            value = int.from_bytes(data[index + 8:index + 10], "little") | flags
            data[index + 8:index + 10] = value.to_bytes(2, "little")
            index += 4
    if method is not None:
        index = 0
        while True:
            index = data.find(b"PK\x03\x04", index)
            if index < 0:
                break
            data[index + 8:index + 10] = int(method).to_bytes(2, "little")
            index += 4
        index = 0
        while True:
            index = data.find(b"PK\x01\x02", index)
            if index < 0:
                break
            data[index + 10:index + 12] = int(method).to_bytes(2, "little")
            index += 4
    path.write_bytes(bytes(data))
    return path


def _staging_dirs(dest: Path) -> list[Path]:
    if not dest.exists():
        return []
    return [item for item in dest.iterdir() if item.name.startswith(".knulli-staging-")]


def _seven_listing(files: dict[str, bytes], packed: dict[str, int] | None = None) -> str:
    lines = [
        "7-Zip fake listing",
        "",
        "Path = archive.7z",
        "Type = 7z",
        "Physical Size = 12",
        "Headers Size = 0",
        "",
    ]
    for name, data in files.items():
        size = len(data)
        packed_size = packed[name] if packed and name in packed else (max(1, size // 2) if size else 0)
        lines.extend(
            [
                f"Path = {name}",
                f"Size = {size}",
                f"Packed Size = {packed_size}",
                "Attributes = A",
                "Encrypted = -",
                "",
            ]
        )
    return "\n".join(lines)


def _make_fake_7z(
    directory: Path,
    name: str = "7zr",
    *,
    files: dict[str, bytes] | None = None,
    listing: str | None = None,
    sleep: float = 0.0,
    handle_term: bool = False,
    extra_files: dict[str, bytes] | None = None,
    oversize: dict[str, int] | None = None,
) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    files = files or {}
    extra_files = extra_files or {}
    oversize = oversize or {}
    if listing is None:
        listing = _seven_listing(files)
    encoded_files = {key: base64.b64encode(value).decode("ascii") for key, value in files.items()}
    encoded_extra = {key: base64.b64encode(value).decode("ascii") for key, value in extra_files.items()}
    script = (
        f"#!{sys.executable}\n"
        "import base64, json, os, signal, sys, time\n"
        f"LISTING = {listing!r}\n"
        f"FILES = {encoded_files!r}\n"
        f"EXTRA_FILES = {encoded_extra!r}\n"
        f"SLEEP = {sleep!r}\n"
        f"HANDLE_TERM = {handle_term!r}\n"
        f"OVERSIZE = {oversize!r}\n"
        "args = sys.argv[1:]\n"
        "log_path = os.environ.get('FAKE_7Z_LOG')\n"
        "if log_path:\n"
        "    with open(log_path, 'a', encoding='utf-8') as fh:\n"
        "        fh.write(json.dumps({'argv': args, 'cwd': os.getcwd(), 'lc_all': os.environ.get('LC_ALL')}) + '\\n')\n"
        "if HANDLE_TERM:\n"
        "    def _term(signum, frame):\n"
        "        marker = os.environ.get('FAKE_7Z_TERM')\n"
        "        if marker:\n"
        "            with open(marker, 'a', encoding='utf-8') as fh:\n"
        "                fh.write('SIGTERM')\n"
        "        sys.exit(3)\n"
        "    signal.signal(signal.SIGTERM, _term)\n"
        "if args and args[0] == 'l':\n"
        "    sys.stdout.write(LISTING)\n"
        "    sys.exit(0)\n"
        "if args and args[0] == 'x':\n"
        "    if SLEEP:\n"
        "        start = os.environ.get('FAKE_7Z_START')\n"
        "        if start:\n"
        "            with open(start, 'w', encoding='utf-8') as fh:\n"
        "                fh.write(str(os.getpid()))\n"
        "        time.sleep(SLEEP)\n"
        "    out = None\n"
        "    for arg in args:\n"
        "        if arg.startswith('-o'):\n"
        "            out = arg[2:]\n"
        "    if not out:\n"
        "        sys.exit(2)\n"
        "    for rel, encoded in FILES.items():\n"
        "        dest = os.path.join(out, rel)\n"
        "        os.makedirs(os.path.dirname(dest), exist_ok=True)\n"
        "        with open(dest, 'wb') as fh:\n"
        "            fh.write(base64.b64decode(encoded))\n"
        "    for rel, encoded in EXTRA_FILES.items():\n"
        "        dest = os.path.join(out, rel)\n"
        "        os.makedirs(os.path.dirname(dest), exist_ok=True)\n"
        "        with open(dest, 'wb') as fh:\n"
        "            fh.write(base64.b64decode(encoded))\n"
        "    for rel, size in OVERSIZE.items():\n"
        "        dest = os.path.join(out, rel)\n"
        "        os.makedirs(os.path.dirname(dest), exist_ok=True)\n"
        "        with open(dest, 'wb') as fh:\n"
        "            fh.write(b'X' * size)\n"
        "    sys.exit(0)\n"
        "sys.exit(2)\n"
    )
    binary = directory / name
    binary.write_text(script, encoding="utf-8")
    binary.chmod(0o755)
    return binary


def _read_fake_log(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


@pytest.mark.parametrize(
    "entry",
    [
        "../evil.cue",
        "game/../../evil.cue",
        "/tmp/evil.cue",
        "\\evil.cue",
        "dir\\evil.cue",
        "bad\x01name.cue",
        "Game/./evil.cue",
    ],
)
def test_zip_rejects_unsafe_entries(tmp_path: Path, systems, entry: str) -> None:
    src = _write_zip(tmp_path / "bad.zip", {entry: b"payload"})
    dest = tmp_path / "dest"
    with pytest.raises(UnsafeArchive):
        extract_archive(src, dest, "psx", systems, limits=ExtractLimits())
    assert _staging_dirs(dest) == []
    assert not (tmp_path / "evil.cue").exists()
    assert not (tmp_path / "dest").joinpath("evil.cue").exists()
    with pytest.raises(UnsafeArchive):
        estimate_extract_bytes(src, "psx", systems, limits=ExtractLimits())


def test_zip_rejects_symlink_encrypted_and_unknown_method(tmp_path: Path, systems) -> None:
    symlink_zip = tmp_path / "symlink.zip"
    with zipfile.ZipFile(symlink_zip, "w") as archive:
        info = zipfile.ZipInfo("link.cue")
        info.external_attr = (0o120777 << 16)
        archive.writestr(info, "/etc/passwd")
    dest = tmp_path / "dest"
    with pytest.raises(UnsafeArchive):
        extract_archive(symlink_zip, dest, "psx", systems, limits=ExtractLimits())
    assert _staging_dirs(dest) == []

    encrypted = _patch_zip_flags(_write_zip(tmp_path / "encrypted.zip", {"game.cue": b"data"}), flags=0x1)
    with pytest.raises(UnsafeArchive):
        extract_archive(encrypted, dest, "psx", systems, limits=ExtractLimits())
    assert _staging_dirs(dest) == []

    unknown_method = _patch_zip_flags(_write_zip(tmp_path / "method.zip", {"game.cue": b"data"}), method=99)
    with pytest.raises(ArchiveError):
        extract_archive(unknown_method, dest, "psx", systems, limits=ExtractLimits())
    with pytest.raises(ArchiveError):
        estimate_extract_bytes(unknown_method, "psx", systems, limits=ExtractLimits())
    assert _staging_dirs(dest) == []


def test_zip_limits_entries_size_total_and_ratio(tmp_path: Path, systems) -> None:
    dest = tmp_path / "dest"
    many = _write_zip(
        tmp_path / "many.zip",
        {"a.cue": b"a", "b.cue": b"b", "c.cue": b"c"},
    )
    with pytest.raises(ArchiveTooLarge):
        extract_archive(many, dest, "psx", systems, limits=ExtractLimits(max_entries=2))
    assert _staging_dirs(dest) == []

    big = _write_zip(tmp_path / "big.zip", {"game.cue": b"x" * 100})
    with pytest.raises(ArchiveTooLarge):
        extract_archive(big, dest, "psx", systems, limits=ExtractLimits(max_file_bytes=50))
    assert _staging_dirs(dest) == []

    total = _write_zip(tmp_path / "total.zip", {"a.cue": b"a" * 30, "b.cue": b"b" * 30})
    with pytest.raises(ArchiveTooLarge):
        extract_archive(total, dest, "psx", systems, limits=ExtractLimits(max_total_bytes=50))
    assert _staging_dirs(dest) == []

    bomb = _write_zip(tmp_path / "bomb.zip", {"game.cue": b"A" * 10000}, compression=zipfile.ZIP_DEFLATED)
    with zipfile.ZipFile(bomb) as archive:
        info = archive.infolist()[0]
        assert info.compress_size > 0
        assert info.file_size / info.compress_size > 10
    with pytest.raises(ArchiveTooLarge):
        extract_archive(bomb, dest, "psx", systems, limits=ExtractLimits(max_ratio=10))
    assert _staging_dirs(dest) == []


def test_extract_zip_flattens_single_root_and_keeps_only_compatible(tmp_path: Path, systems) -> None:
    src = tmp_path / "game.zip"
    with zipfile.ZipFile(src, "w", compression=zipfile.ZIP_STORED) as archive:
        archive.writestr("Game (USA)/", b"")
        archive.writestr("Game (USA)/game.cue", b'FILE "game.bin" BINARY\n')
        archive.writestr("Game (USA)/game.bin", b"\x00" * 32)
        archive.writestr("Game (USA)/readme.txt", b"notes")
        archive.writestr("Game (USA)/cover.jpg", b"jpeg")
    dest = tmp_path / "dest"
    result = extract_archive(src, dest, "psx", systems, limits=ExtractLimits())
    assert result.kind == "game_dir"
    assert result.primary == "game.cue"
    assert result.files == ["game.bin", "game.cue"]
    assert result.total_bytes == len(b'FILE "game.bin" BINARY\n') + 32
    staging = Path(result.staging_dir)
    assert staging.parent == dest
    assert sorted(p.name for p in staging.iterdir()) == ["game.bin", "game.cue"]
    assert (staging / "game.cue").read_bytes() == b'FILE "game.bin" BINARY\n'
    assert (staging / "game.bin").read_bytes() == b"\x00" * 32
    assert not (staging / "readme.txt").exists()
    assert not (staging / "cover.jpg").exists()


def test_extract_zip_rejects_nested_container_only(tmp_path: Path, systems) -> None:
    inner = _write_zip(tmp_path / "inner.zip", {"game.sfc": b"payload"})
    src = _write_zip(
        tmp_path / "outer.zip",
        {"nested.zip": inner.read_bytes(), "readme.txt": b"notes"},
    )
    with pytest.raises(ArchiveUnsupported, match="no compatible files"):
        extract_archive(src, tmp_path / "dest", "snes", systems, limits=ExtractLimits())
    with pytest.raises(ArchiveUnsupported, match="no compatible files"):
        estimate_extract_bytes(src, "snes", systems, limits=ExtractLimits())
    assert _staging_dirs(tmp_path / "dest") == []


def test_extract_zip_ignores_nested_container_when_valid_rom_present(
    tmp_path: Path, systems
) -> None:
    inner = _write_zip(tmp_path / "inner.zip", {"other.sfc": b"other"})
    src = _write_zip(
        tmp_path / "game.zip",
        {
            "Nested.zip": inner.read_bytes(),
            "Game (USA).sfc": b"rom-data",
            "readme.txt": b"notes",
        },
    )
    dest = tmp_path / "dest"
    result = extract_archive(src, dest, "snes", systems, limits=ExtractLimits())
    assert result.kind == "single"
    assert result.files == ["Game (USA).sfc"]
    assert result.primary == "Game (USA).sfc"
    staging = Path(result.staging_dir)
    assert sorted(p.name for p in staging.iterdir()) == ["Game (USA).sfc"]


def test_extract_zip_does_not_flatten_when_top_level_file_breaks_root(tmp_path: Path, systems) -> None:
    src = _write_zip(
        tmp_path / "mixed.zip",
        {
            "Game (USA)/game.cue": b'FILE "game.bin" BINARY\n',
            "Game (USA)/game.bin": b"\x01" * 16,
            "readme.txt": b"top level",
        },
    )
    dest = tmp_path / "dest"
    result = extract_archive(src, dest, "psx", systems, limits=ExtractLimits())
    assert result.kind == "game_dir"
    assert result.primary == "Game (USA)/game.cue"
    assert result.files == ["Game (USA)/game.bin", "Game (USA)/game.cue"]
    staging = Path(result.staging_dir)
    assert (staging / "Game (USA)" / "game.cue").exists()
    assert (staging / "Game (USA)" / "game.bin").exists()
    assert not (staging / "readme.txt").exists()
    assert not (staging / "game.cue").exists()


def test_extract_zip_descriptor_reference_and_gdi_tracks(tmp_path: Path, systems) -> None:
    cue_src = _write_zip(
        tmp_path / "cue.zip",
        {
            "Game (USA).cue": b'FILE "Game (USA) (Track 1).bin" BINARY\n  TRACK 01 MODE2/2352\n    INDEX 01 00:00:00\n',
            "Game (USA) (Track 1).bin": b"\x02" * 48,
        },
    )
    dest = tmp_path / "dest"
    result = extract_archive(cue_src, dest, "psx", systems, limits=ExtractLimits())
    assert result.kind == "game_dir"
    assert result.primary == "Game (USA).cue"
    assert result.files == ["Game (USA) (Track 1).bin", "Game (USA).cue"]

    gdi_src = _write_zip(
        tmp_path / "gdi.zip",
        {
            "Sonic.gdi": b"1 0 4 2352 track01.bin 0\n2 450 0 2352 track02.raw 0\n",
            "track01.bin": b"\x03" * 24,
            "track02.raw": b"\x04" * 12,
            "unused.txt": b"noise",
        },
        compression=zipfile.ZIP_STORED,
    )
    dest2 = tmp_path / "dest2"
    result2 = extract_archive(gdi_src, dest2, "dreamcast", systems, limits=ExtractLimits())
    assert result2.kind == "game_dir"
    assert result2.primary == "Sonic.gdi"
    assert result2.files == ["Sonic.gdi", "track01.bin", "track02.raw"]


def test_extract_zip_multidisc_disc_set_and_numeric_primary(tmp_path: Path, systems) -> None:
    files: dict[str, bytes] = {}
    for number in (1, 2, 10):
        files[f"Game (Disc {number}).cue"] = f'FILE "Game (Disc {number}).bin" BINARY\n'.encode("ascii")
        files[f"Game (Disc {number}).bin"] = bytes([number]) * 16
    src = _write_zip(tmp_path / "multi.zip", files)
    dest = tmp_path / "dest"
    result = extract_archive(src, dest, "psx", systems, limits=ExtractLimits())
    assert result.kind == "disc_set"
    assert result.primary == "Game (Disc 1).cue"
    assert len(result.files) == 6
    assert "Game (Disc 1).cue" in result.files
    assert "Game (Disc 10).cue" in result.files
    assert any(warning.startswith("disc_gap:Game") for warning in result.warnings)
    staging = Path(result.staging_dir)
    assert sorted(p.name for p in staging.iterdir()) == sorted(result.files)

    two_ten = _write_zip(
        tmp_path / "two-ten.zip",
        {
            "Game (Disc 10).cue": b'FILE "Game (Disc 10).bin" BINARY\n',
            "Game (Disc 10).bin": b"ten",
            "Game (Disc 2).cue": b'FILE "Game (Disc 2).bin" BINARY\n',
            "Game (Disc 2).bin": b"two",
        },
    )
    result2 = extract_archive(two_ten, tmp_path / "dest2", "psx", systems, limits=ExtractLimits())
    assert result2.kind == "disc_set"
    assert result2.primary == "Game (Disc 2).cue"


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("Game (Disc 1).cue", "Game"),
        ("Game (Disk 2 of 3).chd", "Game"),
        ("Game (CD1).bin", "Game"),
        ("Game ( Disc 10 ).cue", "Game"),
        ("Game [Disc 2].iso", "Game"),
        ("Game (Disc 1) (USA).cue", "Game (USA)"),
        ("Game - Disc 1.cue", "Game"),
        ("Game (USA).cue", None),
        ("Discworld (USA).cue", None),
        ("ABCD1.cue", None),
        ("game.cue", None),
    ],
)
def test_disc_base_name(filename: str, expected: str | None) -> None:
    assert disc_base_name(filename) == expected


def test_group_disc_sets_numeric_order_variants_and_gaps() -> None:
    paths = [
        Path("Game (Disc 10).cue"),
        Path("Other (Disc 1).cue"),
        Path("Game (CD 2).cue"),
        Path("Game (Disk 1 of 3).cue"),
        Path("Untagged.cue"),
        Path("Game (Disc 5).cue"),
    ]
    groups = group_disc_sets(paths)
    assert [group.base_name for group in groups] == ["Game", "Other"]
    game = groups[0]
    assert [disc.name for disc in game.discs] == [
        "Game (Disk 1 of 3).cue",
        "Game (CD 2).cue",
        "Game (Disc 5).cue",
        "Game (Disc 10).cue",
    ]
    assert game.gaps == [3, 4, 6, 7, 8, 9]
    other = groups[1]
    assert [disc.name for disc in other.discs] == ["Other (Disc 1).cue"]
    assert other.gaps == []


def test_keep_packed_returns_single_without_extraction(tmp_path: Path, systems) -> None:
    src = _write_zip(tmp_path / "game.zip", {"game.rom": b"payload"})
    dest = tmp_path / "dest"
    result = extract_archive(src, dest, "fbneo", systems, limits=ExtractLimits())
    assert result.kind == "single"
    assert result.primary == "game.zip"
    assert result.files == ["game.zip"]
    assert result.total_bytes == src.stat().st_size
    assert src.exists()
    assert not dest.exists()
    assert estimate_extract_bytes(src, "fbneo", systems, limits=ExtractLimits()) == 0
    estimate_extract_bytes(src, "mame", systems, limits=ExtractLimits()) == 0


def test_rar_and_invalid_archives_rejected(tmp_path: Path, systems) -> None:
    rar = tmp_path / "game.rar"
    rar.write_bytes(b"Rar! dummy")
    for system in ("psx", "fbneo"):
        with pytest.raises(ArchiveUnsupported):
            estimate_extract_bytes(rar, system, systems, limits=ExtractLimits())
        with pytest.raises(ArchiveUnsupported):
            extract_archive(rar, tmp_path / "dest", system, systems, limits=ExtractLimits())
    bad_zip = tmp_path / "bad.zip"
    bad_zip.write_bytes(b"not a zip at all")
    with pytest.raises(ArchiveError):
        extract_archive(bad_zip, tmp_path / "dest2", "psx", systems, limits=ExtractLimits())
    bad_7z = tmp_path / "bad.7z"
    bad_7z.write_bytes(b"not a 7z archive")
    with pytest.raises(ArchiveError):
        extract_archive(bad_7z, tmp_path / "dest3", "psx", systems, limits=ExtractLimits())
    assert _staging_dirs(tmp_path / "dest") == []
    assert _staging_dirs(tmp_path / "dest2") == []
    assert _staging_dirs(tmp_path / "dest3") == []


def test_estimate_extract_bytes_zip_only_reads_central_directory(tmp_path: Path, systems) -> None:
    src = _write_zip(
        tmp_path / "game.zip",
        {
            "Game/game.cue": b'FILE "game.bin" BINARY\n',
            "Game/game.bin": b"\x00" * 50,
            "Game/readme.txt": b"long readme" * 100,
            "other.iso": b"\x01" * 70,
        },
        compression=zipfile.ZIP_DEFLATED,
    )
    before = sorted(p.name for p in tmp_path.iterdir())
    estimate = estimate_extract_bytes(src, "psx", systems, limits=ExtractLimits())
    assert estimate == len(b'FILE "game.bin" BINARY\n') + 50
    assert sorted(p.name for p in tmp_path.iterdir()) == before
    assert not (tmp_path / "dest").exists()


def test_fake_7z_estimate_extract_records_args_and_cwd(tmp_path: Path, systems, monkeypatch) -> None:
    bin_dir = tmp_path / "bin"
    files = {
        "game.cue": b'FILE "game.bin" BINARY\n',
        "game.bin": b"\x05" * 80,
    }
    fake = _make_fake_7z(bin_dir, "7zr", files=files)
    log_path = tmp_path / "7z.log"
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("FAKE_7Z_LOG", str(log_path))
    src = tmp_path / "game.7z"
    src.write_bytes(b"7z\xbc\xaf\x27\x1c" + b"dummy")
    dest = tmp_path / "dest"
    assert find_seven_zip() == str(fake.resolve())
    assert estimate_extract_bytes(src, "psx", systems, limits=ExtractLimits()) == len(files["game.cue"]) + 80
    log = _read_fake_log(log_path)
    assert len(log) == 1
    assert log[0]["argv"][0] == "l"
    assert "-slt" in log[0]["argv"]
    assert Path(log[0]["cwd"]).resolve() == bin_dir.resolve()
    assert log[0]["lc_all"] == "C"
    assert not dest.exists()
    result = extract_archive(src, dest, "psx", systems, limits=ExtractLimits())
    assert result.kind == "game_dir"
    assert result.primary == "game.cue"
    assert result.files == ["game.bin", "game.cue"]
    assert result.total_bytes == len(files["game.cue"]) + 80
    log = _read_fake_log(log_path)
    assert len(log) == 3
    assert log[1]["argv"][0] == "l"
    extract_call = log[2]
    assert extract_call["argv"][0] == "x"
    assert "-y" in extract_call["argv"]
    assert "-bd" in extract_call["argv"]
    assert any(arg.startswith("-o") for arg in extract_call["argv"])
    assert Path(extract_call["cwd"]).resolve() == bin_dir.resolve()
    assert extract_call["lc_all"] == "C"
    staging = Path(result.staging_dir)
    for rel in result.files:
        assert (staging.joinpath(*rel.split("/"))).lstat().st_size <= len(files[rel])


def test_fake_7z_fallback_uses_7z_and_its_own_directory(tmp_path: Path, systems, monkeypatch) -> None:
    bin_dir = tmp_path / "only7z"
    files = {"game.bin": b"\x06" * 20}
    fake = _make_fake_7z(bin_dir, "7z", files=files)
    log_path = tmp_path / "7z-fallback.log"
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("FAKE_7Z_LOG", str(log_path))
    assert find_seven_zip() == str(fake.resolve())
    src = tmp_path / "game.7z"
    src.write_bytes(b"7z\xbc\xaf\x27\x1c" + b"dummy")
    assert estimate_extract_bytes(src, "psx", systems, limits=ExtractLimits()) == 20
    log = _read_fake_log(log_path)
    assert len(log) == 1
    assert Path(log[0]["cwd"]).resolve() == bin_dir.resolve()
    assert Path(log[0]["cwd"]).resolve() != Path("/usr/bin")


def test_7z_runner_seam_receives_listing_args(tmp_path: Path, systems, monkeypatch) -> None:
    bin_dir = tmp_path / "bin"
    fake = _make_fake_7z(bin_dir, "7zr", files={"game.bin": b"\x07" * 10})
    monkeypatch.setenv("PATH", str(bin_dir))
    calls: list[dict] = []

    class FakeRunner:
        def run(self, args, **kwargs):
            calls.append({"args": args, **kwargs})
            return subprocess.CompletedProcess(args, 0, stdout=_seven_listing({"game.bin": b"\x07" * 10}), stderr="")

    src = tmp_path / "game.7z"
    src.write_bytes(b"7z\xbc\xaf\x27\x1c" + b"dummy")
    estimate = estimate_extract_bytes(src, "psx", systems, limits=ExtractLimits(), runner=FakeRunner())
    assert estimate == 10
    assert len(calls) == 1
    args = calls[0]["args"]
    assert args[0] == str(fake.resolve())
    assert args[1:3] == ["l", "-slt"]
    assert args[3] == str(src)
    assert Path(calls[0]["cwd"]).resolve() == bin_dir.resolve()
    assert calls[0]["env"]["LC_ALL"] == "C"
    assert calls[0]["shell"] is False


def test_7z_missing_extractor_and_large_archive_rejected(tmp_path: Path, systems, monkeypatch) -> None:
    empty_bin = tmp_path / "emptybin"
    empty_bin.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))
    assert find_seven_zip() is None
    src = tmp_path / "game.7z"
    src.write_bytes(b"7z\xbc\xaf\x27\x1c" + b"dummy")
    with pytest.raises(ArchiveUnsupported):
        estimate_extract_bytes(src, "psx", systems, limits=ExtractLimits())
    dest = tmp_path / "dest"
    with pytest.raises(ArchiveUnsupported):
        extract_archive(src, dest, "psx", systems, limits=ExtractLimits())
    assert _staging_dirs(dest) == []

    bin_dir = tmp_path / "bin"
    _make_fake_7z(bin_dir, "7zr", files={"game.bin": b"\x08" * 10})
    log_path = tmp_path / "big.log"
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("FAKE_7Z_LOG", str(log_path))
    big = tmp_path / "big.7z"
    big.write_bytes(b"7z\xbc\xaf\x27\x1c" + b"X" * (1024 * 1024 + 16))
    limits = ExtractLimits(max_7z_mb=1)
    with pytest.raises(ArchiveTooLarge):
        estimate_extract_bytes(big, "psx", systems, limits=limits)
    dest2 = tmp_path / "dest2"
    with pytest.raises(ArchiveTooLarge):
        extract_archive(big, dest2, "psx", systems, limits=limits)
    assert _staging_dirs(dest2) == []
    assert _read_fake_log(log_path) == []


def test_7z_extracted_size_and_unlisted_file_are_rejected(tmp_path: Path, systems, monkeypatch) -> None:
    bin_dir = tmp_path / "bin"
    files = {"game.cue": b"\x09" * 100}
    listing = _seven_listing(files, packed={"game.cue": 50})
    # Claim 50 bytes in the listing while the extractor writes 100 bytes.
    listing = listing.replace("Size = 100", "Size = 50")
    fake = _make_fake_7z(bin_dir, "7zr", files=files, listing=listing)
    monkeypatch.setenv("PATH", str(bin_dir))
    src = tmp_path / "game.7z"
    src.write_bytes(b"7z\xbc\xaf\x27\x1c" + b"dummy")
    dest = tmp_path / "dest"
    with pytest.raises(ArchiveTooLarge):
        extract_archive(src, dest, "psx", systems, limits=ExtractLimits())
    assert _staging_dirs(dest) == []

    bin_dir2 = tmp_path / "bin2"
    _make_fake_7z(bin_dir2, "7zr", files={"game.cue": b"\x09" * 10}, extra_files={"extra.cue": b"extra"})
    monkeypatch.setenv("PATH", str(bin_dir2))
    dest2 = tmp_path / "dest2"
    with pytest.raises(UnsafeArchive):
        extract_archive(src, dest2, "psx", systems, limits=ExtractLimits())
    assert _staging_dirs(dest2) == []

    bin_dir3 = tmp_path / "bin3"
    symlink_listing = (
        "Path = archive.7z\nType = 7z\n\n"
        "Path = link.cue\nSize = 10\nPacked Size = 10\nAttributes = l\nSymbolic Link = /etc/passwd\n"
    )
    _make_fake_7z(bin_dir3, "7zr", files={"link.cue": b"x" * 10}, listing=symlink_listing)
    monkeypatch.setenv("PATH", str(bin_dir3))
    log_path = tmp_path / "symlink.log"
    monkeypatch.setenv("FAKE_7Z_LOG", str(log_path))
    with pytest.raises(UnsafeArchive):
        estimate_extract_bytes(src, "psx", systems, limits=ExtractLimits())
    with pytest.raises(UnsafeArchive):
        extract_archive(src, tmp_path / "dest3", "psx", systems, limits=ExtractLimits())
    log = _read_fake_log(log_path)
    assert all(entry["argv"][0] == "l" for entry in log)


def test_7z_cancellation_terminates_subprocess_and_removes_staging(tmp_path: Path, systems, monkeypatch) -> None:
    bin_dir = tmp_path / "bin"
    files = {"game.cue": b'FILE "game.bin" BINARY\n', "game.bin": b"\x0a" * 40}
    _make_fake_7z(bin_dir, "7zr", files=files, sleep=10.0, handle_term=True)
    log_path = tmp_path / "cancel.log"
    start_path = tmp_path / "started.txt"
    term_path = tmp_path / "term.txt"
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("FAKE_7Z_LOG", str(log_path))
    monkeypatch.setenv("FAKE_7Z_START", str(start_path))
    monkeypatch.setenv("FAKE_7Z_TERM", str(term_path))
    src = tmp_path / "game.7z"
    src.write_bytes(b"7z\xbc\xaf\x27\x1c" + b"dummy")
    dest = tmp_path / "dest"
    cancel = threading.Event()
    outcome: dict[str, BaseException] = {}

    def worker() -> None:
        try:
            extract_archive(src, dest, "psx", systems, limits=ExtractLimits(), cancel=cancel)
        except BaseException as exc:
            outcome["error"] = exc

    thread = threading.Thread(target=worker)
    thread.start()
    deadline = time.time() + 4.0
    while not start_path.exists() and time.time() < deadline:
        time.sleep(0.01)
    assert start_path.exists(), "fake 7z extractor never started"
    cancel.set()
    thread.join(timeout=5.0)
    assert not thread.is_alive()
    assert "error" in outcome
    assert isinstance(outcome["error"], Exception)
    assert "cancel" in str(outcome["error"]).lower() or outcome["error"].__class__.__name__ == "OperationCancelled"
    assert term_path.exists()
    assert "SIGTERM" in term_path.read_text(encoding="utf-8")
    assert _staging_dirs(dest) == []
    log = _read_fake_log(log_path)
    assert [entry["argv"][0] for entry in log] == ["l", "x"]


def test_write_m3u_relative_posix_lf_no_bom_and_numeric_order(tmp_path: Path) -> None:
    system_dir = tmp_path / "roms" / "psx"
    system_dir.mkdir(parents=True)
    names = [
        "Game (Disc 10).cue",
        "Game (Disc 2).bin",
        "Game (Disc 2).img",
        "Game (Disc 2).sub",
        "Game (Disc 2).raw",
        "Game (Disc 2).cue",
        "notes.txt",
    ]
    for name in names:
        (system_dir / name).write_bytes(b"data")
    paths = [system_dir / name for name in reversed(names)]
    target = write_m3u(system_dir, "Game", paths)
    assert target == system_dir.resolve() / "Game.m3u"
    content = target.read_bytes()
    assert not content.startswith(b"\xef\xbb\xbf")
    assert b"\r" not in content
    assert content.decode("utf-8") == "Game (Disc 2).cue\nGame (Disc 10).cue\n"
    assert sorted(p.name for p in system_dir.iterdir()) == sorted(names + ["Game.m3u"])

    nested_a = system_dir / "Game (Disc 2)" / "Game (Disc 2).cue"
    nested_b = system_dir / "Game (Disc 10)" / "Game (Disc 10).cue"
    nested_a.parent.mkdir()
    nested_b.parent.mkdir()
    nested_a.write_bytes(b"cue")
    nested_b.write_bytes(b"cue")
    target2 = write_m3u(
        system_dir,
        "Nested",
        [nested_b.relative_to(system_dir).as_posix(), nested_a.relative_to(system_dir).as_posix()],
    )
    assert target2.read_text(encoding="utf-8") == (
        "Game (Disc 2)/Game (Disc 2).cue\nGame (Disc 10)/Game (Disc 10).cue\n"
    )


def test_write_m3u_does_not_overwrite_case_insensitive_and_overwrite_flag(tmp_path: Path) -> None:
    system_dir = tmp_path / "roms" / "psx"
    system_dir.mkdir(parents=True)
    disc = system_dir / "Game (Disc 1).cue"
    disc.write_bytes(b"cue")
    existing = system_dir / "game.M3U"
    existing.write_bytes(b"existing\n")
    with pytest.raises(DestinationExistsError):
        write_m3u(system_dir, "Game", [disc])
    assert existing.read_bytes() == b"existing\n"
    assert not (system_dir / "Game.m3u").exists()
    existing.unlink()
    exact = system_dir / "Game.m3u"
    exact.write_bytes(b"old\n")
    with pytest.raises(DestinationExistsError):
        write_m3u(system_dir, "Game", [disc])
    assert exact.read_bytes() == b"old\n"
    result = write_m3u(system_dir, "Game", [disc], overwrite=True)
    assert result == system_dir.resolve() / "Game.m3u"
    assert result.read_text(encoding="utf-8") == "Game (Disc 1).cue\n"
    assert sorted(p.name for p in system_dir.iterdir()) == ["Game (Disc 1).cue", "Game.m3u"]


def test_write_m3u_rejects_outside_paths_and_bad_inputs(tmp_path: Path) -> None:
    system_dir = tmp_path / "roms" / "psx"
    system_dir.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_cue = outside / "evil.cue"
    outside_cue.write_bytes(b"cue")
    with pytest.raises(UnsafePathError):
        write_m3u(system_dir, "Game", [outside_cue])
    with pytest.raises(UnsafePathError):
        write_m3u(system_dir, "Game", ["../outside/evil.cue"])
    assert not (system_dir / "Game.m3u").exists()
    try:
        link = system_dir / "linked.cue"
        link.symlink_to(outside_cue)
    except (OSError, NotImplementedError):
        link = None
    if link is not None:
        with pytest.raises(UnsafePathError):
            write_m3u(system_dir, "Game", [link])
    binary_only = system_dir / "Game (Disc 1).bin"
    binary_only.write_bytes(b"bin")
    with pytest.raises(ArchiveUnsupported):
        write_m3u(system_dir, "Game", [binary_only])
    with pytest.raises(UnsafePathError):
        write_m3u(system_dir, "   ", [])
    cue = system_dir / "Game (Disc 1).cue"
    cue.write_bytes(b"cue")
    target = write_m3u(system_dir, "../evil", [cue])
    assert target.parent == system_dir.resolve()
    assert target.name.endswith(".m3u")
    assert not (system_dir.parent / "evil.m3u").exists()


def test_cleanup_staging_dirs_removes_only_old_real_entries(tmp_path: Path) -> None:
    base = tmp_path / "roms" / "psx"
    tmp_dir = tmp_path / "tmp"
    base.mkdir(parents=True)
    tmp_dir.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    precious = outside / "precious.txt"
    precious.write_bytes(b"keep")
    old_time = time.time() - 1000.0

    old_staging = base / ".knulli-staging-old"
    old_staging.mkdir()
    (old_staging / "file.bin").write_bytes(b"data")
    symlink_ok = True
    try:
        (old_staging / "link.bin").symlink_to(precious)
        (old_staging / "linkdir").symlink_to(outside, target_is_directory=True)
        top_link = base / ".knulli-staging-link"
        top_link.symlink_to(outside, target_is_directory=True)
        bak_link = base / ".Game.nes.op.bak"
        bak_link.symlink_to(precious)
    except (OSError, NotImplementedError):
        symlink_ok = False
    os.utime(old_staging, (old_time, old_time))
    os.utime(precious, (old_time, old_time))
    old_bak = base / ".Game.nes.op1.bak"
    old_bak.write_bytes(b"backup")
    os.utime(old_bak, (old_time, old_time))

    recent_staging = base / ".knulli-staging-new"
    recent_staging.mkdir()
    recent_bak = base / ".Game.nes.op2.bak"
    recent_bak.write_bytes(b"recent")
    nonhidden_bak = base / "foo.bak"
    nonhidden_bak.write_bytes(b"not hidden")
    os.utime(nonhidden_bak, (old_time, old_time))
    file_with_prefix = base / ".knulli-staging-file"
    file_with_prefix.write_bytes(b"not a dir")
    os.utime(file_with_prefix, (old_time, old_time))
    other_staging = tmp_dir / ".knulli-staging-tmp"
    other_staging.mkdir()
    os.utime(other_staging, (old_time, old_time))
    tmp_old_bak = tmp_dir / ".other.bak"
    tmp_old_bak.write_bytes(b"bak")
    os.utime(tmp_old_bak, (old_time, old_time))

    link_arg = tmp_path / "link_arg"
    linked_target = tmp_path / "linked_target"
    linked_target.mkdir()
    linked_old = linked_target / ".knulli-staging-inside"
    linked_old.mkdir()
    os.utime(linked_old, (old_time, old_time))
    try:
        link_arg.symlink_to(linked_target, target_is_directory=True)
    except (OSError, NotImplementedError):
        link_arg = None

    dirs = [base, tmp_dir, base]
    if link_arg is not None:
        dirs.append(link_arg)
    removed = cleanup_staging_dirs(dirs, 60)
    assert removed == 4
    assert not old_staging.exists()
    assert not old_bak.exists()
    assert not other_staging.exists()
    assert not tmp_old_bak.exists()
    assert recent_staging.exists()
    assert recent_bak.exists()
    assert nonhidden_bak.exists()
    assert file_with_prefix.exists()
    assert precious.exists()
    assert outside.exists()
    if symlink_ok:
        assert (base / ".knulli-staging-link").is_symlink()
        assert (base / ".Game.nes.op.bak").is_symlink()
    if link_arg is not None:
        assert linked_old.exists()


def test_cleanup_staging_dirs_skips_stat_for_unrelated_entries(
    tmp_path, monkeypatch
) -> None:
    import tools.archive as archive_module

    base = tmp_path / "roms"
    base.mkdir()
    calls: list[str] = []

    class Entry:
        def __init__(self, name: str, fail: bool = False) -> None:
            self.name = name
            self.path = str(base / name)
            self.fail = fail

        def stat(self, *, follow_symlinks: bool = True):
            if self.fail:
                raise AssertionError("unrelated entries must not be statted")
            calls.append(self.name)
            return os.stat(base)

    entries = [
        Entry("Game.sfc", fail=True),
        Entry("gamelist.xml", fail=True),
        Entry(".hidden-unrelated", fail=True),
        Entry(".knulli-staging-recent"),
        Entry(".matching.bak"),
    ]
    monkeypatch.setattr(
        archive_module.os, "scandir", lambda _directory: list(entries)
    )
    assert cleanup_staging_dirs([base], 60) == 0
    assert calls == [".knulli-staging-recent", ".matching.bak"]


def test_real_7zr_optional(tmp_path: Path, systems) -> None:
    binary = find_seven_zip()
    if binary is None:
        pytest.skip("no real 7z or 7zr extractor is installed")
    input_dir = tmp_path / "input"
    input_dir.mkdir()
    payload = b"real seven zip payload" * 16
    (input_dir / "game.bin").write_bytes(payload)
    archive = tmp_path / "real.7z"
    try:
        proc = subprocess.run(
            [binary, "a", str(archive), "game.bin"],
            cwd=str(input_dir),
            capture_output=True,
            text=True,
            timeout=30,
            shell=False,
        )
    except OSError:
        pytest.skip("real 7z binary could not be executed")
    if proc.returncode != 0 or not archive.exists():
        pytest.skip("real 7z binary could not create a test archive")
    dest = tmp_path / "dest"
    result = extract_archive(archive, dest, "psx", systems, limits=ExtractLimits())
    assert result.kind == "single"
    assert result.files == ["game.bin"]
    assert (Path(result.staging_dir) / "game.bin").read_bytes() == payload
