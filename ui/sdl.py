"""Minimal SDL2 binding through ctypes (video + game controller).

Uses the libSDL2 already present on KNULLI; no pip packages and no compiled
extensions are required on the console.
"""

from __future__ import annotations

import ctypes
import time

from ui import input_log
from ui.canvas import Canvas

SDL_INIT_VIDEO = 0x00000020
SDL_INIT_JOYSTICK = 0x00000200
SDL_INIT_GAMECONTROLLER = 0x00002000

SDL_WINDOW_FULLSCREEN = 0x00000001
SDL_WINDOW_SHOWN = 0x00000004
SDL_WINDOW_FULLSCREEN_DESKTOP = 0x00001001
SDL_WINDOWPOS_UNDEFINED = 0x1FFF0000

SDL_QUIT = 0x100
SDL_KEYDOWN = 0x300
SDL_JOYAXISMOTION = 0x600
SDL_JOYHATMOTION = 0x602
SDL_JOYBUTTONDOWN = 0x603
SDL_JOYBUTTONUP = 0x604
SDL_JOYDEVICEADDED = 0x605
SDL_CONTROLLERBUTTONDOWN = 0x651
SDL_CONTROLLERBUTTONUP = 0x652
SDL_CONTROLLERDEVICEADDED = 0x653
SDL_CONTROLLERAXISMOTION = 0x650

_RAW_EVENTS = frozenset(
    {
        SDL_JOYAXISMOTION,
        SDL_JOYHATMOTION,
        SDL_JOYBUTTONDOWN,
        SDL_JOYBUTTONUP,
    }
)
_CONTROLLER_EVENTS = frozenset(
    {
        SDL_CONTROLLERBUTTONDOWN,
        SDL_CONTROLLERBUTTONUP,
        SDL_CONTROLLERAXISMOTION,
    }
)
_EVENT_TYPE_NAMES = {
    SDL_QUIT: "SDL_QUIT",
    SDL_KEYDOWN: "SDL_KEYDOWN",
    SDL_JOYAXISMOTION: "SDL_JOYAXISMOTION",
    SDL_JOYHATMOTION: "SDL_JOYHATMOTION",
    SDL_JOYBUTTONDOWN: "SDL_JOYBUTTONDOWN",
    SDL_JOYBUTTONUP: "SDL_JOYBUTTONUP",
    SDL_JOYDEVICEADDED: "SDL_JOYDEVICEADDED",
    SDL_CONTROLLERBUTTONDOWN: "SDL_CONTROLLERBUTTONDOWN",
    SDL_CONTROLLERBUTTONUP: "SDL_CONTROLLERBUTTONUP",
    SDL_CONTROLLERDEVICEADDED: "SDL_CONTROLLERDEVICEADDED",
    SDL_CONTROLLERAXISMOTION: "SDL_CONTROLLERAXISMOTION",
}


def _action_log_name(action: str | None) -> str:
    if not action:
        return "none"
    if action.startswith("char:"):
        return "char"
    return action

# An identical action from the same control closer than this is contact bounce
# or a duplicated event, not a second press.
REPEAT_GUARD_S = 0.08
_TRIGGER_AXES = frozenset({4, 5})

# SDL_GameControllerButton values. On KNULLI the printed face buttons are named
# by direction: printed A is EAST (SDL B, 1), printed B is SOUTH (SDL A, 0),
# printed Y is WEST (SDL X, 2) and printed X is NORTH (SDL Y, 3).
_CONTROLLER_BUTTONS = {
    0: "south",
    1: "east",
    2: "west",
    3: "north",
    4: "select",
    6: "start",
    9: "prev_view",
    10: "next_view",
    11: "up",
    12: "down",
    13: "left",
    14: "right",
}

