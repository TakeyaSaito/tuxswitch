#!/usr/bin/env python3
"""TuxSwitch — the remapping engine.

Replaces Input Remapper. One file, two roles:

  remap-engine.py daemon            the root system service: grabs devices,
                                    runs mappings and macros, owns the
                                    virtual keyboard and mouse
  remap-engine.py apply DEV PRESET  everything else is a client talking to it
  remap-engine.py status | stop DEV | stop-all | pause | resume
  remap-engine.py check FILE        validate a preset without the daemon
  remap-engine.py import            one-time copy of Input Remapper presets
  remap-engine.py devices           input devices that can be mapped

Presets are bound to a device by *name*. Every /dev/input node carrying that
name that can report one of the preset's trigger keys is grabbed, so it no
longer matters which interface a keypad happens to send from on a given boot
(see the per-boot origin_hash notes in the project's history).

The macro language is the same text syntax Input Remapper uses — key(), wait(),
hold(), toggle(), if_eq() and friends — so existing macros keep working, but
this is an independent implementation, not Input Remapper's code.

Requires python-evdev. Only the daemon needs root.
"""

import argparse
import asyncio
import errno
import json
import math
import os
import random
import re
import socket
import struct
import sys
import time
from pathlib import Path

try:
    import evdev
    from evdev import ecodes
except ImportError:  # the client half still works for `check` and `import`
    evdev = None
    ecodes = None

APP_NAME = "tuxswitch"
VERSION = "2.2.0"
PRESET_FORMAT = "tuxswitch-preset"
# Written before the rename to TuxSwitch; read the same, rewritten on save.
LEGACY_FORMATS = {"saitos-autoswitcher-preset"}
PRESET_VERSION = 1
DEFAULT_SOCKET = f"/run/{APP_NAME}/engine.sock"
ENGINE_CONF = Path(f"/etc/{APP_NAME}/engine.conf")
PHYS_TAG = "tuxswitch"             # marks every device this engine creates
MAX_REQUEST = 4 * 1024 * 1024
SCAN_INTERVAL = 1.0                # hotplug poll, seconds
GRAB_RETRY = 0.05                  # wait for held keys before grabbing
# Virtual devices are never grabbed: other remappers' forwarding devices carry
# the very same name as the real one (Input Remapper's do), and grabbing them
# would loop or steal Sunshine's injected input. Tests turn this on.
ALLOW_VIRTUAL = False

EV_SYN, EV_KEY, EV_REL = 0, 1, 2
MOUSE_BUTTONS = range(0x110, 0x118)  # BTN_LEFT .. BTN_TASK
REL_HWHEEL, REL_WHEEL, REL_WHEEL_HI_RES, REL_HWHEEL_HI_RES = 0x06, 0x08, 0x0b, 0x0c

# The wheel and its tilt have no key codes: they arrive as scroll events. These
# stand in for them as trigger keys, numbered past the last real key code
# (KEY_MAX is 0x2ff) so they can never be mistaken for one. They are triggers
# only — nothing can send them.
TILT_LEFT, TILT_RIGHT, WHEEL_UP, WHEEL_DOWN = 0x300, 0x301, 0x302, 0x303
SCROLL_NAMES = {"TILT_LEFT": TILT_LEFT, "TILT_RIGHT": TILT_RIGHT,
                "WHEEL_UP": WHEEL_UP, "WHEEL_DOWN": WHEEL_DOWN}
SCROLL_CODES = frozenset(SCROLL_NAMES.values())
TILT_CODES = frozenset((TILT_LEFT, TILT_RIGHT))
# A tilt is held for as long as its repeats keep coming; a wheel notch is a tap.
SCROLL_TRIGGERS = {(REL_HWHEEL, 1): TILT_RIGHT, (REL_HWHEEL, -1): TILT_LEFT,
                   (REL_WHEEL, 1): WHEEL_UP, (REL_WHEEL, -1): WHEEL_DOWN}
HI_RES_OF = {REL_WHEEL_HI_RES: REL_WHEEL, REL_HWHEEL_HI_RES: REL_HWHEEL}
# How long a tilt may go without a repeat before it counts as let go, when the
# mouse doesn't say (openrazer mice do: see tilt_gaps()).
TILT_FIRST_GAP = 0.40
TILT_REPEAT_GAP = 0.15
TILT_MARGIN = 0.06
# openrazer's device_mode: in normal mode a Naga's firmware reports its tilt as
# ordinary up/down scrolling; only in driver mode does the tilt reach the
# driver as its own button, which openrazer turns into horizontal scroll.
RAZER_NORMAL_MODE, RAZER_DRIVER_MODE = b"\x00\x00", b"\x03\x00"
# In driver mode the firmware also stops handling the DPI buttons and reports
# them as plain mouse buttons (browser back/forward). For the mice where that
# is known — product id -> (DPI up, DPI down) — the engine does the stepping
# itself, unless the preset maps those buttons.
RAZER_VENDOR = 0x1532
RAZER_DPI_BUTTONS = {0x0053: (0x114, 0x113)}   # Naga Chroma: BTN_EXTRA, BTN_SIDE
DPI_STEPS = (800, 1800, 4500, 9000, 16000)   # unless devices.json sets a mouse's own
DPI_MIN, DPI_MAX = 100, 50000
# Per-device settings the engine can't read itself (it runs as root with the
# home directory hidden), so its clients send them along: beside config.txt.
DEVICES_FILE = "devices.json"


def valid_dpi_steps(value):
    """A list of DPI steps, sorted and de-duplicated, or None if unusable."""
    if not isinstance(value, list) or not value:
        return None
    if not all(isinstance(v, int) and not isinstance(v, bool)
               and DPI_MIN <= v <= DPI_MAX for v in value):
        return None
    return tuple(sorted(set(value)))


def read_devices_file(path):
    """devices.json as a dict: {"dpi_notifications": bool,
    "devices": {name: {"dpi_steps": [...]}}}. Missing or broken -> {}."""
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def dpi_steps_of(devices_data):
    """{device name: [steps]} from devices.json's contents — what clients send."""
    out = {}
    for name, entry in (devices_data.get("devices") or {}).items():
        steps = valid_dpi_steps((entry or {}).get("dpi_steps")) if isinstance(entry, dict) else None
        if isinstance(name, str) and steps:
            out[name] = list(steps)
    return out


def scroll_trigger(ev_code, value):
    """The trigger code a scroll event stands for, or None. Hi-res events
    count as their low-res partner."""
    if not value:
        return None
    return SCROLL_TRIGGERS.get((HI_RES_OF.get(ev_code, ev_code), 1 if value > 0 else -1))


def log(*parts):
    print(time.strftime("%H:%M:%S"), *parts, file=sys.stderr, flush=True)


# ---------------------------------------------------------------- symbols

# Names people type that are not evdev names. Lookups are case-insensitive.
XKB_ALIASES = {
    "shift_l": "KEY_LEFTSHIFT", "shift_r": "KEY_RIGHTSHIFT",
    "control_l": "KEY_LEFTCTRL", "control_r": "KEY_RIGHTCTRL",
    "alt_l": "KEY_LEFTALT", "alt_r": "KEY_RIGHTALT", "iso_level3_shift": "KEY_RIGHTALT",
    "super_l": "KEY_LEFTMETA", "super_r": "KEY_RIGHTMETA",
    "meta_l": "KEY_LEFTMETA", "meta_r": "KEY_RIGHTMETA",
    "return": "KEY_ENTER", "backspace": "KEY_BACKSPACE", "escape": "KEY_ESC",
    "space": "KEY_SPACE", "tab": "KEY_TAB", "delete": "KEY_DELETE",
    "insert": "KEY_INSERT", "home": "KEY_HOME", "end": "KEY_END",
    "prior": "KEY_PAGEUP", "page_up": "KEY_PAGEUP",
    "next": "KEY_PAGEDOWN", "page_down": "KEY_PAGEDOWN",
    "caps_lock": "KEY_CAPSLOCK", "num_lock": "KEY_NUMLOCK",
    "scroll_lock": "KEY_SCROLLLOCK", "print": "KEY_SYSRQ", "menu": "KEY_COMPOSE",
    "pause": "KEY_PAUSE", "minus": "KEY_MINUS", "equal": "KEY_EQUAL",
    "comma": "KEY_COMMA", "period": "KEY_DOT", "slash": "KEY_SLASH",
    "backslash": "KEY_BACKSLASH", "semicolon": "KEY_SEMICOLON",
    "apostrophe": "KEY_APOSTROPHE", "grave": "KEY_GRAVE",
    "bracketleft": "KEY_LEFTBRACE", "bracketright": "KEY_RIGHTBRACE",
}

DISABLE = "disable"   # an output that swallows the key


def symbol_code(name):
    """evdev key code for a symbol name, or None."""
    if isinstance(name, int) and not isinstance(name, bool):
        name = str(name)             # key(1) means the 1 key, as in Input Remapper
    if not isinstance(name, str):
        return None
    text = name.strip()
    upper = text.upper()
    if upper in SCROLL_NAMES:
        return SCROLL_NAMES[upper]
    if ecodes is None:
        return None
    for candidate in (upper, f"KEY_{upper}", XKB_ALIASES.get(text.lower())):
        if not candidate or not candidate.startswith(("KEY_", "BTN_")):
            continue
        code = ecodes.ecodes.get(candidate)
        if isinstance(code, int):
            return code
    return None


def code_name(code):
    for name, scroll in SCROLL_NAMES.items():
        if code == scroll:
            return name
    if ecodes is None:
        return str(code)
    name = ecodes.KEY.get(code) or ecodes.BTN.get(code)
    if isinstance(name, (list, tuple)):
        name = name[0]
    return name or str(code)


def event_code(value, table):
    """Resolve event(EV_REL, REL_WHEEL, 1)-style arguments."""
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and ecodes is not None:
        code = ecodes.ecodes.get(value.strip().upper())
        if isinstance(code, int):
            return code
    raise MacroError(f"unknown {table} “{value}”")


# ---------------------------------------------------------------- parsing

class MacroError(Exception):
    pass


class Var:
    __slots__ = ("name",)

    def __init__(self, name):
        self.name = name

    def __repr__(self):
        return f"${self.name}"


class Call:
    __slots__ = ("name", "args", "kwargs", "pos")

    def __init__(self, name, args, kwargs, pos):
        self.name, self.args, self.kwargs, self.pos = name, args, kwargs, pos


