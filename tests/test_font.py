"""Tests for the embedded bitmap font and the glyph generator."""

from __future__ import annotations

import importlib.util
import re
import struct
import subprocess
import sys
import zlib
from dataclasses import dataclass
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
FONT_PATH = PROJECT_ROOT / "data" / "ui_font.bin"
LICENSE_PATH = PROJECT_ROOT / "data" / "ui_font.OFL.txt"
GENERATOR = PROJECT_ROOT / "tools" / "gen_font.py"
FONT_DIR = Path("/usr/share/fonts/truetype/jetbrains-mono")
REQUIRED_FONT_FILES = (
    "JetBrainsMono-Regular.ttf",
    "JetBrainsMono-Bold.ttf",
    "JetBrainsMono-ExtraBold.ttf",
)
GENERATOR_AVAILABLE = importlib.util.find_spec("PIL") is not None and all(
    (FONT_DIR / name).is_file() for name in REQUIRED_FONT_FILES
)
GENERATOR_SKIP = pytest.mark.skipif(
    not GENERATOR_AVAILABLE,
    reason="Pillow or JetBrains Mono fonts are not installed",
)

FONT_HEADER = struct.Struct("<HHHHI")
GLYPH_HEADER = struct.Struct("<IHhhHHH")
FACE_NAMES = ("small", "normal", "bold", "title", "huge")
NEW_CODEPOINTS = (
    0x2018,
    0x2019,
    0x201A,
    0x201C,
    0x201D,
    0x201E,
    0x2039,
    0x203A,
    0x1E9E,
)
ORIGINAL_GLYPH_COUNT = 324


@dataclass
class _Glyph:
    codepoint: int
    advance: int
    xoff: int
    yoff: int
    width: int
    height: int
    pixel_count: int
    raw: bytes


@dataclass
class _Face:
    name: str
    px: int
    ascent: int
    line_height: int
    glyphs: list[_Glyph]

    def by_codepoint(self) -> dict[int, _Glyph]:
        return {glyph.codepoint: glyph for glyph in self.glyphs}


def _parse_blob(data: bytes) -> list[_Face]:
    assert data[:4] == b"KRF2", "expected a KRF2 container"
    payload = zlib.decompress(data[4:])
    position = 0
    font_count = payload[position]
    position += 1
    headers: list[tuple[str, int, int, int, int, int]] = []
    for _ in range(font_count):
        name_len = payload[position]
        position += 1
        name = payload[position : position + name_len].decode("utf-8")
        position += name_len
        px, ascent, line_height, glyph_count, glyph_offset = (
            FONT_HEADER.unpack_from(payload, position)
        )
        position += FONT_HEADER.size
        headers.append(
            (name, px, ascent, line_height, glyph_count, glyph_offset)
        )
    faces: list[_Face] = []
    for name, px, ascent, line_height, glyph_count, glyph_offset in headers:
        position = glyph_offset
        glyphs: list[_Glyph] = []
        for _ in range(glyph_count):
            (
                codepoint,
                advance,
                xoff,
                yoff,
                width,
                height,
                pixel_count,
            ) = GLYPH_HEADER.unpack_from(payload, position)
            end = position + GLYPH_HEADER.size + pixel_count * 3
            glyphs.append(
                _Glyph(
                    codepoint,
                    advance,
                    xoff,
                    yoff,
                    width,
                    height,
                    pixel_count,
                    payload[position:end],
                )
            )
            position = end
        faces.append(_Face(name, px, ascent, line_height, glyphs))
    return faces


def _serialize_faces(faces: list[_Face]) -> bytes:
    header_size = 1 + sum(
        1 + len(face.name.encode("utf-8")) + FONT_HEADER.size
        for face in faces
    )
    offsets: list[int] = []
    offset = header_size
    for face in faces:
        offsets.append(offset)
        offset += sum(len(glyph.raw) for glyph in face.glyphs)
    payload = bytearray([len(faces)])
    for face, glyph_offset in zip(faces, offsets):
        encoded = face.name.encode("utf-8")
        payload.append(len(encoded))
        payload.extend(encoded)
        payload.extend(
            FONT_HEADER.pack(
                face.px,
                face.ascent,
                face.line_height,
                len(face.glyphs),
                glyph_offset,
            )
        )
    for face in faces:
        for glyph in face.glyphs:
            payload.extend(glyph.raw)
    return b"KRF2" + zlib.compress(bytes(payload), 9)


