"""Tests for safe ROM path resolution, validation and atomic moves."""

from __future__ import annotations

import hashlib
import os
import random
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.systems import load_systems
from tools import filesystem
from tools.filesystem import (
    DestinationExistsError,
    UnsafePathError,
    ensure_system_dir,
    find_existing,
    move_into_roms,
    next_available_name,
    resolve_rom_path,
    validate_local_source,
    validate_rom_file,
)
from utils.text import UnsafeFilenameError, sanitize_filename


@pytest.fixture()
def systems():
    return load_systems()


def _symlink_supported(tmp_path: Path) -> bool:
    target = tmp_path / "symlink_target"
    target.mkdir()
    link = tmp_path / "symlink_probe"
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):
        return False
    return True


@pytest.mark.parametrize(
    "filename",
    [
        "..",
        "../evil.nes",
        "sub/../evil.nes",
        "foo..bar.nes",
        "/etc/passwd",
        "\\evil.nes",
        "C:\\evil.nes",
        "C:evil.nes",
        "sub/file.nes",
        "sub\\file.nes",
        "bad\x00name.nes",
        "bad\x01name.nes",
        "bad\x7fname.nes",
        "bad\u202ename.nes",
        "bad\u200bname.nes",
        "bad\ufeffname.nes",
        "bad\u061cname.nes",
        "game\uFF0Fevil.cue",
        "game\uFF3Cevil.cue",
        "\uFF23\uFF2F\uFF2E.nes",
        "CON",
        "con.txt",
        "PRN",
        "AUX.nes",
        "NUL",
        "COM1.nes",
        "com9",
        "LPT1.nes",
        "lpt9.txt",
        "bad?name.nes",
        "bad*name.nes",
        "bad:name.nes",
        "bad|name.nes",
        "bad\"name.nes",
        "bad<name.nes",
        "bad>name.nes",
        ".hidden.nes",
        "trailing.",
        "trailing ",
        " leading.nes",
        "x" * 252 + ".nes",
        "\u00e9" * 130 + ".nes",
        "",
        ".",
    ],
)
def test_resolve_rom_path_rejects_unsafe_names(tmp_path: Path, filename: str) -> None:
    root = tmp_path / "roms"
    root.mkdir()
    with pytest.raises(UnsafePathError):
        resolve_rom_path(root, "psx", filename)
    assert list(root.iterdir()) == []


@pytest.mark.parametrize("system", ["", "PSX", "../psx", "ps-x", "ps x", "a/b", "a\\b", "psx.", ".."])
def test_resolve_rom_path_rejects_bad_system(tmp_path: Path, system: str) -> None:
    root = tmp_path / "roms"
    root.mkdir()
    with pytest.raises(UnsafePathError):
        resolve_rom_path(root, system, "game.cue")


def test_resolve_rom_path_rejects_relative_root(tmp_path: Path) -> None:
    with pytest.raises(UnsafePathError):
        resolve_rom_path("roms", "psx", "game.cue")


def test_resolve_rom_path_accepts_valid_name_and_does_not_create_dirs(tmp_path: Path) -> None:
    root = tmp_path / "roms"
    root.mkdir()
    target = resolve_rom_path(root, "psx", "Game (USA) (Disc 1).chd")
    assert target.parent == root.resolve() / "psx"
    assert target.name == "Game (USA) (Disc 1).chd"
    assert not (root / "psx").exists()


def test_resolve_rom_path_rejects_symlink_system_escape(tmp_path: Path) -> None:
    if not _symlink_supported(tmp_path):
        pytest.skip("symlinks are not supported")
    root = tmp_path / "roms"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "psx").symlink_to(outside, target_is_directory=True)
    with pytest.raises(UnsafePathError):
        resolve_rom_path(root, "psx", "game.cue")


def test_resolve_rom_path_rejects_symlink_file_escape(tmp_path: Path) -> None:
    if not _symlink_supported(tmp_path):
        pytest.skip("symlinks are not supported")
    root = tmp_path / "roms"
    system_dir = root / "psx"
    system_dir.mkdir(parents=True)
    outside_file = tmp_path / "outside.bin"
    outside_file.write_bytes(b"secret")
    (system_dir / "game.cue").symlink_to(outside_file)
    with pytest.raises(UnsafePathError):
        resolve_rom_path(root, "psx", "game.cue")


