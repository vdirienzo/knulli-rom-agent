"""Tests for the headless preview renderer that writes every screen to files."""

from __future__ import annotations

import zlib
from pathlib import Path
from types import SimpleNamespace
from typing import Iterator

from ui.preview import PREVIEW_SCREENS, render_preview

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
PPM_HEADER = b"P6\n640 480\n255\n"


def make_cfg():
    return SimpleNamespace(
        ui=SimpleNamespace(
            language="en",
            max_results=6,
            large_file_mb=512,
            color="auto",
            preferred_regions=("USA", "Europe", "Japan"),
        ),
        input=SimpleNamespace(predictor=True, max_suggestions=4),
        paths=SimpleNamespace(
            roms_root="/userdata/roms",
            state_dir="/userdata/system/knulli-rom-agent",
        ),
    )


def png_chunks(raw: bytes) -> Iterator[tuple[bytes, bytes]]:
    assert raw[:8] == PNG_SIGNATURE
    offset = 8
    while offset < len(raw):
        length = int.from_bytes(raw[offset : offset + 4], "big")
        tag = raw[offset + 4 : offset + 8]
        data = raw[offset + 8 : offset + 8 + length]
        crc = int.from_bytes(raw[offset + 8 + length : offset + 12 + length], "big")
        assert crc == zlib.crc32(tag + data) & 0xFFFFFFFF, tag
        yield tag, data
        offset += 12 + length


def test_render_preview_writes_ten_screens_as_ppm_and_png(tmp_path: Path) -> None:
    paths = render_preview(tmp_path, cfg=make_cfg())
    assert len(PREVIEW_SCREENS) == 10
    written = sorted(path.name for path in tmp_path.iterdir())
    assert len(written) == 20
    assert len(paths) == 20
    assert sorted(paths) == [str(path) for path in sorted(tmp_path.iterdir())]

    expected: list[str] = []
    for index, screen in enumerate(PREVIEW_SCREENS, start=1):
        expected.append(f"{index:02d}-{screen}.ppm")
        expected.append(f"{index:02d}-{screen}.png")
    assert written == sorted(expected)

    for path in sorted(tmp_path.iterdir()):
        raw = path.read_bytes()
        if path.suffix == ".ppm":
            assert raw.startswith(PPM_HEADER)
            assert len(raw) == len(PPM_HEADER) + 640 * 480 * 3
            continue
        assert raw.startswith(PNG_SIGNATURE)
        chunks = list(png_chunks(raw))
        assert chunks[0][0] == b"IHDR"
        assert chunks[0][1] == bytes([0, 0, 2, 128, 0, 0, 1, 224, 8, 2, 0, 0, 0])
        assert any(tag == b"IDAT" for tag, _data in chunks)
        assert chunks[-1][0] == b"IEND"
        assert chunks[-1][1] == b""


def test_render_preview_honors_theme_and_lang(tmp_path: Path) -> None:
    english = tmp_path / "english"
    spanish = tmp_path / "spanish"
    matrix = tmp_path / "matrix"
    render_preview(english, cfg=make_cfg(), theme="cyberpunk", lang="en")
    render_preview(spanish, cfg=make_cfg(), theme="cyberpunk", lang="es")
    render_preview(matrix, cfg=make_cfg(), theme="matrix", lang="en")

    home_english = (english / "01-home.ppm").read_bytes()
    assert home_english != (spanish / "01-home.ppm").read_bytes()
    assert home_english != (matrix / "01-home.ppm").read_bytes()
    assert (spanish / "01-home.png").read_bytes() != (matrix / "01-home.png").read_bytes()


def test_render_preview_writes_no_state(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    settings_path = state / "settings.json"
    raw = b'{"version": 1, "theme": "matrix", "language": "es"}\n'
    settings_path.write_bytes(raw)

    out = tmp_path / "out"
    render_preview(out, cfg=make_cfg(), settings_path=settings_path)
    names = sorted(path.name for path in out.iterdir())
    assert len(names) == 20
    assert all(name.endswith((".ppm", ".png")) for name in names)
    assert settings_path.read_bytes() == raw
    assert sorted(path.name for path in state.iterdir()) == ["settings.json"]

    # The settings file is read: its theme and language reach the frames.
    default = tmp_path / "default"
    render_preview(default, cfg=make_cfg())
    assert (out / "01-home.ppm").read_bytes() != (default / "01-home.ppm").read_bytes()