def _run_generator(*args: object) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(GENERATOR), *(str(arg) for arg in args)],
        capture_output=True,
        text=True,
        check=False,
    )


@GENERATOR_SKIP
def test_existing_glyphs_are_byte_identical_after_generation(
    tmp_path: Path,
) -> None:
    stored_faces = _parse_blob(FONT_PATH.read_bytes())
    original_faces: list[_Face] = []
    for face in stored_faces:
        original_glyphs = [
            glyph
            for glyph in face.glyphs
            if glyph.codepoint not in NEW_CODEPOINTS
        ]
        assert len(original_glyphs) == ORIGINAL_GLYPH_COUNT
        original_faces.append(
            _Face(
                face.name,
                face.px,
                face.ascent,
                face.line_height,
                original_glyphs,
            )
        )
    source = tmp_path / "source.bin"
    output = tmp_path / "output.bin"
    source.write_bytes(_serialize_faces(original_faces))
    result = _run_generator("--source", source, "--output", output)
    assert result.returncode == 0, result.stderr + result.stdout
    generated_faces = _parse_blob(output.read_bytes())
    assert [face.name for face in generated_faces] == [
        face.name for face in original_faces
    ]
    for before, after in zip(original_faces, generated_faces):
        assert after.px == before.px
        assert after.ascent == before.ascent
        assert after.line_height == before.line_height
        after_glyphs = after.by_codepoint()
        for glyph in before.glyphs:
            assert after_glyphs[glyph.codepoint].raw == glyph.raw, (
                before.name,
                hex(glyph.codepoint),
            )


def test_new_codepoints_exist_in_all_five_fonts() -> None:
    faces = _parse_blob(FONT_PATH.read_bytes())
    assert [face.name for face in faces] == list(FACE_NAMES)
    for face in faces:
        glyphs = face.by_codepoint()
        for codepoint in NEW_CODEPOINTS:
            assert codepoint in glyphs, (face.name, hex(codepoint))
            glyph = glyphs[codepoint]
            assert glyph.advance >= 1
            assert glyph.width >= 1
            assert glyph.height >= 1
            assert glyph.pixel_count > 0


def test_font_loads_and_measures_new_text() -> None:
    from ui.font import get_font

    font = get_font("normal")
    assert font.text_width("„“”’…") > 0
    fallback = font.glyph("?")
    for char in "„“”’…":
        glyph = font.glyph(char)
        assert glyph is not fallback, f"{char!r} fell back to '?'"
        assert glyph.advance >= 1


def test_ui_font_blob_contains_the_new_codepoints() -> None:
    raw = FONT_PATH.read_bytes()
    assert raw[:4] == b"KRF2"
    faces = _parse_blob(raw)
    assert len(faces) == 5
    for face in faces:
        present = face.by_codepoint()
        missing = [
            hex(codepoint)
            for codepoint in NEW_CODEPOINTS
            if codepoint not in present
        ]
        assert not missing, (face.name, missing)


@GENERATOR_SKIP
def test_check_reports_calibration_without_writing(tmp_path: Path) -> None:
    source = tmp_path / "source.bin"
    source.write_bytes(FONT_PATH.read_bytes())
    before = source.read_bytes()
    result = _run_generator("--source", source, "--check")
    assert result.returncode == 0, result.stderr + result.stdout
    match = re.search(
        r"calibration: (\d+)/(\d+) stored glyphs matched",
        result.stdout,
    )
    assert match is not None, result.stdout
    assert match.group(1) == "1665", result.stdout
    assert match.group(2) == "1665", result.stdout
    assert source.read_bytes() == before


def test_ofl_license_file_is_present() -> None:
    text = LICENSE_PATH.read_text(encoding="utf-8")
    assert "JetBrains Mono" in text
    assert "SIL Open Font License" in text