# Raw joystick ids for the Anbernic RG40XX-H, from es_input.cfg: printed
# A = 3, B = 4, X = 6, Y = 5, L1 = 7, R1 = 8, Select = 9, Start = 10,
# L2 = 13, R2 = 14, D-pad = hat 0.  A raw joystick without a mapping uses the
# same order as the GameController buttons.
_ANBERNIC_BUTTONS = {
    3: "east",
    4: "south",
    5: "west",
    6: "north",
    7: "prev_view",
    8: "next_view",
    9: "select",
    10: "start",
    13: "prev_view",
    14: "next_view",
}

# SDL2 key symbols used by the physical keyboard (PC development and SSH-like
# setups); the handheld pad always goes through the joystick paths.
SDLK_BACKSPACE = 8
SDLK_TAB = 9
SDLK_RETURN = 13
SDLK_ESCAPE = 27
SDLK_SPACE = 32
SDLK_PAGEUP = 1073741899
SDLK_PAGEDOWN = 1073741902
SDLK_RIGHT = 1073741903
SDLK_LEFT = 1073741904
SDLK_DOWN = 1073741905
SDLK_UP = 1073741906
KMOD_CTRL = 0x00C0


def controller_button_to_action(button: int) -> str | None:
    return _CONTROLLER_BUTTONS.get(button)


def joystick_profile_for_name(name: str) -> str:
    lower = (name or "").lower()
    if "anbernic" in lower or "rg40xx" in lower:
        return "anbernic"
    return "generic"


def joystick_button_to_action(button: int, profile: str = "generic") -> str | None:
    if profile == "anbernic":
        return _ANBERNIC_BUTTONS.get(button)
    return _CONTROLLER_BUTTONS.get(button)


def hat_to_action(value: int) -> str | None:
    if value & 1:
        return "up"
    if value & 4:
        return "down"
    if value & 8:
        return "left"
    if value & 2:
        return "right"
    return None


def axis_to_action(
    axis: int, value: int, threshold: int = 16000, profile: str = "generic"
) -> str | None:
    if axis in (0, 6):
        if value <= -threshold:
            return "left"
        if value >= threshold:
            return "right"
    elif axis in (1, 7):
        if value <= -threshold:
            return "up"
        if value >= threshold:
            return "down"
    elif axis == 4 and profile == "generic":
        if value >= threshold:
            return "prev_view"
    elif axis == 5 and profile == "generic":
        if value >= threshold:
            return "next_view"
    return None


def controller_axis_to_action(
    axis: int, value: int, threshold: int = 16000
) -> str | None:
    if axis == 0:
        if value <= -threshold:
            return "left"
        if value >= threshold:
            return "right"
    elif axis == 1:
        if value <= -threshold:
            return "up"
        if value >= threshold:
            return "down"
    elif axis == 4 and value >= threshold:
        return "prev_view"
    elif axis == 5 and value >= threshold:
        return "next_view"
    return None


def key_to_action(sym: int, mod: int = 0) -> str | None:
    if sym == SDLK_UP:
        return "up"
    if sym == SDLK_DOWN:
        return "down"
    if sym == SDLK_LEFT:
        return "left"
    if sym == SDLK_RIGHT:
        return "right"
    if sym == SDLK_PAGEUP:
        return "prev_view"
    if sym == SDLK_PAGEDOWN:
        return "next_view"
    if sym == SDLK_RETURN:
        return "enter"
    if sym in (SDLK_ESCAPE, SDLK_BACKSPACE):
        return "south"
    if sym == SDLK_TAB:
        return "west"
    if sym == ord("c") and (mod & KMOD_CTRL):
        return "ctrl_c"
    if 32 <= sym <= 126:
        return "char:" + chr(sym)
    return None


class SDL_Keysym(ctypes.Structure):
    _fields_ = [
        ("scancode", ctypes.c_int),
        ("sym", ctypes.c_int),
        ("mod", ctypes.c_uint16),
        ("unused", ctypes.c_uint32),
    ]


