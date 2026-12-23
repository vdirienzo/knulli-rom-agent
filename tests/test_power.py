"""Tests for the read-only battery status reader."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from core.power import BatteryStatus, read_battery


def make_supply(root: Path, name: str, **attrs: str) -> Path:
    entry = root / name
    entry.mkdir(parents=True, exist_ok=True)
    for key, value in attrs.items():
        (entry / key).write_text(value, encoding="utf-8")
    return entry


def test_battery_status_is_frozen() -> None:
    status = BatteryStatus(capacity=50, charging=False, status="Discharging")
    with pytest.raises(FrozenInstanceError):
        status.capacity = 60  # type: ignore[misc]


def test_valid_battery_selected_among_usb_entry(tmp_path: Path) -> None:
    make_supply(
        tmp_path,
        "axp2202-battery",
        type="Battery\n",
        capacity="100\n",
        status="Full\n",
    )
    make_supply(
        tmp_path,
        "axp2202-usb",
        type="USB\n",
        capacity="50\n",
        status="Charging\n",
    )
    assert read_battery(tmp_path) == BatteryStatus(capacity=100, charging=True, status="Full")


def test_type_match_is_case_insensitive(tmp_path: Path) -> None:
    make_supply(tmp_path, "bat", type="battery", capacity="42", status="Discharging")
    assert read_battery(str(tmp_path)) == BatteryStatus(capacity=42, charging=False, status="Discharging")
    upper_root = tmp_path / "upper"
    make_supply(upper_root, "bat", type="BATTERY", capacity="7", status="Charging")
    assert read_battery(upper_root) == BatteryStatus(capacity=7, charging=True, status="Charging")


@pytest.mark.parametrize(
    ("status_text", "expected_charging"),
    [
        ("Charging", True),
        ("charging", True),
        ("Full", True),
        ("full", True),
        ("Discharging", False),
        ("Not charging", False),
        ("Unknown", False),
        ("", False),
    ],
)
def test_charging_and_full_statuses(
    tmp_path: Path, status_text: str, expected_charging: bool
) -> None:
    make_supply(tmp_path, "bat", type="Battery", capacity="80", status=status_text)
    result = read_battery(tmp_path)
    assert result is not None
    assert result.capacity == 80
    assert result.charging is expected_charging
    assert result.status == status_text


@pytest.mark.parametrize("status_text", ["???", "Charging-ish", "0", "full charge"])
def test_malformed_status_is_not_charging(tmp_path: Path, status_text: str) -> None:
    make_supply(tmp_path, "bat", type="Battery", capacity="60", status=status_text)
    result = read_battery(tmp_path)
    assert result == BatteryStatus(capacity=60, charging=False, status=status_text)


def test_missing_status_is_not_charging(tmp_path: Path) -> None:
    make_supply(tmp_path, "bat", type="Battery", capacity="60")
    assert read_battery(tmp_path) == BatteryStatus(capacity=60, charging=False, status="")


def test_invalid_utf8_status_is_not_charging(tmp_path: Path) -> None:
    entry = make_supply(tmp_path, "bat", type="Battery", capacity="60")
    (entry / "status").write_bytes(b"\xff\xfe\n")
    result = read_battery(tmp_path)
    assert result is not None
    assert result.capacity == 60
    assert result.charging is False


def test_missing_root_returns_none(tmp_path: Path) -> None:
    assert read_battery(tmp_path / "does-not-exist") is None


def test_root_as_file_returns_none(tmp_path: Path) -> None:
    root_file = tmp_path / "power_supply"
    root_file.write_text("not a directory", encoding="utf-8")
    assert read_battery(root_file) is None


def test_file_entries_are_ignored(tmp_path: Path) -> None:
    (tmp_path / "aaa-battery").write_text("Battery", encoding="utf-8")
    (tmp_path / "zzz-notes").write_text("plain file", encoding="utf-8")
    assert read_battery(tmp_path) is None


def test_file_entry_does_not_hide_later_battery(tmp_path: Path) -> None:
    (tmp_path / "aaa-file").write_text("Battery", encoding="utf-8")
    make_supply(tmp_path, "bbb-battery", type="Battery", capacity="33", status="Discharging")
    assert read_battery(tmp_path) == BatteryStatus(capacity=33, charging=False, status="Discharging")


def test_missing_type_returns_none(tmp_path: Path) -> None:
    make_supply(tmp_path, "bat", capacity="50", status="Charging")
    assert read_battery(tmp_path) is None


def test_no_battery_type_returns_none(tmp_path: Path) -> None:
    make_supply(tmp_path, "axp2202-usb", type="USB", capacity="100", status="Charging")
    make_supply(tmp_path, "ac", type="Mains", capacity="100", status="Full")
    assert read_battery(tmp_path) is None


def test_missing_capacity_is_rejected(tmp_path: Path) -> None:
    make_supply(tmp_path, "bat", type="Battery", status="Charging")
    assert read_battery(tmp_path) is None


def test_unreadable_capacity_is_rejected(tmp_path: Path) -> None:
    entry = make_supply(tmp_path, "bat", type="Battery", status="Charging")
    (entry / "capacity").mkdir()
    assert read_battery(tmp_path) is None


@pytest.mark.parametrize("capacity_text", ["abc", "", "50%", "1.5", "12 34", "0x10"])
def test_non_integer_capacity_is_rejected(tmp_path: Path, capacity_text: str) -> None:
    make_supply(tmp_path, "bat", type="Battery", capacity=capacity_text, status="Charging")
    assert read_battery(tmp_path) is None


@pytest.mark.parametrize("capacity_text", ["-1", "101", "999"])
def test_out_of_range_capacity_is_rejected(tmp_path: Path, capacity_text: str) -> None:
    make_supply(tmp_path, "bat", type="Battery", capacity=capacity_text, status="Charging")
    assert read_battery(tmp_path) is None


@pytest.mark.parametrize("capacity_text", ["0", "100"])
def test_capacity_boundaries_are_accepted(tmp_path: Path, capacity_text: str) -> None:
    make_supply(tmp_path, "bat", type="Battery", capacity=capacity_text, status="Discharging")
    result = read_battery(tmp_path)
    assert result is not None
    assert result.capacity == int(capacity_text)


def test_invalid_battery_does_not_hide_later_valid_battery(tmp_path: Path) -> None:
    make_supply(tmp_path, "aaa-bat", type="Battery", capacity="101", status="Charging")
    make_supply(tmp_path, "bbb-bat", type="Battery", capacity="55", status="Discharging")
    assert read_battery(tmp_path) == BatteryStatus(capacity=55, charging=False, status="Discharging")


def test_first_valid_battery_in_sorted_order(tmp_path: Path) -> None:
    make_supply(tmp_path, "zeta", type="Battery", capacity="90", status="Full")
    make_supply(tmp_path, "alpha", type="Battery", capacity="20", status="Discharging")
    assert read_battery(tmp_path) == BatteryStatus(capacity=20, charging=False, status="Discharging")


def test_nul_root_path_returns_none(tmp_path: Path) -> None:
    assert read_battery(str(tmp_path) + "\x00") is None


def test_empty_root_returns_none(tmp_path: Path) -> None:
    assert read_battery(tmp_path) is None


def test_invalid_bytes_capacity_is_rejected(tmp_path: Path) -> None:
    entry = make_supply(tmp_path, "bat", type="Battery", status="Charging")
    (entry / "capacity").write_bytes(b"\xff\xfe\n")
    assert read_battery(tmp_path) is None