def test_resolve_rom_path_rejects_internal_symlink_components(tmp_path: Path) -> None:
    if not _symlink_supported(tmp_path):
        pytest.skip("symlinks are not supported")
    root = tmp_path / "roms"
    root.mkdir()
    real_dir = root / "real"
    real_dir.mkdir()
    (root / "psx").symlink_to(real_dir, target_is_directory=True)
    with pytest.raises(UnsafePathError):
        resolve_rom_path(root, "psx", "game.cue")
    (root / "psx").unlink()
    (root / "psx").mkdir()
    (real_dir / "game.cue").write_bytes(b"payload")
    (root / "psx" / "game.cue").symlink_to(real_dir / "game.cue")
    with pytest.raises(UnsafePathError):
        resolve_rom_path(root, "psx", "game.cue")


def test_resolve_rom_path_prefix_trap_roms2(tmp_path: Path) -> None:
    if not _symlink_supported(tmp_path):
        pytest.skip("symlinks are not supported")
    root = tmp_path / "roms"
    root.mkdir()
    sibling = tmp_path / "roms2"
    (sibling / "psx").mkdir(parents=True)
    (root / "psx").symlink_to(sibling / "psx", target_is_directory=True)
    with pytest.raises(UnsafePathError):
        resolve_rom_path(root, "psx", "game.cue")
    with pytest.raises(UnsafePathError):
        resolve_rom_path(root, "psx", "../roms2/psx/game.cue")


def test_find_existing_casefold(tmp_path: Path) -> None:
    (tmp_path / "Game (USA).nes").write_bytes(b"x")
    assert find_existing(tmp_path, "game (usa).NES") == "Game (USA).nes"
    assert find_existing(tmp_path, "other.nes") is None
    assert find_existing(tmp_path / "missing", "game.nes") is None


def test_next_available_name_suffixes_and_truncation(tmp_path: Path) -> None:
    assert next_available_name(tmp_path, "Game.nes") == "Game.nes"
    (tmp_path / "Game.nes").write_bytes(b"1")
    assert next_available_name(tmp_path, "Game.nes") == "Game (2).nes"
    (tmp_path / "Game (2).nes").write_bytes(b"2")
    assert next_available_name(tmp_path, "Game.nes") == "Game (3).nes"
    (tmp_path / "GAME (3).NES").write_bytes(b"3")
    assert next_available_name(tmp_path, "Game.nes") == "Game (4).nes"
    (tmp_path / "NoExt").write_bytes(b"x")
    assert next_available_name(tmp_path, "NoExt") == "NoExt (2)"
    long_stem = "\u00e9" * 125
    safe = sanitize_filename(long_stem + ".nes")
    (tmp_path / safe).write_bytes(b"x")
    renamed = next_available_name(tmp_path, long_stem + ".nes")
    assert len((renamed).encode("utf-8")) <= 255
    assert renamed.endswith(".nes")
    assert "(2)" in renamed
    with pytest.raises(UnsafeFilenameError):
        next_available_name(tmp_path, "CON")


def test_ensure_system_dir_only_known_systems(tmp_path: Path, systems) -> None:
    root = tmp_path / "roms"
    subset = {"psx": systems["psx"]}
    created = ensure_system_dir(root, "psx", subset)
    assert created == root.resolve() / "psx"
    assert created.is_dir()
    assert ensure_system_dir(root, "psx", {"psx"}).is_dir()
    with pytest.raises(UnsafePathError):
        ensure_system_dir(root, "not_a_system", subset)
    assert not (root / "not_a_system").exists()
    with pytest.raises(UnsafePathError):
        ensure_system_dir(root, "../psx", subset)
    with pytest.raises(UnsafePathError):
        ensure_system_dir("relative", "psx", subset)


def test_ensure_system_dir_rejects_symlink_target(tmp_path: Path, systems) -> None:
    if not _symlink_supported(tmp_path):
        pytest.skip("symlinks are not supported")
    root = tmp_path / "roms"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "psx").symlink_to(outside, target_is_directory=True)
    with pytest.raises(UnsafePathError):
        ensure_system_dir(root, "psx", {"psx": systems["psx"]})
    assert list(outside.iterdir()) == []


