"""Loader for bundled, read-only agent skill instructions."""

from __future__ import annotations

import os
import re
from pathlib import Path

from core import PROJECT_ROOT

SKILLS_ROOT = PROJECT_ROOT / "data" / "skills"
SKILL_FILENAME = "SKILL.md"
MAX_SKILL_CHARS = 12000
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


def skill_path(
    name: str, *, root: str | os.PathLike[str] | None = None
) -> Path | None:
    """Return the validated path of one skill, or None for an invalid name."""
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
        return None
    base = Path(root) if root is not None else SKILLS_ROOT
    return base / name / SKILL_FILENAME


def load_skill(
    name: str, *, root: str | os.PathLike[str] | None = None
) -> str:
    """Load one skill as plain text; return an empty string when unavailable."""
    path = skill_path(name, root=root)
    if path is None:
        return ""
    try:
        raw = path.read_bytes()
    except OSError:
        return ""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return ""
    if "\x00" in text:
        return ""
    cleaned = text.strip()
    if not cleaned or len(cleaned) > MAX_SKILL_CHARS:
        return ""
    return cleaned


__all__ = ["MAX_SKILL_CHARS", "SKILLS_ROOT", "load_skill", "skill_path"]
