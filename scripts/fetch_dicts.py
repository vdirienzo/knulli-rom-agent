#!/usr/bin/env python3
"""Download and filter FrequencyWords lists for the predictor."""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import sys
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT_DIR = PROJECT_ROOT / "data" / "dict"
COMMIT = "525f9b560de45753a5ea01069454e72e9aa541c6"
SOURCE_REPO = "https://github.com/hermitdave/FrequencyWords"
SOURCE_URL_TEMPLATE = (
    "https://raw.githubusercontent.com/hermitdave/FrequencyWords/"
    "{commit}/content/2018/{lang}/{lang}_50k.txt"
)
EXPECTED_SHA256 = {
    "en": "5351ff405b1126ef555791dd4d9798a48e3e9a501a9fc481a9da957752cfb458",
    "es": "dcff3ad4316192f4dc4ff7d26e637c6ff314ef1ca0f3f720c5649018a71056c0",
}
SUPPORTED_LANGS = ("en", "es")
EXPECTED_LINES = 50000
MAX_WORD_LENGTH = 24
USER_AGENT = "KnulliROM-Agent/1.0"
HTTP_TIMEOUT_S = 20


class FetchDictsError(Exception):
    """Raised for expected download, validation or output failures."""


def fold(text: str) -> str:
    """Fold combining marks and letter case for deduplication."""
    decomposed = unicodedata.normalize("NFD", text)
    stripped = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    return stripped.casefold()


def source_url(lang: str) -> str:
    return SOURCE_URL_TEMPLATE.format(commit=COMMIT, lang=lang)


def is_valid_word(token: str) -> bool:
    """Return whether a token is lowercase Unicode letters of allowed length."""
    if not 1 <= len(token) <= MAX_WORD_LENGTH:
        return False
    return token.isalpha() and token.islower()


def download_source(url: str) -> bytes:
    """Fetch one source list over HTTPS with a fixed user agent."""
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https":
        raise FetchDictsError("refusing to download a non-HTTPS source URL")
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_S) as response:
            return response.read()
    except (urllib.error.URLError, OSError, TimeoutError, ValueError) as exc:
        reason = getattr(exc, "reason", None) or exc
        raise FetchDictsError(f"download failed: {reason}") from exc


def verify_sha256(raw: bytes, lang: str, expected: str | None = None) -> str:
    actual = hashlib.sha256(raw).hexdigest()
    target = expected if expected is not None else EXPECTED_SHA256.get(lang)
    if not target:
        raise FetchDictsError(f"no SHA256 is pinned for language {lang!r}")
    if actual != target:
        raise FetchDictsError(
            f"SHA256 mismatch for {lang} list: expected {target}, got {actual}"
        )
    return actual


