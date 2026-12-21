#!/usr/bin/env python3
"""Install the pinned pure-Python wheels from requirements.lock without pip."""

from __future__ import annotations

import argparse
import errno
import hashlib
import http.client
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional, Sequence


PROJECT_ROOT = Path(__file__).resolve().parent.parent
WHEEL_SUFFIX = "-py3-none-any.whl"
LOCK_VERSION = 1
USER_AGENT = "KnulliROM-Agent/1.0"
HTTP_TIMEOUT_S = 20
MAX_RETRIES = 2
STALE_SECONDS = 24 * 60 * 60
SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
PYTHON_MIN_RE = re.compile(r"^[0-9]+\.[0-9]+(?:\.[0-9]+)?$")
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


class FetchWheelsError(Exception):
    """Raised for any expected bootstrap failure."""


@dataclass(frozen=True)
class Package:
    name: str
    version: str
    filename: str
    url: str
    sha256: str
    requires_python: str


@dataclass(frozen=True)
class Lock:
    lock_version: int
    python_min: str
    packages: tuple[Package, ...]
    sha256: str
    raw: bytes


def _validate_url(url: str, package_name: str, allow_insecure_loopback: bool) -> None:
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in url) or "\\" in url:
        raise FetchWheelsError(
            f"invalid lock: package {package_name!r} url contains forbidden characters"
        )
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError as exc:
        raise FetchWheelsError(
            f"invalid lock: package {package_name!r} url is malformed: {exc}"
        ) from exc
    if parsed.username is not None or parsed.password is not None:
        raise FetchWheelsError(
            f"invalid lock: package {package_name!r} url must not contain userinfo"
        )
    try:
        port = parsed.port
    except ValueError as exc:
        raise FetchWheelsError(
            f"invalid lock: package {package_name!r} url has an invalid port"
        ) from exc
    scheme = parsed.scheme.lower()
    host = parsed.hostname.lower() if parsed.hostname else None
    if scheme == "https":
        if not host:
            raise FetchWheelsError(
                f"invalid lock: package {package_name!r} url must include a host"
            )
        if port is not None and not (1 <= port <= 65535):
            raise FetchWheelsError(
                f"invalid lock: package {package_name!r} url has an invalid port"
            )
        return
    if scheme == "http" and allow_insecure_loopback:
        if host not in LOOPBACK_HOSTS or port is None or not (1 <= port <= 65535):
            raise FetchWheelsError(
                f"invalid lock: package {package_name!r} url must use https:// "
                "(insecure HTTP is allowed only for explicit loopback test servers)"
            )
        return
    if scheme == "http":
        raise FetchWheelsError(
            f"invalid lock: package {package_name!r} url must use https://"
        )
    raise FetchWheelsError(
        f"invalid lock: package {package_name!r} url must use https://"
    )