class SDL_KeyboardEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_uint32),
        ("timestamp", ctypes.c_uint32),
        ("windowID", ctypes.c_uint32),
        ("state", ctypes.c_uint8),
        ("repeat", ctypes.c_uint8),
        ("padding2", ctypes.c_uint8),
        ("padding3", ctypes.c_uint8),
        ("keysym", SDL_Keysym),
    ]


class SDL_ControllerButtonEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_uint32),
        ("timestamp", ctypes.c_uint32),
        ("which", ctypes.c_int32),
        ("button", ctypes.c_uint8),
        ("state", ctypes.c_uint8),
        ("padding1", ctypes.c_uint8),
        ("padding2", ctypes.c_uint8),
    ]


class SDL_ControllerAxisEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_uint32),
        ("timestamp", ctypes.c_uint32),
        ("which", ctypes.c_int32),
        ("axis", ctypes.c_uint8),
        ("padding1", ctypes.c_uint8),
        ("padding2", ctypes.c_uint8),
        ("padding3", ctypes.c_uint8),
        ("value", ctypes.c_int16),
        ("padding4", ctypes.c_uint16),
    ]


class SDL_ControllerDeviceEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_uint32),
        ("timestamp", ctypes.c_uint32),
        ("which", ctypes.c_int32),
    ]


class SDL_JoyButtonEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_uint32),
        ("timestamp", ctypes.c_uint32),
        ("which", ctypes.c_int32),
        ("button", ctypes.c_uint8),
        ("state", ctypes.c_uint8),
        ("padding1", ctypes.c_uint8),
        ("padding2", ctypes.c_uint8),
    ]


class SDL_JoyHatEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_uint32),
        ("timestamp", ctypes.c_uint32),
        ("which", ctypes.c_int32),
        ("hat", ctypes.c_uint8),
        ("value", ctypes.c_uint8),
        ("padding1", ctypes.c_uint8),
        ("padding2", ctypes.c_uint8),
    ]


class SDL_JoyAxisEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_uint32),
        ("timestamp", ctypes.c_uint32),
        ("which", ctypes.c_int32),
        ("axis", ctypes.c_uint8),
        ("padding1", ctypes.c_uint8),
        ("padding2", ctypes.c_uint8),
        ("padding3", ctypes.c_uint8),
        ("value", ctypes.c_int16),
        ("padding4", ctypes.c_uint16),
    ]


class SDL_QuitEvent(ctypes.Structure):
    _fields_ = [("type", ctypes.c_uint32), ("timestamp", ctypes.c_uint32)]


class SDL_Event(ctypes.Union):
    _fields_ = [
        ("type", ctypes.c_uint32),
        ("key", SDL_KeyboardEvent),
        ("cbutton", SDL_ControllerButtonEvent),
        ("caxis", SDL_ControllerAxisEvent),
        ("cdevice", SDL_ControllerDeviceEvent),
        ("jbutton", SDL_JoyButtonEvent),
        ("jhat", SDL_JoyHatEvent),
        ("jaxis", SDL_JoyAxisEvent),
        ("quit", SDL_QuitEvent),
        ("padding", ctypes.c_uint8 * 64),
    ]


_LIB = None


def _load_lib():
    global _LIB
    if _LIB is not None:
        return _LIB
    # Try the stock sonames first: this avoids spawning ldconfig/gcc through
    # ctypes.util.find_library during startup.
    candidates: list[str] = ["libSDL2-2.0.so.0", "libSDL2.so.2", "libSDL2.so"]
    last_error: Exception | None = None
    for candidate in candidates:
        try:
            lib = ctypes.CDLL(candidate)
            break
        except OSError as exc:
            last_error = exc
    else:
        from ctypes import util as ctypes_util

        for name in ("SDL2", "SDL2-2.0"):
            found = ctypes_util.find_library(name)
            if found and found not in candidates:
                candidates.append(found)
        for candidate in candidates[3:]:
            try:
                lib = ctypes.CDLL(candidate)
                break
            except OSError as exc:
                last_error = exc
        else:
            raise RuntimeError(f"libSDL2 not found ({last_error})")
    _configure(lib)
    _LIB = lib
    return lib