class Macro:
    """A chain of calls: key(a).wait(10).key(b)."""
    __slots__ = ("calls",)

    def __init__(self, calls):
        self.calls = calls


TOKEN_RE = re.compile(r"""
    (?P<ws>\s+)
  | (?P<num>[-+]?(?:\d+\.\d*|\.\d+|\d+))(?![A-Za-z_])
  | (?P<str>"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')
  | (?P<var>\$[A-Za-z_][A-Za-z0-9_]*)
  | (?P<ident>[A-Za-z_][A-Za-z0-9_]*)
  | (?P<punct>[().,=])
""", re.X)


def tokenize(text):
    tokens, pos = [], 0
    while pos < len(text):
        match = TOKEN_RE.match(text, pos)
        if not match:
            raise MacroError(f"unexpected “{text[pos]}” at position {pos}")
        kind = match.lastgroup
        if kind != "ws":
            tokens.append((kind, match.group(), pos))
        pos = match.end()
    tokens.append(("end", "", pos))
    return tokens


class Parser:
    def __init__(self, text):
        self.tokens = tokenize(text)
        self.i = 0

    def peek(self, offset=0):
        return self.tokens[min(self.i + offset, len(self.tokens) - 1)]

    def take(self, kind=None, value=None):
        tok = self.peek()
        if (kind and tok[0] != kind) or (value is not None and tok[1] != value):
            want = value or kind
            got = tok[1] or "end of text"
            raise MacroError(f"expected “{want}” but found “{got}” at position {tok[2]}")
        self.i += 1
        return tok

    def chain(self):
        calls = [self.call()]
        while self.peek()[1] == ".":
            self.take()
            calls.append(self.call())
        return Macro(calls)

    def call(self):
        _kind, name, pos = self.take("ident")
        name = SHORT_NAMES.get(name, name)
        self.take("punct", "(")
        args, kwargs = [], {}
        if self.peek()[1] != ")":
            while True:
                if self.peek()[0] == "ident" and self.peek(1)[1] == "=":
                    key = self.take()[1]
                    self.take()
                    kwargs[key] = self.value()
                else:
                    if kwargs:
                        raise MacroError(f"{name}(): positional argument after a keyword one")
                    args.append(self.value())
                if self.peek()[1] == ",":
                    self.take()
                    continue
                break
        self.take("punct", ")")
        return Call(name, args, kwargs, pos)

    def value(self):
        kind, text, _pos = self.peek()
        if kind == "ident" and self.peek(1)[1] == "(":
            return self.chain()
        if text in (",", ")"):
            return None              # an empty argument, as in if_eq(a, b, , key(c))
        self.take()
        if kind == "num":
            number = float(text)
            return int(number) if re.fullmatch(r"[-+]?\d+", text) else number
        if kind == "str":
            return re.sub(r"\\(.)", r"\1", text[1:-1])
        if kind == "var":
            return Var(text[1:])
        if kind == "ident":
            return None if text == "None" else text
        raise MacroError(f"unexpected “{text}”")


# Old one-letter spellings, still found in older macros.
SHORT_NAMES = {"m": "modify", "r": "repeat", "k": "key", "e": "event", "w": "wait",
               "h": "hold"}

# name: (positional parameters, defaults, spread parameter or None)
SIGNATURES = {
    "key": (["symbol"], {}, None),
    "key_down": (["symbol"], {}, None),
    "key_up": (["symbol"], {}, None),
    "wait": (["time", "max_time"], {"max_time": None}, None),
    "repeat": (["repeats", "macro"], {}, None),
    "hold": (["macro"], {"macro": None}, None),
    "hold_keys": ([], {}, "symbols"),
    "modify": (["modifier", "macro"], {}, None),
    "toggle": (["macro"], {}, None),
    "event": (["type", "code", "value"], {}, None),
    "set": (["variable", "value"], {}, None),
    "add": (["variable", "value"], {}, None),
    "if_eq": (["value_1", "value_2", "then", "else"], {"then": None, "else": None}, None),
    "ifeq": (["variable", "value", "then", "else"], {"then": None, "else": None}, None),
    "if_tap": (["then", "else", "timeout"], {"then": None, "else": None, "timeout": 300}, None),
    "if_single": (["then", "else", "timeout"], {"then": None, "else": None, "timeout": None}, None),
    "parallel": ([], {}, "macros"),
    "mouse": (["direction", "speed", "acceleration"], {"acceleration": 1}, None),
    "mouse_xy": (["x", "y", "acceleration"], {"x": 0, "y": 0, "acceleration": 1}, None),
    "wheel": (["direction", "speed"], {}, None),
    "dpi_up": ([], {}, None),
    "dpi_down": ([], {}, None),
    "dpi": (["value"], {}, None),
    "dpi_hold": (["value"], {}, None),
}
SYMBOL_PARAMS = {"key": "symbol", "key_down": "symbol", "key_up": "symbol",
                 "modify": "modifier"}
MACRO_PARAMS = {"repeat": ["macro"], "modify": ["macro"], "toggle": ["macro"],
                "if_eq": ["then", "else"], "ifeq": ["then", "else"],
                "if_tap": ["then", "else"], "if_single": ["then", "else"]}
DIRECTIONS = {"up", "down", "left", "right"}


def bind_arguments(call):
    """Turn a Call's args into {param: value}, checking the signature."""
    if call.name not in SIGNATURES:
        raise MacroError(f"unknown function “{call.name}”")
    params, defaults, spread = SIGNATURES[call.name]
    if spread:
        if call.kwargs:
            raise MacroError(f"{call.name}() takes no keyword arguments")
        return {spread: list(call.args)}
    if len(call.args) > len(params):
        raise MacroError(f"{call.name}() takes at most {len(params)} argument(s), "
                         f"got {len(call.args)}")
    bound = dict(zip(params, call.args))
    for key, value in call.kwargs.items():
        if key not in params:
            raise MacroError(f"{call.name}() has no argument “{key}”")
        if key in bound:
            raise MacroError(f"{call.name}(): “{key}” given twice")
        bound[key] = value
    for param in params:
        if param not in bound:
            if param not in defaults:
                raise MacroError(f"{call.name}() is missing “{param}”")
            bound[param] = defaults[param]
    return bound


def is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def check_symbol(fn, value):
    if isinstance(value, Var):
        return
    code = symbol_code(value)
    if code is None:
        raise MacroError(f"{fn}(): unknown key “{value}”")
    if code in SCROLL_CODES:
        raise MacroError(f"{fn}(): {code_name(code)} can only be a trigger, not sent")


def validate(macro):
    """Check a parsed macro thoroughly, so mistakes show up when saving rather
    than as a key that silently does nothing."""
    for call in macro.calls:
        bound = bind_arguments(call)
        fn = call.name
        for param in MACRO_PARAMS.get(fn, []):
            value = bound[param]
            if value is not None and not isinstance(value, Macro):
                raise MacroError(f"{fn}(): “{param}” must be a macro, got “{value}”")
        if fn in SYMBOL_PARAMS:
            check_symbol(fn, bound[SYMBOL_PARAMS[fn]])
        elif fn == "hold_keys":
            if not bound["symbols"]:
                raise MacroError("hold_keys() needs at least one key")
            for value in bound["symbols"]:
                check_symbol(fn, value)
        elif fn == "hold":
            value = bound["macro"]
            if isinstance(value, str):
                check_symbol(fn, value)
        elif fn == "wait":
            for param in ("time", "max_time"):
                value = bound[param]
                if value is not None and not is_number(value) and not isinstance(value, Var):
                    raise MacroError(f"wait(): “{value}” is not a number")
        elif fn == "repeat":
            value = bound["repeats"]
            if not isinstance(value, (int, Var)):
                raise MacroError(f"repeat(): “{value}” is not a whole number")
        elif fn == "event":
            event_code(bound["type"], "event type")
            if not isinstance(bound["code"], Var):
                event_code(bound["code"], "event code")
            if not isinstance(bound["value"], (int, Var)):
                raise MacroError(f"event(): value “{bound['value']}” is not a whole number")
        elif fn in ("set", "add"):
            if not isinstance(bound["variable"], str) or not re.fullmatch(
                    r"[A-Za-z_][A-Za-z0-9_]*", bound["variable"]):
                raise MacroError(f"{fn}(): “{bound['variable']}” is not a variable name")
            if fn == "add" and not is_number(bound["value"]) and not isinstance(bound["value"], Var):
                raise MacroError(f"add(): “{bound['value']}” is not a number")
        elif fn in ("mouse", "wheel"):
            if str(bound["direction"]).lower() not in DIRECTIONS:
                raise MacroError(f"{fn}(): direction must be up, down, left or right")
            if not is_number(bound["speed"]):
                raise MacroError(f"{fn}(): speed “{bound['speed']}” is not a number")
        elif fn in ("dpi", "dpi_hold"):
            value = bound["value"]
            if not isinstance(value, Var) and not (
                    isinstance(value, int) and not isinstance(value, bool)
                    and DPI_MIN <= value <= DPI_MAX):
                raise MacroError(f"{fn}(): DPI must be a whole number from "
                                 f"{DPI_MIN} to {DPI_MAX}, got “{value}”")
        elif fn == "parallel":
            for value in bound["macros"]:
                if not isinstance(value, Macro):
                    raise MacroError("parallel() takes macros only")
        for value in list(bound.values()):
            for item in (value if isinstance(value, list) else [value]):
                if isinstance(item, Macro):
                    validate(item)


def compile_output(text):
    """('keys', [codes]) | ('disable', []) | ('macro', Macro).

    Plain outputs are a key or a "+"-joined combination, held for as long as
    the trigger is; anything with a bracket is a macro.
    """
    text = (text or "").strip()
    if not text:
        raise MacroError("empty output")
    if text.lower() == DISABLE:
        return "disable", []
    if "(" not in text:
        codes = []
        for part in text.split("+"):
            code = symbol_code(part)
            if code is None:
                raise MacroError(f"unknown key “{part.strip()}”")
            if code in SCROLL_CODES:
                raise MacroError(f"{code_name(code)} can only be a trigger, not sent")
            codes.append(code)
        return "keys", codes
    parser = Parser(text)
    macro = parser.chain()
    if parser.peek()[0] != "end":
        tok = parser.peek()
        raise MacroError(f"unexpected “{tok[1]}” at position {tok[2]}")
    validate(macro)
    return "macro", macro