def _load_lock(lock_path: Path, allow_insecure_loopback: bool) -> Lock:
    try:
        raw = lock_path.read_bytes()
    except OSError as exc:
        raise FetchWheelsError(f"cannot read lock file {lock_path}: {exc}") from exc
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise FetchWheelsError(f"invalid lock file {lock_path}: {exc}") from exc
    if not isinstance(data, dict):
        raise FetchWheelsError("invalid lock: top-level JSON value must be an object")
    lock_version = data.get("lock_version")
    if type(lock_version) is not int or lock_version != LOCK_VERSION:
        raise FetchWheelsError(
            f"invalid lock: lock_version must be {LOCK_VERSION}"
        )
    python_min = data.get("python_min")
    if not isinstance(python_min, str) or not PYTHON_MIN_RE.match(python_min):
        raise FetchWheelsError(
            "invalid lock: python_min must be a dotted version string such as \"3.10\""
        )
    required = tuple(int(part) for part in python_min.split(".")[:2])
    if sys.version_info[:2] < required:
        running = f"{sys.version_info.major}.{sys.version_info.minor}"
        raise FetchWheelsError(
            f"Python {python_min} or newer is required (running {running})"
        )
    packages_data = data.get("packages")
    if not isinstance(packages_data, list) or not packages_data:
        raise FetchWheelsError("invalid lock: packages must be a non-empty list")
    packages: list[Package] = []
    seen_names: set[str] = set()
    seen_filenames: set[str] = set()
    required_fields = (
        "name",
        "version",
        "filename",
        "url",
        "sha256",
        "requires_python",
    )
    for index, entry in enumerate(packages_data):
        if not isinstance(entry, dict):
            raise FetchWheelsError(
                f"invalid lock: packages[{index}] must be an object"
            )
        for field in required_fields:
            value = entry.get(field)
            if not isinstance(value, str) or not value.strip():
                raise FetchWheelsError(
                    f"invalid lock: packages[{index}].{field} must be a non-empty string"
                )
        name = entry["name"]
        version = entry["version"]
        filename = entry["filename"]
        url = entry["url"]
        sha256_value = entry["sha256"]
        requires_python = entry["requires_python"]
        if name != name.strip() or any(ord(ch) < 32 for ch in name):
            raise FetchWheelsError(
                f"invalid lock: packages[{index}].name is not valid"
            )
        if (
            filename in (".", "..")
            or "/" in filename
            or "\\" in filename
            or any(ord(ch) < 32 for ch in filename)
        ):
            raise FetchWheelsError(
                f"invalid lock: package {name!r} has an unsafe filename {filename!r}"
            )
        if not filename.endswith(WHEEL_SUFFIX):
            raise FetchWheelsError(
                f"invalid lock: package {name!r} filename {filename!r} must end with "
                f"{WHEEL_SUFFIX} (sdists and platform wheels are rejected)"
            )
        if not SHA256_RE.match(sha256_value):
            raise FetchWheelsError(
                f"invalid lock: package {name!r} sha256 must be 64 hexadecimal characters"
            )
        _validate_url(url, name, allow_insecure_loopback)
        if name in seen_names:
            raise FetchWheelsError(
                f"invalid lock: duplicate package name {name!r}"
            )
        if filename in seen_filenames:
            raise FetchWheelsError(
                f"invalid lock: duplicate package filename {filename!r}"
            )
        seen_names.add(name)
        seen_filenames.add(filename)
        packages.append(
            Package(
                name=name,
                version=version,
                filename=filename,
                url=url,
                sha256=sha256_value.lower(),
                requires_python=requires_python,
            )
        )
    return Lock(
        lock_version=lock_version,
        python_min=python_min,
        packages=tuple(packages),
        sha256=hashlib.sha256(raw).hexdigest(),
        raw=raw,
    )


def _dist_info_dir(package: Package) -> str:
    normalized = re.sub(r"[-_.]+", "_", package.name).lower()
    return f"{normalized}-{package.version}.dist-info"


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError as exc:
        return exc.errno == errno.EPERM
    return True


def _remove_path(path: Path) -> None:
    try:
        if path.is_symlink() or path.is_file():
            path.unlink()
        elif path.is_dir():
            shutil.rmtree(path)
    except FileNotFoundError:
        pass
    except OSError:
        pass


def _parse_suffix_int(name: str, prefix: str) -> Optional[int]:
    if not name.startswith(prefix):
        return None
    suffix = name[len(prefix):]
    if not suffix.isdigit():
        return None
    return int(suffix)


def _find_backups(vendor: Path) -> list[tuple[int, int, Path]]:
    parent = vendor.parent
    if not parent.is_dir():
        return []
    prefix = f"{vendor.name}.old."
    backups: list[tuple[int, int, Path]] = []
    try:
        entries = list(parent.iterdir())
    except OSError:
        return []
    for entry in entries:
        pid = _parse_suffix_int(entry.name, prefix)
        if pid is None:
            continue
        try:
            if entry.is_symlink() or not entry.is_dir():
                continue
            mtime_ns = entry.stat().st_mtime_ns
        except OSError:
            continue
        backups.append((mtime_ns, pid, entry))
    return backups


def _recover_vendor(vendor: Path) -> Optional[Path]:
    if vendor.exists():
        return None
    backups = _find_backups(vendor)
    if not backups:
        return None
    backups.sort(key=lambda item: (item[0], item[1]))
    _, _, newest = backups[-1]
    try:
        os.replace(newest, vendor)
    except OSError as exc:
        raise FetchWheelsError(
            f"cannot restore vendor backup {newest} to {vendor}: {exc}"
        ) from exc
    print(f"Recovered vendor directory from backup {newest.name}.")
    return vendor


def _staging_base_for(vendor: Path, project_root: Path) -> Path:
    try:
        vendor_parent = vendor.parent.resolve()
        if vendor_parent.is_dir():
            if vendor_parent.stat().st_dev != project_root.stat().st_dev:
                return vendor_parent
    except OSError:
        pass
    return project_root