def test_validate_local_source_rejects_bad_sources(tmp_path: Path) -> None:
    regular = tmp_path / "source.bin"
    regular.write_bytes(b"data")
    assert validate_local_source(regular) == regular
    assert validate_local_source(str(regular)) == regular
    with pytest.raises(UnsafePathError):
        validate_local_source(tmp_path / "missing.bin")
    directory = tmp_path / "folder"
    directory.mkdir()
    with pytest.raises(UnsafePathError):
        validate_local_source(directory)
    with pytest.raises(UnsafePathError):
        validate_local_source("bad\x00name")
    with pytest.raises(UnsafePathError):
        validate_local_source("bad\x01name")
    with pytest.raises(UnsafePathError):
        validate_local_source("")
    if _symlink_supported(tmp_path):
        target = tmp_path / "target.bin"
        target.write_bytes(b"data")
        link = tmp_path / "link.bin"
        link.symlink_to(target)
        with pytest.raises(UnsafePathError):
            validate_local_source(link)
    fifo = tmp_path / "pipe.bin"
    try:
        os.mkfifo(fifo)
    except (OSError, AttributeError):
        fifo = None
    if fifo is not None:
        with pytest.raises(UnsafePathError):
            validate_local_source(fifo)


def test_move_into_roms_no_overwrite_default(tmp_path: Path) -> None:
    dest_dir = tmp_path / "roms" / "psx"
    dest_dir.mkdir(parents=True)
    existing = dest_dir / "Game.nes"
    existing.write_bytes(b"old")
    source = tmp_path / "Game.nes"
    source.write_bytes(b"new")
    result = move_into_roms(source, dest_dir, "Game.nes")
    assert result == dest_dir.resolve() / "Game (2).nes"
    assert existing.read_bytes() == b"old"
    assert result.read_bytes() == b"new"
    assert not source.exists()
    assert sorted(p.name for p in dest_dir.iterdir()) == ["Game (2).nes", "Game.nes"]


def test_move_into_roms_casefold_collision_adds_suffix(tmp_path: Path) -> None:
    dest_dir = tmp_path / "roms" / "psx"
    dest_dir.mkdir(parents=True)
    (dest_dir / "GAME.NES").write_bytes(b"old")
    source = tmp_path / "game.nes"
    source.write_bytes(b"new")
    result = move_into_roms(source, dest_dir, "game.nes")
    assert result.name == "game (2).nes"
    assert (dest_dir / "GAME.NES").read_bytes() == b"old"
    assert result.read_bytes() == b"new"


def test_move_into_roms_overwrite_backup_hidden_and_removed(tmp_path: Path) -> None:
    dest_dir = tmp_path / "roms" / "psx"
    dest_dir.mkdir(parents=True)
    existing = dest_dir / "Game.nes"
    existing.write_bytes(b"old")
    source = tmp_path / "Game.nes"
    source.write_bytes(b"new")
    calls: list[tuple[Path, Path]] = []
    real_replace = os.replace

    def spy_replace(src_path, dst_path, *args, **kwargs):
        calls.append((Path(src_path), Path(dst_path)))
        return real_replace(src_path, dst_path, *args, **kwargs)

    original = os.replace
    os.replace = spy_replace
    try:
        result = move_into_roms(source, dest_dir, "Game.nes", overwrite=True, op_id="op7")
    finally:
        os.replace = original
    assert result == dest_dir.resolve() / "Game.nes"
    assert result.read_bytes() == b"new"
    assert not source.exists()
    backup_calls = [dst for _src, dst in calls if dst.name.startswith(".") and dst.name.endswith(".bak")]
    assert backup_calls
    assert "op7" in backup_calls[0].name
    assert sorted(p.name for p in dest_dir.iterdir()) == ["Game.nes"]


def test_move_into_roms_overwrite_rollback_restores_backup(tmp_path: Path) -> None:
    dest_dir = tmp_path / "roms" / "psx"
    dest_dir.mkdir(parents=True)
    existing = dest_dir / "Game.nes"
    existing.write_bytes(b"old")
    source = tmp_path / "Game.nes"
    source.write_bytes(b"new")
    real_replace = os.replace

    def failing_replace(src_path, dst_path, *args, **kwargs):
        if Path(src_path) == source and Path(dst_path).name == "Game.nes":
            raise OSError("simulated placement failure")
        return real_replace(src_path, dst_path, *args, **kwargs)

    original = os.replace
    os.replace = failing_replace
    try:
        with pytest.raises(OSError):
            move_into_roms(source, dest_dir, "Game.nes", overwrite=True, op_id="op8")
    finally:
        os.replace = original
    assert existing.read_bytes() == b"old"
    assert source.read_bytes() == b"new"
    assert sorted(p.name for p in dest_dir.iterdir()) == ["Game.nes"]