# ---------------------------------------------------------------- presets

def trigger_codes(trigger):
    """A mapping's trigger as a tuple of key codes. Raises MacroError."""
    if isinstance(trigger, str):
        trigger = [trigger]
    if not isinstance(trigger, list) or not trigger:
        raise MacroError("trigger must be a key name or a list of key names")
    codes = []
    for name in trigger:
        code = symbol_code(name) if not isinstance(name, int) else name
        if code is None:
            raise MacroError(f"unknown trigger key “{name}”")
        if code in codes:
            raise MacroError(f"trigger lists “{name}” twice")
        codes.append(code)
    return tuple(codes)


def is_preset(data):
    """True for a preset in this program's format (either name it has had)."""
    return isinstance(data, dict) and (data.get("format") == PRESET_FORMAT
                                       or data.get("format") in LEGACY_FORMATS)


def check_preset(data):
    """[(index, error)] for a preset dict; empty when it is all valid."""
    problems = []
    if not isinstance(data, dict) or not is_preset(data):
        return [(None, "not a preset file of this program")]
    if data.get("version", 0) > PRESET_VERSION:
        return [(None, f"preset version {data.get('version')} is newer than this "
                       f"engine understands ({PRESET_VERSION})")]
    seen = {}
    for index, mapping in enumerate(data.get("mappings") or []):
        try:
            if not isinstance(mapping, dict):
                raise MacroError("mapping is not an object")
            codes = trigger_codes(mapping.get("trigger"))
            key = frozenset(codes)
            if key in seen:
                raise MacroError(f"same trigger as mapping {seen[key] + 1}")
            seen[key] = index
            compile_output(mapping.get("output"))
        except MacroError as exc:
            problems.append((index, str(exc)))
    return problems


# ---------------------------------------------------------------- runtime

def precise_ticks(rate):
    """An async generator ticking `rate` times a second without drifting."""
    async def ticks():
        loop = asyncio.get_running_loop()
        period = 1.0 / rate
        target = loop.time()
        while True:
            yield
            target += period
            delay = target - loop.time()
            if delay < -period:          # fell behind (suspend?): don't burst
                target = loop.time()
                delay = 0
            await asyncio.sleep(max(delay, 0))
    return ticks()


class TriggerState:
    """Whether a macro's trigger key is held, shared by the whole macro tree."""

    def __init__(self):
        self.released = asyncio.Event()
        self.released.set()
        self.pressed = asyncio.Event()
        self.toggles = {}            # id(toggle Call) -> presses seen

    def holding(self):
        return not self.released.is_set()

    def press(self):
        for key in self.toggles:
            self.toggles[key] += 1
        if self.holding():
            return
        self.released.clear()
        self.pressed.set()

    def release(self):
        if not self.holding():
            return
        self.pressed.clear()
        self.released.set()


def collect_toggles(macro, out):
    for call in macro.calls:
        if call.name == "toggle":
            out[id(call)] = 0
        for value in list(call.args) + list(call.kwargs.values()):
            if isinstance(value, Macro):
                collect_toggles(value, out)
    return out


class MacroRunner:
    """Runs one compiled macro. emit(type, code, value) writes an event."""

    def __init__(self, macro, emit, variables, settings, listeners, dpi=None):
        self.macro = macro
        self.dpi = dpi                 # DpiControl, for the dpi_*() actions
        self.emit = emit
        self.vars = variables
        self.key_pause = max(0, float(settings.get("key_pause_ms", 0))) / 1000
        self.rel_rate = max(1, float(settings.get("rel_rate", 60)))
        self.listeners = listeners
        self.state = TriggerState()
        self.state.toggles = collect_toggles(macro, {})
        self.task = None

    # trigger handling ---------------------------------------------------
    def press(self):
        self.state.press()
        if self.task is None or self.task.done():
            self.task = asyncio.get_running_loop().create_task(self._run_top())

    def release(self):
        self.state.release()

    def cancel(self):
        self.state.release()
        for key in self.state.toggles:
            self.state.toggles[key] = 0
        if self.task and not self.task.done():
            self.task.cancel()

    async def _run_top(self):
        try:
            await self.run(self.macro)
        except asyncio.CancelledError:
            raise
        except Exception as exc:   # a broken macro must never kill the engine
            log(f"macro failed: {exc!r}")

    # evaluation ---------------------------------------------------------
    def value(self, value):
        if isinstance(value, Var):
            return self.vars.get(value.name)
        return value

    async def pause(self):
        await asyncio.sleep(self.key_pause)

    def code(self, symbol):
        code = symbol_code(self.value(symbol))
        if code is None:
            raise MacroError(f"unknown key “{self.value(symbol)}”")
        return code

    async def run(self, macro):
        for call in macro.calls:
            await getattr(self, "fn_" + call.name)(bind_arguments(call), call)

    async def fn_key(self, a, _call):
        code = self.code(a["symbol"])
        self.emit(EV_KEY, code, 1)
        await self.pause()
        self.emit(EV_KEY, code, 0)
        await self.pause()

    async def fn_key_down(self, a, _call):
        self.emit(EV_KEY, self.code(a["symbol"]), 1)
        await self.pause()

    async def fn_key_up(self, a, _call):
        self.emit(EV_KEY, self.code(a["symbol"]), 0)
        await self.pause()

    async def fn_wait(self, a, _call):
        low = self.value(a["time"]) or 0
        high = self.value(a["max_time"])
        if high is not None and high > low:
            low = random.uniform(low, high)
        await asyncio.sleep(max(0, low) / 1000)

    async def fn_repeat(self, a, _call):
        for _ in range(int(self.value(a["repeats"]) or 0)):
            await self.run(a["macro"])

    async def fn_hold(self, a, _call):
        inner = a["macro"]
        if inner is None:
            await self.state.released.wait()
        elif isinstance(inner, Macro):
            # The body always runs to completion, so a key it pressed is
            # released before the loop ends.
            while self.state.holding():
                await self.run(inner)
                await asyncio.sleep(0.001)   # never spin the event loop
        else:
            code = self.code(inner)
            self.emit(EV_KEY, code, 1)
            await self.state.released.wait()
            self.emit(EV_KEY, code, 0)

    async def fn_hold_keys(self, a, _call):
        codes = [self.code(s) for s in a["symbols"]]
        for code in codes:
            self.emit(EV_KEY, code, 1)
            await self.pause()
        await self.state.released.wait()
        for code in reversed(codes):
            self.emit(EV_KEY, code, 0)
            await self.pause()

    async def fn_modify(self, a, _call):
        code = self.code(a["modifier"])
        self.emit(EV_KEY, code, 1)
        await self.pause()
        try:
            await self.run(a["macro"])
        finally:
            self.emit(EV_KEY, code, 0)
        await self.pause()

    async def fn_toggle(self, a, call):
        # The press that started this counts as 1; the next press ends it after
        # the current pass.
        key = id(call)
        while self.state.toggles.get(key, 0) <= 1:
            await self.run(a["macro"])
            await asyncio.sleep(0.001)
        self.state.toggles[key] = 0

    async def fn_event(self, a, _call):
        self.emit(event_code(self.value(a["type"]), "event type"),
                  event_code(self.value(a["code"]), "event code"),
                  int(self.value(a["value"])))
        await self.pause()

    async def fn_set(self, a, _call):
        self.vars[a["variable"]] = self.value(a["value"])

    async def fn_add(self, a, _call):
        current = self.vars.get(a["variable"])
        if current is None:
            current = 0
        if not is_number(current):
            log(f"add(): ${a['variable']} holds “{current}”, not a number")
            return
        self.vars[a["variable"]] = current + self.value(a["value"])

    async def fn_if_eq(self, a, _call):
        branch = a["then"] if self.value(a["value_1"]) == self.value(a["value_2"]) else a["else"]
        if branch is not None:
            await self.run(branch)

    async def fn_ifeq(self, a, _call):
        branch = a["then"] if self.vars.get(a["variable"]) == self.value(a["value"]) else a["else"]
        if branch is not None:
            await self.run(branch)

    async def fn_if_tap(self, a, _call):
        async def tapped():
            if not self.state.holding():
                await self.state.pressed.wait()
            await self.state.released.wait()
        try:
            await asyncio.wait_for(tapped(), (self.value(a["timeout"]) or 0) / 1000)
            branch = a["then"]
        except asyncio.TimeoutError:
            branch = a["else"]
        if branch is not None:
            await self.run(branch)

    async def fn_if_single(self, a, _call):
        other = asyncio.Event()

        def listener(ev_type, _code, value):
            if ev_type == EV_KEY and value == 1:
                other.set()
        self.listeners.add(listener)
        try:
            timeout = self.value(a["timeout"])
            waiters = [asyncio.ensure_future(other.wait()),
                       asyncio.ensure_future(self.state.released.wait())]
            _done, pending = await asyncio.wait(
                waiters, timeout=timeout / 1000 if timeout else None,
                return_when=asyncio.FIRST_COMPLETED)
            for waiter in pending:
                waiter.cancel()
        finally:
            self.listeners.discard(listener)
        branch = a["then"] if not self.state.holding() else a["else"]
        if branch is not None:
            await self.run(branch)

    async def fn_parallel(self, a, _call):
        await asyncio.gather(*(self.run(m) for m in a["macros"]))

    async def _axis(self, code, speed, fraction):
        acceleration = speed * fraction
        direction = -1 if speed < 0 else 1
        current = carry = 0.0
        step = int(speed) if acceleration <= 0 else 0
        async for _ in precise_ticks(self.rel_rate):
            if not self.state.holding():
                return
            if acceleration:
                current = direction * min(abs(current + acceleration), abs(speed))
                carry += current
                step = int(carry)
                carry -= step
            if step:
                self.emit(EV_REL, code, step)

    async def fn_mouse(self, a, _call):
        code, sign = {"up": (ecodes.REL_Y, -1), "down": (ecodes.REL_Y, 1),
                      "left": (ecodes.REL_X, -1), "right": (ecodes.REL_X, 1)}[
            str(a["direction"]).lower()]
        await self._axis(code, sign * self.value(a["speed"]), self.value(a["acceleration"]))

    async def fn_mouse_xy(self, a, _call):
        fraction = self.value(a["acceleration"])
        await asyncio.gather(self._axis(ecodes.REL_X, self.value(a["x"]), fraction),
                             self._axis(ecodes.REL_Y, self.value(a["y"]), fraction))

    def dpi_value(self, a, fn):
        value = self.value(a["value"])
        if not isinstance(value, int) or not DPI_MIN <= value <= DPI_MAX:
            raise MacroError(f"{fn}(): “{value}” is not a DPI")
        return value

    async def fn_dpi_up(self, _a, _call):
        if self.dpi:
            self.dpi.step(True)

    async def fn_dpi_down(self, _a, _call):
        if self.dpi:
            self.dpi.step(False)

    async def fn_dpi(self, a, _call):
        value = self.dpi_value(a, "dpi")
        if self.dpi:
            self.dpi.set(value)

    async def fn_dpi_hold(self, a, _call):
        """Sniper: this DPI while the trigger is held, then back."""
        value = self.dpi_value(a, "dpi_hold")
        previous = self.dpi.set(value) if self.dpi else {}
        try:
            await self.state.released.wait()
        finally:
            if self.dpi:
                self.dpi.restore(previous)

    async def fn_wheel(self, a, _call):
        low, high, sign = {
            "up": (ecodes.REL_WHEEL, ecodes.REL_WHEEL_HI_RES, 1),
            "down": (ecodes.REL_WHEEL, ecodes.REL_WHEEL_HI_RES, -1),
            "left": (ecodes.REL_HWHEEL, ecodes.REL_HWHEEL_HI_RES, 1),
            "right": (ecodes.REL_HWHEEL, ecodes.REL_HWHEEL_HI_RES, -1),
        }[str(a["direction"]).lower()]
        speed = self.value(a["speed"])
        # speed is in hi-res units (120 = one notch) per tick.
        carry = [0.0, 0.0]
        async for _ in precise_ticks(self.rel_rate):
            if not self.state.holding():
                return
            for i, (code, unit) in enumerate(((low, 1 / 120), (high, 1))):
                value = sign * unit * speed + carry[i]
                carry[i] = math.fmod(value, 1)
                if abs(value) >= 1:
                    self.emit(EV_REL, code, int(value))