def _configure(lib) -> None:
    lib.SDL_Init.argtypes = [ctypes.c_uint32]
    lib.SDL_Init.restype = ctypes.c_int
    lib.SDL_InitSubSystem.argtypes = [ctypes.c_uint32]
    lib.SDL_InitSubSystem.restype = ctypes.c_int
    lib.SDL_Quit.argtypes = []
    lib.SDL_Quit.restype = None
    lib.SDL_GetError.argtypes = []
    lib.SDL_GetError.restype = ctypes.c_char_p

    lib.SDL_CreateWindow.argtypes = [
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_uint32,
    ]
    lib.SDL_CreateWindow.restype = ctypes.c_void_p
    lib.SDL_DestroyWindow.argtypes = [ctypes.c_void_p]
    lib.SDL_DestroyWindow.restype = None
    lib.SDL_GetWindowSurface.argtypes = [ctypes.c_void_p]
    lib.SDL_GetWindowSurface.restype = ctypes.c_void_p
    lib.SDL_UpdateWindowSurface.argtypes = [ctypes.c_void_p]
    lib.SDL_UpdateWindowSurface.restype = ctypes.c_int

    lib.SDL_CreateRGBSurfaceFrom.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_uint32,
    ]
    lib.SDL_CreateRGBSurfaceFrom.restype = ctypes.c_void_p
    lib.SDL_FreeSurface.argtypes = [ctypes.c_void_p]
    lib.SDL_FreeSurface.restype = None
    lib.SDL_UpperBlitScaled.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    lib.SDL_UpperBlitScaled.restype = ctypes.c_int

    lib.SDL_PollEvent.argtypes = [ctypes.POINTER(SDL_Event)]
    lib.SDL_PollEvent.restype = ctypes.c_int
    lib.SDL_WaitEventTimeout.argtypes = [ctypes.POINTER(SDL_Event), ctypes.c_int]
    lib.SDL_WaitEventTimeout.restype = ctypes.c_int

    lib.SDL_NumJoysticks.argtypes = []
    lib.SDL_NumJoysticks.restype = ctypes.c_int
    lib.SDL_IsGameController.argtypes = [ctypes.c_int]
    lib.SDL_IsGameController.restype = ctypes.c_int
    lib.SDL_GameControllerOpen.argtypes = [ctypes.c_int]
    lib.SDL_GameControllerOpen.restype = ctypes.c_void_p
    lib.SDL_GameControllerClose.argtypes = [ctypes.c_void_p]
    lib.SDL_GameControllerClose.restype = None
    lib.SDL_JoystickOpen.argtypes = [ctypes.c_int]
    lib.SDL_JoystickOpen.restype = ctypes.c_void_p
    lib.SDL_JoystickNameForIndex.argtypes = [ctypes.c_int]
    lib.SDL_JoystickNameForIndex.restype = ctypes.c_char_p
    lib.SDL_JoystickClose.argtypes = [ctypes.c_void_p]
    lib.SDL_JoystickClose.restype = None
    lib.SDL_JoystickEventState.argtypes = [ctypes.c_int]
    lib.SDL_JoystickEventState.restype = ctypes.c_int
    lib.SDL_GameControllerEventState.argtypes = [ctypes.c_int]
    lib.SDL_GameControllerEventState.restype = ctypes.c_int


def _error(lib) -> str:
    raw = lib.SDL_GetError()
    return raw.decode("utf-8", "replace") if raw else "unknown SDL error"