def test_move_into_roms_cross_filesystem_copy_and_fsync(tmp_path: Path, monkeypatch) -> None:
    dest_dir = tmp_path / "roms" / "psx"
    source_dir = tmp_path / "staging"
    source_dir.mkdir()
    source = source_dir / "Game.nes"
    source.write_bytes(b"payload")
    real_stat = os.stat

    def fake_stat(path, *args, **kwargs):
        result = real_stat(path, *args, **kwargs)
        try:
            text = os.fspath(path)
        except TypeError:
            return result
        if text == os.fspath(source):
            return SimpleNamespace(st_dev=result.st_dev + 1)
        return result

    fsync_calls: list[int] = []
    real_fsync = os.fsync

    def spy_fsync(fd):
        fsync_calls.append(fd)
        return real_fsync(fd)

    monkeypatch.setattr(os, "stat", fake_stat)
    monkeypatch.setattr(os, "fsync", spy_fsync)
    result = move_into_roms(source, dest_dir, "Game.nes", op_id="op9")
    assert result == dest_dir.resolve() / "Game.nes"
    assert result.read_bytes() == b"payload"
    assert not source.exists()
    assert fsync_calls
    assert sorted(p.name for p in dest_dir.iterdir()) == ["Game.nes"]


def test_move_into_roms_cross_filesystem_rollback_with_overwrite(tmp_path: Path, monkeypatch) -> None:
    dest_dir = tmp_path / "roms" / "psx"
    dest_dir.mkdir(parents=True)
    existing = dest_dir / "Game.nes"
    existing.write_bytes(b"old")
    source = tmp_path / "Game.nes"
    source.write_bytes(b"new")
    real_stat = os.stat

    def fake_stat(path, *args, **kwargs):
        result = real_stat(path, *args, **kwargs)
        try:
            text = os.fspath(path)
        except TypeError:
            return result
        if text == os.fspath(source):
            return SimpleNamespace(st_dev=result.st_dev + 1)
        return result

    def boom(*_args, **_kwargs):
        raise OSError("simulated copy failure")

    monkeypatch.setattr(os, "stat", fake_stat)
    monkeypatch.setattr(filesystem, "_copy_with_fsync", boom)
    with pytest.raises(OSError):
        move_into_roms(source, dest_dir, "Game.nes", overwrite=True, op_id="op10")
    assert existing.read_bytes() == b"old"
    assert source.read_bytes() == b"new"
    assert sorted(p.name for p in dest_dir.iterdir()) == ["Game.nes"]


def test_move_into_roms_sanitizes_name_and_rejects_bad_inputs(tmp_path: Path) -> None:
    dest_dir = tmp_path / "roms" / "psx"
    dest_dir.mkdir(parents=True)
    source = tmp_path / "payload.bin"
    source.write_bytes(b"data")
    result = move_into_roms(source, dest_dir, "../evil.nes")
    assert result.parent == dest_dir.resolve()
    assert not (tmp_path / "evil.nes").exists()
    assert result.exists()
    source.write_bytes(b"data")
    with pytest.raises(UnsafePathError):
        move_into_roms(source, "relative", "game.nes")
    source.write_bytes(b"data")
    with pytest.raises(UnsafeFilenameError):
        move_into_roms(source, dest_dir, "CON")
    missing = tmp_path / "missing.bin"
    with pytest.raises(UnsafePathError):
        move_into_roms(missing, dest_dir, "x.nes")