# ---------------------------------------------------------------- devices

class VirtualOutputs:
    """The engine's own keyboard and mouse, kept for its whole lifetime.

    Two devices shaped like the real thing rather than one with every code:
    libinput classifies by capabilities, and a device that is keyboard, pointer
    and gamepad at once gets its events ignored.
    """

    def __init__(self, instance=""):
        suffix = f" {instance}" if instance else ""
        all_keys = sorted(c for c in ecodes.keys if isinstance(c, int) and c < ecodes.KEY_CNT)
        self.keyboard_codes = set(c for c in all_keys if c < 0x100 or c >= 0x160)
        self.keyboard = evdev.UInput(
            {EV_KEY: sorted(self.keyboard_codes)},
            name=f"TuxSwitch keyboard{suffix}", phys=f"{PHYS_TAG}/keyboard{suffix}")
        self.mouse = evdev.UInput(
            {EV_KEY: list(MOUSE_BUTTONS),
             EV_REL: [ecodes.REL_X, ecodes.REL_Y, ecodes.REL_HWHEEL, ecodes.REL_WHEEL,
                      ecodes.REL_WHEEL_HI_RES, ecodes.REL_HWHEEL_HI_RES]},
            name=f"TuxSwitch mouse{suffix}", phys=f"{PHYS_TAG}/mouse{suffix}")
        self.held = {}     # (device, code) -> set of owners

    def target(self, ev_type, code):
        if ev_type == EV_REL or (ev_type == EV_KEY and code in MOUSE_BUTTONS):
            return self.mouse
        if ev_type == EV_KEY and code in self.keyboard_codes:
            return self.keyboard
        return None

    def write(self, owner, ev_type, code, value):
        device = self.target(ev_type, code)
        if device is None:
            log(f"no virtual device can send event {ev_type}/{code}; dropped")
            return
        if ev_type == EV_KEY:
            owners = self.held.setdefault((id(device), code), set())
            if value == 1:
                owners.add(owner)
            elif value == 0:
                owners.discard(owner)
                if owners:
                    return    # someone else still holds it
        device.write(ev_type, code, value)
        device.syn()

    def release_owner(self, owner):
        """Release every key `owner` still has down."""
        for (dev_id, code), owners in list(self.held.items()):
            if owner in owners:
                owners.discard(owner)
                if not owners:
                    device = self.keyboard if dev_id == id(self.keyboard) else self.mouse
                    device.write(EV_KEY, code, 0)
                    device.syn()

    def release_everything(self):
        for (dev_id, code), owners in list(self.held.items()):
            if owners:
                owners.clear()
                device = self.keyboard if dev_id == id(self.keyboard) else self.mouse
                device.write(EV_KEY, code, 0)
                device.syn()

    def close(self):
        self.release_everything()
        self.keyboard.close()
        self.mouse.close()


def node_identity(path):
    """(name, sysfs input object) for /dev/input/eventN, or None.

    The input object (input59...) changes on re-enumeration while event numbers
    get reused, so it is what tells a replugged device from the old one.
    """
    sys_dir = Path("/sys/class/input") / Path(path).name / "device"
    try:
        name = (sys_dir / "name").read_text().strip()
        phys = (sys_dir / "phys").read_text().strip() if (sys_dir / "phys").exists() else ""
        resolved = sys_dir.resolve()
    except OSError:
        return None
    if phys.startswith(PHYS_TAG):
        return None
    if not ALLOW_VIRTUAL and "/devices/virtual/" in str(resolved):
        return None
    return name, resolved.name


def list_event_nodes():
    nodes = Path("/dev/input").glob("event*")
    return sorted((str(p) for p in nodes), key=lambda p: int(re.sub(r"\D", "", p) or 0))


def node_codes(device):
    """Every trigger code an opened node can report: its keys, plus the scroll
    triggers for the wheels it has."""
    caps = device.capabilities()
    codes = set(caps.get(EV_KEY, []))
    rel = caps.get(EV_REL, [])
    if REL_HWHEEL in rel:
        codes |= {TILT_LEFT, TILT_RIGHT}
    if REL_WHEEL in rel:
        codes |= {WHEEL_UP, WHEEL_DOWN}
    return codes


def razer_dir(path):
    """openrazer's sysfs directory for the HID interface behind an input node,
    if that driver (with tilt support) has it."""
    hid = Path("/sys/class/input") / Path(path).name / "device" / "device"
    if (hid / "device_mode").exists() and (hid / "tilt_hwheel").exists():
        return hid.resolve()
    return None


def razer_pointer_dirs(device_name):
    """openrazer directories of `device_name`'s pointer interfaces — the ones
    whose device_mode decides how the tilt is reported."""
    dirs = set()
    for path in list_event_nodes():
        identity = node_identity(path)
        if not identity or identity[0] != device_name:
            continue
        caps = Path("/sys/class/input") / Path(path).name / "device" / "capabilities" / "rel"
        try:
            rel = int(caps.read_text().split()[-1], 16)
        except (OSError, ValueError, IndexError):
            continue
        hid = razer_dir(path)
        if hid and rel & 1 and rel & (1 << REL_HWHEEL):
            dirs.add(hid)
    return dirs


def tilt_gaps(path):
    """(first, repeat): how long a held tilt goes quiet between repeats on this
    node, plus a margin — longer than that and it has been let go."""
    hid = razer_dir(path)
    if hid is None:
        return TILT_FIRST_GAP, TILT_REPEAT_GAP
    try:
        delay = int((hid / "tilt_repeat_delay").read_text()) / 1000
        repeat = int((hid / "tilt_repeat").read_text()) / 1000
    except (OSError, ValueError):
        return TILT_FIRST_GAP, TILT_REPEAT_GAP
    if not delay or not repeat:      # no repeating: one event per tilt
        return TILT_MARGIN, TILT_MARGIN
    return delay + TILT_MARGIN, repeat + TILT_MARGIN


def read_dpi(hid):
    try:
        return int((hid / "dpi").read_text().split(":")[0])
    except (OSError, ValueError):
        return None


def write_dpi(hid, value, name):
    try:
        (hid / "dpi").write_bytes(struct.pack(">H", value))
    except OSError as exc:
        log(f"{name}: cannot set DPI via {hid}: {exc}")
        return False
    return True


def next_dpi(current, up, steps):
    """The step after `current` going up or down; stays put at either end."""
    if up:
        return next((d for d in steps if d > current), steps[-1])
    return next((d for d in reversed(steps) if d < current), steps[0])


def razer_mice():
    """{openrazer dir: device name} for every connected openrazer mouse."""
    mice = {}
    for path in list_event_nodes():
        identity = node_identity(path)
        if identity:
            for hid in razer_pointer_dirs(identity[0]):
                mice[hid] = identity[0]
    return mice


class DpiControl:
    """DPI changes on openrazer mice: from the Naga's own DPI buttons in driver
    mode, and from the dpi_*() macro actions on any key."""

    def __init__(self, engine):
        self.engine = engine
        self.steps = {}           # device name -> tuple of steps, from clients

    def load(self, steps):
        """Every device's steps at once, as clients send them (devices.json)."""
        if not isinstance(steps, dict):
            return
        loaded = {}
        for name, value in steps.items():
            valid = valid_dpi_steps(value)
            if isinstance(name, str) and valid:
                loaded[name] = valid
        self.steps = loaded

    def targets(self, only=None):
        mice = razer_mice() if only is None else only
        if not mice:
            log("DPI action: no openrazer mouse is connected")
        return mice

    def changed(self, name, old, new):
        log(f"{name}: DPI {old} -> {new}")
        self.engine.broadcast_dpi(name, old, new)

    def step(self, up, only=None):
        for hid, name in self.targets(only).items():
            current = read_dpi(hid)
            if current is None:
                continue
            target = next_dpi(current, up, self.steps.get(name, DPI_STEPS))
            if target != current and write_dpi(hid, target, name):
                self.changed(name, current, target)

    def set(self, value):
        """Set every mouse to `value`. {dir: (name, previous DPI)} for restore()."""
        previous = {}
        for hid, name in self.targets().items():
            current = read_dpi(hid)
            if current is None:
                continue
            previous[hid] = (name, current)
            if current != value and write_dpi(hid, value, name):
                self.changed(name, current, value)
        return previous

    def restore(self, previous):
        for hid, (name, value) in previous.items():
            current = read_dpi(hid)
            if current is not None and current != value and write_dpi(hid, value, name):
                self.changed(name, current, value)


