"""Application lifecycle, single-instance lock and interactive loop."""

from __future__ import annotations

import errno
import json
import os
import re
import shutil
import socket
import stat
import sys
import threading
import time
import uuid
from core import PROJECT_ROOT
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Callable, Mapping

if TYPE_CHECKING:
    from core.settings import SettingsBundle


class InstanceLockError(RuntimeError):
    """Raised when the single-instance lock cannot be acquired."""


class InstanceLock:
    """Single-instance lock with flock and O_EXCL fallback for exFAT/FUSE."""

    def __init__(
        self,
        state_dir: str | os.PathLike[str],
        *,
        clock: Callable[[], float] = time.time,
        hostname: str | None = None,
        stale_after_s: float = 86400.0,
    ) -> None:
        self.state_dir = Path(state_dir)
        self.lock_path = self.state_dir / "agent.lock"
        self.clock = clock
        self.hostname = hostname if hostname is not None else socket.gethostname()
        self.stale_after_s = float(stale_after_s)
        self._fd: int | None = None
        self._mode: str | None = None
        self._held = False

    @property
    def held(self) -> bool:
        return self._held

    @property
    def mode(self) -> str | None:
        return self._mode

    @staticmethod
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
            if exc.errno == errno.ESRCH:
                return False
            return True
        return True

    def _payload(self) -> bytes:
        return json.dumps(
            {"pid": os.getpid(), "started_at": self.clock(), "host": self.hostname},
            separators=(",", ":"),
        ).encode("utf-8")

    def _write_fd(self, fd: int) -> None:
        try:
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, self._payload())
            try:
                os.fsync(fd)
            except OSError:
                pass
        except OSError:
            pass

    def _write_path(self, path: Path) -> None:
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(path, flags, 0o600)
        try:
            os.write(fd, self._payload())
            try:
                os.fsync(fd)
            except OSError:
                pass
        finally:
            os.close(fd)

    def _read_lock_info(self) -> dict[str, Any] | None:
        try:
            st = os.lstat(self.lock_path)
        except OSError:
            return None
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return None
        if st.st_size > 4096:
            return None
        try:
            raw = self.lock_path.read_bytes()
            data = json.loads(raw.decode("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return None
        if not isinstance(data, dict):
            return None
        pid = data.get("pid")
        started = data.get("started_at")
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
            return None
        if isinstance(started, bool) or not isinstance(started, (int, float)):
            return None
        host = data.get("host")
        if host is not None and not isinstance(host, str):
            return None
        return data

    def _acquire_fallback(self) -> bool:
        import fcntl  # noqa: F401 - keep import available for monkeypatched tests

        for _ in range(4):
            try:
                self._write_path(self.lock_path)
                self._mode = "excl"
                self._held = True
                return True
            except FileExistsError:
                info = self._read_lock_info()
                if info is None:
                    raise InstanceLockError("Another instance is already running")
                host = info.get("host")
                if host is not None and host != self.hostname:
                    raise InstanceLockError("Another instance is already running")
                pid = int(info["pid"])
                if self._pid_alive(pid):
                    raise InstanceLockError("Another instance is already running")
                age = float(self.clock()) - float(info["started_at"])
                if age <= self.stale_after_s:
                    raise InstanceLockError("Another instance is already running")
                try:
                    os.unlink(self.lock_path)
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    raise InstanceLockError("Cannot reclaim stale instance lock") from exc
            except OSError as exc:
                raise InstanceLockError("Cannot create instance lock") from exc
        raise InstanceLockError("Another instance is already running")

    def acquire(self) -> bool:
        if self._held:
            return True
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise InstanceLockError("Cannot create state directory for lock") from exc
        import fcntl

        created = False
        fd: int | None = None
        try:
            try:
                flags = os.O_RDWR | os.O_CREAT | os.O_EXCL
                if hasattr(os, "O_NOFOLLOW"):
                    flags |= os.O_NOFOLLOW
                fd = os.open(self.lock_path, flags, 0o600)
                created = True
            except FileExistsError:
                flags = os.O_RDWR
                if hasattr(os, "O_NOFOLLOW"):
                    flags |= os.O_NOFOLLOW
                try:
                    fd = os.open(self.lock_path, flags)
                except OSError as exc:
                    raise InstanceLockError("Cannot open instance lock") from exc
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                unsupported = {
                    errno.ENOLCK,
                    errno.EOPNOTSUPP,
                    getattr(errno, "ENOSYS", -1),
                }
                if exc.errno in unsupported:
                    if created:
                        self._write_fd(fd)
                        os.close(fd)
                        fd = None
                        self._mode = "excl"
                        self._held = True
                        return True
                    os.close(fd)
                    fd = None
                    return self._acquire_fallback()
                os.close(fd)
                fd = None
                raise InstanceLockError("Another instance is already running") from exc
            self._write_fd(fd)
            self._fd = fd
            self._mode = "flock"
            self._held = True
            return True
        except InstanceLockError:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            raise
        except OSError as exc:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            raise InstanceLockError("Cannot acquire instance lock") from exc

    def release(self) -> None:
        if not self._held:
            return
        mode = self._mode
        self._held = False
        self._mode = None
        if mode == "flock":
            fd = self._fd
            self._fd = None
            if fd is not None:
                try:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
                try:
                    os.close(fd)
                except OSError:
                    pass
        elif mode == "excl":
            try:
                info = self._read_lock_info()
                if info is None or int(info.get("pid", -1)) == os.getpid():
                    os.unlink(self.lock_path)
            except OSError:
                pass

    def __enter__(self) -> "InstanceLock":
        self.acquire()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> bool:
        self.release()
        return False


# ---------------------------------------------------------------------------
# Dependency helpers and runtime adapters
# ---------------------------------------------------------------------------


def _dep(deps: Any, name: str, default: Any = None) -> Any:
    if deps is None:
        return default
    if isinstance(deps, Mapping):
        return deps.get(name, default)
    return getattr(deps, name, default)


def _record_field(record: Any, *names: str, default: Any = None) -> Any:
    if isinstance(record, Mapping):
        for name in names:
            if name in record and record[name] is not None:
                return record[name]
        return default
    for name in names:
        value = getattr(record, name, None)
        if value is not None:
            return value
    return default


def _session_reader_wrapper(reader: Any, session: Any) -> Any:
    if session is None:
        return reader

    class _WrappedReader:
        def __init__(self) -> None:
            self._reader = reader
            self._session = session
            self.eof = False

        def wait(self, timeout_s: float) -> Any:
            from ui.input import EOF, Eof, Wakeup

            if self._session.shutdown:
                self.eof = True
                return EOF
            event = self._session.wait(timeout_s, reader=self._reader)
            if self._session.shutdown:
                self.eof = True
                return EOF
            if isinstance(event, (type(EOF), type(Eof))):
                self.eof = True
                return EOF
            if event is not None and type(event).__name__ == "Wakeup":
                self._session.consume_resize()
                return Wakeup()
            return event

        def poll_key(self, timeout_s: float = 0.0) -> Any:
            from ui.input import EOF, Eof

            if self._session.shutdown:
                self.eof = True
                return EOF
            event = self._reader.poll_key(timeout_s)
            if isinstance(event, (type(EOF), type(Eof))):
                self.eof = True
            return event

        def __getattr__(self, item: str) -> Any:
            return getattr(self._reader, item)

    return _WrappedReader()


class AppRunnerProxy:
    """Attach UI busy state, key polling and cancellation to OperationRunner."""

    def __init__(self, runner: Any, ui: Any, reader: Any = None, session: Any = None) -> None:
        self._runner = runner
        self.ui = ui
        self.reader = reader
        self.session = session
        self.stuck = False
        self.eof = False

    @property
    def busy(self) -> bool:
        if self._runner is None:
            return False
        return bool(getattr(self._runner, "busy", False))

    def _cancel_runner(self) -> None:
        if self._runner is not None and hasattr(self._runner, "cancel"):
            try:
                self._runner.cancel()
            except Exception:
                pass

    def cancel(self) -> None:
        self._cancel_runner()
        request = getattr(self.ui, "_request_cancel", None)
        if callable(request):
            try:
                request()
            except Exception:
                pass

    def wait(self, timeout_s: float | None = None) -> Any:
        if self._runner is not None and hasattr(self._runner, "wait"):
            try:
                return self._runner.wait(timeout_s)
            except Exception:
                return None
        return None

    def close(self, timeout_s: float = 2.0) -> bool:
        if self._runner is not None and hasattr(self._runner, "close"):
            try:
                return bool(self._runner.close(timeout_s))
            except Exception:
                return False
        return True

    def _poll_keys(self) -> None:
        if self.session is not None and getattr(self.session, "shutdown", False):
            self.eof = True
            self._cancel_runner()
            request = getattr(self.ui, "_request_cancel", None)
            if callable(request):
                try:
                    request()
                except Exception:
                    pass
            return
        if self.reader is None:
            return
        poll = getattr(self.reader, "poll_key", None)
        if not callable(poll):
            return
        from ui.input import EOF, Eof

        for _ in range(32):
            try:
                event = poll(0.0)
            except Exception:
                break
            if event is None:
                break
            if isinstance(event, (type(EOF), type(Eof))):
                self.eof = True
                break
            if type(event).__name__ == "Wakeup":
                continue
            try:
                self.ui.handle_key(event)
            except Exception:
                pass
            if getattr(self.ui, "cancel_requested", False):
                break

    def _tick(self, user_tick: Callable[[], Any] | None) -> bool:
        self._poll_keys()
        if user_tick is not None:
            try:
                if user_tick():
                    return True
            except Exception:
                pass
        return bool(getattr(self.ui, "cancel_requested", False))

    def _render(self, user_render: Callable[[], Any] | None) -> None:
        if user_render is not None:
            try:
                user_render()
            except Exception:
                pass
        refresh = getattr(self.ui, "refresh", None)
        if callable(refresh):
            try:
                refresh(force=True)
            except Exception:
                pass

    def run(
        self,
        kind: str,
        work: Callable[[Callable[[str, dict], None], Any], Any],
        *,
        on_event: Callable[[Any], Any] | None = None,
        on_tick: Callable[[], Any] | None = None,
        on_render: Callable[[], Any] | None = None,
    ) -> Any:
        from core.worker import OperationCancelled, OperationResult, ProgressEvent, WorkerStuckError

        if self._runner is None:
            cancel = threading.Event()

            def emit(stage: str, payload: Mapping[str, Any] | None = None) -> None:
                event = ProgressEvent("sync", str(stage), dict(payload or {}))
                if on_event is not None:
                    try:
                        on_event(event)
                    except Exception:
                        pass

            try:
                value = work(emit, cancel)
            except OperationCancelled:
                return OperationResult("sync", "cancelled", cancelled=True)
            except BaseException as exc:
                return OperationResult("sync", "error", error=exc)
            return OperationResult("sync", "ok", value=value)
        activity = {
            "llm": "busy.thinking",
            "search": "busy.searching",
            "download": "busy.downloading",
            "extract": "busy.extracting",
        }.get(kind, "busy.working")
        set_busy = getattr(self.ui, "set_busy", None)
        if callable(set_busy):
            try:
                set_busy(activity=activity, progress=None, cancel_callback=self._cancel_runner)
            except Exception:
                pass

        def event_cb(event: Any) -> None:
            if on_event is not None:
                try:
                    on_event(event)
                except Exception:
                    pass
            stage = getattr(event, "stage", "")
            payload = getattr(event, "payload", {}) or {}
            if stage in ("download", "extract", "search", "progress"):
                show = getattr(self.ui, "show_progress", None)
                if callable(show):
                    try:
                        show(payload)
                    except Exception:
                        pass

        def tick_cb() -> bool:
            return self._tick(on_tick)

        def render_cb() -> None:
            self._render(on_render)

        result: Any = None
        try:
            run_method = getattr(self._runner, "run", None)
            if callable(run_method):
                try:
                    result = run_method(
                        kind,
                        work,
                        on_event=event_cb,
                        on_tick=tick_cb,
                        on_render=render_cb,
                    )
                except TypeError:
                    result = run_method(kind, work)
            elif callable(self._runner):
                result = self._runner(work)
            else:
                raise RuntimeError("invalid operation runner")
        except WorkerStuckError as exc:
            self.stuck = True
            show = getattr(self.ui, "show_message", None)
            if callable(show):
                try:
                    show("errors.worker_stuck")
                except Exception:
                    pass
            result = OperationResult("stuck", "error", error=exc)
        except BaseException as exc:
            result = OperationResult("proxy", "error", error=exc)
        finally:
            if self.stuck:
                if callable(set_busy):
                    try:
                        set_busy(activity="errors.worker_stuck", progress=None, cancel_callback=None)
                    except Exception:
                        pass
            else:
                clear = getattr(self.ui, "clear_busy", None)
                if callable(clear):
                    try:
                        clear()
                    except Exception:
                        pass
        return result


# ---------------------------------------------------------------------------
# App helpers
# ---------------------------------------------------------------------------


def _translator_message(translator: Any, key: str, default: str, **kwargs: Any) -> str:
    if translator is not None:
        try:
            text = translator.t(key, **kwargs)
            if isinstance(text, str) and text and text != key:
                return text
        except Exception:
            pass
    return default


def _translator_plural_message(
    translator: Any, key: str, number: Any, default: str, **kwargs: Any
) -> str:
    if translator is not None:
        try:
            tn = getattr(translator, "tn", None)
            if callable(tn):
                text = tn(key, number, **kwargs)
                if isinstance(text, str) and text and text != key:
                    return text
        except Exception:
            pass
    return default


def _reader_eof(reader: Any) -> bool:
    if reader is None:
        return True
    return bool(getattr(reader, "eof", False))


_COMMON_SYSTEMS = (
    "fbneo",
    "mame",
    "nes",
    "snes",
    "gb",
    "gba",
    "n64",
    "megadrive",
    "segacd",
    "dreamcast",
    "psx",
    "psp",
    "neogeo",
)
_SYSTEM_CONFIDENCE_THRESHOLD = 0.5


def _close_history_panel(ui: Any) -> None:
    if not getattr(ui, "history_active", False):
        return
    close_history = getattr(ui, "close_history", None)
    if callable(close_history):
        try:
            close_history()
            return
        except Exception:
            pass
    for attr, value in (
        ("history_active", False),
        ("history_records", []),
        ("history_index", 0),
        ("history_scroll", 0),
        ("history_menu", None),
        ("history_confirm", False),
        ("history_confirm_index", 0),
        ("history_status", ""),
        ("_pending_history_redownload", None),
    ):
        try:
            setattr(ui, attr, value)
        except Exception:
            pass
    try:
        ui._dirty = True
    except Exception:
        pass


def _close_modals(ui: Any) -> None:
    close_keyboard = getattr(ui, "close_keyboard", None)
    if callable(close_keyboard):
        try:
            close_keyboard()
        except Exception:
            pass
    close_system_dropdown = getattr(ui, "close_system_dropdown", None)
    if callable(close_system_dropdown) and getattr(ui, "system_dropdown_open", False):
        try:
            close_system_dropdown(cancel=True)
        except Exception:
            pass
    if getattr(ui, "confirm_active", False):
        finish = getattr(ui, "_finish_confirm", None)
        if callable(finish):
            try:
                finish(False)
            except Exception:
                pass
    if getattr(ui, "selection_active", False):
        cancel = getattr(ui, "_cancel_selection", None)
        if callable(cancel):
            try:
                cancel()
            except Exception:
                pass
    if getattr(ui, "settings_open", False):
        close_settings = getattr(ui, "close_settings", None)
        if callable(close_settings):
            try:
                close_settings()
            except Exception:
                pass
    _close_history_panel(ui)


def _register_local_paths(text: str, provenance: Any, turn_id: str) -> None:
    candidates: list[str] = []
    quoted = re.findall(r'"([^"]+)"|\'([^\']+)\'', text)
    for first, second in quoted:
        candidates.append(first or second)
    for token in text.split():
        cleaned = token.strip(" \t\r\n.,;:!?()[]{}\"'")
        if cleaned and not cleaned.lower().startswith(("http://", "https://")):
            candidates.append(cleaned)
    seen: set[str] = set()
    for raw in candidates:
        if not raw or raw in seen:
            continue
        seen.add(raw)
        if not ("/" in raw or "\\" in raw or raw.startswith("~") or "." in raw):
            continue
        try:
            path = Path(os.path.expanduser(raw))
            st = os.lstat(path)
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode) and not stat.S_ISLNK(st.st_mode):
            provenance.register_local_file(path, turn_id)


def _format_options(pending: list[Any], limit: int, Option: Any) -> list[Any]:
    options: list[Any] = []
    for index, candidate in enumerate(pending[:limit], start=1):
        raw_verified = getattr(candidate, "dat_verified", False)
        if isinstance(raw_verified, str):
            dat_verified = raw_verified.strip().casefold() in (
                "1",
                "true",
                "yes",
                "on",
            )
        else:
            dat_verified = bool(raw_verified)
        dat_name = str(getattr(candidate, "dat_name", None) or "")
        try:
            option = Option(
                index=index,
                title=str(getattr(candidate, "title", "") or ""),
                region=getattr(candidate, "region", None),
                size_bytes=getattr(candidate, "size_bytes", None),
                source=str(getattr(candidate, "provider", "archive_org") or "archive_org"),
                filename=str(getattr(candidate, "filename", "") or ""),
                system=str(getattr(candidate, "system", "") or ""),
                dat_verified=dat_verified,
                dat_name=dat_name,
            )
        except Exception:
            option = SimpleNamespace(
                index=index,
                title=str(getattr(candidate, "title", "") or ""),
                region=getattr(candidate, "region", None),
                size_bytes=getattr(candidate, "size_bytes", None),
                source=str(getattr(candidate, "provider", "archive_org") or "archive_org"),
                filename=str(getattr(candidate, "filename", "") or ""),
                system=str(getattr(candidate, "system", "") or ""),
                dat_verified=dat_verified,
                dat_name=dat_name,
            )
        options.append(option)
    return options


def _print_tool_result(ui: Any, translator: Any, result: Mapping[str, Any]) -> None:
    if not isinstance(result, Mapping):
        return
    if "status" not in result and "error" in result:
        code = str(result.get("error", "internal_error"))
        message = _translator_message(translator, f"errors.tool.{code}", str(result.get("hint") or code))
        ui.print_transcript(message)
        return
    status = result.get("status")
    if status == "dry_run":
        path = str(result.get("path") or "")
        ui.print_transcript(_translator_message(translator, "download.dry_run", f"Dry run: would save to {path}.", path=path))
        return
    if status == "done":
        path = str(result.get("path") or "")
        files = list(result.get("files") or [])
        if files:
            count = len(files)
            default = (
                f"Saved {count} file to {path}."
                if count == 1
                else f"Saved {count} files to {path}."
            )
            message = _translator_plural_message(
                translator,
                "download.success_files",
                count,
                default,
                count=count,
                path=path,
            )
        else:
            message = _translator_message(translator, "download.success", f"Saved to {path}.", path=path)
        ui.print_transcript(message)
        m3u_path = result.get("m3u_path")
        if m3u_path:
            ui.print_transcript(
                _translator_message(translator, "download.m3u_notice", f"Playlist generated: {m3u_path}.", path=m3u_path)
            )
        ui.print_transcript(
            _translator_message(
                translator,
                "download.gamelist_notice",
                "Refresh the gamelist or restart EmulationStation to see the change.",
            )
        )
        return
    if status == "cancelled":
        ui.print_transcript(_translator_message(translator, "download.cancelled", "Download cancelled."))
        return
    if status == "failed":
        code = str(result.get("error") or "download_failed")
        localized = _translator_message(translator, f"errors.tool.{code}", code).rstrip(".")
        ui.print_transcript(
            _translator_message(translator, "download.failed", f"Download failed: {localized}.", error=localized)
        )
        hint = result.get("hint")
        if hint:
            ui.print_transcript(str(hint))
        return


def _download_candidate(
    ctx: Any,
    registry: Mapping[str, Any],
    ui: Any,
    translator: Any,
    index: int,
    *,
    quiet_confirmation_cancel: bool = False,
) -> Mapping[str, Any]:
    result = registry["download_rom"](candidate_index=index)
    if not (
        quiet_confirmation_cancel
        and isinstance(result, Mapping)
        and result.get("error") == "confirmation_cancelled"
    ):
        _print_tool_result(ui, translator, result)
    return result


def _group_options_by_system(options: list[Any]) -> list[Any]:
    systems = {
        str(getattr(option, "system", "") or "")
        for option in options
    }
    systems.discard("")
    if len(systems) <= 1:
        return options
    for option in options:
        try:
            option.group = str(getattr(option, "system", "") or "")
        except Exception:
            pass
    return options


def _selection_flow(ctx: Any, registry: Mapping[str, Any], ui: Any, translator: Any, Option: Any) -> bool:
    """Show pending candidates and download the selected one; return True if EOF."""
    pending = ctx.provenance.get_pending()
    if not pending:
        return False
    limit = max(1, int(getattr(ctx.cfg.ui, "max_results", 8)))
    options = _group_options_by_system(_format_options(pending, limit, Option))
    keywords = getattr(ctx, "keywords", {})
    from core.selector import select_from_text

    def resolve_text(text: str) -> int | None:
        return select_from_text(text, pending, keywords)

    title = _translator_message(translator, "selection.title", "Candidates")
    position = 0
    while True:
        if getattr(ui, "_quit_requested", False):
            return True
        selected = ui.select(
            options,
            title,
            resolve_text=resolve_text,
            initial_index=position,
        )
        if getattr(ui, "_quit_requested", False):
            return True
        if selected is None:
            return _reader_eof(getattr(ui, "key_reader", None))
        try:
            index = int(selected)
        except (TypeError, ValueError):
            return False
        position = max(0, min(len(options) - 1, index - 1))
        for candidate_position, option in enumerate(options):
            try:
                option_index = int(getattr(option, "index", candidate_position + 1))
            except (TypeError, ValueError):
                continue
            if option_index == index:
                position = candidate_position
                break
        result = _download_candidate(
            ctx,
            registry,
            ui,
            translator,
            index,
            quiet_confirmation_cancel=True,
        )
        if getattr(ui, "_quit_requested", False):
            return True
        if isinstance(result, Mapping) and result.get("error") == "confirmation_cancelled":
            clear = getattr(ctx.provenance, "clear_rejections", None)
            if callable(clear):
                try:
                    clear(getattr(ctx, "turn_id", ""))
                except Exception:
                    pass
            continue
        return False


def _ask_system(ui: Any, translator: Any, systems: Mapping[str, Any], Option: Any) -> str | None:
    common = list(_COMMON_SYSTEMS)
    names = [name for name in common if name in systems and bool(getattr(systems[name], "downloadable", True))]
    if not names:
        names = [name for name in sorted(systems) if bool(getattr(systems[name], "downloadable", True))][:12]
    options = [
        Option(
            index=i + 1,
            title=name,
            region=None,
            size_bytes=None,
            source="",
            filename="",
            system=name,
        )
        for i, name in enumerate(names)
    ]
    selected = ui.select(options, _translator_message(translator, "local.ask_system", "Which system is it for?"))
    if selected is None:
        return None
    try:
        pos = int(selected) - 1
    except (TypeError, ValueError):
        return None
    if 0 <= pos < len(names):
        return names[pos]
    return None


def _downloadable_system(system: Any, systems: Mapping[str, Any]) -> str | None:
    if not isinstance(system, str) or not system.strip():
        return None
    from core.systems import normalize_system_name

    canonical = normalize_system_name(system, systems)
    if canonical is None:
        return None
    info = systems.get(canonical)
    if info is None or not bool(getattr(info, "downloadable", True)):
        return None
    return canonical


def _detected_system_suggestions(detection: Any, systems: Mapping[str, Any]) -> list[str]:
    ranked: list[tuple[str, float, int]] = []
    order: dict[str, int] = {}

    def add(name: Any, confidence: Any = 0.0) -> None:
        canonical = _downloadable_system(name, systems)
        if canonical is None:
            return
        try:
            value = float(confidence or 0.0)
        except (TypeError, ValueError):
            value = 0.0
        if canonical in order:
            index = order[canonical]
            existing_name, existing_confidence, existing_order = ranked[index]
            if value > existing_confidence:
                ranked[index] = (existing_name, value, existing_order)
            return
        order[canonical] = len(ranked)
        ranked.append((canonical, value, len(ranked)))

    if detection is not None:
        add(
            getattr(detection, "system", None),
            getattr(detection, "confidence", 0.0),
        )
        for alternative in getattr(detection, "alternatives", None) or []:
            if isinstance(alternative, Mapping):
                add(
                    alternative.get("system"),
                    alternative.get("confidence", 0.0),
                )
            else:
                add(
                    getattr(alternative, "system", None),
                    getattr(alternative, "confidence", 0.0),
                )
    ranked.sort(key=lambda item: (-item[1], item[2]))
    suggestions = [name for name, _confidence, _order in ranked]
    for name in _COMMON_SYSTEMS:
        canonical = _downloadable_system(name, systems)
        if canonical is not None and canonical not in suggestions:
            suggestions.append(canonical)
    if not suggestions:
        for name in sorted(systems):
            canonical = _downloadable_system(name, systems)
            if canonical is not None and canonical not in suggestions:
                suggestions.append(canonical)
            if len(suggestions) >= 12:
                break
    return suggestions


def _resolve_direct_system(
    title: str,
    manual_system: Any,
    explicit_system: Any,
    ctx: Any,
    ui: Any,
    translator: Any,
    Option: Any,
    *,
    search_all: bool = False,
    allow_all: bool = True,
) -> tuple[str | None, bool, bool]:
    """Resolve the search scope; return (system, eof, use_all_systems)."""
    from tools.system_detector import detect_system

    systems = ctx.systems
    if isinstance(manual_system, str) and manual_system.strip():
        canonical = _downloadable_system(manual_system, systems)
        if canonical is None:
            ui.print_transcript(
                _translator_message(translator, "errors.tool.unknown_system", "Unknown system.")
            )
        return canonical, False, False
    if isinstance(explicit_system, str) and explicit_system.strip():
        canonical = _downloadable_system(explicit_system, systems)
        if canonical is None:
            ui.print_transcript(
                _translator_message(translator, "errors.tool.unknown_system", "Unknown system.")
            )
        return canonical, False, False
    if search_all and allow_all:
        return None, False, True
    detection = detect_system(title, systems)
    top = _downloadable_system(getattr(detection, "system", None), systems)
    try:
        confidence = float(getattr(detection, "confidence", 0.0) or 0.0)
    except (TypeError, ValueError):
        confidence = 0.0
    if top is not None and confidence >= _SYSTEM_CONFIDENCE_THRESHOLD:
        return top, False, False
    suggestions = _detected_system_suggestions(detection, systems)
    choose = getattr(ui, "choose_system", None)
    if callable(choose):
        try:
            chosen = choose(
                suggestions,
                title=_translator_message(
                    translator, "canvas.home.system_title", "Choose system"
                ),
            )
        except Exception:
            chosen = None
        if not isinstance(chosen, str) or not chosen.strip():
            return None, _reader_eof(getattr(ui, "key_reader", None)), False
        canonical = _downloadable_system(chosen, systems)
        if canonical is None:
            ui.print_transcript(
                _translator_message(translator, "errors.tool.unknown_system", "Unknown system.")
            )
        return canonical, False, False
    system = _ask_system(ui, translator, systems, Option)
    if not system:
        return None, _reader_eof(getattr(ui, "key_reader", None)), False
    canonical = _downloadable_system(system, systems)
    if canonical is None:
        ui.print_transcript(
            _translator_message(translator, "errors.tool.unknown_system", "Unknown system.")
        )
    return canonical, False, False


def _search_direct_title(
    ctx: Any,
    registry: Mapping[str, Any],
    ui: Any,
    translator: Any,
    Option: Any,
    *,
    title: str,
    system: str | None,
    region: str | None,
    all_systems: bool = False,
) -> bool:
    if all_systems and system is None:
        ui.print_transcript(
            _translator_message(
                translator,
                "local.searching_all",
                f"Searching {title} across all consoles...",
                title=title,
            )
        )
    else:
        info = ctx.systems.get(system)
        if info is None or not bool(getattr(info, "downloadable", True)):
            ui.print_transcript(
                _translator_message(translator, "errors.tool.unknown_system", "Unknown system.")
            )
            return False
        ui.print_transcript(
            _translator_message(
                translator,
                "local.searching_title",
                f"Searching {title} ({system})...",
                title=title,
                system=system,
            )
        )
    if all_systems:
        result = registry["search_roms"](
            query=title, system=None, region=region, all_systems=True
        )
    else:
        result = registry["search_roms"](query=title, system=system, region=region)
    if "error" in result:
        code = str(result.get("error"))
        ui.print_transcript(
            _translator_message(translator, f"errors.tool.{code}", str(result.get("hint") or code))
        )
        return False
    if int(result.get("count", 0)) <= 0:
        ui.print_transcript(_translator_message(translator, "local.no_results", "No good results found."))
        return False
    predictor = getattr(ctx, "predictor", None)
    if predictor is not None:
        for candidate in ctx.provenance.get_pending():
            try:
                predictor.learn_from_title(getattr(candidate, "title", ""))
            except Exception:
                pass
    return _selection_flow(ctx, registry, ui, translator, Option)


def _run_direct_search_flow(
    text: str,
    ctx: Any,
    registry: Mapping[str, Any],
    ui: Any,
    translator: Any,
    Option: Any,
) -> bool:
    """Search-first SDL route: plain titles need no verb and bypass the LLM."""
    if not isinstance(text, str) or not text.strip():
        return False
    from core.intent import parse_intent

    raw = text.strip()
    turn_id = getattr(ctx, "turn_id", "")
    urls = ctx.provenance.get_user_urls(turn_id) if turn_id else []
    intent = parse_intent(raw, ctx.systems, getattr(ctx, "keywords", {}))
    action = getattr(intent, "action", None)
    title = getattr(intent, "title", None)
    explicit_system = getattr(intent, "system", None) if action in ("search", "download") else None
    region = getattr(intent, "region", None) if action in ("search", "download") else None
    manual_system = getattr(ui, "selected_system", None)
    search_all = bool(getattr(ui, "search_all_systems", False))
    if urls:
        url = urls[0]
        detect_text = title if isinstance(title, str) and title.strip() else url
        system, eof, _use_all = _resolve_direct_system(
            detect_text,
            manual_system,
            explicit_system,
            ctx,
            ui,
            translator,
            Option,
            search_all=search_all,
            allow_all=False,
        )
        if system is None:
            return eof
        result = registry["download_rom"](url=url, system=system)
        _print_tool_result(ui, translator, result)
        return False
    if action in ("search", "download") and isinstance(title, str) and title.strip():
        search_title = title.strip()
    else:
        search_title = raw
        region = None
        explicit_system = None
    system, eof, use_all = _resolve_direct_system(
        search_title,
        manual_system,
        explicit_system,
        ctx,
        ui,
        translator,
        Option,
        search_all=search_all,
        allow_all=True,
    )
    if use_all:
        return _search_direct_title(
            ctx,
            registry,
            ui,
            translator,
            Option,
            title=search_title,
            system=None,
            region=region,
            all_systems=True,
        )
    if system is None:
        return eof
    return _search_direct_title(
        ctx,
        registry,
        ui,
        translator,
        Option,
        title=search_title,
        system=system,
        region=region,
    )


def _run_local_flow(
    text: str,
    ctx: Any,
    registry: Mapping[str, Any],
    ui: Any,
    translator: Any,
    Option: Any,
) -> bool:
    """Handle a turn without the LLM; return True if EOF was reached."""
    from core.intent import parse_intent
    from tools.system_detector import detect_system

    intent = parse_intent(text, ctx.systems, getattr(ctx, "keywords", {}))
    turn_id = getattr(ctx, "turn_id", "")
    urls = ctx.provenance.get_user_urls(turn_id) if turn_id else []
    if intent.action in ("confirm", "cancel"):
        return False
    if intent.action == "unknown":
        if urls:
            intent = SimpleNamespace(action="download", title=None, system=None, region=None)
        else:
            ui.print_transcript(_translator_message(translator, "local.unknown", "I did not understand that."))
            return False
    if intent.action in ("download", "search"):
        if urls and intent.action == "download":
            url = urls[0]
            system = intent.system
            if not system:
                detected = detect_system(intent.title or url, ctx.systems)
                if detected.system and detected.confidence >= 0.5:
                    system = detected.system
            if not system:
                system = _ask_system(ui, translator, ctx.systems, Option)
                if not system:
                    return _reader_eof(getattr(ui, "key_reader", None))
            info = ctx.systems.get(system)
            if info is None or not bool(getattr(info, "downloadable", True)):
                ui.print_transcript(_translator_message(translator, "errors.tool.unknown_system", "Unknown system."))
                return False
            result = registry["download_rom"](url=url, system=system)
            _print_tool_result(ui, translator, result)
            return False
        title = intent.title
        if not title:
            ui.print_transcript(_translator_message(translator, "local.unknown", "I did not understand that."))
            return False
        system = intent.system
        if not system:
            detected = detect_system(title, ctx.systems)
            if detected.system and detected.confidence >= 0.5:
                system = detected.system
            else:
                system = _ask_system(ui, translator, ctx.systems, Option)
                if not system:
                    return _reader_eof(getattr(ui, "key_reader", None))
        info = ctx.systems.get(system)
        if info is None or not bool(getattr(info, "downloadable", True)):
            ui.print_transcript(_translator_message(translator, "errors.tool.unknown_system", "Unknown system."))
            return False
        ui.print_transcript(
            _translator_message(translator, "local.understood", f"Understood: {title} ({system}). Searching...", title=title, system=system)
        )
        result = registry["search_roms"](query=title, system=system, region=intent.region)
        if "error" in result:
            code = str(result.get("error"))
            ui.print_transcript(_translator_message(translator, f"errors.tool.{code}", str(result.get("hint") or code)))
            return False
        if int(result.get("count", 0)) <= 0:
            ui.print_transcript(_translator_message(translator, "local.no_results", "No good results found."))
            return False
        predictor = getattr(ctx, "predictor", None)
        if predictor is not None:
            for candidate in ctx.provenance.get_pending():
                try:
                    predictor.learn_from_title(getattr(candidate, "title", ""))
                except Exception:
                    pass
        return _selection_flow(ctx, registry, ui, translator, Option)
    if intent.action == "help":
        show = getattr(ui, "show_help", None)
        if callable(show):
            show()
    elif intent.action == "systems":
        show = getattr(ui, "show_systems", None)
        if callable(show):
            show(ctx.systems)
    elif intent.action == "history":
        show = getattr(ui, "show_history", None)
        if callable(show):
            show(ctx.state.load_history())
    elif intent.action == "space":
        from tools.download import check_space

        space = check_space(
            ctx.cfg.paths.effective_temp_dir,
            ctx.cfg.paths.roms_root,
            0,
            0,
            ctx.cfg.download,
        )
        show = getattr(ui, "show_space", None)
        if callable(show):
            show(space)
    else:
        ui.print_transcript(_translator_message(translator, "local.unknown", "I did not understand that."))
    return False


_ARCHIVE_PROBE_URL = "https://archive.org/"
_STARTUP_PROBE_TIMEOUT_S = 3.0
_STARTUP_PROBE_DEADLINE_S = 4.5


def _startup_probe_spec(deps: Any) -> Any:
    probe = _dep(deps, "net_probe", None)
    if probe is not None:
        return probe
    if deps is not None:
        return None
    return "default"


def _run_startup_probe(spec: Any, timeout: float) -> bool:
    if spec == "default":
        from utils.http import probe_https

        probe = probe_https
    else:
        probe = spec
    return _probe_online(probe, _ARCHIVE_PROBE_URL, timeout)


def _probe_online(probe: Any, url: str, timeout: float) -> bool:
    try:
        outcome = probe(url, timeout=timeout)
    except Exception:
        return False
    if hasattr(outcome, "ok"):
        return bool(getattr(outcome, "ok", False))
    if isinstance(outcome, tuple):
        return bool(outcome[0]) if outcome else False
    return bool(outcome)


def _startup_stage(ui: Any, stage_key: str) -> None:
    if ui is None or getattr(ui, "startup_stage", None) is None:
        return
    setter = getattr(ui, "set_startup_stage", None)
    if callable(setter):
        try:
            setter(stage_key)
            return
        except Exception:
            pass
    try:
        ui.startup_stage = stage_key
        refresh = getattr(ui, "refresh", None)
        if callable(refresh):
            refresh(force=True)
    except Exception:
        pass


def _warn_offline(ui: Any, translator: Any) -> None:
    message = _translator_message(
        translator,
        "startup.offline_short",
        "No Internet connection: searches and downloads will fail until the console is online.",
    )
    try:
        ui.print_transcript(message)
    except Exception:
        pass
    title = _translator_message(
        translator, "startup.offline_title", "No Internet connection"
    )
    rows = [
        (
            "warn",
            _translator_message(
                translator,
                "startup.offline_body",
                "No Internet connection was detected while starting the app.",
            ),
        ),
        (
            "body",
            _translator_message(
                translator,
                "startup.offline_detail",
                "Without a connection the app will not be able to search for or download ROMs.",
            ),
        ),
        (
            "muted",
            _translator_message(
                translator,
                "startup.offline_hint",
                "Connect the console to WiFi and try again; if there is still no network, reopen the app.",
            ),
        ),
    ]
    opener = getattr(ui, "_open_info", None)
    if callable(opener):
        try:
            opener(title, rows)
            return
        except Exception:
            pass
    for _style, text_row in rows:
        try:
            ui.print_transcript(text_row)
        except Exception:
            pass


def run_app(
    cfg: Any,
    deps: Any = None,
    *,
    dry_run: bool | None = None,
    config_path: str | os.PathLike[str] | None = None,
    ui_mode: str = "auto",
    windowed: bool = False,
    settings_bundle: SettingsBundle | None = None,
) -> int:
    """Run the interactive application loop and return the process exit code."""
    from i18n import (
        LANGUAGE_NAMES,
        SUPPORTED_LANGUAGES,
        Translator,
        resolve_initial_language,
    )
    from ui.options import Option

    ui_mode = str(_dep(deps, "ui_mode", ui_mode) or "auto").lower()
    if ui_mode not in ("auto", "sdl", "tui"):
        ui_mode = "auto"
    windowed = bool(_dep(deps, "windowed", windowed)) or os.environ.get(
        "KNULLI_ROM_AGENT_WINDOWED", ""
    ).strip().lower() in ("1", "true", "yes")

    dry_run = bool(dry_run) if dry_run is not None else bool(_dep(deps, "dry_run", False))
    clock = _dep(deps, "clock", time.monotonic)
    real_clock = _dep(deps, "real_clock", time.time)
    battery_reader = _dep(deps, "battery_reader", None)
    if not callable(battery_reader):
        from core.power import read_battery

        battery_reader = read_battery
    wall_clock = _dep(deps, "wall_clock", None)
    if not callable(wall_clock):
        from datetime import datetime

        wall_clock = datetime.now
    injected_ui = _dep(deps, "ui", None)
    console = _dep(deps, "console", None)
    reader = _dep(deps, "key_reader", None)
    session = _dep(deps, "terminal_session", None)
    stdin = _dep(deps, "stdin", sys.stdin)
    stdout = _dep(deps, "stdout", sys.stdout)

    use_sdl = False
    if injected_ui is None:
        if ui_mode == "sdl":
            use_sdl = True
        elif ui_mode == "auto":
            from ui.input import is_tty

            clean_deps = (
                _dep(deps, "console", None) is None
                and _dep(deps, "key_reader", None) is None
                and _dep(deps, "terminal_session", None) is None
                and _dep(deps, "stdin", None) is None
            )
            display_available = bool(
                os.environ.get("DISPLAY")
                or os.environ.get("WAYLAND_DISPLAY")
                or os.environ.get("SDL_VIDEODRIVER")
            )
            interactive_input = is_tty(stdin)
            use_sdl = clean_deps and display_available and (interactive_input or windowed)
        if not use_sdl:
            try:
                import rich  # noqa: F401
            except Exception:
                _write_startup_error(deps, "error: rich is not installed; run scripts/bootstrap.sh")
                return 1

    keywords = json.loads((PROJECT_ROOT / "data" / "keywords.json").read_text(encoding="utf-8"))
    translator = _dep(deps, "translator", None)
    if translator is None:
        translator = Translator(
            cfg.ui.language,
            env=os.environ,
            keywords=keywords,
            fixed=cfg.ui.language in SUPPORTED_LANGUAGES,
        )
    probe_spec = _startup_probe_spec(deps)
    probe_state: dict[str, Any] = {"online": True}
    probe_thread: threading.Thread | None = None
    state_ref: dict[str, Any] = {
        "ui": injected_ui,
        "lock": None,
        "logger": None,
        "session": session,
        "runner_obj": None,
        "proxy": None,
    }
    ui: Any = injected_ui
    exit_code = 0
    cfg_ref: dict[str, Any] = {"cfg": cfg}
    predictor_ref: dict[str, Any] = {"p": None}

    def _initialize_runtime(stage_cb: Any) -> dict[str, Any]:
        stage_cb("startup.stage.data")
        from core.commands import CommandRegistry, command_entries, recent_titles
        from core.state import StateStore
        from core.systems import load_systems
        from core.worker import OperationRunner

        ui_local = state_ref["ui"]
        session_local = state_ref["session"]
        reader_local = reader
        console_local = console

        systems_local = load_systems()

        if not dry_run:
            lock_local = InstanceLock(cfg.paths.state_dir, clock=real_clock)
            state_ref["lock"] = lock_local
            try:
                lock_local.acquire()
            except InstanceLockError as exc:
                reason = str(exc)
                if "Another instance is already running" in reason:
                    message = _translator_message(
                        translator,
                        "errors.instance_lock_busy",
                        "Another instance is already running. Close the other window and try again.",
                    )
                    stream = _dep(deps, "stderr", sys.stderr)
                    try:
                        print(message, file=stream)
                    except Exception:
                        pass
                else:
                    message = _translator_message(
                        translator,
                        "errors.instance_lock_failed",
                        "Could not prepare the state directory: {path}.",
                        path=str(cfg.paths.state_dir),
                    )
                    _write_startup_error(deps, f"error: {message}")
                return {"exit_code": 1}
        state_store = _dep(deps, "state_store", None)
        if state_store is None:
            state_store = StateStore(
                cfg.paths.state_dir,
                history_limit=cfg.state.history_limit,
                lexicon_limit=cfg.state.user_lexicon_limit,
                max_file_bytes=cfg.state.max_state_file_bytes,
                read_only=dry_run,
                clock=real_clock,
            )
        config_path_local = config_path or _dep(deps, "config_path", PROJECT_ROOT / "config.yaml")
        resolution = None
        if _dep(deps, "client", None) is None and _dep(deps, "llm_client", None) is None:
            from core.config import resolve_api_key

            resolution = resolve_api_key(
                cfg,
                env=os.environ,
                project_root=PROJECT_ROOT,
                config_path=config_path_local,
            )
        secret_values = [resolution.key.reveal()] if resolution is not None and resolution.key is not None else []
        if not dry_run:
            cfg.paths.state_dir.mkdir(parents=True, exist_ok=True)
            cfg.paths.effective_temp_dir.mkdir(parents=True, exist_ok=True)
            from core.logging import configure_logging

            logger_local = configure_logging(
                cfg.paths.state_dir,
                max_bytes=cfg.state.log_max_bytes,
                backups=cfg.state.log_backups,
                secrets=secret_values,
            )
            state_ref["logger"] = logger_local
            logger_local.info("KnulliROM-Agent %s starting", "1.0.0")

        stage_cb("startup.stage.files")
        if not dry_run:
            from tools.archive import cleanup_staging_dirs
            from tools.download import cleanup_stale_partials

            max_age_s = cfg.download.cleanup_max_age_h * 3600
            temp_dir = cfg.paths.effective_temp_dir
            cleanup_stale_partials(temp_dir, max_age_s)
            cleanup_dirs = [temp_dir]
            for name in systems_local:
                candidate = Path(cfg.paths.roms_root) / name
                if candidate.is_dir() and not candidate.is_symlink():
                    cleanup_dirs.append(candidate)
            cleanup_staging_dirs(cleanup_dirs, max_age_s)

        stage_cb("startup.stage.tools")
        commands = command_entries()
        messages: list[str] = []
        disk_percent: float | None = None
        predictor: Any = None
        if injected_ui is None:
            predictor = _dep(deps, "predictor", None)
            if predictor is None and bool(cfg.input.predictor):
                from ui.predictor import Predictor

                try:
                    predictor = Predictor(
                        PROJECT_ROOT / "data" / "lexicon",
                        PROJECT_ROOT / "data" / "dict",
                        state_store,
                        keywords,
                        translator.language,
                        max_suggestions=cfg.input.max_suggestions,
                        commands=commands,
                    )
                except Exception:
                    predictor = None
            if not use_sdl:
                from ui.input import is_tty

                if console_local is None:
                    from rich.console import Console

                    color = getattr(cfg.ui, "color", "auto")
                    tty_out = is_tty(stdout)
                    console_local = Console(
                        file=stdout,
                        force_terminal=bool(tty_out or color == "always"),
                        no_color=bool(color == "never"),
                        highlight=False,
                    )
                if reader_local is None and session_local is None:
                    from ui.input import KeyReader, TerminalError, TerminalSession

                    tty_in = is_tty(stdin)
                    if tty_in:
                        try:
                            fd = stdin.fileno() if hasattr(stdin, "fileno") else 0
                            session_local = TerminalSession(fd)
                            session_local.open()
                            state_ref["session"] = session_local
                            reader_local = KeyReader(fd)
                        except TerminalError as exc:
                            _write_startup_error(deps, f"error: {exc}")
                            return {"exit_code": 1}
                        except Exception as exc:
                            _write_startup_error(deps, f"error: terminal initialization failed: {type(exc).__name__}")
                            return {"exit_code": 1}
                    else:
                        reader_local = KeyReader(stdin)
                if session_local is not None and reader_local is not None and not isinstance(reader_local, type(None)):
                    reader_local = _session_reader_wrapper(reader_local, session_local)
                from ui.terminal_ui import TerminalUI

                ui_local = TerminalUI(
                    console_local,
                    translator,
                    cfg,
                    key_reader=reader_local,
                    keywords=keywords,
                    commands=commands,
                    recent_titles_fn=lambda: recent_titles(state_store.load_history(), 8),
                    input_enabled=True,
                    refresh_hz=8,
                    predictor=predictor,
                    clock=clock if callable(clock) else time.monotonic,
                )
                state_ref["ui"] = ui_local
        else:
            predictor = _dep(deps, "predictor", None)
        if ui_local is not None:
            def _delete_history_entry(index: int) -> bool:
                if getattr(state_store, "read_only", False):
                    return False
                delete = getattr(state_store, "delete_history_entry", None)
                if not callable(delete):
                    return False
                try:
                    return bool(delete(index))
                except Exception:
                    return False

            try:
                ui_local.history_delete_fn = _delete_history_entry
            except Exception:
                pass
        predictor_ref["p"] = predictor
        from agent import Agent
        from core.llm import AnthropicCompatibleClient
        from core.models import ProvenanceRegistry, ToolContext
        from core.selector import select_from_text
        from tools import build_tool_registry
        from tools.download import nearest_existing_ancestor

        logger_local = state_ref["logger"]
        if logger_local is not None and resolution is not None:
            english = Translator("en", keywords=keywords)
            for warning in resolution.warnings:
                logger_local.warning("%s", english.t(warning.i18n_key, **warning.params))
        if resolution is not None:
            for warning in resolution.warnings:
                messages.append(translator.t(warning.i18n_key, **warning.params))
        client = _dep(deps, "client", None) or _dep(deps, "llm_client", None)
        if client is None:
            if resolution is not None and resolution.key is not None:
                try:
                    client = AnthropicCompatibleClient(
                        cfg.llm.base_url,
                        resolution.key,
                        cfg.llm.model,
                        timeout_s=cfg.llm.timeout_s,
                        read_timeout_s=cfg.llm.read_timeout_s,
                        retries=cfg.llm.retries,
                        anthropic_version=cfg.llm.anthropic_version,
                        opener=_dep(deps, "llm_opener", None),
                        sleeper=_dep(deps, "sleeper", time.sleep),
                    )
                except Exception:
                    client = None
                    messages.append(translator.t("local_mode.failure"))
            else:
                messages.append(translator.t("local_mode.no_key"))
        try:
            ancestor = nearest_existing_ancestor(cfg.paths.effective_temp_dir)
            usage = shutil.disk_usage(ancestor)
            if usage.total > 0:
                disk_percent = (usage.used / usage.total) * 100.0
        except Exception:
            pass

        runner_obj = _dep(deps, "runner", None)
        if runner_obj is None:
            runner_obj = OperationRunner(clock=clock if callable(clock) else time.monotonic)
        state_ref["runner_obj"] = runner_obj
        proxy = AppRunnerProxy(
            runner_obj,
            ui_local,
            reader=getattr(ui_local, "key_reader", reader_local),
            session=session_local,
        )
        state_ref["proxy"] = proxy
        provenance = _dep(deps, "provenance", None)
        if provenance is None:
            provenance = ProvenanceRegistry(uuid.uuid4().hex[:12], max_candidates=cfg.search.max_candidates)
        search_provider = _dep(deps, "search_provider", _dep(deps, "provider", None))
        if search_provider is None:
            from tools.search import ArchiveOrgProvider

            http_get_json = _dep(deps, "http_get_json", None)
            if http_get_json is not None:
                search_provider = ArchiveOrgProvider(http_get_json=http_get_json)
            else:
                search_provider = ArchiveOrgProvider()
        dat_store = _dep(deps, "dat_store", None)
        if dat_store is None:
            from tools.search import ArchiveOrgProvider

            if isinstance(search_provider, ArchiveOrgProvider):
                from tools.dats import DatStore

                dat_store = DatStore(
                    cfg.paths.state_dir,
                    enabled=cfg.search.dats_enabled,
                    refresh_days=cfg.search.dats_refresh_days,
                    read_only=dry_run,
                )
        ctx = ToolContext(
            cfg=cfg,
            systems=systems_local,
            state=state_store,
            ui=ui_local,
            runner=proxy,
            dry_run=dry_run,
            provenance=provenance,
            dat_store=dat_store,
        )
        ctx.keywords = keywords
        ctx.turn_id = ""
        ctx.predictor = predictor_ref["p"]
        ctx.search_provider = search_provider
        registry = build_tool_registry(ctx)
        agent = Agent(client, registry, ctx) if client is not None else None
        command_registry = CommandRegistry()
        command_ctx = SimpleNamespace(
            translator=translator,
            configured_language=cfg.ui.language,
            state=state_store,
            cfg=cfg,
            check_space=None,
            language=translator.language,
        )

        def _set_cfg(new_cfg: Any) -> None:
            cfg_ref["cfg"] = new_cfg
            ctx.cfg = new_cfg
            if ui_local is not None:
                try:
                    ui_local.cfg = new_cfg
                except Exception:
                    pass
            command_ctx.cfg = new_cfg
            command_ctx.configured_language = new_cfg.ui.language

        def _publish_predictor(predictor: Any) -> None:
            predictor_ref["p"] = predictor
            ctx.predictor = predictor
            if hasattr(ui_local, "set_predictor"):
                try:
                    ui_local.set_predictor(predictor)
                except Exception:
                    pass

        def _predictor_factory() -> Any:
            existing = predictor_ref.get("p")
            if existing is not None:
                setter = getattr(existing, "set_language", None)
                if callable(setter):
                    setter(translator.language)
                return existing
            cfg_local = cfg_ref["cfg"]
            from ui.predictor import Predictor

            built = Predictor(
                PROJECT_ROOT / "data" / "lexicon",
                PROJECT_ROOT / "data" / "dict",
                state_store,
                keywords,
                translator.language,
                max_suggestions=cfg_local.input.max_suggestions,
                commands=commands,
            )
            setter = getattr(built, "set_language", None)
            if callable(setter):
                setter(translator.language)
            return built

        if settings_bundle is not None and hasattr(ui_local, "settings_open"):
            from core import diagnostics as diagnostics_module
            from core.settings import SettingsReadOnlyError
            from core.settings_controller import SettingsController
            from i18n.format import format_time

            def _diagnostics_rows(cancel: Any) -> list[tuple[str, str, str]]:
                cfg_now = cfg_ref["cfg"]
                settings_path = settings_bundle.path
                return diagnostics_module.run_diagnostics(
                    cfg_now,
                    translator,
                    env=os.environ,
                    net_probe=_dep(deps, "net_probe", None),
                    battery_reader=battery_reader,
                    settings_path=settings_path,
                    settings_source=(
                        "file" if settings_path.exists() else "defaults"
                    ),
                    state_dir=cfg_now.paths.state_dir,
                    temp_dir=cfg_now.paths.effective_temp_dir,
                    cancel=cancel,
                    config_path=config_path_local,
                )

            def _diagnostics_runner(
                cancel: Any,
            ) -> list[tuple[str, str, str]]:
                return _diagnostics_rows(cancel)

            def _report_writer(cancel: Any) -> Path | None:
                if dry_run or settings_bundle.read_only:
                    raise SettingsReadOnlyError(
                        "export_report is not available in read-only mode"
                    )
                cfg_now = cfg_ref["cfg"]
                rows = _diagnostics_rows(cancel)
                if cancel.is_set():
                    return None
                stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
                secret_values = (
                    [resolution.key.reveal()]
                    if resolution is not None and resolution.key is not None
                    else []
                )
                return diagnostics_module.write_report(
                    cfg_now.paths.state_dir / f"diagnostics-{stamp}.txt",
                    cfg_now,
                    translator,
                    rows,
                    env=os.environ,
                    log_path=cfg_now.paths.log_file,
                    secrets=secret_values,
                    config_path=config_path_local,
                )

            controller = SettingsController(
                file_cfg=settings_bundle.file_cfg,
                cli_overrides=settings_bundle.overrides,
                settings=settings_bundle.settings,
                settings_path=settings_bundle.path,
                read_only=bool(settings_bundle.read_only or dry_run),
                translator=translator,
                ui=ui_local,
                cfg_sink=_set_cfg,
                predictor_factory=_predictor_factory,
                predictor_sink=_publish_predictor,
                dat_store=dat_store,
                state_store=state_store,
                diagnostics_runner=_diagnostics_runner,
                report_writer=_report_writer,
                temp_dir=cfg.paths.effective_temp_dir,
                theme_override=settings_bundle.theme_override,
            )
            ui_local.settings_controller = controller
            apply_initial = getattr(controller, "apply_initial", None)
            if callable(apply_initial):
                try:
                    apply_initial()
                except Exception:
                    pass
            else:
                try:
                    ui_local.set_theme(controller.get("theme"))
                except Exception:
                    pass
            set_tick_callback = getattr(ui_local, "set_tick_callback", None)
            if callable(set_tick_callback):
                last_battery_at: float | None = None
                last_clock_text: str | None = None

                def _tick(now: Any) -> None:
                    nonlocal last_battery_at, last_clock_text
                    try:
                        current = float(now)
                    except (TypeError, ValueError):
                        current = None
                    if bool(getattr(ui_local, "show_battery", False)):
                        if current is not None and (
                            last_battery_at is None
                            or current - last_battery_at >= 30.0
                        ):
                            last_battery_at = current
                            try:
                                status = battery_reader()
                            except Exception:
                                status = None
                            setter = getattr(ui_local, "set_battery", None)
                            if callable(setter):
                                try:
                                    setter(status)
                                except Exception:
                                    pass
                    if bool(getattr(ui_local, "show_clock", False)):
                        try:
                            text = format_time(
                                wall_clock(), translator.language
                            )
                        except Exception:
                            text = None
                        if isinstance(text, str) and text != last_clock_text:
                            last_clock_text = text
                            setter = getattr(ui_local, "set_clock_text", None)
                            if callable(setter):
                                try:
                                    setter(text)
                                except Exception:
                                    pass

                set_tick_callback(_tick)
        return {
            "ui": ui_local,
            "systems": systems_local,
            "state_store": state_store,
            "resolution": resolution,
            "commands": commands,
            "predictor": predictor_ref["p"],
            "client": client,
            "messages": messages,
            "disk_percent": disk_percent,
            "runner_obj": runner_obj,
            "proxy": proxy,
            "provenance": provenance,
            "ctx": ctx,
            "registry": registry,
            "agent": agent,
            "command_registry": command_registry,
            "command_ctx": command_ctx,
            "select_from_text": select_from_text,
            "recent_titles": recent_titles,
            "session": session_local,
            "reader": reader_local,
        }

    try:
        if use_sdl:
            from ui.sdl_ui import SdlUI

            try:
                ui = SdlUI(
                    translator,
                    cfg,
                    keywords=keywords,
                    commands=[],
                    systems=None,
                    input_enabled=True,
                    predictor=None,
                    clock=clock if callable(clock) else time.monotonic,
                    fullscreen=not windowed,
                    startup=True,
                )
            except Exception as exc:
                message = _translator_message(
                    translator,
                    "canvas.errors.no_display",
                    "Could not open the SDL2 interface: {message}. From SSH use --ui tui.",
                    message=str(exc),
                )
                _write_startup_error(deps, f"error: {message}")
                return 1
            state_ref["ui"] = ui
            start = getattr(ui, "start", None)
            if callable(start):
                try:
                    start()
                except Exception:
                    pass
            if probe_spec is not None:
                def _probe_worker() -> None:
                    probe_state["online"] = _run_startup_probe(
                        probe_spec, _STARTUP_PROBE_TIMEOUT_S
                    )

                probe_thread = threading.Thread(
                    target=_probe_worker,
                    name="rom-agent-startup-probe",
                    daemon=True,
                )
                probe_thread.start()

        if use_sdl:
            stage_state = {"stage": "startup.stage.ui"}
            init_done = threading.Event()
            worker_result: dict[str, Any] = {}

            def _init_worker() -> None:
                try:
                    worker_result.update(
                        _initialize_runtime(
                            lambda key: stage_state.__setitem__("stage", key)
                        )
                    )
                except BaseException as exc:  # noqa: BLE001 - re-raised on main
                    worker_result["exception"] = exc
                finally:
                    init_done.set()

            init_worker = threading.Thread(
                target=_init_worker,
                name="rom-agent-startup-init",
                daemon=True,
            )
            init_worker.start()
            last_stage = "startup.stage.ui"
            while not init_done.is_set():
                stage_key = stage_state["stage"]
                try:
                    if stage_key != last_stage:
                        last_stage = stage_key
                        setter = getattr(ui, "set_startup_stage", None)
                        if callable(setter):
                            setter(stage_key)
                        else:
                            ui.startup_stage = stage_key
                            ui.refresh(force=True)
                    else:
                        tick = getattr(ui, "refresh_startup_animation", None)
                        if callable(tick):
                            tick()
                        else:
                            ui.refresh(force=True)
                except Exception:
                    pass
                time.sleep(0.01)
            init_worker.join(timeout=0.1)
            if "exception" in worker_result:
                raise worker_result["exception"]
            result = worker_result
        else:
            result = _initialize_runtime(
                lambda key: _startup_stage(state_ref["ui"], key)
            )
        if result.get("exit_code"):
            return int(result["exit_code"])

        try:
            import ui.input_log as input_log_module
        except ImportError:
            input_log_module = None
        if input_log_module is not None:
            try:
                input_log_enabled = bool(input_log_module.enabled())
            except Exception:
                input_log_enabled = False
            if input_log_enabled:
                input_log_target: Path | None = None
                if not dry_run:
                    state_dir_path = Path(cfg_ref["cfg"].paths.state_dir)
                    try:
                        if state_dir_path.is_dir():
                            input_log_target = state_dir_path / "input.log"
                    except OSError:
                        input_log_target = None
                try:
                    input_log_module.configure(input_log_target)
                except Exception:
                    pass

        ui = result["ui"]
        state_ref["ui"] = ui
        systems = result["systems"]
        state_store = result["state_store"]
        resolution = result["resolution"]
        commands = result["commands"]
        predictor_ref["p"] = result["predictor"]
        client = result["client"]
        runner_obj = result["runner_obj"]
        proxy = result["proxy"]
        provenance = result["provenance"]
        ctx = result["ctx"]
        registry = result["registry"]
        agent = result["agent"]
        command_registry = result["command_registry"]
        command_ctx = result["command_ctx"]
        select_from_text = result["select_from_text"]
        recent_titles = result["recent_titles"]
        session = result["session"]
        state_ref["session"] = session
        reader = result["reader"]
        if injected_ui is not None and predictor_ref["p"] is not None and hasattr(ui, "set_predictor"):
            try:
                ui.set_predictor(predictor_ref["p"])
            except Exception:
                pass
        for message in result.get("messages", []):
            try:
                ui.print_transcript(message)
            except Exception:
                pass
        disk_percent = result.get("disk_percent")
        if disk_percent is not None and hasattr(ui, "set_disk_usage"):
            try:
                ui.set_disk_usage(disk_percent)
            except Exception:
                pass

        if use_sdl:
            if probe_spec is not None and probe_thread is not None:
                _startup_stage(ui, "startup.stage.network")
                deadline = time.monotonic() + _STARTUP_PROBE_DEADLINE_S
                while probe_thread.is_alive() and time.monotonic() < deadline:
                    try:
                        tick = getattr(ui, "refresh_startup_animation", None)
                        if callable(tick):
                            tick()
                        else:
                            ui.refresh(force=True)
                    except Exception:
                        pass
                    time.sleep(0.02)
                online = (
                    False
                    if probe_thread.is_alive()
                    else bool(probe_state.get("online", False))
                )
            else:
                online = True
            finish = getattr(ui, "finish_startup", None)
            if callable(finish):
                try:
                    finish(
                        keywords=keywords,
                        commands=commands,
                        recent_titles_fn=lambda: recent_titles(state_store.load_history(), 8),
                        history_records_fn=lambda: state_store.load_history(),
                        systems=systems,
                        predictor=predictor_ref["p"],
                    )
                except Exception:
                    pass
            if not online:
                _warn_offline(ui, translator)
        else:
            online = (
                _run_startup_probe(probe_spec, _STARTUP_PROBE_TIMEOUT_S)
                if probe_spec is not None
                else True
            )
            if not online:
                _warn_offline(ui, translator)

        start = getattr(ui, "start", None)
        if callable(start):
            try:
                start()
            except Exception:
                pass
        previous_turn = ""
        if hasattr(ui, "key_reader") and getattr(ui, "key_reader", None) is not None:
            reader = ui.key_reader
        while True:
            text = ui.run_prompt()
            if hasattr(ui, "set_predictor"):
                predictor_ref["p"] = getattr(ui, "predictor", None)
            ctx.predictor = predictor_ref["p"]
            take_redownload = getattr(ui, "take_history_redownload", None)
            pending_record = None
            if callable(take_redownload):
                try:
                    pending_record = take_redownload()
                except Exception:
                    pending_record = None
            if pending_record is not None:
                turn_id = uuid.uuid4().hex[:12]
                if previous_turn:
                    provenance.clear_turn(previous_turn)
                previous_turn = turn_id
                ctx.turn_id = turn_id
                provenance.current_turn_id = turn_id
                raw_url = _record_field(pending_record, "source_url")
                raw_system = _record_field(pending_record, "system")
                provenance.register_user_urls(
                    turn_id, [raw_url] if isinstance(raw_url, str) else []
                )
                url = raw_url.strip() if isinstance(raw_url, str) else ""
                system = _downloadable_system(raw_system, systems)
                allowed = False
                if url:
                    try:
                        from utils.http import validate_https_url

                        validate_https_url(
                            url,
                            getattr(
                                getattr(cfg_ref["cfg"], "download", None),
                                "allowed_hosts",
                                None,
                            ),
                        )
                        allowed = True
                    except Exception:
                        allowed = False
                if not allowed or system is None:
                    ui.print_transcript(translator.t("history.error_redownload"))
                    continue
                redownload_args: dict[str, Any] = {"url": url, "system": system}
                for field_name in ("title", "filename", "md5", "sha1"):
                    stored_value = _record_field(pending_record, field_name)
                    if isinstance(stored_value, str) and stored_value.strip():
                        redownload_args[field_name] = stored_value
                stored_size = _record_field(pending_record, "size_bytes")
                if (
                    isinstance(stored_size, int)
                    and not isinstance(stored_size, bool)
                    and stored_size >= 0
                ):
                    redownload_args["size_bytes"] = stored_size
                result = registry["download_rom"](**redownload_args)
                _print_tool_result(ui, translator, result)
                continue
            if text is None:
                break
            text = text.strip()
            if not text:
                continue
            if text.startswith("/"):
                if translator is not None:
                    command_ctx.language = translator.language
                invocation = command_registry.resolve(text)
                result = command_registry.execute(invocation, command_ctx)
                if result.status == "unknown":
                    ui.print_transcript(translator.t("commands.unknown"))
                    continue
                if result.status == "usage":
                    usage_text = translator.t(result.i18n_key)
                    ui.print_transcript(translator.t("commands.argument_usage", usage=usage_text))
                    continue
                if result.command_id == "help":
                    ui.show_help()
                elif result.command_id == "systems":
                    ui.show_systems(systems)
                elif result.command_id == "history":
                    ui.show_history(state_store.load_history())
                elif result.command_id == "space":
                    space = result.params.get("space")
                    paths_info = {
                        "temp_dir": result.params.get("temp_dir"),
                        "roms_root": result.params.get("roms_root"),
                    }
                    ui.show_space(space, paths_info=paths_info)
                elif result.command_id == "language":
                    params = dict(result.params)
                    if result.action == "set_language":
                        target = str(result.params.get("language", "en"))
                        if target == "auto":
                            target, _fixed = resolve_initial_language("auto")
                        apply_language = getattr(ui, "apply_language", None)
                        if callable(apply_language):
                            apply_language(target)
                        else:
                            translator.set_language(target)
                            current_predictor = predictor_ref["p"]
                            if current_predictor is not None:
                                current_predictor.set_language(
                                    translator.language
                                )
                        if result.i18n_key in (
                            "language.auto",
                            "language.changed",
                        ):
                            params["language"] = LANGUAGE_NAMES.get(
                                target, target
                            )
                    elif result.i18n_key == "language.current":
                        current = str(
                            getattr(
                                translator,
                                "language",
                                params.get("language", "en"),
                            )
                        )
                        params["language"] = LANGUAGE_NAMES.get(
                            current, current
                        )
                    ui.print_transcript(
                        translator.t(result.i18n_key, **params)
                    )
                elif result.action == "cancel_worker":
                    if proxy.busy:
                        proxy.cancel()
                        ui.print_transcript(translator.t("commands.cancelling"))
                    else:
                        _close_modals(ui)
                        provenance.clear_pending()
                        ui.print_transcript(translator.t("commands.nothing_to_cancel"))
                elif result.action == "clear_session":
                    ui.clear_view()
                    reset_session = getattr(ui, "reset_session", None)
                    if callable(reset_session):
                        reset_session()
                    provenance.reset()
                    ctx.turn_id = ""
                    previous_turn = ""
                    ui.print_transcript(translator.t("commands.session_cleared"))
                elif result.action == "exit":
                    if proxy.busy or proxy.stuck:
                        proxy.cancel()
                        proxy.wait(1.0)
                        if proxy.busy or proxy.stuck:
                            ui.print_transcript(translator.t("errors.worker_stuck"))
                            exit_code = 1
                    break
                continue

            turn_id = uuid.uuid4().hex[:12]
            if previous_turn:
                provenance.clear_turn(previous_turn)
            previous_turn = turn_id
            ctx.turn_id = turn_id
            provenance.current_turn_id = turn_id
            provenance.register_user_input(turn_id, text)
            _register_local_paths(text, provenance, turn_id)
            pending = provenance.get_pending()
            if pending:
                selected = select_from_text(text, pending, keywords)
                if selected is not None:
                    _download_candidate(ctx, registry, ui, translator, selected)
                    continue
            handled = False
            if getattr(ui, "direct_search", False):
                eof = _run_direct_search_flow(text, ctx, registry, ui, translator, Option)
                if eof:
                    break
                handled = True
            if not handled and agent is not None:
                reply = agent.handle_user_input(text)
                if reply.status == "ok":
                    if reply.text:
                        ui.print_transcript(reply.text)
                    handled = True
                    if provenance.get_pending():
                        eof = _selection_flow(ctx, registry, ui, translator, Option)
                        if eof:
                            break
                elif reply.status == "cancelled":
                    ui.print_transcript(translator.t("download.cancelled"))
                    provenance.clear_turn(turn_id)
                    handled = True
                else:
                    if reply.text:
                        ui.print_transcript(reply.text)
            if not handled:
                eof = _run_local_flow(text, ctx, registry, ui, translator, Option)
                if eof:
                    break
            if proxy.stuck:
                ui.print_transcript(translator.t("errors.worker_stuck"))
                exit_code = 1
                break
        return exit_code
    finally:
        ui_cleanup = state_ref.get("ui")
        if ui_cleanup is not None:
            stop = getattr(ui_cleanup, "stop", None)
            if callable(stop):
                try:
                    stop()
                except Exception:
                    pass
            close = getattr(ui_cleanup, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass
        session_cleanup = state_ref.get("session")
        if session_cleanup is not None:
            try:
                session_cleanup.close()
            except Exception:
                pass
        proxy_cleanup = state_ref.get("proxy")
        if proxy_cleanup is not None:
            proxy_cleanup.close(2.0)
        else:
            runner_cleanup = state_ref.get("runner_obj")
            if runner_cleanup is not None and hasattr(runner_cleanup, "close"):
                try:
                    runner_cleanup.close(2.0)
                except Exception:
                    pass
        logger_cleanup = state_ref.get("logger")
        if logger_cleanup is not None:
            for handler in list(logger_cleanup.handlers):
                try:
                    handler.flush()
                    handler.close()
                except Exception:
                    pass
        lock_cleanup = state_ref.get("lock")
        if lock_cleanup is not None:
            lock_cleanup.release()

def _write_startup_error(deps: Any, message: str) -> None:
    stream = _dep(deps, "stderr", sys.stderr)
    try:
        print(message, file=stream)
    except Exception:
        pass
