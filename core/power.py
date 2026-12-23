"""Read-only battery status reader for Linux power supply sysfs entries."""

from __future__ import annotations

import os
from dataclasses import dataclass

DEFAULT_POWER_SUPPLY_ROOT = "/sys/class/power_supply"
_CHARGING_STATUSES = frozenset({"charging", "full"})
_MAX_ATTRIBUTE_BYTES = 128


@dataclass(frozen=True)
class BatteryStatus:
    capacity: int
    charging: bool
    status: str


def _read_attribute(directory: str, name: str) -> str | None:
    path = os.path.join(directory, name)
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            raw = handle.read(_MAX_ATTRIBUTE_BYTES)
    except (OSError, ValueError):
        return None
    return raw.strip("\x00 \t\r\n\f\v")


def _parse_capacity(text: str | None) -> int | None:
    if text is None:
        return None
    try:
        value = int(text, 10)
    except (TypeError, ValueError):
        return None
    if value < 0 or value > 100:
        return None
    return value


def _read_entry(directory: str) -> BatteryStatus | None:
    supply_type = _read_attribute(directory, "type")
    if supply_type is None or supply_type.lower() != "battery":
        return None
    capacity = _parse_capacity(_read_attribute(directory, "capacity"))
    if capacity is None:
        return None
    status = _read_attribute(directory, "status")
    status_text = "" if status is None else status
    charging = status_text.lower() in _CHARGING_STATUSES
    return BatteryStatus(capacity=capacity, charging=charging, status=status_text)


def read_battery(
    root: str | os.PathLike[str] = DEFAULT_POWER_SUPPLY_ROOT,
) -> BatteryStatus | None:
    """Return the first usable Battery supply under root, or None on any failure."""
    try:
        root_path = os.fsdecode(os.fspath(root))
        with os.scandir(root_path) as iterator:
            names = sorted(entry.name for entry in iterator)
        for name in names:
            try:
                result = _read_entry(os.path.join(root_path, name))
            except Exception:
                continue
            if result is not None:
                return result
    except Exception:
        return None
    return None