class DriverModes:
    """Razer mice switched into driver mode for as long as a preset needs it.

    In normal mode a Naga's tilt is indistinguishable from turning the wheel,
    so a preset that maps either is applied with the mouse in driver mode. Only
    mice this put into driver mode are put back: one already in it was set up
    that way by someone else.
    """

    def __init__(self, engine):
        self.engine = engine
        self.ours = {}        # openrazer dir -> device name
        self.holds = {}       # device name -> TimerHandle (GUI learning/capturing)

    def wanted(self, name):
        if name in self.holds:
            return True
        binding = self.engine.bindings.get(name)
        return bool(binding and not self.engine.paused
                    and binding.trigger_set & SCROLL_CODES)

    @staticmethod
    def read(hid):
        try:
            return (hid / "device_mode").read_bytes()[:2]
        except OSError:
            return None

    def write(self, hid, mode, name):
        try:
            (hid / "device_mode").write_bytes(mode)
        except OSError as exc:
            log(f"{name}: cannot set device mode via {hid}: {exc}")
            self.engine.note_error(f"{name}: cannot set driver mode: {exc}")
            return False
        log(f"{name}: {'driver' if mode == RAZER_DRIVER_MODE else 'normal'} mode ({hid.name})")
        return True

    def update(self, name):
        want = self.wanted(name)
        current = razer_pointer_dirs(name) if want or name in self.ours.values() else set()
        for hid, owner in list(self.ours.items()):
            if owner != name:
                continue
            if hid not in current:
                del self.ours[hid]          # unplugged: it came back in normal mode
            elif not want:
                self.write(hid, RAZER_NORMAL_MODE, name)
                del self.ours[hid]
        if not want:
            return
        for hid in current:
            mode = self.read(hid)
            if mode == RAZER_DRIVER_MODE:
                continue                    # ours already, or someone else's
            if hid in self.ours or mode is not None:
                if self.write(hid, RAZER_DRIVER_MODE, name):
                    self.ours[hid] = name

    def hold(self, name, seconds):
        handle = self.holds.pop(name, None)
        if handle:
            handle.cancel()
        if is_number(seconds) and seconds > 0:
            self.holds[name] = asyncio.get_running_loop().call_later(
                seconds, self.hold, name, 0)
        self.update(name)

    def active(self, name):
        return sorted(str(h) for h, owner in self.ours.items() if owner == name)

    def restore_all(self):
        for handle in self.holds.values():
            handle.cancel()
        self.holds.clear()
        for hid, name in list(self.ours.items()):
            self.write(hid, RAZER_NORMAL_MODE, name)
        self.ours.clear()


class SourceNode:
    """One grabbed /dev/input node and the device forwarding what isn't mapped."""

    def __init__(self, binding, path, identity, device):
        self.binding = binding
        self.path = path
        self.identity = identity
        self.device = device
        self.forward = None
        self.fwd_down = set()
        self.task = None
        self.tilt_gaps = tilt_gaps(path)
        self.razer = razer_dir(path)
        info = device.info
        self.dpi_buttons = (RAZER_DPI_BUTTONS.get(info.product, ())
                            if self.razer and info.vendor == RAZER_VENDOR else ())

    def codes(self):
        return node_codes(self.device)

    def open_forward(self):
        caps = self.device.capabilities(absinfo=True)
        caps.pop(EV_SYN, None)
        caps.pop(ecodes.EV_FF, None)
        info = self.device.info
        try:
            props = self.device.input_props()
        except Exception:
            props = None
        name = f"{self.device.name} (remapped)"[:79]
        self.forward = evdev.UInput(caps, name=name, vendor=info.vendor,
                                    product=info.product, version=info.version,
                                    bustype=info.bustype, phys=f"{PHYS_TAG}/forward",
                                    input_props=props)

    def write_forward(self, ev):
        if self.forward is None:
            return
        try:
            self.forward.write(ev.type, ev.code, ev.value)
        except OSError:
            return
        if ev.type == EV_KEY:
            if ev.value == 0:
                self.fwd_down.discard(ev.code)
            else:
                self.fwd_down.add(ev.code)

    def close(self):
        if self.task and not self.task.done():
            self.task.cancel()
        if self.forward is not None:
            try:
                for code in list(self.fwd_down):
                    self.forward.write(EV_KEY, code, 0)
                self.forward.syn()
                self.forward.close()
            except OSError:
                pass
        self.forward = None
        self.fwd_down.clear()
        try:
            self.device.ungrab()
        except OSError:
            pass
        try:
            self.device.close()
        except OSError:
            pass


class CompiledMapping:
    def __init__(self, index, codes, kind, payload, settings, binding):
        self.index = index
        self.codes = codes
        self.kind = kind
        self.payload = payload
        self.settings = settings
        self.binding = binding
        self.runner = None
        self.active = False
        if kind == "macro":
            self.runner = MacroRunner(payload, binding.emit_for(self),
                                      binding.engine.variables, settings,
                                      binding.listeners, binding.engine.dpi)

    def activate(self):
        if self.active:
            return
        self.active = True
        if self.kind == "keys":
            for code in self.payload:
                self.binding.emit(self, EV_KEY, code, 1)
        elif self.kind == "macro":
            self.runner.press()

    def deactivate(self):
        if not self.active:
            return
        self.active = False
        if self.kind == "keys":
            for code in reversed(self.payload):
                self.binding.emit(self, EV_KEY, code, 0)
        elif self.kind == "macro":
            self.runner.release()

    def shutdown(self):
        self.active = False
        if self.runner:
            self.runner.cancel()
        self.binding.engine.outputs.release_owner(self)