def parse_frequency_lines(raw: bytes, lang: str) -> list[tuple[str, int]]:
    """Validate a raw 50k list and return filtered, folded-unique entries."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise FetchDictsError(
            f"invalid UTF-8 in {lang} list at byte {exc.start}: {exc.reason}"
        ) from exc
    lines = [line for line in text.splitlines() if line.strip()]
    if len(lines) != EXPECTED_LINES:
        raise FetchDictsError(
            f"{lang} list has {len(lines)} non-empty lines; expected {EXPECTED_LINES}"
        )
    best: dict[str, tuple[str, int, int]] = {}
    order = 0
    for number, line in enumerate(lines, 1):
        fields = line.split()
        if len(fields) != 2:
            raise FetchDictsError(
                f"{lang} list line {number} does not have two fields"
            )
        word, freq_text = fields
        if not freq_text.isascii() or not freq_text.isdigit():
            raise FetchDictsError(
                f"{lang} list line {number} has an invalid frequency"
            )
        freq = int(freq_text)
        if not is_valid_word(word):
            continue
        key = fold(word)
        if not key:
            continue
        existing = best.get(key)
        if existing is None:
            best[key] = (word, freq, order)
            order += 1
        elif freq > existing[1]:
            best[key] = (word, freq, existing[2])
    ordered = sorted(best.values(), key=lambda item: item[2])
    return [(word, freq) for word, freq, _position in ordered]


def process_source(
    raw: bytes, lang: str, *, expected_sha256: str | None = None
) -> tuple[list[tuple[str, int]], str]:
    """Verify a raw source list and return its entries and SHA256 digest."""
    digest = verify_sha256(raw, lang, expected_sha256)
    return parse_frequency_lines(raw, lang), digest


def render_entries(entries: Iterable[tuple[str, int]]) -> str:
    return "".join(f"{word} {freq}\n" for word, freq in entries)


def render_notice(records: Sequence[dict[str, Any]]) -> str:
    lines = [
        "# Frequency list notices",
        "",
        "The frequency lists in this directory were generated by "
        "`scripts/fetch_dicts.py` from FrequencyWords by hermitdave.",
        "",
        f"- Source repository: {SOURCE_REPO}",
        f"- Source commit: {COMMIT}",
        "- License: Creative Commons Attribution-ShareAlike 4.0 International "
        "(CC-BY-SA 4.0)",
        "- Attribution: FrequencyWords by hermitdave",
        "",
        "## Pinned sources",
        "",
    ]
    for lang in SUPPORTED_LANGS:
        digest = EXPECTED_SHA256.get(lang, "")
        lines.append(f"- `{lang}`: {source_url(lang)}")
        if digest:
            lines.append(f"  - SHA256: {digest}")
    lines.extend(["", "## Generated files", ""])
    processed = {record["lang"] for record in records}
    for record in records:
        lines.append(
            f"- `{record['lang']}.txt`: {record['entries']} entries from "
            f"{EXPECTED_LINES} source lines"
        )
        lines.append(f"  - Source URL: {record['url']}")
        lines.append(f"  - Source SHA256: {record['sha256']}")
    for lang in SUPPORTED_LANGS:
        if lang not in processed:
            lines.append(f"- `{lang}.txt`: not generated in this run")
    lines.append("")
    return "\n".join(lines)


def _write_outputs(out_dir: Path, files: dict[str, str]) -> None:
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise FetchDictsError(f"cannot create output directory: {exc}") from exc
    staged: list[tuple[Path, Path]] = []
    try:
        for name, content in files.items():
            final_path = out_dir / name
            part_path = out_dir / f"{name}.part"
            staged.append((part_path, final_path))
            with open(part_path, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
        for part_path, final_path in staged:
            os.replace(part_path, final_path)
    except OSError as exc:
        raise FetchDictsError(f"cannot write output files: {exc}") from exc
    finally:
        for part_path, _final_path in staged:
            try:
                if part_path.exists():
                    part_path.unlink()
            except OSError:
                pass


def _read_fixture(path: Path, lang: str) -> bytes:
    try:
        return path.read_bytes()
    except OSError as exc:
        detail = exc.strerror or exc.__class__.__name__
        raise FetchDictsError(
            f"cannot read fixture for {lang}: {detail}"
        ) from exc


def _resolve_langs(value: str | None, fixture: str | None) -> list[str]:
    if value is None:
        if fixture is not None:
            stem = Path(fixture).name.lower()
            match = re.search(r"(?:^|[_-])(en|es)(?:[_-]|$)", stem)
            if not match:
                raise FetchDictsError(
                    "when --fixture is used, pass --lang en or --lang es"
                )
            return [match.group(1)]
        return list(SUPPORTED_LANGS)
    if value == "both":
        value = "all"
    if value == "all":
        if fixture is not None:
            raise FetchDictsError(
                "--fixture reads one raw file; pass --lang en or --lang es"
            )
        return list(SUPPORTED_LANGS)
    if value in SUPPORTED_LANGS:
        return [value]
    raise FetchDictsError(f"unsupported language: {value!r}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Download FrequencyWords lists, verify their hashes and write "
            "filtered word frequency files and NOTICE.md."
        )
    )
    parser.add_argument(
        "--lang",
        choices=("en", "es", "all", "both"),
        default=None,
        help="language to fetch (en, es or all; default: all)",
    )
    parser.add_argument(
        "--out",
        default=str(DEFAULT_OUT_DIR),
        help="output directory (default: data/dict under the project root)",
    )
    parser.add_argument(
        "--fixture",
        default=None,
        help="read one raw local list instead of downloading",
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    fetch: Callable[[str], bytes] | None = None,
) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 2
        return code
    try:
        langs = _resolve_langs(args.lang, args.fixture)
        records: list[dict[str, Any]] = []
        files: dict[str, str] = {}
        downloader = fetch if fetch is not None else download_source
        for lang in langs:
            url = source_url(lang)
            if args.fixture is not None:
                raw = _read_fixture(Path(args.fixture), lang)
            else:
                try:
                    raw = downloader(url)
                except FetchDictsError as exc:
                    raise FetchDictsError(
                        f"failed to download {lang} frequency list: {exc}"
                    ) from exc
                except Exception as exc:
                    raise FetchDictsError(
                        f"failed to download {lang} frequency list: "
                        f"{exc.__class__.__name__}"
                    ) from exc
            if not isinstance(raw, (bytes, bytearray)):
                raise FetchDictsError(
                    f"downloader for {lang} did not return bytes"
                )
            entries, digest = process_source(bytes(raw), lang)
            files[f"{lang}.txt"] = render_entries(entries)
            records.append(
                {
                    "lang": lang,
                    "url": url,
                    "sha256": digest,
                    "entries": len(entries),
                }
            )
        files["NOTICE.md"] = render_notice(records)
        _write_outputs(Path(args.out), files)
    except FetchDictsError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    for record in records:
        print(
            f"wrote {record['lang']}.txt ({record['entries']} entries)"
        )
    print(f"wrote NOTICE.md in {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
