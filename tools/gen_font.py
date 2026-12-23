"""Append the missing typographic glyphs to the embedded KRF2 font.

The existing container is parsed and every stored glyph record is copied byte
for byte. Only codepoints in ``ADDITIONAL_CODEPOINTS`` that are not already
present are rasterized from JetBrains Mono with Pillow and appended to each
face. The face order and the stored metrics (pixel size, ascent and line
height) are kept unchanged.
"""

from __future__ import annotations

import argparse
import struct
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Sequence

from PIL import ImageFont

MAGIC = b"KRF2"
FONT_HEADER = struct.Struct("<HHHHI")
GLYPH_HEADER = struct.Struct("<IHhhHHH")
ADDITIONAL_CODEPOINTS = (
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
PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_FONT_PATH = PROJECT_ROOT / "data" / "ui_font.bin"
FONT_DIR = Path("/usr/share/fonts/truetype/jetbrains-mono")

# Calibrated against the stored records: the title and huge faces match
# JetBrainsMono-ExtraBold pixel for pixel, while bold matches JetBrainsMono-Bold.
FACE_FONT_FILES = {
    "small": "JetBrainsMono-Regular.ttf",
    "normal": "JetBrainsMono-Regular.ttf",
    "bold": "JetBrainsMono-Bold.ttf",
    "title": "JetBrainsMono-ExtraBold.ttf",
    "huge": "JetBrainsMono-ExtraBold.ttf",
}


@dataclass
class StoredGlyph:
    codepoint: int
    advance: int
    xoff: int
    yoff: int
    width: int
    height: int
    pixel_count: int
    raw: bytes


@dataclass
class Face:
    name: str
    px: int
    ascent: int
    line_height: int
    glyphs: list[StoredGlyph] = field(default_factory=list)


def parse_container(data: bytes) -> list[Face]:
    """Parse a KRF2 container, preserving each stored glyph record verbatim."""
    if data[:4] != MAGIC:
        raise ValueError("expected a KRF2 container")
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
        (
            px,
            ascent,
            line_height,
            glyph_count,
            glyph_offset,
        ) = FONT_HEADER.unpack_from(payload, position)
        position += FONT_HEADER.size
        headers.append(
            (name, px, ascent, line_height, glyph_count, glyph_offset)
        )
    faces: list[Face] = []
    for name, px, ascent, line_height, glyph_count, glyph_offset in headers:
        position = glyph_offset
        glyphs: list[StoredGlyph] = []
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
                StoredGlyph(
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
        faces.append(Face(name, px, ascent, line_height, glyphs))
    return faces


def build_container(faces: Sequence[Face]) -> bytes:
    """Serialize faces back to the KRF2 format with fresh glyph offsets."""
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
        encoded_name = face.name.encode("utf-8")
        payload.append(len(encoded_name))
        payload.extend(encoded_name)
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
    return MAGIC + zlib.compress(bytes(payload), 9)


def load_face_font(face: Face) -> ImageFont.FreeTypeFont:
    """Load the JetBrains Mono face that matches the stored records."""
    filename = FACE_FONT_FILES.get(face.name)
    if filename is None:
        raise ValueError(f"unknown font face: {face.name}")
    return ImageFont.truetype(str(FONT_DIR / filename), face.px)


def rasterize_glyph(
    font: ImageFont.FreeTypeFont,
    ascent: int,
    codepoint: int,
) -> StoredGlyph:
    """Rasterize one codepoint using the encoding of the stored glyphs."""
    char = chr(codepoint)
    advance = max(1, int(round(font.getlength(char))))
    bbox = font.getbbox(char)
    mask = font.getmask(char)
    mask_width, mask_height = mask.size
    if mask_width <= 0 or mask_height <= 0:
        xoff = 0
        yoff = ascent
        width = advance
        height = 1
        pixel_data = b""
        pixel_count = 0
    else:
        xoff = bbox[0]
        yoff = bbox[1]
        width = mask_width
        height = mask_height
        mask_bytes = bytes(mask)
        pixels = bytearray()
        pixel_count = 0
        for y in range(height):
            row_start = y * width
            for x in range(width):
                alpha = mask_bytes[row_start + x]
                if alpha:
                    pixels.extend((x, y, alpha))
                    pixel_count += 1
        pixel_data = bytes(pixels)
    raw = (
        GLYPH_HEADER.pack(
            codepoint,
            advance,
            xoff,
            yoff,
            width,
            height,
            pixel_count,
        )
        + pixel_data
    )
    return StoredGlyph(
        codepoint,
        advance,
        xoff,
        yoff,
        width,
        height,
        pixel_count,
        raw,
    )


def append_missing_glyphs(faces: list[Face]) -> int:
    """Append rasterized glyphs for missing additional codepoints."""
    added = 0
    for face in faces:
        present = {glyph.codepoint for glyph in face.glyphs}
        missing = [
            codepoint
            for codepoint in ADDITIONAL_CODEPOINTS
            if codepoint not in present
        ]
        if not missing:
            continue
        font = load_face_font(face)
        for codepoint in missing:
            face.glyphs.append(rasterize_glyph(font, face.ascent, codepoint))
            added += 1
    return added


def calibrate(faces: Sequence[Face]) -> int:
    """Re-rasterize stored glyphs and report how many match their records."""
    total = 0
    matches = 0
    mismatches: list[tuple[str, int]] = []
    for face in faces:
        font = load_face_font(face)
        face_matches = 0
        for glyph in face.glyphs:
            total += 1
            candidate = rasterize_glyph(font, face.ascent, glyph.codepoint)
            if candidate.raw == glyph.raw:
                matches += 1
                face_matches += 1
            else:
                mismatches.append((face.name, glyph.codepoint))
        print(f"face {face.name}: {face_matches}/{len(face.glyphs)} matched")
    print(f"calibration: {matches}/{total} stored glyphs matched")
    if mismatches:
        print(
            f"warning: {len(mismatches)} stored glyph(s) did not match the "
            "re-rasterized records"
        )
        for name, codepoint in mismatches[:10]:
            print(f"warning: {name} U+{codepoint:04X} mismatch")
        if len(mismatches) > 10:
            print(f"warning: {len(mismatches) - 10} more mismatch(es) omitted")
    return matches


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Append missing JetBrains Mono glyphs to a KRF2 font blob."
    )
    parser.add_argument(
        "--source",
        type=Path,
        default=DEFAULT_FONT_PATH,
        help="existing KRF2 container to read (default: data/ui_font.bin)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="container to write (default: same path as --source)",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="re-rasterize stored glyphs and report calibration matches",
    )
    args = parser.parse_args(argv)
    source: Path = args.source
    faces = parse_container(source.read_bytes())
    if args.check:
        calibrate(faces)
        return 0
    added = append_missing_glyphs(faces)
    output = args.output if args.output is not None else source
    output.write_bytes(build_container(faces))
    print(
        f"wrote {output}: added {added} glyph(s) across {len(faces)} face(s)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