class DeviceBinding:
    """A device name, the preset applied to it, and the nodes it has grabbed."""

    def __init__(self, engine, device_name):
        self.engine = engine
        self.name = device_name
        self.preset_name = None
        self.mappings = []
        self.trigger_set = set()
        self.nodes = {}          # path -> SourceNode
        self.waiting = set()     # paths waiting for keys to be released
        self.down = set()
        self.route = {}          # code -> ("fwd", node) | ("map", mapping) | None
        self.listeners = set()
        self.errors = []
        self.tilts = {}          # held tilt code -> TimerHandle that releases it
        self.dpi_down = set()    # DPI buttons whose press stepped the DPI
        self.swallow = {}        # scroll axis -> was its last event a mapped trigger

    def emit_for(self, mapping):
        return lambda t, c, v: self.emit(mapping, t, c, v)

    def emit(self, owner, ev_type, code, value):
        self.engine.outputs.write(owner, ev_type, code, value)

    # preset ---------------------------------------------------------------
    def apply(self, preset_name, data):
        problems = dict(check_preset(data))
        if None in problems:
            raise MacroError(problems[None])
        settings = data.get("settings") or {}
        compiled = []
        for index, mapping in enumerate(data.get("mappings") or []):
            if index in problems:
                continue
            kind, payload = compile_output(mapping["output"])
            merged = dict(settings, **(mapping.get("settings") or {}))
            compiled.append(CompiledMapping(index, trigger_codes(mapping["trigger"]),
                                            kind, payload, merged, self))
        self.clear_mappings()
        self.preset_name = preset_name
        self.mappings = compiled
        self.trigger_set = {c for m in compiled for c in m.codes}
        self.errors = [f"mapping {i + 1}: {e}" for i, e in sorted(problems.items())]
        self.sync_nodes()
        return self.errors

    def clear_mappings(self):
        self.cancel_tilts()
        for mapping in self.mappings:
            mapping.shutdown()
        for code, route in list(self.route.items()):
            if route and route[0] == "map":
                self.route[code] = None    # its release has nowhere to go now
        self.mappings = []
        self.trigger_set = set()

    def stop(self):
        self.clear_mappings()
        for path in list(self.nodes):
            self.drop_node(path)
        self.waiting.clear()
        self.engine.driver_modes.update(self.name)

    # nodes ----------------------------------------------------------------
    def wanted(self, codes):
        return not self.engine.paused and bool(self.trigger_set & codes)

    def sync_nodes(self):
        for path, node in list(self.nodes.items()):
            if not self.wanted(node.codes()):
                self.drop_node(path)
        for path in list_event_nodes():
            if path in self.nodes:
                continue
            identity = node_identity(path)
            if identity and identity[0] == self.name:
                self.try_attach(path, identity)
        self.engine.driver_modes.update(self.name)

    def try_attach(self, path, identity):
        if path in self.waiting:
            return
        try:
            device = evdev.InputDevice(path)
        except OSError:
            return
        if not self.wanted(node_codes(device)):
            device.close()
            return
        if device.active_keys():
            # Grabbing now would swallow the release of a key the desktop has
            # already seen go down, leaving it stuck for the whole session.
            device.close()
            self.waiting.add(path)
            asyncio.get_running_loop().call_later(GRAB_RETRY, self.retry, path, identity)
            return
        try:
            device.grab()
        except OSError as exc:
            device.close()
            reason = ("another program has it grabbed (is Input Remapper still "
                      "running?)" if exc.errno == errno.EBUSY else str(exc))
            log(f"{self.name}: cannot grab {path}: {reason}")
            self.engine.note_error(f"{self.name}: {path}: {reason}")
            return
        node = SourceNode(self, path, identity, device)
        try:
            node.open_forward()
        except OSError as exc:
            log(f"{self.name}: cannot create forwarding device for {path}: {exc}")
            node.close()
            return
        self.nodes[path] = node
        node.task = asyncio.get_running_loop().create_task(self.read_loop(node))
        log(f"{self.name}: grabbed {path} ({identity[1]})")

    def retry(self, path, identity):
        self.waiting.discard(path)
        if path not in self.nodes and node_identity(path) == identity:
            self.try_attach(path, identity)

    def drop_node(self, path):
        node = self.nodes.pop(path, None)
        if node is None:
            return
        for code, route in list(self.route.items()):
            if route and route[0] == "fwd" and route[1] is node:
                del self.route[code]
                self.down.discard(code)
        node.close()
        log(f"{self.name}: released {path}")

    async def read_loop(self, node):
        try:
            async for ev in node.device.async_read_loop():
                self.handle(node, ev)
        except asyncio.CancelledError:
            raise
        except OSError:
            pass
        if self.nodes.get(node.path) is node:
            log(f"{self.name}: {node.path} went away")
            self.drop_node(node.path)

    # events ---------------------------------------------------------------
    def best_mapping(self, code):
        best = None
        for mapping in self.mappings:
            if code in mapping.codes and all(c in self.down for c in mapping.codes):
                if best is None or len(mapping.codes) > len(best.codes):
                    best = mapping
        return best

    def notify(self, code, value):
        for listener in list(self.listeners):
            listener(EV_KEY, code, value)
        if value in (0, 1):
            self.engine.broadcast(self.name, code, value)

    def handle(self, node, ev):
        if ev.type == EV_REL and self.trigger_set & SCROLL_CODES:
            if self.handle_scroll(node, ev):
                return
        if ev.type == EV_KEY and self.handle_dpi(node, ev):
            return
        if ev.type == EV_KEY:
            self.notify(ev.code, ev.value)
        if ev.type != EV_KEY or ev.code not in self.trigger_set:
            if ev.type == EV_KEY:
                if ev.value == 1:
                    self.route[ev.code] = ("fwd", node)
                    self.down.add(ev.code)
                elif ev.value == 0:
                    self.route.pop(ev.code, None)
                    self.down.discard(ev.code)
            node.write_forward(ev)
            return
        self.key(node, ev.code, ev.value, ev)

    def key(self, node, code, value, ev=None):
        """A trigger key going down (1), up (0) or repeating (2). `ev` is the
        real event to forward when nothing is mapped to it; scroll triggers
        have none — their scroll event is forwarded by handle_scroll instead."""
        if value == 1:
            self.down.add(code)
            mapping = self.best_mapping(code)
            if mapping is None:
                if ev is None:
                    self.route[code] = None
                    return
                self.route[code] = ("fwd", node)
                node.write_forward(ev)
                node.forward.syn()
                return
            self.route[code] = ("map", mapping)
            if len(mapping.codes) > 1 and mapping.settings.get(
                    "release_combination_keys", True):
                for other in mapping.codes:
                    route = self.route.get(other)
                    if other != code and route and route[0] == "fwd":
                        route[1].forward.write(EV_KEY, other, 0)
                        route[1].forward.syn()
                        route[1].fwd_down.discard(other)
                        self.route[other] = None
            mapping.activate()
        elif value == 0:
            self.down.discard(code)
            route = self.route.pop(code, None)
            if route is None:
                return
            if route[0] == "fwd":
                route[1].write_forward(ev)
                route[1].forward.syn()
            else:
                route[1].deactivate()
        else:   # autorepeat
            route = self.route.get(code)
            if route and route[0] == "fwd":
                route[1].write_forward(ev)
                route[1].forward.syn()

    def handle_dpi(self, node, ev):
        """A Razer DPI button in driver mode, not mapped: step the DPI as the
        firmware would have, and keep it from the desktop. True when used."""
        if ev.code not in node.dpi_buttons or ev.code in self.trigger_set:
            return False
        if ev.value == 1:
            if node.razer not in self.engine.driver_modes.ours or ev.code in self.route:
                return False
            self.dpi_down.add(ev.code)
            self.engine.dpi.step(ev.code == node.dpi_buttons[0], only={node.razer: self.name})
            return True
        if ev.code in self.dpi_down:     # its release or repeat
            if ev.value == 0:
                self.dpi_down.discard(ev.code)
            return True
        return False

    def handle_scroll(self, node, ev):
        """Wheel and tilt as trigger keys. True when the event was used by a
        mapping and must not be forwarded."""
        code = scroll_trigger(ev.code, ev.value)
        if code in TILT_CODES and ev.code not in HI_RES_OF:
            # Tilting the other way lets go of a held tilt, mapped or not.
            other = TILT_LEFT if code == TILT_RIGHT else TILT_RIGHT
            if other in self.tilts:
                self.end_tilt(other)
        if code is None or code not in self.trigger_set:
            return False
        if ev.code in HI_RES_OF:
            # The hi-res half of a notch follows its low-res event in the same
            # frame, and goes wherever that one went. Before any low-res event
            # (a hi-res wheel's first partial step) assume a plain mapping eats it.
            fallback = any(m.codes == (code,) for m in self.mappings)
            return self.swallow.get((HI_RES_OF[ev.code], code), fallback)
        if code in TILT_CODES:
            used = self.tilt(node, code)
        else:
            # A wheel notch has no hold: each one is a tap.
            self.notify(code, 1)
            self.key(node, code, 1)
            route = self.route.get(code)
            used = bool(route and route[0] == "map")
            self.key(node, code, 0)
            self.notify(code, 0)
        self.swallow[(ev.code, code)] = used
        return used

    def tilt(self, node, code):
        """A tilt event: the first presses, the repeats of a held tilt keep it
        down, and it is released once they stop coming."""
        first_gap, repeat_gap = node.tilt_gaps
        handle = self.tilts.pop(code, None)
        if handle:
            handle.cancel()
            gap = repeat_gap
        else:
            gap = first_gap
            self.notify(code, 1)
            self.key(node, code, 1)
        self.tilts[code] = asyncio.get_running_loop().call_later(gap, self.end_tilt, code)
        route = self.route.get(code)
        return bool(route and route[0] == "map")

    def end_tilt(self, code):
        handle = self.tilts.pop(code, None)
        if handle is None:
            return
        handle.cancel()
        self.key(None, code, 0)
        self.notify(code, 0)

    def cancel_tilts(self):
        for code in list(self.tilts):
            self.end_tilt(code)
        self.swallow.clear()

    def describe(self):
        return {"device": self.name, "preset": self.preset_name,
                "mappings": len(self.mappings), "nodes": sorted(self.nodes),
                "waiting_for_key_release": sorted(self.waiting),
                "driver_mode": self.engine.driver_modes.active(self.name),
                "errors": self.errors}