def test_validate_rom_file_size_extension_and_checksums(tmp_path: Path, systems) -> None:
    data = b'FILE "game.bin" BINARY\n' * 4
    rom = tmp_path / "game.cue"
    rom.write_bytes(data)
    md5 = hashlib.md5(data).hexdigest()
    sha1 = hashlib.sha1(data).hexdigest()
    good = validate_rom_file(
        rom,
        "psx",
        expected_size=len(data),
        systems=systems,
        expected_md5=md5.upper(),
        expected_sha1=sha1,
    )
    assert good.ok is True
    assert good.size_bytes == len(data)
    assert good.errors == []
    assert good.md5_ok is True
    assert good.sha1_ok is True
    assert good.needs_confirmation is False
    wrong_size = validate_rom_file(rom, "psx", expected_size=len(data) + 1, systems=systems)
    assert wrong_size.ok is False
    assert "size_mismatch" in wrong_size.errors
    bad_md5 = validate_rom_file(rom, "psx", systems=systems, expected_md5="0" * 32)
    assert bad_md5.ok is False
    assert bad_md5.md5_ok is False
    assert "md5_mismatch" in bad_md5.errors
    bad_sha1 = validate_rom_file(rom, "psx", systems=systems, expected_sha1="0" * 40)
    assert bad_sha1.ok is False
    assert bad_sha1.sha1_ok is False
    assert "sha1_mismatch" in bad_sha1.errors


def test_validate_rom_file_rejects_zero_bytes_and_unknown_extension(tmp_path: Path, systems) -> None:
    empty = tmp_path / "empty.cue"
    empty.write_bytes(b"")
    result = validate_rom_file(empty, "psx", systems=systems)
    assert result.ok is False
    assert result.size_bytes == 0
    assert "empty_file" in result.errors
    unknown = tmp_path / "game.xyz"
    unknown.write_bytes(b"data")
    result = validate_rom_file(unknown, "psx", systems=systems)
    assert result.ok is True
    assert result.needs_confirmation is True
    assert "unknown_extension" in result.warnings
    missing = validate_rom_file(tmp_path / "missing.cue", "psx", systems=systems)
    assert missing.ok is False
    assert "file_not_found" in missing.errors
    unknown_system = validate_rom_file(unknown, "not_a_system", systems=systems)
    assert unknown_system.ok is False
    assert "unknown_system" in unknown_system.errors


def test_validate_rom_file_rejects_non_regular_and_detects_zip(tmp_path: Path, systems) -> None:
    directory = tmp_path / "folder.cue"
    directory.mkdir()
    result = validate_rom_file(directory, "psx", systems=systems)
    assert result.ok is False
    assert "not_regular_file" in result.errors
    if _symlink_supported(tmp_path):
        target = tmp_path / "target.cue"
        target.write_bytes(b"data")
        link = tmp_path / "link.cue"
        link.symlink_to(target)
        result = validate_rom_file(link, "psx", systems=systems)
        assert result.ok is False
        assert "not_regular_file" in result.errors
    archive = tmp_path / "game.zip"
    archive.write_bytes(b"PK\x03\x04" + b"\x00" * 30)
    result = validate_rom_file(archive, "fbneo", systems=systems)
    assert result.ok is True
    assert result.format == "zip"
    default_file = tmp_path / "default.xyz"
    default_file.write_bytes(b"data")
    default_systems = validate_rom_file(default_file, "psx")
    assert default_systems.ok is True
    assert default_systems.needs_confirmation is True


def test_fuzz_resolve_rom_path_never_escapes(tmp_path: Path) -> None:
    root = tmp_path / "roms"
    root.mkdir()
    root_real = root.resolve()
    rng = random.Random(20261221)
    pool = [
        "a",
        "b",
        "C",
        "1",
        ".",
        "-",
        "_",
        " ",
        "\u00e9",
        "\u4e2d",
        "\u202e",
        "\u200b",
        "\x00",
        "\x01",
        "/",
        "\\",
        ":",
        "*",
        "?",
        "<",
        ">",
        "|",
        "CON",
        "..",
        "\uFF0F",
    ]
    accepted = 0
    for _ in range(500):
        length = rng.randint(0, 12)
        name = "".join(rng.choice(pool) for _ in range(length))
        try:
            path = resolve_rom_path(root, "psx", name)
        except UnsafePathError:
            continue
        except Exception as exc:  # pragma: no cover - surfaced by assertion
            raise AssertionError(f"unexpected exception for {name!r}: {exc!r}") from exc
        accepted += 1
        try:
            common = os.path.commonpath([str(root_real), str(path)])
        except ValueError as exc:  # pragma: no cover
            raise AssertionError(f"path escaped root for {name!r}") from exc
        assert common == str(root_real), name
        assert path.parent == root_real / "psx", name
        assert path.name == name
    assert accepted > 0
    assert list(root.iterdir()) == []