def _cleanup_stale(project_root: Path, staging_base: Path, vendor: Path) -> None:
    now = time.time()
    roots: list[Path] = []
    for root in (project_root, staging_base):
        try:
            resolved = root.resolve()
        except OSError:
            resolved = root
        if resolved not in roots:
            roots.append(resolved)
    prefix = ".vendor-tmp-"
    for root in roots:
        try:
            entries = list(root.glob(prefix + "*"))
        except OSError:
            continue
        for entry in entries:
            pid = _parse_suffix_int(entry.name, prefix)
            try:
                age = now - entry.lstat().st_mtime
            except OSError:
                continue
            if pid is not None:
                if _pid_alive(pid):
                    continue
                _remove_path(entry)
            elif age > STALE_SECONDS:
                _remove_path(entry)
    parent = vendor.parent
    if parent.is_dir():
        backup_prefix = f"{vendor.name}.old."
        try:
            entries = list(parent.glob(backup_prefix + "*"))
        except OSError:
            entries = []
        for entry in entries:
            pid = _parse_suffix_int(entry.name, backup_prefix)
            if pid is None:
                continue
            if _pid_alive(pid):
                continue
            _remove_path(entry)


def _is_installed(vendor: Path, lock: Lock) -> bool:
    marker_path = vendor / ".wheel-lock.json"
    if not marker_path.is_file():
        return False
    try:
        marker = json.loads(marker_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return False
    if not isinstance(marker, dict):
        return False
    marker_hash = (
        marker.get("lock_sha256")
        or marker.get("lock_hash")
        or marker.get("sha256")
    )
    if marker_hash != lock.sha256:
        return False
    for package in lock.packages:
        if not (vendor / _dist_info_dir(package)).is_dir():
            return False
    return True


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            while True:
                chunk = handle.read(65536)
                if not chunk:
                    break
                digest.update(chunk)
    except OSError as exc:
        raise FetchWheelsError(f"cannot read wheel file {path}: {exc}") from exc
    return digest.hexdigest()


def _copy_local_wheel(wheel_dir: Path, package: Package, destination: Path) -> None:
    source = wheel_dir / package.filename
    if not source.is_file():
        raise FetchWheelsError(
            f"wheel not found in --wheel-dir: {package.filename}"
        )
    try:
        shutil.copyfile(source, destination)
    except OSError as exc:
        raise FetchWheelsError(
            f"cannot copy wheel {package.filename} from --wheel-dir: {exc}"
        ) from exc


def _download_wheel(
    package: Package,
    destination: Path,
    opener: Optional[Any],
) -> None:
    attempts = MAX_RETRIES + 1
    last_detail = ""
    for attempt in range(1, attempts + 1):
        try:
            request = urllib.request.Request(
                package.url,
                headers={"User-Agent": USER_AGENT},
            )
            if opener is not None:
                open_callable = getattr(opener, "open", opener)
                response = open_callable(request, timeout=HTTP_TIMEOUT_S)
            else:
                response = urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_S)
            try:
                status = getattr(response, "status", None)
                if status is None:
                    getcode = getattr(response, "getcode", None)
                    if callable(getcode):
                        status = getcode()
                if status is not None:
                    status_int = int(status)
                    if status_int >= 500:
                        raise urllib.error.URLError(f"HTTP {status_int}")
                    if not (200 <= status_int < 300):
                        raise FetchWheelsError(
                            f"download failed for {package.filename}: HTTP {status_int}"
                        )
                with destination.open("wb") as handle:
                    while True:
                        chunk = response.read(65536)
                        if not chunk:
                            break
                        if isinstance(chunk, str):
                            chunk = chunk.encode("utf-8")
                        handle.write(chunk)
                return
            finally:
                close = getattr(response, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:
                        pass
        except FetchWheelsError:
            raise
        except urllib.error.HTTPError as exc:
            if exc.code >= 500 and attempt < attempts:
                last_detail = f"HTTP {exc.code}"
                continue
            raise FetchWheelsError(
                f"download failed for {package.filename}: HTTP {exc.code}"
            ) from exc
        except (
            urllib.error.URLError,
            TimeoutError,
            OSError,
            http.client.HTTPException,
        ) as exc:
            last_detail = str(getattr(exc, "reason", exc))
            if attempt < attempts:
                continue
            raise FetchWheelsError(
                f"download failed for {package.filename} after {attempts} attempts: "
                f"{last_detail}"
            ) from exc
    raise FetchWheelsError(
        f"download failed for {package.filename}: {last_detail}"
    )


def _validate_wheel_zip(package: Package, wheel_path: Path) -> None:
    try:
        archive = zipfile.ZipFile(wheel_path)
    except (OSError, zipfile.BadZipFile) as exc:
        raise FetchWheelsError(
            f"invalid wheel archive {package.filename}: {exc}"
        ) from exc
    with archive:
        infos = archive.infolist()
        if not infos:
            raise FetchWheelsError(
                f"invalid wheel archive {package.filename}: archive is empty"
            )
        for info in infos:
            name = info.filename
            if not name:
                raise FetchWheelsError(
                    f"unsafe wheel member in {package.filename}: empty member name"
                )
            if "\x00" in name or any(ord(ch) < 32 for ch in name):
                raise FetchWheelsError(
                    f"unsafe wheel member in {package.filename}: control character"
                )
            if "\\" in name:
                raise FetchWheelsError(
                    f"unsafe wheel member in {package.filename}: backslash in {name!r}"
                )
            if name.startswith("/") or re.match(r"^[A-Za-z]:", name):
                raise FetchWheelsError(
                    f"unsafe wheel member in {package.filename}: absolute path {name!r}"
                )
            parts = name.split("/")
            if any(part == ".." for part in parts):
                raise FetchWheelsError(
                    f"unsafe wheel member in {package.filename}: parent traversal {name!r}"
                )
            mode = (info.external_attr >> 16) & 0xFFFF
            if mode:
                if stat.S_ISLNK(mode):
                    raise FetchWheelsError(
                        f"unsafe wheel member in {package.filename}: symlink {name!r}"
                    )
                file_type = stat.S_IFMT(mode)
                if file_type not in (0, stat.S_IFREG, stat.S_IFDIR):
                    raise FetchWheelsError(
                        f"unsafe wheel member in {package.filename}: special file {name!r}"
                    )
            if info.flag_bits & 0x1:
                raise FetchWheelsError(
                    f"unsafe wheel member in {package.filename}: encrypted entry {name!r}"
                )


def _extract_wheel(package: Package, wheel_path: Path, destination: Path) -> None:
    destination_root = destination.resolve()
    try:
        with zipfile.ZipFile(wheel_path) as archive:
            for info in archive.infolist():
                target = (destination / info.filename).resolve()
                if target != destination_root and destination_root not in target.parents:
                    raise FetchWheelsError(
                        f"unsafe wheel member in {package.filename}: {info.filename!r}"
                    )
            archive.extractall(destination)
    except FetchWheelsError:
        raise
    except (OSError, zipfile.BadZipFile, RuntimeError) as exc:
        raise FetchWheelsError(
            f"cannot extract wheel {package.filename}: {exc}"
        ) from exc


def _validate_imports(staged_vendor: Path) -> None:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(staged_vendor)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    command = [
        sys.executable,
        "-S",
        "-c",
        "import rich, pygments, markdown_it, mdurl",
    ]
    try:
        result = subprocess.run(
            command,
            env=env,
            cwd=str(staged_vendor.parent),
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise FetchWheelsError(f"import validation could not run: {exc}") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip().splitlines()
        reason = detail[-1] if detail else f"exit code {result.returncode}"
        raise FetchWheelsError(f"import validation failed: {reason}")


def _write_marker(staged_vendor: Path, lock: Lock) -> None:
    marker = {
        "lock_version": lock.lock_version,
        "lock_sha256": lock.sha256,
        "packages": {package.name: package.version for package in lock.packages},
    }
    marker_path = staged_vendor / ".wheel-lock.json"
    try:
        marker_path.write_text(
            json.dumps(marker, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    except OSError as exc:
        raise FetchWheelsError(f"cannot write wheel marker: {exc}") from exc


def _swap_vendor(staged_vendor: Path, vendor: Path) -> None:
    try:
        vendor.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise FetchWheelsError(
            f"cannot create vendor parent directory {vendor.parent}: {exc}"
        ) from exc
    backup = vendor.parent / f"{vendor.name}.old.{os.getpid()}"
    if backup.exists() or backup.is_symlink():
        _remove_path(backup)
        if backup.exists() or backup.is_symlink():
            raise FetchWheelsError(
                f"cannot remove stale backup directory {backup}"
            )
    had_old = vendor.exists() or vendor.is_symlink()
    if had_old:
        try:
            os.replace(vendor, backup)
        except OSError as exc:
            raise FetchWheelsError(
                f"cannot move existing vendor directory to backup {backup}: {exc}"
            ) from exc
    try:
        os.replace(staged_vendor, vendor)
    except Exception as exc:
        restore_error: Optional[Exception] = None
        if had_old:
            try:
                os.replace(backup, vendor)
            except Exception as inner:  # noqa: BLE001 - report rollback failure
                restore_error = inner
        if restore_error is not None:
            raise FetchWheelsError(
                f"cannot replace vendor directory: {exc}; "
                f"backup restore failed: {restore_error}"
            ) from exc
        raise FetchWheelsError(
            f"cannot replace vendor directory: {exc}"
        ) from exc
    if had_old:
        try:
            if backup.is_dir() and not backup.is_symlink():
                shutil.rmtree(backup)
            elif backup.exists() or backup.is_symlink():
                backup.unlink()
        except OSError as exc:
            print(
                f"warning: could not delete old vendor backup {backup}: {exc}",
                file=sys.stderr,
            )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Install the pinned pure-Python wheels from requirements.lock without pip."
    )
    parser.add_argument(
        "--lock",
        default=str(PROJECT_ROOT / "requirements.lock"),
        help="path to requirements.lock (default: <project>/requirements.lock)",
    )
    parser.add_argument(
        "--vendor",
        default=str(PROJECT_ROOT / "vendor"),
        help="destination vendor directory (default: <project>/vendor)",
    )
    parser.add_argument(
        "--wheel-dir",
        default=None,
        help="offline mode: directory containing the exact wheels listed in the lock",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="reinstall even when the vendor directory is already up to date",
    )
    return parser


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    opener: Optional[Any] = None,
    allow_insecure_loopback: bool = False,
) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    lock_path = Path(os.path.abspath(os.fspath(args.lock)))
    vendor = Path(os.path.abspath(os.fspath(args.vendor)))
    wheel_dir = (
        Path(os.path.abspath(os.fspath(args.wheel_dir)))
        if args.wheel_dir is not None
        else None
    )
    try:
        lock = _load_lock(lock_path, allow_insecure_loopback)
        project_root = Path(PROJECT_ROOT).resolve()
        _recover_vendor(vendor)
        staging_base = _staging_base_for(vendor, project_root)
        _cleanup_stale(project_root, staging_base, vendor)
        if not args.force and _is_installed(vendor, lock):
            print(f"Vendor directory is up to date: {vendor}")
            return 0
        if wheel_dir is not None:
            if not wheel_dir.is_dir():
                raise FetchWheelsError(
                    f"--wheel-dir does not exist or is not a directory: {wheel_dir}"
                )
            missing = [
                package.filename
                for package in lock.packages
                if not (wheel_dir / package.filename).is_file()
            ]
            if missing:
                raise FetchWheelsError(
                    "missing wheel(s) in --wheel-dir "
                    f"{wheel_dir}: {', '.join(missing)}"
                )
        pid = os.getpid()
        staging = staging_base / f".vendor-tmp-{pid}"
        counter = 1
        while staging.exists() or staging.is_symlink():
            staging = staging_base / f".vendor-tmp-{pid}-{counter}"
            counter += 1
        try:
            staging.mkdir(parents=True)
            downloads = staging / "downloads"
            downloads.mkdir()
            wheel_files: list[Path] = []
            for package in lock.packages:
                destination = downloads / package.filename
                if wheel_dir is not None:
                    _copy_local_wheel(wheel_dir, package, destination)
                else:
                    _download_wheel(package, destination, opener)
                digest = _sha256_file(destination)
                if digest != package.sha256:
                    raise FetchWheelsError(
                        f"sha256 mismatch for {package.filename}: "
                        f"expected {package.sha256}, got {digest}"
                    )
                wheel_files.append(destination)
            for package, wheel_path in zip(lock.packages, wheel_files):
                _validate_wheel_zip(package, wheel_path)
            staged_vendor = staging / "vendor"
            staged_vendor.mkdir()
            for package, wheel_path in zip(lock.packages, wheel_files):
                _extract_wheel(package, wheel_path, staged_vendor)
            _validate_imports(staged_vendor)
            _write_marker(staged_vendor, lock)
            _swap_vendor(staged_vendor, vendor)
            print(
                f"Installed {len(lock.packages)} wheel(s) into {vendor}"
            )
            return 0
        finally:
            _remove_path(staging)
    except FetchWheelsError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 - CLI must fail cleanly
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