class Engine:
    def __init__(self, socket_path, allowed_uids, instance=""):
        self.socket_path = socket_path
        self.allowed_uids = allowed_uids
        self.instance = instance
        self.bindings = {}
        self.variables = {}          # shared by every macro, like Input Remapper's
        self.paused = False
        self.pause_handle = None
        self.recent_errors = []
        self.watchers = {}           # device name -> {StreamWriter}
        self.outputs = None
        self.driver_modes = DriverModes(self)
        self.dpi = DpiControl(self)
        self.dpi_watchers = set()    # StreamWriters of `watch-dpi` clients

    def note_error(self, text):
        self.recent_errors = (self.recent_errors + [f"{time.strftime('%H:%M:%S')} {text}"])[-20:]

    # requests -------------------------------------------------------------
    def request(self, msg):
        cmd = msg.get("command")
        if cmd == "hello":
            return {"ok": True, "version": VERSION, "preset_version": PRESET_VERSION,
                    "pid": os.getpid()}
        if cmd == "apply":
            device = msg.get("device")
            if not isinstance(device, str) or not device:
                return {"ok": False, "error": "no device given"}
            if "dpi_steps" in msg:
                self.dpi.load(msg["dpi_steps"])
            binding = self.bindings.get(device) or DeviceBinding(self, device)
            try:
                errors = binding.apply(str(msg.get("preset_name") or "?"), msg.get("preset"))
            except MacroError as exc:
                return {"ok": False, "error": str(exc)}
            self.bindings[device] = binding
            log(f"{device}: applied “{binding.preset_name}” "
                f"({len(binding.mappings)} mappings, {len(binding.nodes)} node(s))")
            return {"ok": True, "errors": errors, "nodes": sorted(binding.nodes),
                    "waiting": sorted(binding.waiting)}
        if cmd == "stop":
            binding = self.bindings.pop(msg.get("device"), None)
            if binding:
                binding.stop()
            return {"ok": True, "stopped": bool(binding)}
        if cmd == "stop-all":
            for binding in self.bindings.values():
                binding.stop()
            count = len(self.bindings)
            self.bindings.clear()
            self.outputs.release_everything()
            return {"ok": True, "stopped": count}
        if cmd == "pause":
            seconds = msg.get("seconds")
            self.set_paused(True)
            if self.pause_handle:
                self.pause_handle.cancel()
                self.pause_handle = None
            if is_number(seconds) and seconds > 0:
                # A GUI that crashes mid-recording must not leave remapping off.
                self.pause_handle = asyncio.get_running_loop().call_later(
                    seconds, self.set_paused, False)
            return {"ok": True}
        if cmd == "resume":
            if self.pause_handle:
                self.pause_handle.cancel()
                self.pause_handle = None
            self.set_paused(False)
            return {"ok": True}
        if cmd == "dpi-steps":
            self.dpi.load(msg.get("steps"))
            return {"ok": True}
        if cmd == "scroll-capture":
            # The GUI is about to learn or record from this device: let its
            # tilt be told from its wheel meanwhile (see DriverModes). Expires
            # by itself, so a GUI that dies can't leave the mouse switched.
            device = msg.get("device")
            if not isinstance(device, str) or not device:
                return {"ok": False, "error": "no device given"}
            self.driver_modes.hold(device, msg.get("seconds"))
            return {"ok": True, "driver_mode": self.driver_modes.active(device)}
        if cmd == "release-all":
            self.outputs.release_everything()
            return {"ok": True}
        if cmd == "status":
            return {"ok": True, "version": VERSION, "paused": self.paused, "pid": os.getpid(),
                    "devices": [b.describe() for b in self.bindings.values()],
                    "variables": {k: v for k, v in self.variables.items()
                                  if isinstance(v, (int, float, str)) or v is None},
                    "recent_errors": self.recent_errors}
        return {"ok": False, "error": f"unknown command “{cmd}”"}

    def set_paused(self, paused):
        if paused == self.paused:
            return
        self.paused = paused
        log("paused" if paused else "resumed")
        for binding in self.bindings.values():
            if paused:
                binding.cancel_tilts()
                for mapping in binding.mappings:
                    mapping.shutdown()
                binding.route.clear()
                binding.down.clear()
            binding.sync_nodes()

    def broadcast(self, device, code, value):
        """Tell `watch` clients a physical key on `device` went down or up.

        Only which key and whether it is down — the GUI uses it to light keys
        up on its layout while the engine holds the device. A client that stops
        reading is dropped rather than buffered for.
        """
        writers = self.watchers.get(device)
        if not writers:
            return
        line = (json.dumps({"code": code, "value": value}) + "\n").encode()
        for writer in list(writers):
            transport = writer.transport
            if transport.is_closing() or transport.get_write_buffer_size() > 65536:
                writers.discard(writer)
                writer.close()
                continue
            writer.write(line)

    def broadcast_dpi(self, device, old, new):
        """Tell `watch-dpi` clients (the notification helper) a DPI changed."""
        line = (json.dumps({"device": device, "old": old, "new": new}) + "\n").encode()
        for writer in list(self.dpi_watchers):
            transport = writer.transport
            if transport.is_closing() or transport.get_write_buffer_size() > 65536:
                self.dpi_watchers.discard(writer)
                writer.close()
                continue
            writer.write(line)

    async def watch_dpi(self, reader, writer):
        self.dpi_watchers.add(writer)
        writer.write((json.dumps({"ok": True, "watching": "dpi"}) + "\n").encode())
        try:
            await writer.drain()
            while await reader.read(1024):
                pass
        finally:
            self.dpi_watchers.discard(writer)

    async def watch(self, device, reader, writer):
        """Keep the connection open, streaming key presses, until it closes."""
        writers = self.watchers.setdefault(device, set())
        writers.add(writer)
        writer.write((json.dumps({"ok": True, "watching": device}) + "\n").encode())
        try:
            await writer.drain()
            while await reader.read(1024):
                pass             # anything sent is ignored; EOF ends the watch
        finally:
            writers.discard(writer)
            if not writers:
                self.watchers.pop(device, None)

    async def client(self, reader, writer):
        try:
            sock = writer.get_extra_info("socket")
            creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                                    struct.calcsize("3i"))
            _pid, uid, _gid = struct.unpack("3i", creds)
            if uid != 0 and uid not in self.allowed_uids:
                reply = {"ok": False, "error": f"user {uid} is not allowed to use the "
                                               f"engine (see {ENGINE_CONF})"}
            else:
                line = await reader.readline()
                if len(line) > MAX_REQUEST:
                    reply = {"ok": False, "error": "request too large"}
                else:
                    try:
                        msg = json.loads(line or b"{}")
                        if isinstance(msg, dict) and msg.get("command") == "watch" \
                                and isinstance(msg.get("device"), str):
                            await self.watch(msg["device"], reader, writer)
                            return
                        if isinstance(msg, dict) and msg.get("command") == "watch-dpi":
                            await self.watch_dpi(reader, writer)
                            return
                        reply = self.request(msg if isinstance(msg, dict) else {})
                    except ValueError:
                        reply = {"ok": False, "error": "request is not JSON"}
                    except Exception as exc:
                        log(f"request failed: {exc!r}")
                        reply = {"ok": False, "error": f"engine error: {exc}"}
            writer.write((json.dumps(reply) + "\n").encode())
            await writer.drain()
        except (OSError, ValueError, asyncio.IncompleteReadError):
            pass        # oversized or dropped request: just hang up
        finally:
            writer.close()

    async def hotplug(self):
        known = {}
        while True:
            await asyncio.sleep(SCAN_INTERVAL)
            if not self.bindings and not self.driver_modes.holds:
                continue
            current = {}
            for path in list_event_nodes():
                identity = node_identity(path)
                if identity:
                    current[path] = identity
            for binding in self.bindings.values():
                for path, node in list(binding.nodes.items()):
                    if current.get(path) != node.identity:
                        binding.drop_node(path)
                for path, identity in current.items():
                    if (identity[0] == binding.name and path not in binding.nodes
                            and known.get(path) != identity):
                        binding.try_attach(path, identity)
            if current != known:
                # A replugged Razer mouse comes back in normal mode.
                for name in set(self.bindings) | set(self.driver_modes.holds):
                    self.driver_modes.update(name)
            # Only new or changed nodes are retried; a node that is simply not
            # needed is not reopened every second.
            known = current

    async def serve(self):
        self.outputs = VirtualOutputs(self.instance)
        path = Path(self.socket_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() or path.is_symlink():
            path.unlink()
        server = await asyncio.start_unix_server(self.client, path=str(path),
                                                 limit=MAX_REQUEST + 1)
        os.chmod(path, 0o666)   # access is decided per connection by SO_PEERCRED
        log(f"listening on {path}; allowed uids: {sorted(self.allowed_uids) or 'root only'}")
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        import signal
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            loop.add_signal_handler(sig, stop.set)
        hotplug = loop.create_task(self.hotplug())
        await stop.wait()
        log("shutting down")
        # Watch clients keep their connection open for good; close them, or
        # the server waits for them forever and the service never stops.
        for writers in list(self.watchers.values()) + [self.dpi_watchers]:
            for writer in list(writers):
                writer.close()
        self.watchers.clear()
        self.dpi_watchers.clear()
        server.close()
        hotplug.cancel()
        for binding in self.bindings.values():
            binding.stop()
        self.driver_modes.restore_all()
        self.outputs.close()
        try:
            path.unlink()
        except OSError:
            pass


def read_engine_conf(path=ENGINE_CONF):
    """allowed_users = name name ...  (uids or user names)."""
    uids = set()
    try:
        text = path.read_text()
    except OSError:
        return uids
    import pwd
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if "=" not in line:
            continue
        key, value = (s.strip() for s in line.split("=", 1))
        if key != "allowed_users":
            continue
        for item in value.replace(",", " ").split():
            if item.isdigit():
                uids.add(int(item))
            else:
                try:
                    uids.add(pwd.getpwnam(item).pw_uid)
                except KeyError:
                    log(f"{path}: no such user “{item}”")
    return uids


# ---------------------------------------------------------------- client side

def config_dir():
    """The folder config.txt is in: AUTOSWITCH_CONFIG(_DIR), else this file's."""
    if os.environ.get("AUTOSWITCH_CONFIG"):
        return Path(os.environ["AUTOSWITCH_CONFIG"]).expanduser().parent
    if os.environ.get("AUTOSWITCH_CONFIG_DIR"):
        return Path(os.environ["AUTOSWITCH_CONFIG_DIR"]).expanduser()
    return Path(__file__).resolve().parent


def show_osd(text):
    """Plasma's on-screen display — the volume/brightness popup. It is made
    for rapid changes, where Plasma refuses a burst of notifications as spam.
    False where there is no Plasma, so the caller can fall back."""
    import subprocess
    try:
        return subprocess.run(
            ["gdbus", "call", "--session", "--dest", "org.kde.plasmashell",
             "--object-path", "/org/kde/osdService",
             "--method", "org.kde.osdService.showText", "input-mouse", text],
            capture_output=True, timeout=3).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def watch_dpi(socket_path, devices_file, notify):
    """Print each DPI change the engine reports; with `notify`, also show it
    on screen — Plasma's OSD, else a notification replacing the previous one.
    Reconnects when the engine restarts; runs until killed."""
    import subprocess
    note_id = None
    while True:
        try:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.connect(socket_path or DEFAULT_SOCKET)
            sock.sendall(b'{"command": "watch-dpi"}\n')
            stream = sock.makefile("rb")
            for line in stream:
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if "new" not in msg:
                    continue
                print(f"{msg.get('device')}: DPI {msg.get('old')} -> {msg['new']}", flush=True)
                # Read each time, so the window's on/off switch applies at once.
                if not notify or read_devices_file(devices_file).get(
                        "dpi_notifications", True) is False:
                    continue
                text = f"DPI {msg['new']}"
                if show_osd(text):
                    continue
                cmd = ["notify-send", "-a", "TuxSwitch", "-p", "-t", "1500",
                       "-h", "boolean:transient:true", text, f"{msg.get('old')} → {msg['new']}"]
                if note_id:
                    cmd[1:1] = ["-r", note_id]
                try:
                    out = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
                    # A refused one leaves nothing to replace: start afresh next time.
                    note_id = out.stdout.strip() if out.returncode == 0 else None
                    if out.returncode:
                        print(f"notify-send failed ({out.returncode}): {out.stderr.strip()}",
                              file=sys.stderr, flush=True)
                except (OSError, subprocess.SubprocessError) as exc:
                    print(f"notify-send failed: {exc}", file=sys.stderr, flush=True)
        except OSError:
            pass
        finally:
            try:
                sock.close()
            except (OSError, UnboundLocalError):
                pass
        time.sleep(2)


def preset_dir(explicit=None):
    """Where presets live: beside config.txt, like everything else.

    Same resolution as the GUI and auto-switch.sh: AUTOSWITCH_CONFIG(_DIR), else
    the folder this file is in. settings.conf may name another `preset_dir`.
    """
    if explicit:
        return Path(explicit).expanduser()
    if os.environ.get("AUTOSWITCH_PRESET_DIR"):
        return Path(os.environ["AUTOSWITCH_PRESET_DIR"]).expanduser()
    base = config_dir()
    settings = base / "settings.conf"
    try:
        for line in settings.read_text().splitlines():
            line = line.split("#", 1)[0].strip()
            if line.startswith("preset_dir") and "=" in line:
                return Path(line.split("=", 1)[1].strip().strip('"')).expanduser()
    except OSError:
        pass
    return base / "presets"


def preset_path(directory, device, preset):
    return Path(directory) / device / f"{preset}.json"


def send(msg, socket_path=None):
    path = socket_path or os.environ.get("AUTOSWITCH_ENGINE_SOCKET") or DEFAULT_SOCKET
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(10)
            sock.connect(path)
            sock.sendall((json.dumps(msg) + "\n").encode())
            data = b""
            while not data.endswith(b"\n"):
                chunk = sock.recv(65536)
                if not chunk:
                    break
                data += chunk
    except FileNotFoundError:
        return {"ok": False, "error": f"the engine is not running (no {path})"}
    except OSError as exc:
        return {"ok": False, "error": f"cannot reach the engine at {path}: {exc}"}
    try:
        return json.loads(data or b"{}")
    except ValueError:
        return {"ok": False, "error": "garbled reply from the engine"}


def load_preset(path):
    try:
        return json.loads(Path(path).read_text())
    except OSError as exc:
        raise MacroError(f"cannot read {path}: {exc.strerror}")
    except ValueError as exc:
        raise MacroError(f"{path} is not valid JSON: {exc}")


def mappable_devices():
    """[(name, kinds)] for devices with keys or buttons, from sysfs (no root)."""
    found = {}
    for path in list_event_nodes():
        identity = node_identity(path)
        if not identity:     # also drops virtual devices (Sunshine, Input Remapper)
            continue
        caps = Path("/sys/class/input") / Path(path).name / "device" / "capabilities"
        try:
            key_bits = (caps / "key").read_text().split()
            ev_bits = int((caps / "ev").read_text().strip() or "0", 16)
        except OSError:
            continue
        if not any(int(word, 16) for word in key_bits):
            continue
        bits = 0
        for word in key_bits:          # sysfs prints the highest word first
            bits = (bits << 64) | int(word, 16)
        kinds = found.setdefault(identity[0], set())
        if bits & (1 << 30):                       # KEY_A
            kinds.add("keyboard")
        if bits & (1 << 0x110) and ev_bits & (1 << EV_REL):
            kinds.add("mouse")
        if bits & (1 << 0x130) or bits & (1 << 0x120):   # BTN_SOUTH / BTN_TRIGGER
            kinds.add("gamepad")
        if not kinds:
            kinds.add("buttons")
    return sorted((name, sorted(kinds)) for name, kinds in found.items())


# --------------------------------------------------- Input Remapper import

def remapper_trigger_name(item):
    """Our trigger name for one Input Remapper input, or None. Wheel and tilt
    inputs are EV_REL with a signed analog_threshold for the direction."""
    try:
        ev_type, code = int(item.get("type", 1)), int(item["code"])
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    if ev_type == EV_KEY:
        return code_name(code)
    if ev_type == EV_REL:
        try:
            direction = int(item.get("analog_threshold") or 0)
        except (TypeError, ValueError):
            return None
        trigger = scroll_trigger(code, direction)
        return code_name(trigger) if trigger is not None else None
    return None


def convert_remapper_preset(raw, device):
    """An Input Remapper preset (parsed JSON) in this program's format.

    Returns (data, notes). Mirrored copies of a mapping (one per device node,
    which this program used to write) collapse into one, since the engine binds
    by device name.
    """
    notes = []
    if isinstance(raw, dict):           # Input Remapper 1.x layout
        entries = []
        for key, value in (raw.get("mapping") or {}).items():
            try:
                parts = [int(x) for x in str(key).split(",")]
                ev_type, code = parts[:2]
            except ValueError:
                notes.append(f"unreadable 1.x trigger “{key}” left out")
                continue
            direction = parts[2] if len(parts) > 2 else 0
            entries.append({"input_combination": [{"type": ev_type, "code": code,
                                                   "analog_threshold": direction}],
                            "output_symbol": value[0] if isinstance(value, list) else value})
        raw = entries
    mappings, seen = [], {}
    for entry in raw if isinstance(raw, list) else []:
        combo = entry.get("input_combination") or []
        names = [remapper_trigger_name(i) for i in combo]
        if not combo or None in names:
            notes.append("a non-key trigger (axis/wheel) was left out")
            continue
        output = (entry.get("output_symbol") or "").strip()
        if not output and entry.get("output_code") is not None:
            output = code_name(int(entry["output_code"]))
        if not output:
            # Added but never given an output: Input Remapper skips these, so
            # the key has always worked as normal. Keep it that way, quietly.
            notes.append(f"{'+'.join(names)} had no output (unfinished) and was "
                         "left out — it keeps working as a normal key")
            continue
        key = frozenset(names)
        if key in seen:
            if seen[key]["output"] != output:
                notes.append(f"{'+'.join(names)} had different outputs on "
                             "different nodes; kept the first")
            continue
        mapping = {"trigger": names, "output": output}
        extra = {}
        for ir_key, ours in (("macro_key_sleep_ms", "key_pause_ms"),
                             ("rel_rate", "rel_rate"),
                             ("release_combination_keys", "release_combination_keys")):
            if ir_key in entry:
                extra[ours] = entry[ir_key]
        if extra:
            mapping["settings"] = extra
        seen[key] = mapping
        mappings.append(mapping)
    data = new_preset(device, mappings)
    for index, error in check_preset(data):
        notes.append(f"mapping {index + 1 if index is not None else '?'} "
                     f"will not load: {error}")
    return data, list(dict.fromkeys(notes))


def new_preset(device, mappings=None):
    return {"format": PRESET_FORMAT, "version": PRESET_VERSION,
            "device": device, "mappings": list(mappings or [])}


def write_preset(path, data):
    """Write atomically, so a crash never leaves half a preset."""
    path = Path(path)
    if is_preset(data):
        data = dict(data, format=PRESET_FORMAT)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    tmp.replace(path)


def import_remapper(source, target, force=False, out=print):
    """Copy Input Remapper presets into this program's format. (written, skipped)."""
    written = skipped = 0
    source, target = Path(source), Path(target)
    for device_dir in sorted(p for p in source.iterdir() if p.is_dir()):
        for file in sorted(device_dir.glob("*.json")):
            dest = target / device_dir.name / file.name
            if dest.exists() and not force:
                out(f"  exists, kept: {device_dir.name}/{file.stem}")
                skipped += 1
                continue
            try:
                raw = json.loads(file.read_text() or "[]")
            except (OSError, ValueError) as exc:
                out(f"  unreadable, skipped: {device_dir.name}/{file.stem}: {exc}")
                skipped += 1
                continue
            data, notes = convert_remapper_preset(raw, device_dir.name)
            write_preset(dest, data)
            written += 1
            out(f"  imported: {device_dir.name}/{file.stem} ({len(data['mappings'])} mappings)")
            for note in notes:
                out(f"      note: {note}")
    return written, skipped


def default_remapper_dir():
    config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    for name in ("input-remapper-2", "input-remapper"):
        if (config / name / "presets").is_dir():
            return config / name / "presets"
    return config / "input-remapper-2" / "presets"


# ---------------------------------------------------------------- CLI

def main(argv=None):
    parser = argparse.ArgumentParser(prog="remap-engine.py", description=__doc__.split("\n")[0])
    parser.add_argument("--version", action="version", version=f"TuxSwitch {VERSION}")
    parser.add_argument("--socket", help="engine socket (default %(default)s)",
                        default=os.environ.get("AUTOSWITCH_ENGINE_SOCKET") or DEFAULT_SOCKET)
    parser.add_argument("--preset-dir", help="preset folder (default: presets/ beside config.txt)")
    parser.add_argument("--devices-file",
                        help=f"per-device settings (default: {DEVICES_FILE} beside config.txt)")
    sub = parser.add_subparsers(dest="command", required=True)
    d = sub.add_parser("daemon", help="run the engine (root)")
    d.add_argument("--allow-uid", type=int, action="append", default=[],
                   help="also allow this uid (in addition to engine.conf)")
    d.add_argument("--instance", default="", help="suffix for virtual device names (tests)")
    d.add_argument("--allow-virtual", action="store_true",
                   help="also grab virtual (uinput) devices — for tests only")
    a = sub.add_parser("apply", help="apply a preset to a device")
    a.add_argument("device")
    a.add_argument("preset")
    s = sub.add_parser("stop", help="stop remapping a device")
    s.add_argument("device")
    sub.add_parser("stop-all", help="stop remapping every device")
    p = sub.add_parser("pause", help="release all grabs, e.g. while recording")
    p.add_argument("--seconds", type=float, default=0,
                   help="resume by itself after this long (0 = until resumed)")
    sub.add_parser("resume")
    sub.add_parser("release-all", help="release every key the engine holds")
    sub.add_parser("status")
    sub.add_parser("hello", help="exit 0 when the engine answers")
    c = sub.add_parser("check", help="validate a preset file")
    c.add_argument("file")
    sub.add_parser("devices", help="list input devices that have keys or buttons")
    i = sub.add_parser("import", help="copy Input Remapper presets into this format")
    i.add_argument("--from", dest="source", help="Input Remapper presets folder")
    i.add_argument("--force", action="store_true", help="overwrite presets already imported")
    w = sub.add_parser("watch-dpi", help="print DPI changes as they happen")
    w.add_argument("--notify", action="store_true", help="also show desktop notifications")
    args = parser.parse_args(argv)
    devices_file = Path(args.devices_file).expanduser() if args.devices_file \
        else config_dir() / DEVICES_FILE

    if args.command == "watch-dpi":
        try:
            watch_dpi(args.socket, devices_file, args.notify)
        except KeyboardInterrupt:
            pass
        return 0

    if args.command == "daemon":
        if evdev is None:
            sys.exit("python-evdev is not installed")
        global ALLOW_VIRTUAL
        ALLOW_VIRTUAL = args.allow_virtual
        uids = read_engine_conf() | set(args.allow_uid)
        engine = Engine(args.socket, uids, args.instance)
        asyncio.run(engine.serve())
        return 0

    if args.command == "check":
        try:
            problems = check_preset(load_preset(args.file))
        except MacroError as exc:
            print(exc)
            return 1
        for index, error in problems:
            print(f"mapping {index + 1}: {error}" if index is not None else error)
        return 1 if problems else 0

    if args.command == "devices":
        for name, kinds in mappable_devices():
            print(f"{name}\t{','.join(kinds)}")
        return 0

    if args.command == "import":
        source = Path(args.source).expanduser() if args.source else default_remapper_dir()
        target = preset_dir(args.preset_dir)
        if not source.is_dir():
            print(f"no Input Remapper presets at {source}")
            return 1
        print(f"Importing {source} -> {target}")
        written, skipped = import_remapper(source, target, args.force)
        print(f"{written} preset(s) imported, {skipped} skipped")
        return 0

    if args.command == "apply":
        path = preset_path(preset_dir(args.preset_dir), args.device, args.preset)
        try:
            data = load_preset(path)
        except MacroError as exc:
            print(exc, file=sys.stderr)
            return 1
        reply = send({"command": "apply", "device": args.device,
                      "preset_name": args.preset, "preset": data,
                      "dpi_steps": dpi_steps_of(read_devices_file(devices_file))},
                     args.socket)
    elif args.command == "stop":
        reply = send({"command": "stop", "device": args.device}, args.socket)
    elif args.command == "pause":
        reply = send({"command": "pause", "seconds": args.seconds}, args.socket)
    else:
        reply = send({"command": args.command}, args.socket)

    if not reply.get("ok"):
        print(reply.get("error", "failed"), file=sys.stderr)
        return 1
    if args.command == "status":
        print(json.dumps(reply, indent=2))
    elif args.command == "hello":
        print(reply.get("pid", ""))
    for error in reply.get("errors") or []:
        print(f"warning: {error}", file=sys.stderr)
    if args.command == "apply" and not reply.get("nodes") and not reply.get("waiting"):
        print("warning: no node of that device is plugged in or reports these keys; "
              "it will be picked up when it appears", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