class SdlBackend:
    def __init__(
        self,
        width: int = 640,
        height: int = 480,
        fullscreen: bool = True,
        title: str = "KnulliROM-Agent",
    ):
        self.lib = _load_lib()
        self.width = width
        self.height = height
        # Open the window with video only so the splash can appear sooner;
        # joystick/game-controller input is initialized after the first frame.
        if self.lib.SDL_Init(SDL_INIT_VIDEO) != 0:
            raise RuntimeError(f"SDL_Init: {_error(self.lib)}")
        self._input_ready = False
        self._closed = False
        if fullscreen:
            flag_options = (
                SDL_WINDOW_FULLSCREEN_DESKTOP,
                SDL_WINDOW_FULLSCREEN,
                SDL_WINDOW_SHOWN,
            )
        else:
            flag_options = (SDL_WINDOW_SHOWN,)
        self.window = None
        for window_flags in flag_options:
            self.window = self.lib.SDL_CreateWindow(
                title.encode("utf-8"),
                SDL_WINDOWPOS_UNDEFINED,
                SDL_WINDOWPOS_UNDEFINED,
                width,
                height,
                window_flags,
            )
            if self.window:
                break
        if not self.window:
            message = _error(self.lib)
            self.lib.SDL_Quit()
            raise RuntimeError(f"SDL_CreateWindow: {message}")
        self._src_surface = None
        self._src_marker = None
        self._canvas = None
        self.controller = None
        self.joystick = None
        self.joystick_profile = "generic"
        self.input_source = "none"
        self._axis_last: dict[tuple, str | None] = {}
        self._last_emit: dict[tuple, tuple[str | None, float]] = {}
        self._clock = time.monotonic

    def start_input(self) -> None:
        """Initialize joystick/game-controller input after the first frame."""
        if self._input_ready or self._closed:
            return
        self._input_ready = True
        flags = SDL_INIT_JOYSTICK | SDL_INIT_GAMECONTROLLER
        if self.lib.SDL_InitSubSystem(flags) != 0:
            return
        # Both streams stay enabled so device-added notifications arrive; the
        # events themselves are filtered by input_source in poll_events().
        self.lib.SDL_JoystickEventState(1)
        self.lib.SDL_GameControllerEventState(1)
        self._open_controller()

    def _open_controller(self) -> None:
        if self.controller or self.joystick:
            return
        count = self.lib.SDL_NumJoysticks()
        for idx in range(count):
            if self.lib.SDL_IsGameController(idx):
                handle = self.lib.SDL_GameControllerOpen(idx)
                if handle:
                    self.controller = handle
                    self.input_source = "controller"
                    return
        if count > 0:
            handle = self.lib.SDL_JoystickOpen(0)
            if handle:
                self.joystick = handle
                raw = self.lib.SDL_JoystickNameForIndex(0)
                name = raw.decode("utf-8", "replace") if raw else ""
                self.joystick_profile = joystick_profile_for_name(name)
                self.input_source = "joystick"

    def _source_surface(self, canvas: Canvas):
        if self._canvas is not canvas or self._src_surface is None:
            if self._src_surface:
                self.lib.SDL_FreeSurface(self._src_surface)
                self._src_surface = None
            marker = (ctypes.c_char * len(canvas.buffer)).from_buffer(canvas.buffer)
            surface = self.lib.SDL_CreateRGBSurfaceFrom(
                ctypes.cast(marker, ctypes.c_void_p),
                canvas.width,
                canvas.height,
                24,
                canvas.width * 3,
                0x0000FF,
                0x00FF00,
                0xFF0000,
                0,
            )
            if not surface:
                raise RuntimeError(f"SDL_CreateRGBSurfaceFrom: {_error(self.lib)}")
            self._src_marker = marker
            self._canvas = canvas
            self._src_surface = surface
        return self._src_surface

    def present(self, canvas: Canvas) -> None:
        source = self._source_surface(canvas)
        window_surface = self.lib.SDL_GetWindowSurface(self.window)
        if not window_surface:
            raise RuntimeError(f"SDL_GetWindowSurface: {_error(self.lib)}")
        if self.lib.SDL_UpperBlitScaled(source, None, window_surface, None) != 0:
            raise RuntimeError(f"SDL_UpperBlitScaled: {_error(self.lib)}")
        if self.lib.SDL_UpdateWindowSurface(self.window) != 0:
            raise RuntimeError(f"SDL_UpdateWindowSurface: {_error(self.lib)}")

    def _repeat_too_fast(self, source: tuple, action: str) -> bool:
        now = self._clock()
        previous, previous_at = self._last_emit.get(source, (None, 0.0))
        self._last_emit[source] = (action, now)
        return action == previous and now - previous_at < REPEAT_GUARD_S

    def poll_events(self, timeout_ms: int = 0) -> list[str]:
        if not self._input_ready:
            self.start_input()
        actions: list[str] = []
        event = SDL_Event()
        if timeout_ms > 0:
            got = self.lib.SDL_WaitEventTimeout(ctypes.byref(event), int(timeout_ms))
        else:
            got = self.lib.SDL_PollEvent(ctypes.byref(event))
        if not got:
            return actions
        while got:
            etype = event.type
            action = None
            if etype == SDL_QUIT:
                action = "quit"
            elif etype == SDL_KEYDOWN:
                if not event.key.repeat:
                    action = key_to_action(event.key.keysym.sym, event.key.keysym.mod)
            elif etype in _RAW_EVENTS:
                if self.input_source == "joystick":
                    if etype == SDL_JOYBUTTONDOWN:
                        action = joystick_button_to_action(
                            event.jbutton.button, self.joystick_profile
                        )
                        if action and self._repeat_too_fast(
                            ("button", event.jbutton.which, event.jbutton.button), action
                        ):
                            action = None
                    elif etype == SDL_JOYHATMOTION:
                        action = hat_to_action(event.jhat.value)
                        if action and self._repeat_too_fast(
                            ("hat", event.jhat.which, event.jhat.hat), action
                        ):
                            action = None
                    else:
                        key = ("axis", event.jaxis.which, event.jaxis.axis)
                        action = axis_to_action(
                            event.jaxis.axis,
                            event.jaxis.value,
                            profile=self.joystick_profile,
                        )
                        previous = self._axis_last.get(key)
                        self._axis_last[key] = action
                        if action == previous:
                            action = None
                        elif (
                            action
                            and event.jaxis.axis in _TRIGGER_AXES
                            and self._repeat_too_fast(key, action)
                        ):
                            action = None
            elif etype in _CONTROLLER_EVENTS:
                if self.input_source == "controller":
                    if etype == SDL_CONTROLLERBUTTONDOWN:
                        action = controller_button_to_action(event.cbutton.button)
                        if action and self._repeat_too_fast(
                            ("cbutton", event.cbutton.which, event.cbutton.button), action
                        ):
                            action = None
                    elif etype == SDL_CONTROLLERAXISMOTION:
                        key = ("caxis", event.caxis.which, event.caxis.axis)
                        action = controller_axis_to_action(
                            event.caxis.axis, event.caxis.value
                        )
                        previous = self._axis_last.get(key)
                        self._axis_last[key] = action
                        if action == previous:
                            action = None
                        elif (
                            action
                            and event.caxis.axis in _TRIGGER_AXES
                            and self._repeat_too_fast(key, action)
                        ):
                            action = None
            elif etype in (SDL_CONTROLLERDEVICEADDED, SDL_JOYDEVICEADDED):
                self._open_controller()
            event_name = _EVENT_TYPE_NAMES.get(etype, "UNKNOWN")
            input_log.log(
                f"event={event_name} type={etype} action={_action_log_name(action)}"
            )
            if action:
                actions.append(action)
            got = self.lib.SDL_PollEvent(ctypes.byref(event))
        return actions

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._src_surface:
            self.lib.SDL_FreeSurface(self._src_surface)
            self._src_surface = None
        if self.controller:
            self.lib.SDL_GameControllerClose(self.controller)
            self.controller = None
        if self.joystick:
            self.lib.SDL_JoystickClose(self.joystick)
            self.joystick = None
        if getattr(self, "window", None):
            self.lib.SDL_DestroyWindow(self.window)
            self.window = None
        self.lib.SDL_Quit()
