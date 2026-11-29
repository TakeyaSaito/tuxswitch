#!/usr/bin/env python3
"""TuxSwitch — app-aware macro system. The GUI.

Edits the mapping config (process|device|preset), edits presets and records
macros, and controls the tuxswitch user service. Remapping
itself is done by remap-engine.py, the root system service beside this file.
Run with --help for how the config file is located.
"""

import functools
import grp
import inspect
import json
import os
import pwd
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

from PyQt6.QtCore import (QEventLoop, QObject, QPointF, QProcess, QRectF, QSize, Qt,
                          QTimer, pyqtSignal)
from PyQt6.QtGui import (QBrush, QColor, QFont, QFontMetrics, QIcon, QKeySequence,
                         QLinearGradient, QPainter, QPainterPath, QPen, QShortcut)
from PyQt6.QtWidgets import (
    QAbstractButton, QAbstractItemView, QAbstractSpinBox,
    QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFrame,
    QListWidgetItem, QScrollArea, QSizePolicy, QSpinBox, QStackedWidget, QStyle,
    QStyledItemDelegate,
    QInputDialog,
    QGroupBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
    QListWidget, QMainWindow, QMenu, QMessageBox, QPlainTextEdit, QPushButton,
    QToolButton,
    QSplitter, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget, QWidgetAction,
)

HOME = Path.home()
SCRIPT_DIR = Path(__file__).resolve().parent
APP_NAME = "tuxswitch"   # ids: unit, paths, icon
DISPLAY_NAME = "TuxSwitch"

XDG_CONFIG_HOME = Path(os.environ.get("XDG_CONFIG_HOME") or HOME / ".config")
XDG_DATA_HOME = Path(os.environ.get("XDG_DATA_HOME") or HOME / ".local/share")


def resolve_config_file(explicit=None):
    """Same order as auto-switch.sh, so both halves always agree.

    The default is config.txt *beside the script*, so the whole folder can be
    dropped anywhere and stays self-contained. Whether that file exists yet makes
    no difference — it is where one gets created. An explicit path always wins,
    which is how the installed copy points at $XDG_CONFIG_HOME instead.
    """
    if explicit:
        return Path(explicit).expanduser()
    env = os.environ.get("AUTOSWITCH_CONFIG")
    if env:
        return Path(env).expanduser()
    env_dir = os.environ.get("AUTOSWITCH_CONFIG_DIR")
    if env_dir:
        return Path(env_dir).expanduser() / "config.txt"
    return SCRIPT_DIR / "config.txt"


def config_candidates():
    """Every place a config could be, in resolution order, with its size.

    Several can exist at once — a checkout's own config.txt and the XDG one, say
    — and only the first is used. Showing the others is what stops "my mappings
    vanished" being a mystery.
    """
    seen, out = set(), []
    for path in (os.environ.get("AUTOSWITCH_CONFIG"),
                 (os.environ.get("AUTOSWITCH_CONFIG_DIR") or "") and
                 os.path.join(os.environ["AUTOSWITCH_CONFIG_DIR"], "config.txt"),
                 SCRIPT_DIR / "config.txt",
                 # not used by default any more, but an installed copy keeps its
                 # config here — worth naming if it has mappings in it.
                 XDG_CONFIG_HOME / APP_NAME / "config.txt"):
        if not path:
            continue
        path = Path(path).expanduser()
        if path in seen:
            continue
        seen.add(path)
        count = 0
        if path.is_file():
            try:
                count = sum(1 for line in path.read_text().splitlines()
                            if line.split("#", 1)[0].strip())
            except OSError:
                count = -1
        out.append((path, count))
    return out


def read_settings(config_dir):
    """Parse the optional settings.conf (key=value); never executed."""
    settings = {}
    path = config_dir / "settings.conf"
    if not path.is_file():
        return settings
    try:
        text = path.read_text(errors="replace")
    except OSError:
        return settings
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if "=" in line:
            key, value = line.split("=", 1)
            settings[key.strip()] = value.strip().strip('"')
    return settings


def resolve_preset_dir(config_file, settings):
    """presets/ beside config.txt, like everything else — same order as
    auto-switch.sh and remap-engine.py."""
    env = os.environ.get("AUTOSWITCH_PRESET_DIR") or settings.get("preset_dir")
    if env:
        return Path(env).expanduser()
    return config_file.parent / "presets"


def load_engine():
    """remap-engine.py, imported as a module: the GUI uses its preset format,
    macro checker and client so that all three halves always agree."""
    import importlib.util
    path = SCRIPT_DIR / "remap-engine.py"
    if not path.is_file():
        sys.exit(f"remap-engine.py is missing from {SCRIPT_DIR}")
    spec = importlib.util.spec_from_file_location("remap_engine", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ENGINE = load_engine()


def config_from_argv(argv):
    """--config PATH or --config=PATH, without pulling in argparse."""
    for i, arg in enumerate(argv):
        if arg.startswith("--config="):
            return arg.split("=", 1)[1]
        if arg == "--config" and i + 1 < len(argv):
            return argv[i + 1]
    return None


CONFIG_FILE = resolve_config_file(config_from_argv(sys.argv[1:]))
SETTINGS = read_settings(CONFIG_FILE.parent)
PRESET_DIR = resolve_preset_dir(CONFIG_FILE, SETTINGS)
SERVICE = f"{APP_NAME}.service"
APP_ICON = APP_NAME            # must match Icon= in the .desktop install.sh writes
ENGINE_SERVICE = f"{APP_NAME}-engine.service"  # system service, needs root
DEFAULT_PRESET = "Default"

HEADER = "# process_name_or_unique_fragment | device name | preset name (without .json)\n"
DEFAULT_KEY = "DEFAULT"


# sudo -n failing for want of a password looks different from the command itself
# failing, and only the former is worth escalating to a graphical prompt.
SUDO_NEEDS_PASSWORD_RE = re.compile(
    r"password is required|no askpass|no tty present|a terminal is required|"
    r"may not run|not allowed to execute|is not in the sudoers", re.I)

PRIVILEGED_TIMEOUT_MS = 180_000  # long enough for someone to type a password


def run_command(cmd, timeout_ms=15_000):
    """Run a command, keeping the GUI responsive if one is up. (code, output)."""
    if QApplication.instance() is None:
        try:
            res = subprocess.run(cmd, capture_output=True, text=True,
                                 timeout=timeout_ms / 1000)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return 1, str(exc)
        return res.returncode, (res.stdout + res.stderr).strip()

    # QProcess + a nested event loop, so a polkit prompt doesn't freeze the window.
    proc = QProcess()
    proc.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
    loop = QEventLoop()
    proc.finished.connect(lambda *_: loop.quit())
    timer = QTimer()
    timer.setSingleShot(True)
    timer.timeout.connect(loop.quit)
    proc.start(cmd[0], cmd[1:])
    if not proc.waitForStarted(5000):
        return 1, f"could not run {cmd[0]}"
    timer.start(timeout_ms)
    loop.exec()
    if proc.state() != QProcess.ProcessState.NotRunning:
        proc.kill()
        proc.waitForFinished(2000)
        return 1, f"timed out after {timeout_ms // 1000}s"
    output = bytes(proc.readAll()).decode("utf-8", "replace").strip()
    return proc.exitCode(), output


def run_privileged(args):
    """Run a root command, asking for credentials only when we have to.

    Tries passwordless sudo first (silent when a NOPASSWD rule exists), then
    plain systemctl — systemd asks polkit, which pops the desktop's password
    dialog — and finally pkexec. (code, output, how).
    """
    code, out = run_command(["sudo", "-n"] + args)
    if code == 0:
        return 0, out, "sudo"
    if not SUDO_NEEDS_PASSWORD_RE.search(out or ""):
        return code, out, "sudo"  # sudo worked; the command itself failed

    if args and args[0] == "systemctl":
        code, out = run_command(args, PRIVILEGED_TIMEOUT_MS)
        if code == 0:
            return 0, out, "polkit"

    if shutil.which("pkexec"):
        code2, out2 = run_command(["pkexec"] + args, PRIVILEGED_TIMEOUT_MS)
        if code2 == 0:
            return 0, out2, "pkexec"
        out = out2 or out
        code = code2
    return code or 1, out, "denied"


def passwordless_sudo():
    return run_command(["sudo", "-n", "true"], 5000)[0] == 0


def systemctl(*args, check_output=False, system=False, root=False):
    """Run systemctl. `system` drops --user; `root` escalates privileges (needed
    to change a system unit, but not to query one)."""
    cmd = ["systemctl"] + ([] if system else ["--user"]) + list(args)
    if root:
        code, out, _how = run_privileged(cmd)
        return out if check_output else (code, out)
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"error: {exc}" if check_output else (1, str(exc))
    if check_output:
        return (res.stdout or res.stderr).strip()
    return res.returncode, (res.stdout + res.stderr).strip()


def known_devices():
    if not PRESET_DIR.is_dir():
        return []
    return sorted(p.name for p in PRESET_DIR.iterdir() if p.is_dir())


def mappable_devices():
    """Plugged-in devices with keys or buttons, minus virtual ones (the engine's
    own, Sunshine's, an old Input Remapper's). Read from sysfs, so no access to
    the devices themselves is needed."""
    try:
        return [name for name, _kinds in ENGINE.mappable_devices()]
    except OSError:
        return []


def all_device_names():
    """Devices that have presets, plus anything mappable that's plugged in.

    A brand new device has no preset directory yet, so it would never show up if
    we only looked at the presets folder.
    """
    return sorted(set(mappable_devices()) | set(known_devices()))


def presets_for(device):
    d = PRESET_DIR / device
    if not d.is_dir():
        return []
    return sorted(p.stem for p in d.glob("*.json"))


def preset_exists(device, preset):
    return (PRESET_DIR / device / f"{preset}.json").is_file()


def gui_state_path():
    return Path(os.environ.get("XDG_STATE_HOME") or HOME / ".local/state") \
        / APP_NAME / "gui-state.json"


def load_gui_state():
    try:
        return json.loads(gui_state_path().read_text())
    except (OSError, ValueError):
        return {}


def save_gui_state(updates):
    """Remember small UI choices, like which device was last being edited."""
    state = load_gui_state()
    state.update(updates)
    path = gui_state_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(state, indent=2))
    except OSError:
        pass


# Extensions and engine suffixes that are part of the executable name but not
# of the game's name — "Palworld-Win64-Shipping.exe" is a Palworld preset.
PROCESS_NOISE_RE = re.compile(
    r"(-(Win64|WinGDK|Win32)-Shipping)?"
    r"(\.(exe|x86_64|x86|bin|sh|jar|AppImage|bin\.x86_64))?$", re.I)


def clean_process_name(process):
    """A likely preset name for a process: 'Palworld-Win64-Shipping.exe' -> 'Palworld'."""
    name = (process or "").strip()
    previous = None
    while name and name != previous:          # strip .bin.x86_64 and friends
        previous = name
        name = PROCESS_NOISE_RE.sub("", name).strip()
    return name or (process or "").strip()


def preset_for_process(device, process):
    """Which preset a new mapping for this process should point at.

    Matches an existing preset by name where one fits, otherwise seeds the
    process's own name so the row flags itself until the preset is created —
    the same behaviour as importing from Steam. Picking whatever sorted first
    silently attached games to an unrelated preset.
    """
    presets = presets_for(device)
    if not process:
        return DEFAULT_PRESET if DEFAULT_PRESET in presets else (
            presets[0] if presets else "")
    guess = clean_process_name(process)
    by_norm = {normalize(name): name for name in presets}
    return by_norm.get(normalize(guess), safe_preset_name(guess))


def normalize(text):
    return re.sub(r"[^a-z0-9]", "", text.lower())


def safe_preset_name(name):
    """Presets are stored as <name>.json, so keep it path-safe."""
    return re.sub(r"[/\\:\x00]", "-", name).strip() or "Unnamed"


# ---------------- devices and the engine ----------------


def input_nodes():
    """Every /dev/input/event* node this user can read.

    evdev.list_devices() is not used: it also demands *write* access, which
    reading capabilities and recording never need. A read-only ACL (or a POSIX
    named-user entry, which overrides the input group's rw) made it return
    nothing, and every device then showed as "not connected".
    """
    nodes = sorted(Path("/dev/input").glob("event*"),
                   key=lambda p: int(p.name[5:]) if p.name[5:].isdigit() else 0)
    return [str(p) for p in nodes if os.access(p, os.R_OK)]


def unreadable_input_names():
    """Names of input devices that exist but this user can't open.

    Taken from sysfs, which is world-readable, so a device can be told apart
    from one that really is unplugged.
    """
    names = set()
    for node in Path("/dev/input").glob("event*"):
        if os.access(node, os.R_OK):
            continue
        try:
            names.add((Path("/sys/class/input") / node.name / "device" / "name")
                      .read_text().strip())
        except OSError:
            pass
    return names


# ---------------- device access: groups and OpenRazer ----------------
# install.sh --access-only does the actual work (it knows the distros); the GUI
# only notices what is missing and opens it in a terminal.

RAZER_RULES = ("/etc/udev/rules.d/99-razer.rules", "/usr/lib/udev/rules.d/99-razer.rules",
               "/lib/udev/rules.d/99-razer.rules")


def razer_products():
    """Product names of the Razer USB devices (vendor 1532) plugged in."""
    names = set()
    for vendor in Path("/sys/bus/usb/devices").glob("*/idVendor"):
        try:
            if vendor.read_text().strip() != "1532":
                continue
        except OSError:
            continue
        try:
            names.add((vendor.parent / "product").read_text().strip() or "Razer device")
        except OSError:
            names.add("Razer device")
    return sorted(names)


def openrazer_installed():
    return bool(shutil.which("openrazer-daemon")) or os.access("/usr/bin/openrazer-daemon", os.X_OK)


def openrazer_group():
    """The group OpenRazer's udev rule gives the devices to (plugdev, openrazer…)."""
    for rules in RAZER_RULES:
        try:
            found = re.search(r'GROUP:?="([^"]+)"', Path(rules).read_text())
        except OSError:
            continue
        if found:
            return found.group(1)
    return None


def input_group():
    """The group owning input nodes this user can't read, or None if all are readable."""
    for node in Path("/dev/input").glob("event*"):
        if os.access(node, os.R_OK):
            continue
        try:
            name = grp.getgrgid(node.stat().st_gid).gr_name
        except (OSError, KeyError):
            continue
        if name != "root":
            return name
    return None


def group_state(name):
    """'active' in this session, 'relogin' when added but not yet applied, else 'missing'."""
    try:
        gid = grp.getgrnam(name).gr_gid
    except KeyError:
        return "missing"
    if gid in os.getgroups():
        return "active"
    user = pwd.getpwuid(os.getuid())
    if gid in os.getgrouplist(user.pw_name, user.pw_gid):
        return "relogin"
    return "missing"


def access_report():
    """What still needs setting up for device access."""
    razer = razer_products()
    installed = openrazer_installed()
    groups = {}
    for name in (input_group(), openrazer_group() if installed else None):
        if name:
            groups[name] = group_state(name)
    return {"razer": razer, "offer_openrazer": bool(razer) and not installed,
            "missing": [g for g, st in groups.items() if st == "missing"],
            "relogin": [g for g, st in groups.items() if st == "relogin"]}


def launch_access_setup(*extra):
    """Open install.sh --access-only in a terminal window. False if it can't."""
    script = SCRIPT_DIR / "install.sh"
    if not script.is_file():
        return False
    # Without a terminal on stdout the installer reopens itself in one.
    env = {k: v for k, v in os.environ.items() if k != "AUTOSWITCH_IN_TERMINAL"}
    try:
        subprocess.Popen(["/bin/sh", str(script), "--access-only", *extra], env=env,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        return False
    return True


def devices_file():
    return CONFIG_FILE.parent / ENGINE.DEVICES_FILE


def load_devices():
    return ENGINE.read_devices_file(devices_file())


def save_devices(data):
    path = devices_file()
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    tmp.replace(path)


def dpi_steps_for(device):
    return ENGINE.dpi_steps_of(load_devices()).get(device) or list(ENGINE.DPI_STEPS)


def is_razer_mouse(device):
    """An openrazer-driven mouse, whose DPI TuxSwitch can set."""
    return bool(ENGINE.razer_pointer_dirs(device))


def razer_dpi_buttons(device):
    """(DPI up, DPI down) button codes when this is a mouse whose own DPI
    buttons the engine handles in driver mode, else ()."""
    for path in device_nodes(device):
        ids = Path("/sys/class/input") / Path(path).name / "device" / "id"
        try:
            vendor = int((ids / "vendor").read_text(), 16)
            product = int((ids / "product").read_text(), 16)
        except (OSError, ValueError):
            continue
        if vendor == ENGINE.RAZER_VENDOR and product in ENGINE.RAZER_DPI_BUTTONS:
            return ENGINE.RAZER_DPI_BUTTONS[product]
    return ()


def device_nodes(device_name):
    """Every /dev/input node carrying this device's name, readable or not.

    The engine binds presets by name and grabs whichever of these can report
    the preset's keys, so which node sends a keypress on a given boot no longer
    matters.
    """
    found = []
    for path in sorted(Path("/dev/input").glob("event*"),
                       key=lambda p: int(p.name[5:]) if p.name[5:].isdigit() else 0):
        identity = ENGINE.node_identity(str(path))
        if identity and identity[0] == device_name:
            found.append(str(path))
    return found


def backup_dir():
    return XDG_DATA_HOME / APP_NAME / "preset-backups"


def trash_dir():
    """Deleted presets are moved here rather than unlinked, so a mistaken
    delete is always recoverable."""
    return XDG_DATA_HOME / APP_NAME / "deleted-presets"


def delete_preset(device, preset):
    """Move a preset to the trash folder. (ok, message)."""
    if preset == DEFAULT_PRESET:
        return False, f"refused to delete “{DEFAULT_PRESET}”"
    source = PRESET_DIR / device / f"{preset}.json"
    if not source.is_file():
        return False, f"“{preset}” not found"
    target_dir = trash_dir() / device
    stamp = time.strftime("%Y%m%d-%H%M%S")
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        shutil.move(str(source), str(target_dir / f"{preset}.json.{stamp}"))
    except OSError as exc:
        return False, f"“{preset}”: {exc}"
    return True, f"deleted “{preset}”"


def create_preset_from(device, preset, base=DEFAULT_PRESET):
    """Copy one of the device's presets to a new name. (ok, message)."""
    base = base or DEFAULT_PRESET
    source = PRESET_DIR / device / f"{base}.json"
    target = PRESET_DIR / device / f"{safe_preset_name(preset)}.json"
    if target.exists():
        return False, f"“{preset}” already exists"
    if not source.is_file():
        return False, f"no {base}.json to copy for “{device}”"
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
    except OSError as exc:
        return False, f"“{preset}”: {exc}"
    return True, f"created “{target.stem}” from “{base}”"


def choose_base_preset(parent, device, what):
    """Ask which existing preset a new one should be copied from.

    Returns the chosen name, or None if the user cancelled. Copying Default was
    the old fixed behaviour; it stays the preselected answer, and the question is
    skipped entirely when the device has nothing to choose between.
    """
    presets = presets_for(device)
    if not presets:
        return DEFAULT_PRESET    # nothing to copy; create_preset_from says why
    if len(presets) == 1:
        return presets[0]
    preferred = DEFAULT_PRESET if DEFAULT_PRESET in presets else presets[0]
    name, ok = QInputDialog.getItem(
        parent, "Base the new preset on",
        f"Create {what} by copying which preset of “{device}”?",
        presets, presets.index(preferred), False)
    return name if ok else None


def write_empty_preset(path, device):
    """A valid preset with no mappings yet."""
    ENGINE.write_preset(path, ENGINE.new_preset(device))


def read_preset(path, device):
    """(data, notes) for a preset file; an Input Remapper-format file left over
    from before is converted on the fly (and saved in the new format next time)."""
    raw = json.loads(Path(path).read_text() or "[]")
    if ENGINE.is_preset(raw):
        raw["format"] = ENGINE.PRESET_FORMAT      # older name; saved as the new one
        return raw, []
    data, notes = ENGINE.convert_remapper_preset(raw, device)
    return data, ["converted from Input Remapper's format"] + notes


def engine_send(command, **fields):
    """One request to the engine. Never raises: {"ok": False, "error": …}."""
    try:
        return ENGINE.send(dict(fields, command=command))
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def release_all_keys():
    """Release every key the engine's own devices have down."""
    return bool(engine_send("release-all").get("ok"))


def apply_now(device, preset):
    """Apply a preset straight away. (ok, message)."""
    path = PRESET_DIR / device / f"{preset}.json"
    try:
        data, _notes = read_preset(path, device)
    except (OSError, ValueError) as exc:
        return False, f"could not read “{preset}”: {exc}"
    reply = engine_send("apply", device=device, preset_name=preset, preset=data,
                        dpi_steps=ENGINE.dpi_steps_of(load_devices()))
    if not reply.get("ok"):
        return False, reply.get("error", "apply failed")
    problems = reply.get("errors") or []
    return True, (f"applied “{preset}”" + (f" ({len(problems)} mapping(s) skipped: "
                                           f"{problems[0]})" if problems else ""))


def active_preset(device):
    """The preset the engine has on a device right now, or None."""
    for entry in engine_send("status").get("devices") or []:
        if entry.get("device") == device:
            return entry.get("preset")
    return None


# Clearing a key the compositor still believes is held means the evdev node it
# came from has to go away and come back. USBDEVFS_RESET does not do that: it
# port-resets the device and then re-binds the same drivers to the same
# interfaces, so /dev/input/eventNN survives with its number and capabilities
# unchanged — measured here, and the stuck key survives with it. Unbinding the
# USB device and binding it again does destroy and recreate the interfaces.
USB_REBIND_SCRIPT = (
    "import sys, time\n"
    "d = '/sys/bus/usb/drivers/usb/'\n"
    "try:\n"
    "    open(d + 'unbind', 'w').write(sys.argv[1])\n"
    "    time.sleep(1.0)\n"
    "finally:\n"
    # Always bind back. A device left unbound is gone until it is replugged,
    # which is a far worse outcome than a key that is still stuck.
    "    open(d + 'bind', 'w').write(sys.argv[1])\n")


def usb_sysfs_id_for(device_name):
    """The USB device's sysfs name behind an input device ("1-5.1"), or None.

    Climbs from the device's /sys entry until it reaches the USB device that
    owns it — the event node itself sits several levels below.
    """
    for path in device_nodes(device_name):
        node = Path("/sys/class/input") / Path(path).name / "device"
        try:
            node = node.resolve()
        except OSError:
            continue
        for _ in range(8):
            try:
                if (node / "idVendor").exists():
                    return node.name
            except OSError:
                break
            node = node.parent
    return None


def reset_input_device(device_name):
    """Make a device disconnect and come back, clearing any key stuck down.

    A key whose release never arrived (a remapper torn down mid-press, a crash)
    stays down in the compositor for the whole session — every app, with and
    without Shift. Key state is tracked per device, so a synthetic device
    cannot release it on the real one's behalf; only the device itself can, and
    re-enumerating it is what makes the compositor drop the state.
    """
    usb_id = usb_sysfs_id_for(device_name)
    if usb_id is None:
        return False, f"“{device_name}” is not on USB, or has gone away"
    code, out, how = run_privileged(
        [sys.executable or "python3", "-c", USB_REBIND_SCRIPT, usb_id])
    if code == 0:
        return True, f"re-enumerated “{device_name}”"
    if how == "denied":
        return False, f"“{device_name}”: authorization declined"
    return False, (f"“{device_name}”: "
                   f"{(out or '').strip().splitlines()[-1] if out else 'reset failed'}")


def reload_switcher():
    """Restart the switcher so it re-reads config.txt and re-applies presets.

    Presets themselves need nothing restarted — the switcher reads the file
    each time it applies one — but the switcher only re-reads config.txt every
    minute, and remembers what it last applied.
    """
    if systemctl("is-active", SERVICE, check_output=True) != "active":
        return "auto-switch is stopped — nothing re-applied"
    code, out = systemctl("restart", SERVICE)
    return "auto-switch restarted" if code == 0 else f"auto-switch restart failed: {out}"


# ---------------- Steam library scanning ----------------

STEAM_ROOTS = [HOME / ".steam/steam", HOME / ".local/share/Steam", HOME / ".steam/root"]

# Runtimes and utilities that aren't games.
TOOL_RE = re.compile(r"^(proton|steam linux runtime|steamworks|steamvr|steam controller|"
                     r"wallpaper engine|lossless scaling)|uploader$", re.I)
# Directories that only ever hold engine helpers or redistributables. Skipping
# "engine" is what keeps CrashReportClient/EpicWebHelper out of UE results.
SKIP_DIRS = {"engine", "redist", "redistributable", "_commonredist", "commonredist",
             "directx", "vcredist", "dotnet", "easyanticheat", "eac", "battleye",
             "installers", "support", "tools", "dxsetup", "__installer"}
JUNK_RE = re.compile(r"crashreport|crashhandler|crashpad|epicwebhelper|easyanticheat|"
                     r"battleye|unins|setup|vc_redist|dxsetup|dotnet|touchup|helper|"
                     r"server|benchmark|editor|-cmd|selector|launcher|familyshare|"
                     r"restarter", re.I)
SHIPPING_RE = re.compile(r"-(Win64|WinGDK|Win32)-Shipping\.exe$", re.I)
NATIVE_RE = re.compile(r"\.(x86_64|x86|sh)$")
# Native launchers are often tiny shims (Oxygen Not Included's is 4 KB next to a
# 12 MB Restarter), so this only filters out obvious data files.
MIN_NATIVE_SIZE = 2048


def steam_libraries():
    """Every Steam library path, from libraryfolders.vdf in each Steam root."""
    libs, out, seen = [], [], set()
    for root in STEAM_ROOTS:
        vdf = root / "steamapps" / "libraryfolders.vdf"
        if not vdf.is_file():
            continue
        try:
            text = vdf.read_text(errors="replace")
        except OSError:
            continue
        libs += [Path(m.group(1)) for m in re.finditer(r'"path"\s*"([^"]+)"', text)]
    for lib in libs:
        try:
            real = lib.resolve()
        except OSError:
            continue
        if real not in seen and (real / "steamapps").is_dir():
            seen.add(real)
            out.append(real)
    return out


def steam_apps():
    """Installed games as (appid, name, install_path), games only, sorted by name."""
    found = []
    for lib in steam_libraries():
        for acf in (lib / "steamapps").glob("appmanifest_*.acf"):
            try:
                text = acf.read_text(errors="replace")
            except OSError:
                continue

            def field(key):
                m = re.search(rf'"{key}"\s*"([^"]*)"', text)
                return m.group(1) if m else ""

            name, installdir = field("name"), field("installdir")
            if not name or not installdir or TOOL_RE.search(name):
                continue
            path = lib / "steamapps" / "common" / installdir
            if path.is_dir():
                found.append((field("appid"), name, path))
    return sorted(found, key=lambda a: a[1].lower())


def executable_candidates(root, max_depth=5):
    """Rank launchable binaries under a game dir; best first.

    Unreal games ship a stub <Game>.exe in the install root that only bounces to
    the real binary in <Game>/Binaries/Win64/<Game>-Win64-Shipping.exe, and it is
    the latter that shows up in the process list — so shipping binaries outrank
    everything else.
    """
    out = []
    root_str = str(root)
    for dirpath, dirnames, filenames in os.walk(root):
        depth = dirpath[len(root_str):].count(os.sep)
        if depth >= max_depth:
            dirnames[:] = []
        dirnames[:] = [d for d in dirnames
                       if d.lower() not in SKIP_DIRS and not d.lower().endswith("_data")]
        for filename in filenames:
            full = Path(dirpath) / filename
            windows = filename.lower().endswith(".exe")
            extensionless = "." not in filename and depth == 0
            native = bool(NATIVE_RE.search(filename)) or extensionless
            if not (windows or native):
                continue
            try:
                stat = full.stat()
            except OSError:
                continue
            if not full.is_file():
                continue
            if extensionless and (stat.st_size < MIN_NATIVE_SIZE
                                  or not os.access(full, os.X_OK)):
                continue

            score, kind = 0.0, "executable"
            if SHIPPING_RE.search(filename) and "binaries" in dirpath.lower():
                score += 100
                kind = "Unreal shipping binary"
            elif native and depth == 0:
                score += 40
                kind = "native Linux binary"
            elif windows and depth == 0:
                kind = "Windows .exe (install root)"
            # Outweighs the size bonus: the binary named after the game beats a
            # bigger helper sitting beside it.
            if normalize(full.stem) == normalize(root.name):
                score += 60
            if JUNK_RE.search(filename):
                score -= 80
                kind = "helper / tool — probably not the game"
            score += min(stat.st_size / 1e9, 5)
            out.append((score, filename, str(full), kind))
    out.sort(key=lambda c: -c[0])
    return out[:8]


class ProcessPicker(QDialog):
    """Pick a currently running process to use as a match fragment."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Pick a running process")
        self.resize(640, 520)
        self.choice = None

        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(
            "Select a running process. The name is matched with <tt>pgrep -fi</tt>, "
            "so a unique fragment is enough."))

        self.filter = QLineEdit(placeholderText="Filter…")
        layout.addWidget(self.filter)

        self.list = QListWidget()
        layout.addWidget(self.list, 1)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        refresh = buttons.addButton("Refresh", QDialogButtonBox.ButtonRole.ActionRole)
        layout.addWidget(buttons)

        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        refresh.clicked.connect(self.reload)
        self.filter.textChanged.connect(self.apply_filter)
        self.list.itemDoubleClicked.connect(lambda _: self.accept())

        self.reload()

    def reload(self):
        self.list.clear()
        try:
            out = subprocess.run(["ps", "-eo", "comm="], capture_output=True,
                                 text=True, timeout=10).stdout
        except (OSError, subprocess.TimeoutExpired):
            out = ""
        names = sorted({n.strip() for n in out.splitlines() if n.strip()},
                       key=str.lower)
        self.list.addItems(names)
        self.apply_filter(self.filter.text())

    def apply_filter(self, text):
        text = text.lower()
        for i in range(self.list.count()):
            item = self.list.item(i)
            item.setHidden(text not in item.text().lower())

    def accept(self):
        item = self.list.currentItem()
        if item and not item.isHidden():
            self.choice = item.text()
        super().accept()


# ---------------- preset editing ----------------
#
# Presets are plain JSON in remap-engine.py's format, and the editor checks
# them with the engine's own parser, so what it calls valid is exactly what the
# engine will run.


def guard(method):
    """Keep an exception inside a Qt slot from aborting the process.

    PyQt6 calls abort() when an exception escapes a slot, which would take the
    whole GUI down over something as small as an unexpected field type.

    Extra positional arguments are dropped to match the wrapped method. PyQt
    inspects a slot's signature and passes as many arguments as it will accept —
    clicked() offers a `checked` bool — so a naive *args wrapper would forward an
    argument the real method never had.
    """
    accepted = len([
        p for p in inspect.signature(method).parameters.values()
        if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)])

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        args = args[:max(0, accepted - 1)]  # -1 for self
        try:
            return method(self, *args, **kwargs)
        except Exception as exc:
            label = getattr(self, "error_label", None)
            if label is not None:
                label.setText(f"<span style='color:#d13438'>⚠ {method.__name__}: "
                              f"{exc}</span>")
            else:
                print(f"[autoswitch-gui] {method.__name__}: {exc}", file=sys.stderr)
    return wrapper


class InputKey:
    """One key of a trigger; .type/.code like an evdev event."""
    __slots__ = ("type", "code")

    def __init__(self, code, ev_type=1):
        self.type, self.code = ev_type, code


class EditMapping:
    """A mapping being edited: a trigger (keys held together) and an output.

    Anything else stored on the mapping (per-mapping settings, a name) is kept
    in `extra` and written back untouched.
    """

    def __init__(self, trigger=None, output=None, extra=None):
        self.input_combination = [InputKey(c) for c in (trigger or [])]
        self.output_symbol = output
        self.extra = dict(extra or {})

    @classmethod
    def from_data(cls, entry):
        codes = ENGINE.trigger_codes(entry.get("trigger"))
        extra = {k: v for k, v in entry.items() if k not in ("trigger", "output")}
        return cls(codes, entry.get("output"), extra)

    def to_data(self):
        return dict(self.extra, trigger=[key_name(k.code) for k in self.input_combination],
                    output=(self.output_symbol or "").strip())

    def has_input_defined(self):
        return bool(self.input_combination)

    def problem(self):
        """Why the engine would refuse this mapping, or ''."""
        if not self.input_combination:
            return "no input key"
        if not (self.output_symbol or "").strip():
            return "no output"
        try:
            ENGINE.compile_output(self.output_symbol)
        except ENGINE.MacroError as exc:
            return str(exc)
        return ""

    def is_valid(self):
        return not self.problem()


def event_label(ev_type, code):
    """Name a code within its own event type — REL_X, ABS_Y, KEY_A…

    Codes are only unique per type: code 0 is KEY_RESERVED, REL_X or ABS_X
    depending on the event type it arrived with.
    """
    try:
        import evdev
    except ImportError:
        return f"type {ev_type} code {code}"
    name = evdev.ecodes.bytype.get(ev_type, {}).get(code)
    if isinstance(name, (list, tuple)):
        name = name[0]
    return name or f"type {ev_type} code {code}"


def key_name(code):
    if code in ENGINE.SCROLL_CODES:
        return ENGINE.code_name(code)
    try:
        import evdev
        name = evdev.ecodes.bytype.get(evdev.ecodes.EV_KEY, {}).get(code)
    except ImportError:
        return str(code)
    if isinstance(name, (list, tuple)):
        name = name[0]
    return name or str(code)


def scroll_press(event):
    """The wheel/tilt trigger code a scroll event stands for, or None. Only
    the low-res half of a notch counts, so each notch is seen once."""
    if event.type != 2 or event.code in ENGINE.HI_RES_OF:
        return None
    return ENGINE.scroll_trigger(event.code, event.value)


class Recorder(QDialog):
    """Capture a keypress from real hardware instead of typing its name.

    Two modes. "input" listens to the preset's own device — which means pausing
    the engine first, because it holds an exclusive grab on it while
    remapping. "output" listens to everything else, so you can press the key you
    want produced.
    """

    def __init__(self, paths, title, prompt, combination=False, parent=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(460, 210)
        self.result_keys = []       # [(type, code, origin_hash)]
        self._devices = []
        self._pressed = {}
        self._combination = combination

        layout = QVBoxLayout(self)
        self.label = QLabel(prompt)
        self.label.setWordWrap(True)
        layout.addWidget(self.label)
        self.captured = QLabel("<i>waiting…</i>")
        font = QFont("monospace"); font.setPointSize(font.pointSize() + 2)
        self.captured.setFont(font)
        layout.addWidget(self.captured)
        self.countdown = QLabel()
        layout.addWidget(self.countdown)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self._open_devices(paths)

        # Hard stop: never leave the keyboard grabbed if something goes wrong.
        self._remaining = 20
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(1000)
        self._tick()

    def _open_devices(self, paths):
        try:
            import evdev
        except ImportError:
            self.label.setText("python-evdev is not installed — cannot record.")
            return
        from PyQt6.QtCore import QSocketNotifier

        # The daemon may not have let go the instant we asked it to, so nodes that
        # refuse are retried — but in rounds against one shared deadline, not one
        # wait per node. A node that is permanently held by something else would
        # otherwise put seconds between pressing Record and recording starting.
        pending = list(paths)
        deadline = time.monotonic() + 1.0
        while True:
            still = []
            for path in pending:
                device = None
                try:
                    device = evdev.InputDevice(path)
                    device.grab()
                except OSError:
                    if device is not None:
                        device.close()
                    still.append(path)
                    continue
                notifier = QSocketNotifier(device.fd, QSocketNotifier.Type.Read, self)
                notifier.activated.connect(lambda _s, d=device: self._read(d))
                self._devices.append((device, notifier))
            pending = still
            if not pending or time.monotonic() >= deadline:
                break
            time.sleep(0.05)
            QApplication.processEvents()
        failed = pending

        if not self._devices:
            self.label.setText(
                "<b>Could not get exclusive access to the device.</b><br><br>"
                "Something else is holding it — usually Input Remapper's service "
                "still running (sudo systemctl disable --now input-remapper), or "
                "a game with exclusive access. Close it and try again.")
        elif failed:
            # Partial access is the dangerous case: the dialog looks fine but the
            # node carrying the keypresses may be the one we missed.
            self.label.setText(
                self.label.text()
                + f"<br><br><span style='color:#c07000'>Note: {len(failed)} of "
                f"{len(paths)} device nodes could not be captured. If nothing is "
                "detected, close whatever else is holding the device and "
                "retry.</span>")

    def _read(self, device):
        import evdev
        from hashlib import md5
        try:
            events = list(device.read())
        except OSError:
            return
        digest = md5((str(device.capabilities(absinfo=False))
                      + device.name).encode()).hexdigest().lower()
        for event in events:
            scroll = scroll_press(event)
            if scroll is not None:
                # No release follows a wheel notch or a tilt: it counts as
                # pressed, and ends the capture unless a key is still held.
                if (1, scroll) not in self._pressed:
                    self._pressed[(1, scroll)] = digest
                    self._refresh()
                QTimer.singleShot(400, self._finish_unless_held)
                continue
            if event.type != evdev.ecodes.EV_KEY:
                continue
            if event.value == 1:      # key down
                self._pressed[(event.type, event.code)] = digest
                self._refresh()
                if not self._combination:
                    QTimer.singleShot(120, self._finish)
            elif event.value == 0 and self._combination and self._pressed:
                # Combination is complete once the user lets go.
                QTimer.singleShot(120, self._finish)

    def _refresh(self):
        names = " + ".join(key_name(code) for _t, code in self._pressed)
        self.captured.setText(names or "<i>waiting…</i>")

    def _finish_unless_held(self):
        held = any(dev.active_keys() for dev, _n in self._devices)
        if not (self._combination and held):
            self._finish()

    def _finish(self):
        if not self._pressed:
            return
        self.result_keys = [(t, c, h) for (t, c), h in self._pressed.items()]
        self.accept()

    def _tick(self):
        self.countdown.setText(
            f"<i>cancels automatically in {self._remaining}s</i>")
        self._remaining -= 1
        if self._remaining < 0:
            self.reject()

    def closeEvent(self, event):
        self._timer.stop()
        for device, notifier in self._devices:
            notifier.setEnabled(False)
            try:
                device.ungrab()
            except OSError:
                pass
            device.close()
        self._devices = []
        super().closeEvent(event)

    def reject(self):
        self.close()
        super().reject()

    def accept(self):
        self.close()
        super().accept()


def uses_left_click_input(mapping):
    """Does this mapping consume the left mouse button?"""
    try:
        import evdev
        combination = mapping.input_combination
    except Exception:
        return False
    return any(config.type == evdev.ecodes.EV_KEY
               and config.code == evdev.ecodes.BTN_LEFT
               for config in combination)


def produces_left_click(mapping):
    """Does this mapping give left click back? The engine always sends BTN_LEFT
    from its virtual mouse, so mentioning it is enough."""
    return bool(re.search(r"\bbtn_left\b", (mapping.output_symbol or "").lower()))


def disables_left_click(mappings):
    """True when a preset swallows left click without handing it back.

    Losing left click makes a desktop very hard to recover — you can't click the
    window you'd need to undo it — so this is worth blocking on. A mapping
    that remaps left click *to* left click, or another that re-emits it, is fine.
    """
    valid = [m for m in mappings if m.is_valid()]
    if not any(uses_left_click_input(m) for m in valid):
        return False
    return not any(produces_left_click(m) for m in valid)


TRAILING_WAIT_RE = re.compile(r"\.(?:wait|w)\((\d+)\)\s*$")


def split_trailing_wait(text):
    """(macro without its trailing wait, that wait in ms or None)."""
    match = TRAILING_WAIT_RE.search(text or "")
    return (text[:match.start()], int(match.group(1))) if match else (text, None)


# The ways the output can loop. hold(...) runs while the trigger key is down;
# toggle(...) starts on one press and stops on the next, so the key doesn't have
# to be held. turbo is not a wrapper of its own but a pattern built from hold():
# `X.wait(initial).hold(X.wait(rate))` fires once, and if the key is still down
# after the initial delay, keeps firing at the rate — hold() checks the key
# before each pass, so a quick tap fires exactly once. Order matters only for
# the combo box.
LOOP_MODES = ("hold", "toggle", "turbo")
WRAPPER_MODES = ("hold", "toggle")


# key(X) and hold_keys(A, B) as whole steps. The lookbehind keeps key( from
# matching inside hold_keys( or key_down(.
WHOLE_PRESS_RE = re.compile(r"(?<!\w)(key|hold_keys)\(([^()]*)\)")
# key_down(A).key_down(B).wait(H).key_up(B).key_up(A) — a split press or chord.
SPLIT_PRESS_RE = re.compile(
    r"((?:key_down\([^()]*\)\.)+)(?:wait|w)\((\d+)\)((?:\.key_up\([^()]*\))+)")
STEP_ARG_RE = re.compile(r"key_(?:down|up)\(([^()]*)\)")


def split_presses(text, held_ms):
    """Turn every key(X) into key_down(X).wait(held).key_up(X).

    Some games miss a key() press because its down and up land in the same
    frame; holding it for a set time fixes that. Chords get the same treatment,
    released in reverse order.
    """
    def expand(match):
        keys = [k.strip() for k in match.group(2).split(",") if k.strip()]
        if not keys:
            return match.group(0)
        downs = "".join(f"key_down({k})." for k in keys)
        ups = "".join(f".key_up({k})" for k in reversed(keys))
        return f"{downs}wait({held_ms}){ups}"
    return WHOLE_PRESS_RE.sub(expand, text)


def _split_groups(text):
    """(match, keys, held ms) for each split press whose ups mirror its downs."""
    for match in SPLIT_PRESS_RE.finditer(text):
        downs = [k.strip() for k in STEP_ARG_RE.findall(match.group(1))]
        ups = [k.strip() for k in STEP_ARG_RE.findall(match.group(3))]
        if ups == downs[::-1]:
            yield match, downs, int(match.group(2))


def join_presses(text, held_ms):
    """Undo split_presses for the presses held exactly `held_ms`."""
    out, last = [], 0
    for match, keys, held in _split_groups(text):
        if held != held_ms:
            continue
        out.append(text[last:match.start()])
        out.append(f"key({keys[0]})" if len(keys) == 1
                   else "hold_keys(" + ", ".join(keys) + ")")
        last = match.end()
    return "".join(out) + text[last:]


def split_press_ms(text):
    """The held time when every press in `text` is a split one, else None.

    Only an output made entirely of split presses with one shared held time
    counts, so a recorded macro with real, varying hold times is left alone.
    """
    helds = {held for _m, _k, held in _split_groups(text or "")}
    if len(helds) != 1:
        return None
    held = helds.pop()
    rest = join_presses(text, held)
    if "key_down(" in rest or "key_up(" in rest:
        return None
    return held


def build_output(base, mode, delay_ms=None, initial_ms=None, press_ms=None):
    """Assemble the output symbol from its parts.

    `mode` is one of LOOP_MODES, or None for no looping. A wait at the end of
    the loop body is what stops it repeating as fast as the CPU allows.
    `initial_ms` is turbo's pause between the first press and the repeats.
    `press_ms` splits each key press into key_down/key_up held that long.
    """
    base = (base or "").strip()
    if not base:
        return ""
    if mode not in LOOP_MODES:
        if not press_ms:
            return base
        return split_presses(base if "(" in base else f"key({base})", press_ms)
    # Any trailing wait is the loop delay's, so drop it before adding the
    # current one — otherwise editing a macro stacks a second wait each pass.
    base, _existing = split_trailing_wait(base)
    inner = base if "(" in base else f"key({base})"
    if press_ms:
        inner = split_presses(inner, press_ms)
    body = f"{inner}.wait({delay_ms})" if delay_ms else inner
    if mode == "turbo":
        first = f"{inner}.wait({initial_ms})" if initial_ms else inner
        return f"{first}.hold({body})"
    return f"{mode}({body})"


def split_turbo(text):
    """(repeated body with its wait, initial delay in ms or None) for a turbo
    output, or None when `text` isn't one.

    Turbo is `X.wait(N).hold(X.wait(M))`: a trailing .hold(...) at the top level
    whose body, minus its wait, is exactly what runs before it.
    """
    text = (text or "").strip()
    if not text.endswith(")"):
        return None
    for match in re.finditer(r"\.hold\(", text):
        start = match.start()
        if text[:start].count("(") != text[:start].count(")"):
            continue  # nested inside something else
        depth = 0
        for index in range(match.end() - 1, len(text)):
            if text[index] == "(":
                depth += 1
            elif text[index] == ")":
                depth -= 1
                if depth == 0:
                    break
        if index != len(text) - 1:
            continue  # this hold() is followed by more steps
        first, initial = split_trailing_wait(text[:start])
        body = text[match.end():-1].strip()
        if first.strip() and first.strip() == split_trailing_wait(body)[0].strip():
            return body, initial
    return None


def loop_mode_of(text):
    """'hold', 'toggle', 'turbo' or None — how the whole expression loops.

    Only a wrapper whose opening bracket closes at the very end counts, so
    `hold(a).key(b)` is not treated as a loop.
    """
    text = (text or "").strip()
    if split_turbo(text):
        return "turbo"
    for mode in WRAPPER_MODES:
        # hold_keys(...) is a different function; the "(" in the prefix excludes it.
        if not text.startswith(f"{mode}(") or not text.endswith(")"):
            continue
        depth = 0
        for index, char in enumerate(text):
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
                if depth == 0:
                    if index == len(text) - 1:
                        return mode
                    break  # closes early, so it only wraps part of the macro
    return None


def is_looped(text):
    """True when the output is a hold(...), toggle(...) or turbo loop."""
    return loop_mode_of(text) is not None


def unwrap_loop(text):
    """Strip an enclosing hold(...)/toggle(...), leaving the loop body.

    For turbo that is the repeated part, which carries the fire-rate wait.
    """
    text = (text or "").strip()
    mode = loop_mode_of(text)
    if mode == "turbo":
        return split_turbo(text)[0]
    return text[len(mode) + 1:-1].strip() if mode else text


def turbo_initial_delay(text):
    """Turbo's initial delay in ms, or None (also for any other output)."""
    turbo = split_turbo(text)
    return turbo[1] if turbo else None


MACRO_STEP_RE = re.compile(r"(key_down|key_up|key|wait|hold_keys|event)\(([^)]*)\)")


# A wheel notch has to be written twice, low-res and high-res.
HI_RES_PARTNER = {"REL_WHEEL": "REL_WHEEL_HI_RES",
                  "REL_HWHEEL": "REL_HWHEEL_HI_RES"}
HI_RES_CODES = {v: k for k, v in HI_RES_PARTNER.items()}


def scroll_direction(step):
    """'up', 'down x3'… for a recorded wheel step."""
    value = step["value"]
    if step["scroll"] == "REL_HWHEEL":
        word = "right" if value > 0 else "left"
    else:
        word = "up" if value > 0 else "down"
    return word if abs(value) == 1 else f"{word} x{abs(value)}"


def step_text(step):
    """One recorded step as macro text."""
    if "wait" in step:
        return f"wait({step['wait']})"
    if "down" in step:
        return f"key_down({step['down']})"
    if "up" in step:
        return f"key_up({step['up']})"
    if "scroll" in step:
        # Both halves, as the engine's own wheel() does. The virtual
        # mouse advertises hi-res support, and libinput ignores plain REL_WHEEL
        # on any device that does — so the low-res event alone scrolls nothing.
        # 120 hi-res units is one notch (kernel EV_REL documentation).
        hires = HI_RES_PARTNER[step["scroll"]]
        return (f"event(EV_REL, {step['scroll']}, {step['value']})"
                f".event(EV_REL, {hires}, {step['value'] * 120})")
    if len(step["keys"]) == 1:
        return f"key({step['keys'][0]})"
    return "hold_keys(" + ", ".join(step["keys"]) + ")"


# A wheel notch written without its hi-res half, which scrolls nothing.
LONE_WHEEL_RE = re.compile(
    r"event\(\s*EV_REL\s*,\s*(REL_H?WHEEL)\s*,\s*(-?\d+)\s*\)"
    r"(?!\s*\.\s*event\(\s*EV_REL\s*,\s*REL_H?WHEEL_HI_RES)")


def upgrade_wheel_events(text):
    """Add the hi-res half to wheel notches that were recorded without it.

    Macros recorded before this was understood contain only
    event(EV_REL, REL_WHEEL, n). libinput ignores the low-res event on any
    device advertising hi-res support — which the virtual mouse does — so those
    macros scroll nothing at all. Repairing them on load is strictly a fix.
    """
    return LONE_WHEEL_RE.sub(
        lambda mm: (f"event(EV_REL, {mm.group(1)}, {mm.group(2)})"
                    f".event(EV_REL, {HI_RES_PARTNER[mm.group(1)]}, "
                    f"{int(mm.group(2)) * 120})"),
        text or "")


def parse_macro_steps(text):
    """Turn macro text back into editable steps, or None if we can't be sure.

    Only round-trips what this recorder produces. Anything more elaborate is
    returned as None so the existing macro is left alone rather than mangled.
    """
    text = upgrade_wheel_events((text or "").strip()).strip()
    if not text:
        return []
    if re.fullmatch(r"[A-Za-z0-9_]+", text):      # a bare symbol like KEY_M
        return [{"keys": [text]}]

    steps = []
    for name, args in MACRO_STEP_RE.findall(text):
        args = args.strip()
        if name == "wait":
            if not args.isdigit():
                return None
            steps.append({"wait": int(args)})
        elif name == "event":
            # Only wheel notches — anything else built with event() is beyond
            # what this recorder can show.
            parts = [a.strip() for a in args.split(",")]
            if len(parts) != 3 or parts[0] != "EV_REL":
                return None
            try:
                value = int(parts[2])
            except ValueError:
                return None
            if parts[1] in HI_RES_CODES:
                # The high-res half of the notch before it: already represented
                # by that step, so it is folded in rather than listed again.
                previous = steps[-1] if steps else None
                if not previous or previous.get("scroll") != HI_RES_CODES[parts[1]] \
                        or previous["value"] * 120 != value:
                    return None
            elif parts[1] in HI_RES_PARTNER:
                steps.append({"scroll": parts[1], "value": value})
            else:
                return None
        elif name in ("key_down", "key_up"):
            # A press or release on its own, from the separate press/release
            # recording mode.
            if not re.fullmatch(r"[A-Za-z0-9_]+", args):
                return None
            steps.append({"down" if name == "key_down" else "up": args})
        else:
            keys = [k.strip() for k in args.split(",") if k.strip()]
            if not keys or (name == "key" and len(keys) != 1):
                return None
            steps.append({"keys": keys})

    # Only trust the parse if it reproduces the original exactly.
    rebuilt = ".".join(step_text(s) for s in steps)
    normalise = lambda t: re.sub(r"\s+", "", t)
    return steps if steps and normalise(rebuilt) == normalise(text) else None


class MacroRecorder(QDialog):
    """Record a whole sequence — keys, chords and the pauses between them.

    Produces macro text: key(KEY_A).wait(250).hold_keys(KEY_B, KEY_C)
    """

    MIN_WAIT_MS = 40      # shorter gaps than this are just human imprecision
    MAX_WAIT_MS = 10_000
    # BTN_LEFT..BTN_TASK — the pointer buttons that also drive the UI.
    MOUSE_BUTTONS = set(range(0x110, 0x118))
    # Wheel axes worth recording. The _HI_RES twins are deliberately absent:
    # they fire alongside these for the same notch and would double every step.
    WHEEL_CODES = {0x08: "REL_WHEEL", 0x06: "REL_HWHEEL"}

    def __init__(self, paths, parent=None, excluded="", initial="", single=False):
        super().__init__(parent)
        # single=True captures one key or chord and closes — the common case,
        # without making the user drive the whole macro screen for it.
        self.single = single
        self.setWindowTitle("Record a key" if single else "Record macro")
        self.paths = list(paths)
        self.steps = []            # {"keys": [names]} or {"wait": ms}
        self._devices = []
        self._held = {}            # code -> name, currently down
        self._chord = []           # names accumulated for the chord in progress
        self._chord_started = None # when that chord began, for measuring the gap
        self._last_release = None
        self._last_event_at = None  # previous press *or* release, for separate mode
        self._ui_click_at = 0.0   # when a click last landed on this dialog
        self._button_click_pending = False   # a button of this dialog was clicked

        # Carry the existing macro in so recording appends to it instead of
        # starting from scratch. Start paused when there is something to keep.
        # Opens idle: nothing is captured until Start recording is pressed.
        self.recording = False
        self.unparsed = ""
        existing = parse_macro_steps(initial)
        if existing:
            self.steps = existing
        elif initial.strip():
            self.unparsed = initial.strip()

        layout = QVBoxLayout(self)
        intro = QLabel(
            "Press the key you want this mapping to produce — or several together "
            "for a chord. It is captured as soon as you let go.<br><br>"
            "<i>Your keyboard keeps working normally, so avoid pressing "
            "shortcuts.</i>"
            if single else
            "Press the keys you want this mapping to produce — one after another, "
            "or several together for a chord. The pauses between them are recorded "
            "too.<br><br>Press <b>Stop</b> when you're done, then trim or retime any "
            "step before accepting.<br><br>"
            "<i>Your keyboard keeps working normally while recording, so avoid "
            "pressing shortcuts.</i>")
        intro.setWordWrap(True)
        layout.addWidget(intro)

        if excluded:
            note = QLabel(
                f"<span style='color:#c07000'>Note: keys and clicks from "
                f"<b>{excluded}</b> are not recorded here — that's the device being "
                "remapped. Use another keyboard or mouse.</span>")
            note.setWordWrap(True)
            layout.addWidget(note)

        if self.unparsed:
            warn = QLabel(
                "<span style='color:#c07000'>The current output "
                f"<tt>{self.unparsed}</tt> uses macro features this recorder "
                "can't represent, so it isn't loaded below. Recording something "
                "new will replace it; cancel to keep it.</span>")
            warn.setWordWrap(True)
            layout.addWidget(warn)

        self.status = QLabel("<b style='color:#d13438'>● recording</b>")
        layout.addWidget(self.status)


        self.list = QListWidget()
        self.list.setMinimumHeight(150)
        self.list.setToolTip("Select a step and press Delete to remove it")
        layout.addWidget(self.list, 1)

        # Only bites while stopped: during recording the event filter swallows
        # keys, so pressing Delete records it as a step instead.
        delete = QShortcut(QKeySequence.StandardKey.Delete, self.list)
        delete.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        delete.activated.connect(self.delete_step)

        edit_row = QHBoxLayout()
        self.stop_button = QPushButton("Stop")
        self.stop_button.clicked.connect(self.toggle_recording)
        edit_row.addWidget(self.stop_button)
        delete = QPushButton("Delete step")
        delete.setToolTip("Remove the selected step  (Delete)")
        delete.clicked.connect(self.delete_step)
        edit_row.addWidget(delete)
        wait_label = QLabel("Wait (ms):")
        edit_row.addWidget(wait_label)
        self.wait_field = QLineEdit()
        self.wait_field.setPlaceholderText("select a wait step")
        self.wait_field.editingFinished.connect(self.retime_step)
        edit_row.addWidget(self.wait_field)
        layout.addLayout(edit_row)

        delay_row = QHBoxLayout()
        self.fixed_delay_check = QCheckBox("Use a fixed delay between steps:")
        self.fixed_delay_check.setToolTip(
            "Insert the same pause between every step instead of recording how "
            "long you actually took.")
        delay_row.addWidget(self.fixed_delay_check)
        self.fixed_delay_field = QLineEdit("100")
        self.fixed_delay_field.setFixedWidth(70)
        self.fixed_delay_field.setToolTip("Milliseconds")
        delay_row.addWidget(self.fixed_delay_field)
        ms_label = QLabel("ms")
        delay_row.addWidget(ms_label)
        delay_row.addStretch(1)
        layout.addLayout(delay_row)

        self.separate_check = QCheckBox("Record press and release as separate steps")
        self.separate_check.setToolTip(
            "Record key_down(...) and key_up(...) instead of a single key(...), so "
            "a key can be held down across other steps — for a macro that holds "
            "aim while it fires, say. The pause between the press and the release "
            "is how long you held it.")
        layout.addWidget(self.separate_check)

        self.balance_warning = QLabel()
        self.balance_warning.setWordWrap(True)
        self.balance_warning.hide()
        layout.addWidget(self.balance_warning)

        macro_label = QLabel("<b>Macro</b>")
        layout.addWidget(macro_label)
        self.preview = QLineEdit(readOnly=True)
        self.preview.setFont(QFont("monospace"))
        layout.addWidget(self.preview)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                                   | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Use this macro")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        if single:
            self.recording = True
            for widget in (self.list, self.stop_button, delete, self.wait_field,
                           self.fixed_delay_check, self.fixed_delay_field,
                           self.separate_check, self.balance_warning,
                           wait_label, ms_label, macro_label, self.preview):
                widget.hide()
            buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Use this key")
            buttons.button(QDialogButtonBox.StandardButton.Ok).setEnabled(False)
            self.status.setText(
                "<b style='color:#d13438'>● listening</b> — press a key")
        if self.recording:
            self._open(paths)
        QApplication.instance().installEventFilter(self)

        # Belt and braces: recording stops on its own, so a wedged dialog can
        # never sit there consuming keystrokes indefinitely.
        self._deadline = QTimer(self)
        self._deadline.setSingleShot(True)
        self._deadline.timeout.connect(self.stop)
        if self.recording:
            self._deadline.start(120_000)

        self.update_recording_state()
        self.refresh()

        # Opens at the smallest usable size. The layout would technically fit in
        # ~360px, but the wait field and macro preview become unreadable, so the
        # width has a floor; it's freely resizable from there.
        # The wrapped instruction text means the needed height depends on the
        # width, and minimumSizeHint() doesn't account for that — ask the layout
        # what it actually needs at the width we're going to use, or the list
        # ends up overlapping the buttons underneath it.
        self.layout().invalidate()
        self.layout().activate()
        smallest = self.minimumSizeHint()
        width = max(smallest.width(), 520)
        height = max(smallest.height(), self.layout().minimumHeightForWidth(width))
        # A hint alone doesn't stop the window being dragged smaller.
        self.setMinimumSize(width, height)
        self.resize(width, height)

    def _open(self, paths):
        """Listen to the keyboard WITHOUT grabbing it.

        Never take an exclusive grab here. This listens to every device except
        the one being remapped — which includes the mouse — and grabbing those
        leaves nothing to click Stop with. Read-only means the keys also reach
        the desktop; that is the acceptable trade, and they are swallowed by the
        dialog's event filter so they can't type into its own fields.
        """
        try:
            import evdev
        except ImportError:
            self.status.setText("python-evdev is not installed — cannot record.")
            return
        from PyQt6.QtCore import QSocketNotifier
        for path in paths:
            try:
                device = evdev.InputDevice(path)
                caps = device.capabilities()
                scrolls = any(code in self.WHEEL_CODES
                              for code in caps.get(evdev.ecodes.EV_REL, []))
                if evdev.ecodes.EV_KEY not in caps and not scrolls:
                    device.close()      # pointer-motion only; nothing to record
                    continue
            except OSError:
                continue
            notifier = QSocketNotifier(device.fd, QSocketNotifier.Type.Read, self)
            notifier.activated.connect(lambda _s, d=device: self._read(d))
            self._devices.append((device, notifier))
        if not self._devices:
            self.status.setText(
                "<b style='color:#d13438'>Could not read any keyboard.</b>")

    def _read(self, device):
        import evdev
        if not self.recording:
            return
        try:
            events = list(device.read())
        except OSError:
            return
        for event in events:
            if event.type == evdev.ecodes.EV_REL:
                self._read_scroll(event)
                continue
            if event.type != evdev.ecodes.EV_KEY:
                continue
            # A click that just operated this dialog's own UI.
            if event.code in self.MOUSE_BUTTONS \
                    and time.monotonic() - self._ui_click_at < 0.25:
                self._held.pop(event.code, None)
                continue
            name = key_name(event.code)
            if self.separate_steps():
                # Each press and release is its own step, so a key can stay down
                # across the steps that follow.
                if event.value not in (0, 1):
                    continue          # key repeat, not a new press
                now = time.monotonic()
                self._append_event_gap(now)
                if event.value == 1:
                    self._held[event.code] = name
                    self.steps.append({"down": name, "at": now})
                else:
                    self._held.pop(event.code, None)
                    self.steps.append({"up": name, "at": now})
                self._last_event_at = now
                self._last_release = now
                self.refresh()
                continue
            if event.value == 1:
                if not self._held:
                    self._chord = []
                    self._chord_started = time.monotonic()
                self._held[event.code] = name
                if name not in self._chord:
                    self._chord.append(name)
            elif event.value == 0:
                self._held.pop(event.code, None)
                if not self._held and self._chord:
                    # The gap is only committed now, together with the step it
                    # precedes. Recording it when the chord *started* left an
                    # orphaned wait behind whenever the chord was later discarded
                    # — which is exactly what a click on this dialog does.
                    self._append_gap()
                    self.steps.append({"keys": list(self._chord),
                                       "at": time.monotonic()})
                    self._chord = []
                    self._last_release = time.monotonic()
                    self.refresh()
                    if self.single:
                        self.status.setText(
                            "<b style='color:#2e7d32'>captured</b> "
                            f"{self.result_text()}")
                        # Give the release a moment to settle, then hand it back.
                        QTimer.singleShot(120, self.accept)
                        return

    def fixed_delay_ms(self):
        text = self.fixed_delay_field.text().strip()
        value = int(text) if text.isdigit() else 100
        return max(1, min(value, self.MAX_WAIT_MS))

    def _append_gap(self):
        """The pause before the chord that has just completed.

        Measured from the previous release to when this chord began, so holding
        a key down doesn't count as part of the pause before it.
        """
        if self.fixed_delay_check.isChecked():
            # Same pause every time, regardless of how long the user took.
            if self.steps and "wait" not in self.steps[-1]:
                self.steps.append({"wait": self.fixed_delay_ms()})
            return
        if self._last_release is None or self._chord_started is None:
            return
        gap = int((self._chord_started - self._last_release) * 1000)
        if self.MIN_WAIT_MS <= gap <= self.MAX_WAIT_MS:
            self.steps.append({"wait": gap})

    def _read_scroll(self, event):
        """Record one wheel notch.

        A notch is instantaneous — there is nothing to hold — so it stays a
        single step even in separate press/release mode, which applies only to
        keys and buttons. Pointer motion is ignored entirely.
        """
        name = self.WHEEL_CODES.get(event.code)
        if not name or not event.value:
            return
        now = time.monotonic()
        if self.separate_steps():
            self._append_event_gap(now)
            self._last_event_at = now
        else:
            self._chord_started = now      # the gap runs up to this notch
            self._append_gap()
        self.steps.append({"scroll": name, "value": int(event.value), "at": now})
        self._last_release = now
        self.refresh()
        if self.single:
            # Same contract as a key: capture it and hand it straight back.
            self.status.setText("<b style='color:#2e7d32'>captured</b> "
                                f"scroll {scroll_direction(self.steps[-1])}")
            QTimer.singleShot(120, self.accept)

    def separate_steps(self):
        """Record key_down/key_up separately instead of a whole key press?"""
        return not self.single and self.separate_check.isChecked()

    def _append_event_gap(self, now):
        """The pause before this press or release.

        Unlike the chord path this measures every event, so the time a key is
        held down becomes a wait between its key_down and key_up — which is the
        point of the mode.
        """
        if self.fixed_delay_check.isChecked():
            if self.steps and "wait" not in self.steps[-1]:
                self.steps.append({"wait": self.fixed_delay_ms()})
            return
        if self._last_event_at is None:
            return
        gap = int((now - self._last_event_at) * 1000)
        if self.MIN_WAIT_MS <= gap <= self.MAX_WAIT_MS:
            self.steps.append({"wait": gap})

    def toggle_recording(self):
        self.stop() if self.recording else self.start()

    def start(self):
        """Resume recording, appending to the steps already listed."""
        if self.recording:
            return
        self._open(self.paths)
        if not self._devices:
            return
        self._held.clear()
        self._chord = []
        self._last_release = None      # don't turn the pause into a wait step
        self._last_event_at = None
        self._button_click_pending = False
        self.recording = True
        self._remaining = 120
        self._deadline.start(120_000)
        self.update_recording_state()
        self.warn_about_held_keys()    # hides it for the duration

    def update_recording_state(self):
        if self.single:
            self.status.setText(
                "<b style='color:#d13438'>● listening</b> — press a key")
            return
        self.stop_button.setText("Stop" if self.recording else "Start recording")
        self.stop_button.setToolTip(
            "Stop recording so the steps can be edited" if self.recording
            else "Record more steps, appended to the list below")
        if self.recording:
            self.status.setText("<b style='color:#d13438'>● recording</b>")
        elif self.steps:
            self.status.setText(
                "<b style='color:#2e7d32'>■ stopped</b> — edit the steps, or "
                "<b>Start recording</b> to add more")
        else:
            self.status.setText(
                "<b>■ not recording</b> — press <b>Start recording</b> to begin")

    def drop_trailing_ui_click(self):
        """Remove the click that pressed this dialog's own button.

        Stopping a recording means clicking Stop (or Use this macro), so that
        click is always the last thing in the macro. This used to match it by
        timestamp and kept getting it wrong: evdev and Qt report the same click
        milliseconds apart in either order, and the release usually never
        arrives at all because the devices are closed first — leaving the press
        behind as a key_down(BTN_LEFT) that nothing ever releases.

        Position is reliable where timing was not. If a button of this dialog
        was clicked, whatever mouse-button step sits at the end of the macro is
        that click, so it goes — along with its other half and the pause that
        led into it.
        """
        # Only when a button of this dialog was actually clicked — pressing
        # Stop with the keyboard, or the recording timing out, leaves a genuine
        # trailing click alone.
        if not self.steps or not self._button_click_pending:
            return
        self._button_click_pending = False
        last = self.steps[-1]
        names = last.get("keys") or [
            n for n in (last.get("down"), last.get("up")) if n]
        if not names or not all(name.startswith("BTN_") for name in names):
            return
        self.steps.pop()
        if self.steps and "wait" in self.steps[-1]:
            self.steps.pop()
        if "up" in last:
            self.drop_matching_press(last["up"])

    def drop_matching_press(self, name):
        """Remove the key_down belonging to a key_up that has just been removed.

        evdev can deliver the press a millisecond or two before Qt reports the
        same click, so the release passes the "created by that click" test while
        the press misses it. Left on its own the press is a button that is
        pushed and never released — a stuck mouse button, for real.
        """
        for index in range(len(self.steps) - 1, -1, -1):
            step = self.steps[index]
            if step.get("up") == name:
                return          # already paired with its own release
            if step.get("down") == name:
                del self.steps[index]
                if index and "wait" in self.steps[index - 1]:
                    del self.steps[index - 1]
                return

    def stop(self):
        if self.recording:
            self.drop_trailing_ui_click()
        self.recording = False
        self._deadline.stop()
        self._release_devices()
        self.update_recording_state()
        self.refresh()

    def refresh(self):
        row = self.list.currentRow()
        self.list.clear()
        for step in self.steps:
            if "wait" in step:
                self.list.addItem(f"wait  {step['wait']} ms")
            elif "scroll" in step:
                self.list.addItem(f"scroll {scroll_direction(step)}")
            elif "down" in step:
                self.list.addItem(f"hold down  {step['down']}")
            elif "up" in step:
                self.list.addItem(f"release    {step['up']}")
            else:
                keys = step["keys"]
                label = " + ".join(keys)
                self.list.addItem(f"press {label}" + ("   (chord)" if len(keys) > 1 else ""))
        if 0 <= row < self.list.count():
            self.list.setCurrentRow(row)
        self.preview.setText(self.macro_text())
        self.warn_about_held_keys()

    def held_at_end(self):
        """Keys the macro presses and never releases."""
        held = []
        for step in self.steps:
            if "down" in step and step["down"] not in held:
                held.append(step["down"])
            elif "up" in step and step["up"] in held:
                held.remove(step["up"])
        return held

    def warn_about_held_keys(self):
        """Flag a macro that leaves a key down when it finishes.

        Only reachable in separate press/release mode. Holding a key on purpose
        is legitimate, but a forgotten key_up leaves it stuck down for real —
        worth saying out loud rather than discovering with a stuck button.
        """
        if self.single:
            return
        # Never while recording. In separate press/release mode a key counts as
        # unreleased between every key_down and its key_up, so this would blink
        # in and out as you type — and each time it appears the layout reflows
        # and the Stop button shifts under the pointer you are reaching for it
        # with. The macro is only finished once recording stops, so that is the
        # only moment the question is worth asking.
        if self.recording:
            if self.balance_warning.isVisibleTo(self):
                self.balance_warning.hide()
                self.refit()
            return
        held = self.held_at_end()
        if not held:
            if self.balance_warning.isVisibleTo(self):
                self.balance_warning.hide()
                self.refit()
            return
        self.balance_warning.setText(
            "<span style='color:#c07000'>This macro never releases "
            f"<b>{', '.join(held)}</b>. That key stays held down after it runs "
            "unless something else releases it.</span>")
        self.balance_warning.show()
        self.refit()

    def refit(self):
        """Grow the window when a message appears.

        The minimum size is worked out at construction, with the warning label
        hidden. Showing it later needs about 40px more than the window has, and
        the layout answers by sliding the buttons up into the step list: a click
        aimed at Stop then lands on the list — recorded into the macro instead of
        stopping — or on the fixed-delay checkbox, silently switching it off.
        """
        layout = self.layout()
        layout.invalidate()
        layout.activate()
        width = max(self.width(), self.minimumSizeHint().width())
        needed = layout.minimumHeightForWidth(width)
        self.setMinimumHeight(needed)
        if self.height() < needed or self.width() < width:
            self.resize(max(self.width(), width), max(self.height(), needed))

    def macro_text(self):
        return ".".join(step_text(step) for step in self.steps)

    def result_text(self):
        """A lone keypress is nicer expressed as the bare symbol."""
        if not self.steps and self.unparsed:
            return self.unparsed      # nothing recorded: keep what was there
        if len(self.steps) == 1 and "keys" in self.steps[0] \
                and len(self.steps[0]["keys"]) == 1:
            return self.steps[0]["keys"][0]
        return self.macro_text()

    def delete_step(self):
        row = self.list.currentRow()
        if not 0 <= row < len(self.steps):
            return
        del self.steps[row]
        self.refresh()
        if self.steps:   # keep a row selected so Delete can be pressed repeatedly
            self.list.setCurrentRow(min(row, len(self.steps) - 1))
            self.list.setFocus()

    def retime_step(self):
        row = self.list.currentRow()
        text = self.wait_field.text().strip()
        if not (0 <= row < len(self.steps)) or "wait" not in self.steps[row]:
            return
        if text.isdigit():
            self.steps[row]["wait"] = max(1, min(int(text), self.MAX_WAIT_MS))
            self.refresh()

    def _release_devices(self):
        for device, notifier in self._devices:
            notifier.setEnabled(False)
            device.close()   # never grabbed, so nothing to release
        self._devices = []

    def eventFilter(self, obj, event):
        """Swallow keystrokes while recording so they don't drive the dialog.

        Devices are never grabbed, so presses still reach the window; this stops
        them landing in the wait field or triggering buttons. Mouse events pass
        through untouched so Stop and Cancel stay clickable — the click that
        presses Stop is stripped from the macro afterwards instead.
        """
        if not self.recording:
            return super().eventFilter(obj, event)

        types = event.Type
        if event.type() in (types.KeyPress, types.KeyRelease, types.ShortcutOverride):
            return True
        # Mouse events pass through so the buttons keep working — but note when
        # one lands on this dialog, so the same physical click arriving from
        # evdev a moment later isn't recorded as part of the macro. This covers
        # every button (Stop, Use this macro, Delete step…), not just Stop.
        if event.type() == types.Wheel:
            # The scroll is being recorded, so don't also scroll the step list.
            return isinstance(obj, QWidget) and self.isAncestorOf(obj)
        if event.type() in (types.MouseButtonPress, types.MouseButtonRelease,
                            types.MouseButtonDblClick):
            if not isinstance(obj, QWidget) or not self.isAncestorOf(obj):
                return super().eventFilter(obj, event)   # not our window
            if self.presses_a_button(obj):
                self._ui_click_at = time.monotonic()
                if event.type() == types.MouseButtonPress:
                    self._button_click_pending = True
                return super().eventFilter(obj, event)
            # Anywhere else on this dialog: the click belongs in the macro, so
            # let evdev record it and stop it reaching the widget underneath —
            # nothing here is meant to be operated mid-recording anyway.
            return True
        return super().eventFilter(obj, event)

    def presses_a_button(self, obj):
        """True when this click is operating one of the dialog's buttons.

        Only buttons end or drive a recording (Stop, Cancel, Use this macro), so
        only they suppress the click. Counting the step list and the wait field
        as well is what stopped left and right click being recordable at all in
        the macro window: its middle is the step list, so almost every click
        landed on a "control", marked itself as UI, and was dropped. The
        single-key window has no list, which is why it kept working.
        """
        widget = obj
        while widget is not None and widget is not self:
            if isinstance(widget, QAbstractButton):
                return True
            widget = widget.parentWidget()
        return False

    def closeEvent(self, event):
        self.recording = False
        self._deadline.stop()
        app = QApplication.instance()
        if app is not None:
            app.removeEventFilter(self)
        self._release_devices()
        super().closeEvent(event)

    def reject(self):
        self.close()
        super().reject()

    def accept(self):
        # "Use this macro" can be pressed while still recording, and that click
        # would otherwise be the last thing in the macro.
        if self.recording:
            self.drop_trailing_ui_click()
            self.recording = False
        stuck = [n for n in self.held_at_end() if n.startswith("BTN_")]
        if stuck and not self.settle_stuck_buttons(stuck):
            return              # keep the dialog open so it can be fixed
        self.close()
        super().accept()

    def settle_stuck_buttons(self, stuck):
        """Last line of defence against handing back a stuck mouse button.

        The warning label says it, but a warning is easy to walk past and the
        consequence here is losing the ability to click at all. A held *key* is
        only warned about; a held mouse button has to be answered for.
        """
        names = ", ".join(stuck)
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("A mouse button is never released")
        box.setText(f"This macro presses <b>{names}</b> and never releases it.")
        box.setInformativeText(
            "Running it would leave that button held down. With left click that "
            "means you can't click anything — including the window you'd need to "
            "undo it.\n\nUsually this is the click that pressed a button in this "
            "recorder, caught by accident.")
        release = box.addButton("Add the release",
                                QMessageBox.ButtonRole.AcceptRole)
        anyway = box.addButton("Use as it is",
                               QMessageBox.ButtonRole.DestructiveRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(release)
        box.exec()
        clicked = box.clickedButton()
        if clicked is release:
            for name in stuck:
                self.steps.append({"up": name, "at": time.monotonic()})
            self.refresh()
            return True
        return clicked is anyway


class PresetEditor(QDialog):
    """Edit a preset's mappings.

    Anything else stored on a mapping (per-mapping settings, a name) is carried
    through untouched on save.
    """

    def __init__(self, device, preset, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Edit preset")
        self.device = device
        self.preset_name = preset
        self.mappings = []
        self.loading = False

        # Remapping is paused only while actually recording — see
        # pause_for_recording(). Leaving it running the rest of the time means
        # the preset can be tried out without closing the editor.
        self.switcher_was_up = False      # "engine was paused by us"
        self.load_notes = []
        self.preset_extra = {}

        layout = QVBoxLayout(self)
        paused = QLabel(
            "<span style='color:#c07000'>⏸ Remapping pauses only while you're "
            "recording a key or macro, so the rest of the time you can try the "
            "preset out with this window open.</span>")
        paused.setWordWrap(True)
        layout.addWidget(paused)

        top = QHBoxLayout()
        top.addWidget(QLabel("Device:"))
        self.device_combo = QComboBox()
        self.device_combo.addItems(known_devices())
        self.device_combo.setCurrentText(device)
        top.addWidget(self.device_combo, 1)
        top.addWidget(QLabel("Preset:"))
        self.preset_combo = QComboBox()
        top.addWidget(self.preset_combo, 1)
        layout.addLayout(top)

        split = QHBoxLayout()
        left = QVBoxLayout()
        left.addWidget(QLabel("<b>Mappings</b>"))
        self.list = QListWidget()
        self.list.setMinimumHeight(200)
        left.addWidget(self.list, 1)
        row = QHBoxLayout()
        for label, slot in (("Add", self.add_mapping), ("Delete", self.delete_mapping)):
            button = QPushButton(label)
            button.clicked.connect(slot)
            row.addWidget(button)
        left.addLayout(row)
        split.addLayout(left, 2)

        right = QVBoxLayout()
        form = QGroupBox("Mapping")
        inner = QVBoxLayout(form)

        inner.addWidget(QLabel("<b>Input</b> — the key you press on this device"))
        input_row = QHBoxLayout()
        self.input_field = QLineEdit(readOnly=True)
        input_row.addWidget(self.input_field, 1)
        self.record_input = QPushButton("Record…")
        self.record_input.clicked.connect(self.do_record_input)
        input_row.addWidget(self.record_input)
        inner.addLayout(input_row)

        inner.addWidget(QLabel("<b>Output</b> — a key name, or a macro like "
                               "<tt>toggle(KEY_A)</tt>. Macros can span several "
                               "lines."))
        output_row = QHBoxLayout()
        self.output_field = MacroEdit()
        # textChanged also fires for programmatic changes, but pull_form() is a
        # no-op while the form is being populated.
        self.output_field.textChanged.connect(self.pull_form)
        output_row.addWidget(self.output_field, 1)
        self.record_key = QPushButton("Single key")
        self.record_key.setToolTip(
            "Press one key (or a chord) and use it as the output — no macro "
            "screen, no timing.")
        self.record_key.clicked.connect(self.do_record_single_key)
        # Top-aligned: the box is several lines tall now, and buttons centred
        # against it float in the middle of nowhere.
        output_row.addWidget(self.record_key, 0, Qt.AlignmentFlag.AlignTop)

        self.record_output = QPushButton("Macro")
        self.record_output.setToolTip(
            "Open the macro editor: review the existing steps, then record more "
            "keys, chords and the pauses between them.")
        self.record_output.clicked.connect(self.do_record_output)
        output_row.addWidget(self.record_output, 0, Qt.AlignmentFlag.AlignTop)
        inner.addLayout(output_row)

        hold_row = QHBoxLayout()
        self.hold_check = QCheckBox("Loop the output —")
        self.hold_check.toggled.connect(self.toggle_hold)
        hold_row.addWidget(self.hold_check)
        self.loop_mode_combo = QComboBox()
        self.loop_mode_combo.addItems(["while the input key is held  (hold)",
                                       "until the key is pressed again  (toggle)",
                                       "turbo: once, then repeat while held"])
        self.loop_mode_combo.setToolTip(
            "hold(…) repeats only while you keep the key down.\n"
            "toggle(…) starts on one press and stops on the next, so the key "
            "does not have to be held.\n"
            "Turbo sends the output once; if the key is still down after the "
            "initial delay it keeps firing at the fire rate until released.")
        self.loop_mode_combo.currentIndexChanged.connect(self.loop_mode_changed)
        hold_row.addWidget(self.loop_mode_combo)
        self.turbo_delay_label = QLabel("initial delay:")
        hold_row.addWidget(self.turbo_delay_label)
        self.turbo_delay_field = QLineEdit()
        self.turbo_delay_field.setFixedWidth(70)
        self.turbo_delay_field.setPlaceholderText("ms")
        self.turbo_delay_field.setToolTip(
            "How long the key has to stay down after the first press before "
            "turbo starts repeating it.")
        self.turbo_delay_field.textEdited.connect(lambda _t: self.rebuild_output())
        hold_row.addWidget(self.turbo_delay_field)
        self.turbo_delay_unit = QLabel("ms")
        hold_row.addWidget(self.turbo_delay_unit)
        self.loop_delay_label = QLabel("loop delay:")
        hold_row.addWidget(self.loop_delay_label)
        self.loop_delay_field = QLineEdit()
        self.loop_delay_field.setFixedWidth(70)
        self.loop_delay_field.setPlaceholderText("ms")
        self.loop_delay_field.setToolTip(
            "Pause added at the end of each pass through the loop, so it repeats "
            "at this interval instead of as fast as possible.")
        self.loop_delay_field.textEdited.connect(lambda _t: self.rebuild_output())
        hold_row.addWidget(self.loop_delay_field)
        hold_row.addWidget(QLabel("ms"))
        hold_row.addStretch(1)
        inner.addLayout(hold_row)

        press_row = QHBoxLayout()
        self.press_check = QCheckBox("Separate key_down / key_up — held for:")
        self.press_check.setToolTip(
            "Send each key press as key_down(…).wait(…).key_up(…) instead of "
            "key(…).\nSome games miss a key(…) press because it goes down and "
            "up within one frame; holding it for a few ms fixes that.\n"
            "Works with every loop mode, turbo included.")
        self.press_check.toggled.connect(self.toggle_press)
        press_row.addWidget(self.press_check)
        self.press_field = QLineEdit()
        self.press_field.setFixedWidth(70)
        self.press_field.setPlaceholderText("ms")
        self.press_field.setToolTip("How long each key stays down.")
        self.press_field.textEdited.connect(lambda _t: self.rebuild_output())
        press_row.addWidget(self.press_field)
        press_row.addWidget(QLabel("ms"))
        press_row.addStretch(1)
        inner.addLayout(press_row)
        # The held time currently written into the output, so it can be taken
        # back out when the time changes or the box is unticked.
        self.press_applied = None

        self.error_label = QLabel()
        self.error_label.setWordWrap(True)
        inner.addWidget(self.error_label)
        right.addWidget(form, 1)
        split.addLayout(right, 3)
        layout.addLayout(split)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save
                                   | QDialogButtonBox.StandardButton.Close)
        buttons.button(QDialogButtonBox.StandardButton.Save).setText(
            "Save/Apply && Close")
        keep_open = buttons.addButton("Save && Apply",
                                      QDialogButtonBox.ButtonRole.ApplyRole)
        keep_open.setToolTip(
            "Write the preset — and re-apply it if it is the one in use — then "
            "carry on editing.")
        keep_open.clicked.connect(lambda: self.save(close_after=False))
        buttons.accepted.connect(lambda: self.save(close_after=True))
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self.list.currentRowChanged.connect(self.show_mapping)
        self.device_combo.currentTextChanged.connect(self.device_changed)
        self.preset_combo.currentTextChanged.connect(self.preset_changed)
        self.device_changed(device)

    # ---------- loading ----------

    @guard
    def device_changed(self, device):
        self.device = device
        self.preset_combo.blockSignals(True)
        self.preset_combo.clear()
        self.preset_combo.addItems(presets_for(device))
        if self.preset_name in presets_for(device):
            self.preset_combo.setCurrentText(self.preset_name)
        self.preset_combo.blockSignals(False)
        self.preset_changed(self.preset_combo.currentText())

    @guard
    def preset_changed(self, preset):
        if not preset:
            return
        self.preset_name = preset
        path = PRESET_DIR / self.device / f"{preset}.json"
        self.mappings = []
        self.load_notes = []
        try:
            data, self.load_notes = read_preset(path, self.device)
            for entry in data.get("mappings") or []:
                try:
                    self.mappings.append(EditMapping.from_data(entry))
                except ENGINE.MacroError as exc:
                    self.load_notes.append(f"a mapping was left out: {exc}")
            self.preset_extra = {k: v for k, v in data.items()
                                 if k not in ("format", "version", "device", "mappings")}
        except (OSError, ValueError) as exc:
            self.load_notes = [str(exc)]
        self.refresh_list()
        if self.load_notes:
            self.error_label.setText(
                "<span style='color:#c07000'>" + "<br>".join(self.load_notes) + "</span>")

    def refresh_list(self, select=0):
        self.list.blockSignals(True)
        self.list.clear()
        for mapping in self.mappings:
            self.list.addItem(self.describe(mapping))
        self.list.blockSignals(False)
        if self.mappings:
            self.list.setCurrentRow(min(select, len(self.mappings) - 1))
        else:
            self.show_mapping(-1)

    def describe(self, mapping):
        # A fresh mapping carries a placeholder combination; don't present that
        # as if the user had recorded it.
        if mapping.has_input_defined():
            keys = " + ".join(event_label(c.type, c.code)
                              for c in mapping.input_combination)
        else:
            keys = "(press Record…)"
        output = mapping.output_symbol or "(not set)"
        return f"{keys}   →   {output}"

    # ---------- form ----------

    def current(self):
        row = self.list.currentRow()
        return self.mappings[row] if 0 <= row < len(self.mappings) else None

    @guard
    def show_mapping(self, _row):
        mapping = self.current()
        self.loading = True
        enabled = mapping is not None
        for widget in (self.input_field, self.output_field, self.record_input,
                       self.record_output, self.hold_check,
                       self.loop_mode_combo, self.record_key, self.press_check):
            widget.setEnabled(enabled)
        if mapping is None:
            self.input_field.clear(); self.output_field.clear()
            self.loading = False
            return

        self.input_field.setText(
            " + ".join(event_label(c.type, c.code) for c in mapping.input_combination)
            if mapping.has_input_defined() else "")
        self.output_field.setText(mapping.output_symbol or "")
        symbol = mapping.output_symbol or ""
        mode = loop_mode_of(symbol)
        self.hold_check.setChecked(mode is not None)
        self.loop_mode_combo.setCurrentIndex(LOOP_MODES.index(mode) if mode else 0)
        # The mode only means anything while the box is ticked.
        self.loop_mode_combo.setEnabled(enabled and mode is not None)
        _base, loop_delay = split_trailing_wait(unwrap_loop(symbol)) if mode \
            else (symbol, None)
        self.loop_delay_field.setText("" if loop_delay is None else str(loop_delay))
        initial = turbo_initial_delay(symbol)
        self.turbo_delay_field.setText("" if initial is None else str(initial))
        self.show_turbo_fields()
        self.press_applied = split_press_ms(symbol)
        self.press_check.setChecked(self.press_applied is not None)
        self.press_field.setText(
            "" if self.press_applied is None else str(self.press_applied))
        self.press_field.setEnabled(self.press_applied is not None)
        self.loading = False
        self.validate_mapping()

    @guard
    def pull_form(self):
        """Copy the form back onto the selected mapping and re-validate."""
        if self.loading:
            return
        mapping = self.current()
        if mapping is None:
            return

        mapping.output_symbol = self.output_field.text().strip() or None
        row = self.list.currentRow()
        if 0 <= row < self.list.count():
            self.list.blockSignals(True)
            self.list.item(row).setText(self.describe(mapping))
            self.list.blockSignals(False)
        self.validate_mapping()

    @guard
    def validate_mapping(self):
        mapping = self.current()
        if mapping is None:
            self.error_label.clear()
            return
        # A mapping you have only just added isn't "wrong" yet — say what it
        # still needs rather than dumping the validator's complaints.
        if not mapping.has_input_defined():
            self.error_label.setText(
                "<span style='color:#c07000'>New mapping — press <b>Record…</b> "
                "next to Input to assign a key, then set an output.</span>")
            return
        if not mapping.output_symbol:
            self.error_label.setText(
                "<span style='color:#c07000'>Now set an output — type a key name "
                "or press <b>Record…</b> next to Output.</span>")
            return

        if uses_left_click_input(mapping) and disables_left_click(self.mappings):
            self.error_label.setText(
                "<span style='color:#d13438'>⚠ This takes over <b>left click</b> "
                "and nothing gives it back — you would be left unable to click. "
                "Map something in this preset to <tt>BTN_LEFT</tt> first.</span>")
            return

        detail = mapping.problem()
        if detail:
            self.error_label.setText(
                f"<span style='color:#d13438'>⚠ {detail}</span>")
        else:
            self.error_label.setText("<span style='color:#2e7d32'>✓ valid</span>")

    # ---------- recording ----------

    @guard
    def do_record_input(self):
        mapping = self.current()
        if mapping is None:
            return
        nodes = device_nodes(self.device)
        if not nodes:
            if self.device in unreadable_input_names():
                group = input_group() or "input"
                if group_state(group) == "relogin":
                    QMessageBox.warning(
                        self, "No permission to read device",
                        f"“{self.device}” is plugged in, and you were added to the "
                        f"<tt>{group}</tt> group, but that only applies after you "
                        "log out and back in.")
                elif QMessageBox.question(
                        self, "No permission to read device",
                        f"“{self.device}” is plugged in, but you don't have "
                        f"permission to read it: you need to be in the <tt>{group}</tt> "
                        "group.<br><br>Add yourself now? A terminal opens and asks for "
                        "your password; log out and back in afterwards.") \
                        == QMessageBox.StandardButton.Yes and not launch_access_setup():
                    QMessageBox.warning(self, "Installer not found",
                                        f"Run as root: usermod -aG {group} $USER")
            else:
                QMessageBox.warning(self, "Device not connected",
                                    f"“{self.device}” isn't connected right now.")
            return

        self.pause_for_recording()
        try:
            recorder = Recorder(
                nodes, "Record input",
                f"Press the key (or several at once) on <b>{self.device}</b>.<br><br>"
                "Remapping is paused while recording, and resumes when you're done."
                "<br><br><i>This device is captured exclusively, so if it's a mouse "
                "its pointer pauses — press Esc to cancel.</i>",
                combination=True, parent=self)
            accepted = recorder.exec()
        finally:
            self.resume_remapping()

        if accepted and recorder.result_keys:
            keys = [InputKey(c) for t, c, _h in recorder.result_keys if t == 1]
            if len(keys) != len(recorder.result_keys):
                QMessageBox.warning(
                    self, "Only keys and buttons",
                    "Only keys, buttons, the wheel and its tilt can be inputs; "
                    "the other movement that was recorded has been left out.")
            if keys:
                mapping.input_combination = keys
            if uses_left_click_input(mapping):
                QMessageBox.warning(
                    self, "That's the left mouse button",
                    "You've bound left click as the input.\n\n"
                    "Unless something in this preset outputs BTN_LEFT, applying it "
                    "will leave you unable to click anything — including the window "
                    "you'd need to undo it.\n\n"
                    "Set this mapping's output to BTN_LEFT, or add another mapping "
                    "that produces one.")
            self.show_mapping(self.list.currentRow())
            self.list.item(self.list.currentRow()).setText(self.describe(mapping))

    @guard
    def do_record_single_key(self):
        """Capture one key or chord straight into the output."""
        mapping = self.current()
        if mapping is None:
            return
        try:
            import evdev
            sources = input_nodes()
        except ImportError:
            sources = []

        self.pause_for_recording()
        try:
            recorder = MacroRecorder(sources, parent=self, single=True)
            accepted = recorder.exec()
        finally:
            self.resume_remapping()
        if not accepted:
            return
        text = recorder.result_text()
        if not text:
            return
        self.output_field.setText(
            build_output(text, self.loop_mode(), self.loop_delay_ms(),
                         self.turbo_delay_ms(), self.press_ms()))
        self.press_applied = self.press_ms()
        self.pull_form()

    @guard
    def do_record_output(self):
        mapping = self.current()
        if mapping is None:
            return
        # Listen to every device, including the one being remapped: its own
        # buttons are a perfectly reasonable output (a Naga side button mapped to
        # a Naga click), and excluding it made clicks unrecordable for anyone
        # whose only mouse is the device they're editing.
        try:
            import evdev
            sources = input_nodes()
        except ImportError:
            sources = []

        # A trailing wait only belongs to the loop delay when the output is a
        # hold(...)/toggle(...) — then it is re-applied on the way back, so
        # leaving it in would return as an extra step and be appended twice.
        # Unlooped it is an ordinary part of the macro and must stay visible.
        current = self.output_field.text()
        if is_looped(current):
            base, _delay = split_trailing_wait(unwrap_loop(current))
        else:
            base = current
        # Show the presses as plain steps; they are split again on the way back.
        if self.press_applied:
            base = join_presses(base, self.press_applied)

        self.pause_for_recording()
        try:
            recorder = MacroRecorder(sources, parent=self, initial=base)
            accepted = recorder.exec()
        finally:
            self.resume_remapping()
        if not accepted:
            return
        text = recorder.result_text()
        if not text:
            return
        # Keep whatever the loop tick, its mode and its delay were set to.
        self.output_field.setText(
            build_output(text, self.loop_mode(), self.loop_delay_ms(),
                         self.turbo_delay_ms(), self.press_ms()))
        self.press_applied = self.press_ms()
        self.pull_form()

    def loop_delay_ms(self):
        text = self.loop_delay_field.text().strip()
        return max(1, min(int(text), 60_000)) if text.isdigit() else None

    def press_ms(self):
        """Held time for split key presses, or None when the box is unticked."""
        if not self.press_check.isChecked():
            return None
        text = self.press_field.text().strip()
        return max(1, min(int(text), 60_000)) if text.isdigit() else None

    @guard
    def toggle_press(self, checked):
        self.press_field.setEnabled(checked)
        if self.loading:
            return
        if checked and not self.press_field.text().strip():
            self.press_field.setText("30")
        self.rebuild_output()

    def turbo_delay_ms(self):
        text = self.turbo_delay_field.text().strip()
        return max(1, min(int(text), 60_000)) if text.isdigit() else None

    def loop_mode(self):
        """'hold', 'toggle', 'turbo' or None — what the Loop row is asking for."""
        if not self.hold_check.isChecked():
            return None
        return LOOP_MODES[self.loop_mode_combo.currentIndex()]

    @guard
    def rebuild_output(self):
        """Re-assemble the output from its base macro, the loop and its delay."""
        if self.loading:
            return
        text = self.output_field.text().strip()
        # A trailing wait is only the loop delay's when the output is actually
        # looped. On an unlooped macro it is an ordinary step, and stripping it
        # here silently deleted it as soon as the delay field was touched.
        base = split_trailing_wait(unwrap_loop(text))[0] if is_looped(text) else text
        press = self.press_ms()
        if self.press_applied:
            base = join_presses(base, self.press_applied)
            # Unticking a single unlooped key gives back the plain key mapping
            # it started as, not a one-step key() macro.
            single = re.fullmatch(r"key\(([^()]*)\)", base.strip())
            if single and not press and self.loop_mode() is None:
                base = single.group(1).strip()
        rebuilt = build_output(base, self.loop_mode(), self.loop_delay_ms(),
                               self.turbo_delay_ms(), press)
        self.press_applied = press
        if rebuilt != self.output_field.text():
            self.output_field.setText(rebuilt)
        self.pull_form()

    def show_turbo_fields(self):
        """The initial delay only exists for turbo, where the loop delay is the
        fire rate."""
        turbo = self.loop_mode_combo.currentIndex() == LOOP_MODES.index("turbo")
        for widget in (self.turbo_delay_label, self.turbo_delay_field,
                       self.turbo_delay_unit):
            widget.setVisible(turbo)
        self.turbo_delay_field.setEnabled(self.hold_check.isChecked())
        self.loop_delay_label.setText("fire every:" if turbo else "loop delay:")

    @guard
    def loop_mode_changed(self, _index):
        self.show_turbo_fields()
        if self.loading:
            return
        # Turbo without its delays fires as fast as the daemon can loop, which
        # is never what a turbo button means, so start from sensible values.
        if self.loop_mode() == "turbo":
            if not self.turbo_delay_field.text().strip():
                self.turbo_delay_field.setText("500")
            if not self.loop_delay_field.text().strip():
                self.loop_delay_field.setText("50")
        self.rebuild_output()

    @guard
    def toggle_hold(self, checked):
        self.loop_mode_combo.setEnabled(checked)
        self.show_turbo_fields()
        if checked and self.loop_mode() == "turbo":
            self.loop_mode_changed(self.loop_mode_combo.currentIndex())
            return
        self.rebuild_output()

    # ---------- mappings ----------

    @guard
    def add_mapping(self):
        self.mappings.append(EditMapping())
        self.refresh_list(select=len(self.mappings) - 1)
        self.list.setCurrentRow(len(self.mappings) - 1)

    @guard
    def delete_mapping(self):
        row = self.list.currentRow()
        if not 0 <= row < len(self.mappings):
            return
        del self.mappings[row]
        self.refresh_list(select=max(0, row - 1))

    # A recording can't outlast this; if the GUI dies mid-recording the engine
    # resumes by itself rather than leaving every device unmapped.
    PAUSE_LIMIT_S = 600

    def pause_for_recording(self):
        """Have the engine let go of every device for the length of a recording.

        A device with an active preset is grabbed, so its keys would arrive
        already translated — press "1" on a mapped keypad and you would record
        whatever it currently emits. The engine keeps its presets while paused
        (the switcher can keep running), and takes the devices back on resume.
        """
        # First, so a Razer mouse stays in driver mode through the pause rather
        # than flipping out of it and back (its tilt is only a tilt in there).
        engine_send("scroll-capture", device=self.device, seconds=self.PAUSE_LIMIT_S)
        self.switcher_was_up = bool(
            engine_send("pause", seconds=self.PAUSE_LIMIT_S).get("ok"))
        # No sleep here on purpose — the recorder retries its grabs for a second,
        # so it starts as soon as the engine has actually let go.

    def resume_remapping(self):
        """Resume remapping — whatever way this window was dismissed."""
        if getattr(self, "switcher_was_up", False):
            self.switcher_was_up = False
            engine_send("resume")
            engine_send("scroll-capture", device=self.device, seconds=0)

    def closeEvent(self, event):
        self.resume_remapping()
        super().closeEvent(event)

    def reject(self):
        self.resume_remapping()
        super().reject()

    def accept(self):
        self.resume_remapping()
        super().accept()

    @guard
    def save(self, close_after=True):
        path = PRESET_DIR / self.device / f"{self.preset_name}.json"
        invalid = [m for m in self.mappings if not m.is_valid()]
        if invalid:
            answer = QMessageBox.question(
                self, "Incomplete mappings",
                f"{len(invalid)} mapping(s) are incomplete and will not be saved "
                f"(first problem: {invalid[0].problem()}).\n\nSave the rest?")
            if answer != QMessageBox.StandardButton.Yes:
                return

        if disables_left_click(self.mappings):
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Icon.Warning)
            box.setWindowTitle("This would disable left click")
            box.setText("This preset remaps the left mouse button and nothing "
                        "in it produces a left click.")
            box.setInformativeText(
                "While it's applied you would not be able to click anything — "
                "including this window, to undo it.\n\n"
                "Recovering usually means a keyboard-only session or editing the "
                "preset file by hand.\n\n"
                "Add a mapping whose output is BTN_LEFT, or map left click to "
                "itself, and it's safe.")
            box.setStandardButtons(QMessageBox.StandardButton.Cancel
                                   | QMessageBox.StandardButton.Save)
            box.setDefaultButton(QMessageBox.StandardButton.Cancel)
            box.button(QMessageBox.StandardButton.Save).setText(
                "Save anyway — I have another way to click")
            if box.exec() != QMessageBox.StandardButton.Save:
                return

        if path.is_file():
            stamp = time.strftime("%Y%m%d-%H%M%S")
            target = backup_dir() / self.device
            try:
                target.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, target / f"{path.name}.{stamp}")
            except OSError:
                pass

        duplicates, entries, seen = [], [], set()
        for mapping in self.mappings:
            if not mapping.is_valid():
                continue
            key = frozenset(k.code for k in mapping.input_combination)
            if key in seen:
                duplicates.append(" + ".join(key_name(k.code)
                                             for k in mapping.input_combination))
                continue
            seen.add(key)
            entries.append(mapping.to_data())
        data = dict(self.preset_extra, **ENGINE.new_preset(self.device, entries))
        try:
            ENGINE.write_preset(path, data)
        except OSError as exc:
            QMessageBox.critical(self, "Could not save", str(exc))
            return

        if not path.is_file():
            QMessageBox.critical(self, "Could not save",
                                 f"{path} was not written.")
            return
        if duplicates:
            QMessageBox.warning(
                self, "Duplicate inputs",
                "These inputs are mapped more than once; only the first was kept:\n\n"
                + "\n".join(f"  • {d}" for d in duplicates))

        # The engine reads a preset when it is applied, so a saved change only
        # takes effect at once if this preset is the one currently in use.
        note = ""
        if active_preset(self.device) == self.preset_name:
            _ok, note = apply_now(self.device, self.preset_name)

        if close_after:
            QMessageBox.information(
                self, "Saved",
                f"“{self.preset_name}” saved.\n\n{note}" if note else "Saved.")
            self.accept()
            return

        # Staying open: reload the preset so the list reflects what is now on
        # disk rather than drifting from it. Remapping keeps running, so the
        # change can be tried out straight away.
        row = self.list.currentRow()
        self.preset_changed(self.preset_name)
        if 0 <= row < self.list.count():
            self.list.setCurrentRow(row)
        self.error_label.setText(
            f"<span style='color:#2e7d32'>✓ saved “{self.preset_name}”"
            + (f" and {note}" if note else "") + " — carry on editing</span>")


class MacroEdit(QPlainTextEdit):
    """The output box: multi-line, but still answers text()/setText().

    A macro of any size is unreadable squeezed onto one line. Keeping the QLineEdit API
    means the rest of the editor doesn't have to know the difference.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFont(QFont("monospace"))
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        # Tab belongs to the form, not the text: this is a field, not an editor.
        self.setTabChangesFocus(True)
        self.setPlaceholderText("KEY_A   or   key(KEY_A).wait(100).key(KEY_B)")
        rows = 4
        self.setMinimumHeight(
            int(QFontMetrics(self.font()).lineSpacing() * rows
                + self.contentsMargins().top() + self.contentsMargins().bottom() + 12))

    def text(self):
        return self.toPlainText()

    def setText(self, value):
        # Guarded: setPlainText moves the cursor and clears undo, so don't do it
        # when nothing actually changed.
        if (value or "") != self.toPlainText():
            self.setPlainText(value or "")


class NoScrollComboBox(QComboBox):
    """A dropdown that ignores the wheel while closed.

    In a scrolling list it is far too easy to spin the wheel over a row and
    silently repoint a game at a different preset. Scrolling passes through to
    the list instead; the dropdown still scrolls once its popup is open.
    """

    def wheelEvent(self, event):
        if self.view().isVisible():
            super().wheelEvent(event)
        else:
            event.ignore()


class SteamPicker(QDialog):
    """Pick games from the installed Steam libraries to add as mappings."""

    def __init__(self, existing, parent=None, presets=(), device=""):
        super().__init__(parent)
        self.setWindowTitle("Add from Steam library")
        self.resize(900, 620)
        self.existing = {normalize(p) for p in existing if p}
        self.chosen = []
        self.presets = list(presets)
        self.device = device

        layout = QVBoxLayout(self)
        self.info = QLabel()
        self.info.setWordWrap(True)
        layout.addWidget(self.info)

        self.filter = QLineEdit(placeholderText="Filter games…")
        layout.addWidget(self.filter)

        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(
            ["Game", "Process to match", "Detected as"])
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        layout.addWidget(self.table, 1)

        self.create_presets = QCheckBox(
            "Create a preset for each game, named after the Steam game — you'll be "
            "asked which existing preset to copy")
        self.create_presets.setChecked(True)
        self.create_presets.setToolTip(
            "Copies a preset you choose to <device>/<game name>.json for any game "
            "that has no preset yet. Existing presets are never overwritten.")
        layout.addWidget(self.create_presets)

        self.reload_after = QCheckBox(
            "Save config.txt afterwards and restart the auto-switch service, so the "
            "new mappings apply straight away")
        self.reload_after.setChecked(True)
        self.reload_after.setToolTip(
            "The switcher re-reads config.txt only once a minute, so it is saved "
            "and the switcher restarted.")
        layout.addWidget(self.reload_after)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        rescan = buttons.addButton("Rescan", QDialogButtonBox.ButtonRole.ActionRole)
        check_all = buttons.addButton("Check all", QDialogButtonBox.ButtonRole.ActionRole)
        check_none = buttons.addButton("Uncheck all", QDialogButtonBox.ButtonRole.ActionRole)
        layout.addWidget(buttons)

        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        rescan.clicked.connect(self.scan)
        check_all.clicked.connect(lambda: self.set_all(True))
        check_none.clicked.connect(lambda: self.set_all(False))
        self.filter.textChanged.connect(self.apply_filter)

        self.scan()

    def scan(self):
        self.table.setRowCount(0)
        apps = steam_apps()
        libs = steam_libraries()
        skipped = 0

        for _appid, name, path in apps:
            candidates = executable_candidates(path)
            if not candidates:
                skipped += 1
                continue
            best = candidates[0]
            already = normalize(best[1]) in self.existing

            r = self.table.rowCount()
            self.table.insertRow(r)

            item = QTableWidgetItem(name)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Unchecked if already
                               else Qt.CheckState.Checked)
            if already:
                item.setToolTip("Already in your config")
                item.setForeground(QBrush(QColor("#888888")))
            self.table.setItem(r, 0, item)

            combo = QComboBox()
            combo.setEditable(True)
            combo.addItems([c[1] for c in candidates])
            for i, c in enumerate(candidates):
                combo.setItemData(i, c[2], Qt.ItemDataRole.ToolTipRole)
            combo.setCurrentIndex(0)
            self.table.setCellWidget(r, 1, combo)

            note = "already configured" if already else best[3]
            self.table.setItem(r, 2, QTableWidgetItem(note))

        self.info.setText(
            f"<b>{self.table.rowCount()}</b> game(s) across <b>{len(libs)}</b> Steam "
            f"librar{'y' if len(libs) == 1 else 'ies'}"
            + (f", {skipped} with no detectable executable" if skipped else "")
            + ".<br>Unreal games are matched on the real "
            "<tt>…/Binaries/Win64/…-Win64-Shipping.exe</tt>, not the stub in the install "
            "root. The process column is a dropdown of the other binaries found, and is "
            "editable if none of them are right.")
        self.apply_filter(self.filter.text())

    def set_all(self, checked):
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        for r in range(self.table.rowCount()):
            if not self.table.isRowHidden(r):
                self.table.item(r, 0).setCheckState(state)

    def apply_filter(self, text):
        text = text.lower()
        for r in range(self.table.rowCount()):
            self.table.setRowHidden(r, text not in self.table.item(r, 0).text().lower())

    def accept(self):
        self.chosen = [
            (self.table.item(r, 0).text(), self.table.cellWidget(r, 1).currentText().strip())
            for r in range(self.table.rowCount())
            if self.table.item(r, 0).checkState() == Qt.CheckState.Checked
            and self.table.cellWidget(r, 1).currentText().strip()
        ]
        super().accept()


# ---------------- main window: theme ----------------
#
# Its own dark look, the same on every desktop: rounded cards, one accent
# colour (settings.conf `accent=#rrggbb`, or --accent), keys that glow when
# mapped.

def accent_setting():
    for i, arg in enumerate(sys.argv):
        if arg.startswith("--accent="):
            return arg.split("=", 1)[1]
        if arg == "--accent" and i + 1 < len(sys.argv):
            return sys.argv[i + 1]
    return SETTINGS.get("accent") or "#4C8DFF"


ACCENT = QColor(accent_setting())
if not ACCENT.isValid():
    ACCENT = QColor("#4C8DFF")
BG, SURFACE, RAISED, BORDER = "#111317", "#171a1f", "#1f232a", "#2a2f38"
TEXT, MUTED, GOOD, WARN, BAD = "#e6e8eb", "#8b93a1", "#3fb950", "#d29922", "#f85149"
LAYOUT_DIR = CONFIG_FILE.parent / "layouts"


def accent_rgba(alpha):
    return f"rgba({ACCENT.red()},{ACCENT.green()},{ACCENT.blue()},{alpha})"


def app_stylesheet():
    a, soft = ACCENT.name(), accent_rgba(46)
    return f"""
    * {{ font-size: 10.5pt; color: {TEXT}; }}
    QMainWindow, QDialog, QMessageBox, QInputDialog {{ background: {BG}; }}
    QWidget#Page {{ background: {BG}; }}
    #Sidebar {{ background: {SURFACE}; border-right: 1px solid {BORDER}; }}
    #Panel {{ background: {SURFACE}; border-left: 1px solid {BORDER}; }}
    #Card {{ background: {RAISED}; border: 1px solid {BORDER}; border-radius: 10px; }}
    QGroupBox {{ background: {RAISED}; border: 1px solid {BORDER}; border-radius: 10px;
                 margin-top: 14px; padding: 10px; }}
    QGroupBox::title {{ subcontrol-origin: margin; left: 12px; padding: 0 4px; color: {MUTED}; }}
    QLabel#H1 {{ font-size: 17pt; font-weight: 600; }}
    QLabel#H2 {{ font-size: 13pt; font-weight: 600; }}
    QLabel#Section {{ color: {MUTED}; font-size: 8.5pt; font-weight: 700;
                      letter-spacing: 1px; padding: 14px 14px 4px 14px; }}
    QLabel#Muted {{ color: {MUTED}; }}
    QLabel#Chip, QPushButton#Chip {{ background: {RAISED}; border: 1px solid {BORDER};
                   border-radius: 11px; padding: 2px 10px; color: {MUTED}; }}
    QPushButton#Chip:hover {{ border-color: {a}; color: {TEXT}; }}
    QLabel#Banner {{ background: {soft}; border: 1px solid {a}; border-radius: 8px;
                     padding: 6px 10px; }}
    QFrame#Banner {{ background: {soft}; border: 1px solid {a}; border-radius: 8px; }}
    QListWidget {{ background: transparent; border: none; outline: none; }}
    QListWidget::item {{ border-radius: 8px; padding: 8px 10px; margin: 1px 8px; }}
    QListWidget::item:hover {{ background: {RAISED}; }}
    QListWidget::item:selected {{ background: {soft}; color: {TEXT}; }}
    QPushButton, QToolButton {{ background: {RAISED}; border: 1px solid {BORDER};
                   border-radius: 8px; padding: 6px 14px; }}
    QPushButton:hover, QToolButton:hover {{ border-color: {a}; }}
    QPushButton:pressed {{ background: {BORDER}; }}
    QPushButton:checked {{ background: {soft}; border-color: {a}; }}
    QPushButton:disabled {{ color: {MUTED}; border-color: {RAISED}; }}
    QPushButton::menu-indicator {{ width: 0; }}
    QPushButton#Primary {{ background: {a}; border: none; color: white; font-weight: 600; }}
    QPushButton#Primary:hover {{ background: {ACCENT.lighter(115).name()}; }}
    QPushButton#Primary:disabled {{ background: {BORDER}; color: {MUTED}; }}
    QPushButton#Ghost {{ background: transparent; border: none; color: {MUTED}; padding: 4px 8px; }}
    QPushButton#Ghost:hover {{ color: {TEXT}; }}
    QPushButton#Ghost:disabled {{ color: {BORDER}; }}
    QPushButton#Danger:hover {{ border-color: {BAD}; color: {BAD}; }}
    QLineEdit, QComboBox, QSpinBox {{ background: {RAISED}; border: 1px solid {BORDER};
                           border-radius: 8px; padding: 5px 10px; }}
    QLineEdit:focus, QComboBox:hover, QSpinBox:hover {{ border-color: {a}; }}
    QLineEdit[bad="true"], QComboBox[bad="true"] {{ border-color: {BAD}; }}
    QComboBox QAbstractItemView {{ background: {RAISED}; border: 1px solid {BORDER};
                                   selection-background-color: {soft}; }}
    QPlainTextEdit, QTableWidget {{ background: {BG}; border: 1px solid {BORDER};
                      border-radius: 8px; padding: 6px; selection-background-color: {a}; }}
    QPlainTextEdit {{ font-family: monospace; }}
    QPlainTextEdit:focus {{ border-color: {a}; }}
    QHeaderView::section {{ background: {RAISED}; border: none; padding: 4px; color: {MUTED}; }}
    QScrollArea {{ background: transparent; border: none; }}
    QScrollArea > QWidget > QWidget {{ background: transparent; }}
    QScrollBar:vertical, QScrollBar:horizontal {{ background: transparent; width: 10px; height: 10px; }}
    QScrollBar::handle {{ background: {BORDER}; border-radius: 5px; min-height: 30px; min-width: 30px; }}
    QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
    QMenu {{ background: {RAISED}; border: 1px solid {BORDER}; border-radius: 8px; padding: 4px; }}
    QMenu::item {{ padding: 6px 18px; border-radius: 6px; }}
    QMenu::item:selected {{ background: {soft}; }}
    QMenu::item:disabled {{ color: {MUTED}; }}
    QMenu::separator {{ height: 1px; background: {BORDER}; margin: 4px 8px; }}
    QToolTip {{ background: {RAISED}; color: {TEXT}; border: 1px solid {BORDER}; }}
    QCheckBox::indicator {{ width: 16px; height: 16px; border-radius: 4px;
                            border: 1px solid {BORDER}; background: {RAISED}; }}
    QCheckBox::indicator:checked {{ background: {a}; border-color: {a}; }}
    QStatusBar {{ background: {SURFACE}; color: {MUTED}; border-top: 1px solid {BORDER}; }}
    """


def short_name(device):
    """'Razer Razer Tartarus V2' -> 'Razer Tartarus V2' — vendors repeat."""
    words = device.split()
    if len(words) > 1 and words[0] == words[1]:
        words = words[1:]
    return " ".join(words).replace("Micro-Star INT'L CO., LTD. ", "")


FRIENDLY_KEYS = {
    "LEFTSHIFT": "Shift", "RIGHTSHIFT": "R Shift", "LEFTCTRL": "Ctrl",
    "RIGHTCTRL": "R Ctrl", "LEFTALT": "Alt", "RIGHTALT": "AltGr", "LEFTMETA": "Super",
    "RIGHTMETA": "R Super", "CAPSLOCK": "Caps", "SPACE": "Space", "ENTER": "Enter",
    "BACKSPACE": "Bksp", "ESC": "Esc", "TAB": "Tab", "GRAVE": "`", "MINUS": "-",
    "EQUAL": "=", "LEFTBRACE": "[", "RIGHTBRACE": "]", "SEMICOLON": ";",
    "APOSTROPHE": "'", "BACKSLASH": "\\", "COMMA": ",", "DOT": ".", "SLASH": "/",
    "UP": "↑", "DOWN": "↓", "LEFT": "←", "RIGHT": "→", "PAGEUP": "PgUp",
    "PAGEDOWN": "PgDn", "DELETE": "Del", "INSERT": "Ins", "HOME": "Home", "END": "End",
    "MIDDLE": "M click", "SIDE": "Side", "EXTRA": "Extra", "FORWARD": "Fwd",
    "BACK": "Back",
    # Arrow first: a label too wide for its tile is cut at the end, and the
    # direction is the part that tells these apart.
    "TILT_LEFT": "← Tilt", "TILT_RIGHT": "→ Tilt",
    "WHEEL_UP": "↑ Scroll", "WHEEL_DOWN": "↓ Scroll",
}
# Labels these keys were learned with before, which didn't fit a tile:
# replaced on load unless the user has renamed them.
OLD_KEY_LABELS = {"Tilt ←": "TILT_LEFT", "Tilt →": "TILT_RIGHT",
                  "Wheel ↑": "WHEEL_UP", "Wheel ↓": "WHEEL_DOWN"}


def key_label(code):
    """A short, readable name for a key: KEY_LEFTSHIFT -> Shift, BTN_SIDE -> Side."""
    full = ENGINE.code_name(code)
    name = full
    for prefix in ("KEY_", "BTN_"):
        if name.startswith(prefix):
            name = name[len(prefix):]
            break
    if full == "BTN_LEFT":
        return "L click"
    if full == "BTN_RIGHT":
        return "R click"
    if name.startswith("KP") and len(name) > 2:
        return "Num " + FRIENDLY_KEYS.get(name[2:], name[2:].title())
    return FRIENDLY_KEYS.get(name, name if len(name) <= 3 else name.title())


def dpi_summary(text):
    """A tile's text for a DPI action, when that is all the output does."""
    compact = re.sub(r"\s+", "", text)
    if compact == "dpi_up()":
        return "DPI ↑"
    if compact == "dpi_down()":
        return "DPI ↓"
    m = re.fullmatch(r"dpi(_hold)?\((\d+)\)", compact)
    if m:
        # Short enough for a tile: 16000 -> 16k, 1800 -> 1.8k.
        value = int(m.group(2))
        short = (str(value) if value < 1000 else f"{value // 1000}k" if value % 1000 == 0
                 else f"{value / 1000:.1f}k")
        return f"{'🎯' if m.group(1) else 'DPI'} {short}"
    return None


def summarize_output(output):
    """A few characters for a tile: what the key does, at a glance."""
    text = (output or "").strip()
    if not text:
        return ""
    if text.lower() == "disable":
        return "off"
    dpi = dpi_summary(text)
    if dpi:
        return dpi
    if "(" not in text:
        parts = []
        for part in text.split("+"):
            code = ENGINE.symbol_code(part)
            parts.append(key_label(code) if code else part.strip())
        return "+".join(parts)
    keys = re.findall(r"\b(?:KEY|BTN)_[A-Z0-9_]+", text)
    first = key_label(ENGINE.symbol_code(keys[0])) if keys and ENGINE.symbol_code(keys[0]) \
        else "macro"
    more = "…" if len(set(keys)) > 1 else ""
    icon = {"hold": "⟳ ", "toggle": "⇄ ", "turbo": "⚡"}.get(loop_mode_of(text), "")
    return f"{icon}{first}{more}"


def load_layout(device):
    try:
        layout = json.loads((LAYOUT_DIR / f"{device}.json").read_text())
    except (OSError, ValueError):
        return None
    for tile in (layout.get("keys") or []) if isinstance(layout, dict) else []:
        if isinstance(tile, dict) and OLD_KEY_LABELS.get(tile.get("label")) == tile.get("code"):
            tile["label"] = key_label(ENGINE.symbol_code(tile["code"]))
    return layout


def save_layout(device, layout):
    path = LAYOUT_DIR / f"{device}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(layout, indent=2, ensure_ascii=False))
    tmp.replace(path)


def grid_layout(device, codes, columns=5):
    return {"device": device, "version": 1, "keys": [
        {"code": ENGINE.code_name(c), "label": key_label(c),
         "x": i % columns, "y": i // columns, "w": 1, "h": 1}
        for i, c in enumerate(codes)]}


def trigger_list(entry):
    trigger = entry.get("trigger")
    return [trigger] if isinstance(trigger, str) else list(trigger or [])


class PauseEngine:
    """The engine lets go of every device while we listen to one."""

    def __init__(self, seconds=300, device=None):
        self.seconds = seconds
        self.device = device        # also keep its tilt apart from its wheel
        self.paused = False

    def __enter__(self):
        if self.device:
            engine_send("scroll-capture", device=self.device, seconds=self.seconds)
        self.paused = bool(engine_send("pause", seconds=self.seconds).get("ok"))
        return self

    def __exit__(self, *exc):
        if self.paused:
            self.paused = False
            engine_send("resume")
        if self.device:
            engine_send("scroll-capture", device=self.device, seconds=0)


def clear_layout(layout):
    while layout.count():
        item = layout.takeAt(0)
        widget = item.widget()
        if widget is not None:
            # Hidden now: deleteLater alone leaves the widget painted where it
            # was until the event loop gets round to deleting it.
            widget.hide()
            widget.deleteLater()
        elif item.layout():
            clear_layout(item.layout())


# ---------------- main window: key layout ----------------

class KeyWatcher(QObject):
    """Physical key presses on one device, whoever holds it.

    While the engine has a node grabbed nobody else can read it, so the engine
    streams that node's presses (`watch`); nodes it doesn't hold — no preset,
    paused, or not needed by the preset — are read here directly, without a
    grab. Both always run: a grabbed node simply delivers nothing to the direct
    reader, and an ungrabbed one nothing to the engine, so there are no
    duplicates to sort out.
    """

    key = pyqtSignal(int, int)       # code, 1 = down / 0 = up

    def __init__(self, device, parent=None):
        super().__init__(parent)
        self.device = device
        self.direct = {}             # path -> (InputDevice, QSocketNotifier)
        self.sock = None
        self.sock_note = None
        self.buffer = b""
        self.ensure()

    def ensure(self):
        """(Re)open whatever isn't open — called on every status refresh, so
        a replugged device or a restarted engine is picked up by itself."""
        from PyQt6.QtCore import QSocketNotifier
        try:
            import evdev
        except ImportError:
            return
        for path in device_nodes(self.device):
            if path in self.direct or not os.access(path, os.R_OK):
                continue
            try:
                dev = evdev.InputDevice(path)
            except OSError:
                continue
            note = QSocketNotifier(dev.fileno(), QSocketNotifier.Type.Read, self)
            note.activated.connect(lambda _fd, p=path: self.read_direct(p))
            self.direct[path] = (dev, note)
        if self.sock is None:
            self.connect_engine()

    def connect_engine(self):
        from PyQt6.QtCore import QSocketNotifier
        import socket as socketlib
        path = os.environ.get("AUTOSWITCH_ENGINE_SOCKET") or ENGINE.DEFAULT_SOCKET
        try:
            sock = socketlib.socket(socketlib.AF_UNIX, socketlib.SOCK_STREAM)
            sock.settimeout(1)
            sock.connect(path)
            sock.sendall((json.dumps({"command": "watch", "device": self.device})
                          + "\n").encode())
            sock.setblocking(False)
        except OSError:
            return
        self.sock = sock
        self.buffer = b""
        self.sock_note = QSocketNotifier(sock.fileno(), QSocketNotifier.Type.Read, self)
        self.sock_note.activated.connect(self.read_engine)

    def read_direct(self, path):
        dev, note = self.direct.get(path, (None, None))
        if dev is None:
            return
        try:
            events = list(dev.read())
        except OSError:               # unplugged: drop it, ensure() reopens it
            note.setEnabled(False)
            dev.close()
            del self.direct[path]
            return
        for ev in events:
            if ev.type == 1 and ev.value in (0, 1):
                self.key.emit(ev.code, ev.value)
                continue
            code = scroll_press(ev)
            if code is not None:        # no release comes: flash it
                self.key.emit(code, 1)
                QTimer.singleShot(150, lambda c=code: self.key.emit(c, 0))

    def read_engine(self):
        try:
            data = self.sock.recv(65536)
        except BlockingIOError:
            return
        except OSError:
            data = b""
        if not data:                  # engine restarted or went away
            self.close_engine()
            return
        self.buffer += data
        while b"\n" in self.buffer:
            line, self.buffer = self.buffer.split(b"\n", 1)
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if "code" in msg:
                self.key.emit(int(msg["code"]), int(msg["value"]))

    def close_engine(self):
        if self.sock_note:
            self.sock_note.setEnabled(False)
            self.sock_note = None
        if self.sock:
            self.sock.close()
            self.sock = None

    def stop(self):
        self.close_engine()
        for dev, note in self.direct.values():
            note.setEnabled(False)
            dev.close()
        self.direct.clear()


class KeyCanvas(QWidget):
    """A device's keys as tiles; in arrange mode they can be dragged."""

    selected = pyqtSignal(int)
    changed = pyqtSignal()

    UNIT, GAP, PAD = 66, 8, 18

    def __init__(self, parent=None):
        super().__init__(parent)
        self.layout_data = {"keys": []}
        self.mapped = {}            # code -> summary text
        self.defaults = {}          # code -> what it does unmapped (Naga DPI buttons)
        self.problems = set()       # codes whose mapping won't load
        self.current = None
        self.arrange = False
        self.hover = None
        self.drag = None            # (tile, offset)
        self.flashes = {}           # code -> time of last press
        self.held = set()           # codes physically down right now
        self.setMouseTracking(True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.flash_timer = QTimer(self, interval=40, timeout=self._tick)

    def tiles(self):
        return self.layout_data.get("keys", [])

    def tile_code(self, tile):
        return ENGINE.symbol_code(tile.get("code")) or 0

    def rect_for(self, tile):
        u, g, p = self.UNIT, self.GAP, self.PAD
        return QRectF(p + tile["x"] * (u + g), p + tile["y"] * (u + g),
                      tile["w"] * u + (tile["w"] - 1) * g,
                      tile["h"] * u + (tile["h"] - 1) * g)

    def sizeHint(self):
        right = bottom = 0
        for tile in self.tiles():
            r = self.rect_for(tile)
            right, bottom = max(right, r.right()), max(bottom, r.bottom())
        extra = (self.UNIT + self.GAP) * 2 if self.arrange else 0
        return QSize(int(right + self.PAD + extra), int(bottom + self.PAD + extra))

    def minimumSizeHint(self):
        return self.sizeHint()

    def set_layout(self, layout):
        self.layout_data = layout or {"keys": []}
        self.updateGeometry()
        self.update()

    def tile_at(self, pos):
        for tile in reversed(self.tiles()):
            if self.rect_for(tile).contains(pos):
                return tile
        return None

    def flash(self, code):
        self.flashes[code] = time.monotonic()
        self.flash_timer.start()

    def key_event(self, code, down):
        """A physical press: glow while held, fade out after release."""
        if down:
            self.held.add(code)
            self.flashes.pop(code, None)
        else:
            self.held.discard(code)
            self.flash(code)
        self.update()

    def has_key(self, code):
        return any(self.tile_code(t) == code for t in self.tiles())

    def _tick(self):
        now = time.monotonic()
        self.flashes = {c: t for c, t in self.flashes.items() if now - t < 0.6}
        if not self.flashes:
            self.flash_timer.stop()
        self.update()

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        if self.arrange:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(BORDER))
            step = (self.UNIT + self.GAP) / 2
            y = self.PAD
            while y < self.height():
                x = self.PAD
                while x < self.width():
                    p.drawEllipse(QPointF(x, y), 1.2, 1.2)
                    x += step
                y += step
        now = time.monotonic()
        for tile in self.tiles():
            self.paint_tile(p, tile, now)

    def paint_tile(self, p, tile, now):
        code = self.tile_code(tile)
        rect = self.rect_for(tile)
        mapped = code in self.mapped
        is_current = code == self.current
        hovered = tile is self.hover
        broken = code in self.problems
        flash = 1.0 if code in self.held else \
            max(0.0, 1 - (now - self.flashes[code]) / 0.6) if code in self.flashes else 0

        path = QPainterPath()
        path.addRoundedRect(rect, 11, 11)
        if mapped or is_current or flash:       # soft glow
            for spread, alpha in ((7, 18), (4, 30), (2, 46)):
                glow = QColor(BAD if broken else ACCENT)
                glow.setAlpha(min(255, int(alpha * (1.6 if is_current else 1) + 120 * flash)))
                p.setPen(QPen(glow, spread))
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawPath(path)

        grad = QLinearGradient(rect.topLeft(), rect.bottomLeft())
        if mapped:
            top, bottom = QColor(ACCENT).darker(330), QColor(ACCENT).darker(420)
        else:
            top, bottom = QColor("#23272f"), QColor("#1c1f25")
        if hovered or is_current:
            top, bottom = top.lighter(125), bottom.lighter(120)
        if flash:
            top = QColor(ACCENT).darker(int(200 - 80 * flash))
        grad.setColorAt(0, top)
        grad.setColorAt(1, bottom)
        border = QColor(BAD if broken else ACCENT if (mapped or is_current) else BORDER)
        if mapped and not is_current:
            border.setAlpha(150)
        p.setPen(QPen(border, 2.2 if is_current else 1.2))
        p.setBrush(QBrush(grad))
        p.drawPath(path)

        inner = rect.adjusted(8, 6, -8, -6)
        label = tile.get("label") or key_label(code)
        metrics_width = int(inner.width())
        if mapped:
            small = QFont(self.font()); small.setPointSizeF(7.5)
            p.setFont(small)
            p.setPen(QColor(MUTED))
            p.drawText(inner, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop,
                       p.fontMetrics().elidedText(label, Qt.TextElideMode.ElideRight,
                                                  metrics_width))
            big = QFont(self.font()); big.setPointSizeF(10); big.setBold(True)
            p.setFont(big)
            p.setPen(QColor(TEXT))
            p.drawText(inner.adjusted(0, 10, 0, 0), Qt.AlignmentFlag.AlignCenter,
                       p.fontMetrics().elidedText(self.mapped[code],
                                                  Qt.TextElideMode.ElideRight, metrics_width))
        elif code in self.defaults:
            # Unmapped but not inert: show what it does, dimmed.
            small = QFont(self.font()); small.setPointSizeF(7.5)
            p.setFont(small)
            p.setPen(QColor(MUTED))
            p.drawText(inner, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop,
                       p.fontMetrics().elidedText(label, Qt.TextElideMode.ElideRight,
                                                  metrics_width))
            big = QFont(self.font()); big.setPointSizeF(10)
            p.setFont(big)
            p.drawText(inner.adjusted(0, 10, 0, 0), Qt.AlignmentFlag.AlignCenter,
                       p.fontMetrics().elidedText(self.defaults[code],
                                                  Qt.TextElideMode.ElideRight, metrics_width))
        else:
            f = QFont(self.font()); f.setPointSizeF(9.5)
            p.setFont(f)
            p.setPen(QColor(TEXT if hovered else MUTED))
            p.drawText(inner, Qt.AlignmentFlag.AlignCenter,
                       p.fontMetrics().elidedText(label, Qt.TextElideMode.ElideRight,
                                                  metrics_width))

    def mousePressEvent(self, event):
        tile = self.tile_at(event.position())
        if tile is None:
            return
        if event.button() == Qt.MouseButton.RightButton and self.arrange:
            self.tile_menu(tile, event.globalPosition().toPoint())
            return
        self.current = self.tile_code(tile)
        self.selected.emit(self.current)
        if self.arrange and event.button() == Qt.MouseButton.LeftButton:
            self.drag = (tile, event.position() - self.rect_for(tile).topLeft())
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
        self.update()

    def mouseMoveEvent(self, event):
        if self.drag:
            tile, offset = self.drag
            step = self.UNIT + self.GAP
            pos = event.position() - offset
            x = max(0.0, round((pos.x() - self.PAD) / step * 2) / 2)
            y = max(0.0, round((pos.y() - self.PAD) / step * 2) / 2)
            if (x, y) != (tile["x"], tile["y"]):
                tile["x"], tile["y"] = x, y
                self.updateGeometry()
                self.update()
            return
        tile = self.tile_at(event.position())
        if tile is not self.hover:
            self.hover = tile
            self.setCursor(Qt.CursorShape.OpenHandCursor if (tile and self.arrange)
                           else Qt.CursorShape.PointingHandCursor if tile
                           else Qt.CursorShape.ArrowCursor)
            self.update()

    def mouseReleaseEvent(self, _event):
        if self.drag:
            self.drag = None
            self.setCursor(Qt.CursorShape.OpenHandCursor)
            self.changed.emit()

    def leaveEvent(self, _event):
        self.hover = None
        self.update()

    def tile_menu(self, tile, where):
        menu = QMenu(self)
        rename = menu.addAction("Rename label…")
        widths = {menu.addAction(f"Width {w:g}"): w for w in (1, 1.5, 2, 3)}
        menu.addSeparator()
        heights = {menu.addAction(f"Height {h:g}"): h for h in (1, 2)}
        menu.addSeparator()
        remove = menu.addAction("Remove from layout")
        chosen = menu.exec(where)
        if chosen is None:
            return
        if chosen is rename:
            text, ok = QInputDialog.getText(self, "Rename key", "Label:",
                                            text=tile.get("label", ""))
            if ok:
                tile["label"] = text.strip() or key_label(self.tile_code(tile))
        elif chosen in widths:
            tile["w"] = widths[chosen]
        elif chosen in heights:
            tile["h"] = heights[chosen]
        elif chosen is remove:
            self.layout_data["keys"].remove(tile)
        self.updateGeometry()
        self.update()
        self.changed.emit()


class LearnDialog(QDialog):
    """Press every key on the device once; each new one becomes a tile."""

    def __init__(self, device, parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"Learn layout — {short_name(device)}")
        self.resize(720, 520)
        self.device = device
        self.codes = []
        self.sources = []
        self.notifiers = []

        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 20, 22, 18)
        layout.setSpacing(12)
        title = QLabel("Press every key on the device", objectName="H2")
        layout.addWidget(title)
        hint = QLabel(
            "Each key appears the first time you press it, in the order you press "
            "them — go row by row and the grid comes out right. Pressing a key "
            "again just flashes it. You can drag keys into place afterwards.<br>"
            "Remapping is paused while this is open.", objectName="Muted")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        row = QHBoxLayout()
        self.count = QLabel("0 keys", objectName="Chip")
        row.addWidget(self.count)
        row.addStretch(1)
        row.addWidget(QLabel("Columns"))
        self.columns = QSpinBox(minimum=1, maximum=24, value=5)
        self.columns.valueChanged.connect(self.reflow)
        row.addWidget(self.columns)
        undo = QPushButton("Undo last")
        undo.clicked.connect(self.undo)
        row.addWidget(undo)
        layout.addLayout(row)

        card = QFrame(objectName="Card")
        inner = QVBoxLayout(card)
        self.canvas = KeyCanvas()
        scroll = QScrollArea(widgetResizable=True)
        scroll.setWidget(self.canvas)
        inner.addWidget(scroll)
        layout.addWidget(card, 1)

        self.status = QLabel(objectName="Muted")
        layout.addWidget(self.status)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        buttons.addWidget(cancel)
        self.done_button = QPushButton("Done — arrange keys", objectName="Primary")
        self.done_button.setEnabled(False)
        self.done_button.clicked.connect(self.accept)
        buttons.addWidget(self.done_button)
        layout.addLayout(buttons)

        self.pause = PauseEngine(600, device)
        self.pause.__enter__()
        QTimer.singleShot(150, self.open_devices)

    def open_devices(self):
        import evdev
        from PyQt6.QtCore import QSocketNotifier
        opened = pointer = 0
        for path in device_nodes(self.device):
            try:
                dev = evdev.InputDevice(path)
            except OSError:
                continue
            caps = dev.capabilities()
            if not caps.get(evdev.ecodes.EV_KEY):
                dev.close()
                continue
            # Grabbing the node that moves the pointer would freeze the mouse;
            # its buttons still arrive without a grab (and still click).
            if evdev.ecodes.EV_REL in caps:
                pointer += 1
            else:
                for _ in range(20):
                    try:
                        dev.grab()
                        break
                    except OSError:
                        time.sleep(0.05)
            note = QSocketNotifier(dev.fileno(), QSocketNotifier.Type.Read, self)
            note.activated.connect(lambda _fd, d=dev: self.read(d))
            self.sources.append(dev)
            self.notifiers.append(note)
            opened += 1
        if not opened:
            self.status.setText(
                f"<span style='color:{BAD}'>Could not open “{self.device}” — is it "
                "plugged in, and are you in the input group?</span>")
        else:
            self.status.setText(f"Listening on {opened} interface(s)"
                                + (" — mouse buttons still click while learning; "
                                   "scroll and tilt the wheel to add those too"
                                   if pointer else ""))

    def read(self, dev):
        import evdev
        try:
            events = list(dev.read())
        except OSError:
            return
        for ev in events:
            code = scroll_press(ev)
            if code is None:
                if ev.type != evdev.ecodes.EV_KEY or ev.value != 1:
                    continue
                code = ev.code
            if code not in self.codes:
                self.codes.append(code)
                self.reflow()
            self.canvas.flash(code)

    def reflow(self):
        self.canvas.set_layout(grid_layout(self.device, self.codes, self.columns.value()))
        self.count.setText(f"{len(self.codes)} key{'s' if len(self.codes) != 1 else ''}")
        self.done_button.setEnabled(bool(self.codes))

    def undo(self):
        if self.codes:
            self.codes.pop()
            self.reflow()

    def learned_layout(self):
        return grid_layout(self.device, self.codes, self.columns.value())

    def done(self, result):
        for dev in self.sources:
            try:
                dev.ungrab()
            except OSError:
                pass
            dev.close()
        self.sources.clear()
        self.notifiers.clear()
        self.pause.__exit__()
        super().done(result)


class MappingPanel(QFrame):
    """The right-hand panel: what the selected key does."""

    edited = pyqtSignal(int, str)     # code, new output ('' = not mapped)

    def __init__(self, parent=None):
        super().__init__(parent, objectName="Panel")
        self.setFixedWidth(340)
        self.code = None
        self.loading = False
        self.defaults = {}         # code -> what the key does when not mapped
        outer = QVBoxLayout(self)
        outer.setContentsMargins(20, 20, 20, 20)
        self.stack = QStackedWidget()
        outer.addWidget(self.stack, 1)

        empty = QWidget()
        e = QVBoxLayout(empty)
        e.addStretch(1)
        msg = QLabel("Select a key\non the layout", objectName="Muted")
        msg.setAlignment(Qt.AlignmentFlag.AlignCenter)
        e.addWidget(msg)
        e.addStretch(2)
        self.stack.addWidget(empty)

        page = QWidget()
        v = QVBoxLayout(page)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(10)
        self.title = QLabel(objectName="H1")
        v.addWidget(self.title)
        self.subtitle = QLabel(objectName="Muted")
        v.addWidget(self.subtitle)
        v.addSpacing(6)
        v.addWidget(QLabel("<b>Output</b>"))
        self.output = QPlainTextEdit()
        self.output.setPlaceholderText(
            "A key like KEY_F, a combo like KEY_LEFTCTRL+KEY_C, or a macro like "
            "hold(key(KEY_F).wait(50))")
        self.output.setFixedHeight(130)
        self.output.textChanged.connect(self.text_changed)
        v.addWidget(self.output)
        self.state = QLabel()
        self.state.setWordWrap(True)
        v.addWidget(self.state)

        row = QHBoxLayout()
        self.record_key = QPushButton("Record key")
        self.record_key.setToolTip("Press one key or chord on any device and use it "
                                   "as the output")
        self.record_key.clicked.connect(lambda: self.record(single=True))
        row.addWidget(self.record_key)
        self.record_macro = QPushButton("Record macro")
        self.record_macro.setToolTip("Record keys, chords, clicks and the pauses "
                                     "between them")
        self.record_macro.clicked.connect(lambda: self.record(single=False))
        row.addWidget(self.record_macro)
        self.dpi_button = QPushButton("Set this key to a DPI action")
        self.dpi_button.setToolTip("Make this key change a Razer mouse's DPI")
        dpi_menu = QMenu(self.dpi_button)
        dpi_menu.addAction("DPI up", lambda: self.set_output("dpi_up()"))
        dpi_menu.addAction("DPI down", lambda: self.set_output("dpi_down()"))
        dpi_menu.addAction("Set DPI…", lambda: self.ask_dpi("dpi", "Set DPI",
                                                            "Switch to this DPI:"))
        dpi_menu.addAction("Sniper while held…", lambda: self.ask_dpi(
            "dpi_hold", "Sniper", "Use this DPI while the key is held:"))
        self.dpi_button.setMenu(dpi_menu)
        v.addLayout(row)

        v.addSpacing(8)
        v.addWidget(QLabel("<b>Repeat</b>"))
        loop = QHBoxLayout()
        self.loop = QComboBox()
        self.loop.addItems(["Once", "While held", "Toggle on/off", "Turbo"])
        self.loop.setToolTip(
            "While held: repeats while you keep the key down.\n"
            "Toggle: starts on one press, stops on the next.\n"
            "Turbo: once, then repeats while held after a short delay.")
        self.loop.currentIndexChanged.connect(self.rebuild)
        loop.addWidget(self.loop, 1)
        loop.addWidget(QLabel("every"))
        self.delay = QSpinBox(minimum=0, maximum=60000, value=50, suffix=" ms")
        self.delay.valueChanged.connect(self.rebuild)
        loop.addWidget(self.delay)
        self.loop.currentIndexChanged.connect(lambda i: self.delay.setEnabled(i != 0))
        v.addLayout(loop)

        v.addSpacing(8)
        v.addWidget(QLabel("<b>DPI</b>"))
        v.addWidget(self.dpi_button)
        # The steps belong to a mouse, not to this key: see MainWindow.show_dpi_settings.
        self.dpi_box = QWidget()
        d = QVBoxLayout(self.dpi_box)
        d.setContentsMargins(0, 4, 0, 0)
        d.setSpacing(6)
        self.dpi_steps_label = QLabel(objectName="Muted")
        d.addWidget(self.dpi_steps_label)
        steps_row = QHBoxLayout()
        self.dpi_steps = QLineEdit()
        self.dpi_steps.setPlaceholderText("800, 1800, 4500, 9000, 16000")
        self.dpi_steps.setToolTip("What DPI up/down step through on this mouse, "
                                  f"{ENGINE.DPI_MIN}–{ENGINE.DPI_MAX}")
        steps_row.addWidget(self.dpi_steps, 1)
        self.dpi_save = QPushButton("Save")
        steps_row.addWidget(self.dpi_save)
        d.addLayout(steps_row)
        self.dpi_notify = QCheckBox("Show the new DPI on screen")
        self.dpi_notify.setToolTip("Plasma's on-screen popup, or a notification on other "
                                   "desktops. Needs notifications on in settings.conf")
        d.addWidget(self.dpi_notify)
        self.dpi_box.hide()
        v.addWidget(self.dpi_box)

        v.addStretch(1)
        clear = QPushButton("Clear this key", objectName="Ghost")
        clear.clicked.connect(lambda: self.output.setPlainText(""))
        v.addWidget(clear, 0, Qt.AlignmentFlag.AlignLeft)
        self.stack.addWidget(page)

    MODES = [None, "hold", "toggle", "turbo"]

    def set_output(self, text):
        self.loop.setCurrentIndex(0)      # DPI actions aren't repeated
        self.output.setPlainText(text)

    def ask_dpi(self, fn, title, prompt):
        value, ok = QInputDialog.getInt(self, title, prompt, 800,
                                        ENGINE.DPI_MIN, ENGINE.DPI_MAX, 100)
        if ok:
            self.set_output(f"{fn}({value})")

    def show_key(self, code, label, output):
        self.code = code
        self.loading = True
        self.stack.setCurrentIndex(1)
        self.title.setText(label)
        self.subtitle.setText(ENGINE.code_name(code))
        self.output.setPlainText(output or "")
        mode = loop_mode_of(output or "")
        self.loop.setCurrentIndex(self.MODES.index(mode))
        self.delay.setEnabled(mode is not None)
        if mode:
            _base, wait = split_trailing_wait(unwrap_loop(output))
            if wait:
                self.delay.setValue(int(wait))
        self.loading = False
        self.validate()

    def show_nothing(self):
        self.code = None
        self.stack.setCurrentIndex(0)

    def text(self):
        return self.output.toPlainText().strip()

    def validate(self):
        text = self.text()
        if not text:
            default = self.defaults.get(self.code)
            self.state.setText(f"<span style='color:{MUTED}'>Not mapped — "
                               + (f"{default} (this button's default)."
                                  if default else "the key works as normal.")
                               + "</span>")
            return
        try:
            ENGINE.compile_output(text)
        except ENGINE.MacroError as exc:
            self.state.setText(f"<span style='color:{BAD}'>⚠ {exc}</span>")
            return
        if self.code == ENGINE.symbol_code("BTN_LEFT") and \
                "btn_left" not in text.lower():
            self.state.setText(
                f"<span style='color:{WARN}'>⚠ This takes over <b>left click</b>. "
                "Unless something else in the preset outputs BTN_LEFT, you won't be "
                "able to click while it's applied.</span>")
            return
        if re.search(r"\bdpi(_up|_down|_hold)?\s*\(", text) and not ENGINE.razer_mice():
            self.state.setText(
                f"<span style='color:{WARN}'>⚠ No Razer mouse is connected through "
                "openrazer right now, so the DPI action will do nothing until one "
                "is.</span>")
            return
        self.state.setText(f"<span style='color:{GOOD}'>✓ Ready</span>")

    def text_changed(self):
        if self.loading or self.code is None:
            return
        self.validate()
        self.edited.emit(self.code, self.text())

    def base_of(self, text):
        if is_looped(text):
            turbo = split_turbo(text)
            return split_trailing_wait(turbo[0] if turbo else unwrap_loop(text))[0]
        return text

    def rebuild(self):
        if self.loading or self.code is None or not self.text():
            return
        text = self.text()
        mode = self.MODES[self.loop.currentIndex()]
        new = build_output(self.base_of(text), mode, self.delay.value() or None,
                           500 if mode == "turbo" else None, None)
        if new != text:
            self.output.setPlainText(new)

    def record(self, single):
        base = self.base_of(self.text())
        with PauseEngine():
            recorder = MacroRecorder(input_nodes(), parent=self, single=single,
                                     initial="" if single else base)
            accepted = recorder.exec()
        if not accepted or not recorder.result_text():
            return
        mode = self.MODES[self.loop.currentIndex()]
        self.output.setPlainText(build_output(
            recorder.result_text(), mode, self.delay.value() or None,
            500 if mode == "turbo" else None, None))


class DeviceDelegate(QStyledItemDelegate):
    """Two-line sidebar entries: name, then a coloured status line."""

    def sizeHint(self, option, index):
        return QSize(option.rect.width(), 54)

    def paint(self, p, option, index):
        p.save()
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(option.rect).adjusted(8, 2, -8, -2)
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
        if selected or hovered:
            fill = QColor(ACCENT) if selected else QColor(RAISED)
            if selected:
                fill.setAlpha(46)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(fill)
            p.drawRoundedRect(rect, 8, 8)
        if selected:
            p.setBrush(QColor(ACCENT))
            p.drawRoundedRect(QRectF(rect.left(), rect.top() + 12, 3,
                                     rect.height() - 24), 1.5, 1.5)
        name, sub, color = index.data(Qt.ItemDataRole.UserRole + 1)
        text_rect = rect.adjusted(14, 7, -8, -7)
        f = QFont(option.font); f.setPointSizeF(10.5); f.setWeight(QFont.Weight.DemiBold)
        p.setFont(f)
        p.setPen(QColor(TEXT))
        p.drawText(text_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop,
                   p.fontMetrics().elidedText(name, Qt.TextElideMode.ElideRight,
                                              int(text_rect.width())))
        f2 = QFont(option.font); f2.setPointSizeF(8.5)
        p.setFont(f2)
        p.setPen(QColor(color))
        p.drawText(text_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignBottom, "●")
        p.setPen(QColor(MUTED))
        p.drawText(text_rect.adjusted(14, 0, 0, 0),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignBottom,
                   p.fontMetrics().elidedText(sub, Qt.TextElideMode.ElideRight,
                                              int(text_rect.width() - 14)))
        p.restore()


# ---------------- main window: pages ----------------

class DevicePage(QWidget):
    """The middle for a device: header, preset bar, and the key layout."""

    def __init__(self):
        super().__init__(objectName="Page")
        v = QVBoxLayout(self)
        v.setContentsMargins(26, 22, 26, 18)
        v.setSpacing(12)

        head = QHBoxLayout()
        titles = QVBoxLayout()
        self.title = QLabel(objectName="H1")
        titles.addWidget(self.title)
        self.status = QLabel(objectName="Muted")
        titles.addWidget(self.status)
        head.addLayout(titles, 1)
        self.learn = QPushButton("Learn layout…")
        self.learn.setToolTip("Press every key on the device to build its layout")
        head.addWidget(self.learn)
        self.arrange = QPushButton("Arrange", checkable=True)
        self.arrange.setToolTip("Drag keys into place; right-click a key to rename, "
                                "resize or remove it")
        head.addWidget(self.arrange)
        v.addLayout(head)

        bar = QHBoxLayout()
        bar.addWidget(QLabel("Preset"))
        self.preset = QComboBox()
        self.preset.setMinimumWidth(220)
        bar.addWidget(self.preset)
        self.preset_menu = QPushButton("⋯", objectName="Ghost")
        self.preset_menu.setToolTip("Preset actions")
        bar.addWidget(self.preset_menu)
        bar.addSpacing(10)
        self.used_by = QHBoxLayout()
        self.used_by.setSpacing(6)
        bar.addLayout(self.used_by)
        bar.addStretch(1)
        self.save = QPushButton("Save", objectName="Primary")
        self.save.setEnabled(False)
        bar.addWidget(self.save)
        v.addLayout(bar)

        self.banner = QFrame(objectName="Banner")
        b = QHBoxLayout(self.banner)
        b.setContentsMargins(12, 6, 8, 6)
        self.banner_text = QLabel()
        self.banner_text.setWordWrap(True)
        b.addWidget(self.banner_text, 1)
        self.banner_button = QPushButton()
        b.addWidget(self.banner_button)
        self.banner.hide()
        v.addWidget(self.banner)

        card = QFrame(objectName="Card")
        c = QVBoxLayout(card)
        c.setContentsMargins(6, 6, 6, 6)
        self.canvas = KeyCanvas()
        scroll = QScrollArea(widgetResizable=True)
        scroll.setWidget(self.canvas)
        c.addWidget(scroll)
        v.addWidget(card, 1)

        self.extra_title = QLabel("MAPPED BUT NOT IN THE LAYOUT", objectName="Section")
        self.extra_title.setContentsMargins(0, 0, 0, 0)
        v.addWidget(self.extra_title)
        self.extra = QHBoxLayout()
        self.extra.setSpacing(6)
        v.addLayout(self.extra)

    def set_banner(self, text, button=None, slot=None):
        if not text:
            self.banner.hide()
            return
        self.banner_text.setText(text)
        try:
            self.banner_button.clicked.disconnect()
        except TypeError:
            pass
        self.banner_button.setVisible(bool(button))
        if button:
            self.banner_button.setText(button)
            self.banner_button.clicked.connect(slot)
        self.banner.show()


class RulesPage(QWidget):
    """Game rules: which running program switches which device to which preset.

    Edited in memory and written to config.txt on Save, in the same format the
    switcher reads, grouped by device with DEFAULT last.
    """

    changed = pyqtSignal()

    def __init__(self, window):
        super().__init__(objectName="Page")
        self.win = window
        self.rules = []          # [[process, device, preset]]
        self.dirty = False
        v = QVBoxLayout(self)
        v.setContentsMargins(26, 22, 26, 18)
        v.setSpacing(10)

        head = QHBoxLayout()
        titles = QVBoxLayout()
        titles.addWidget(QLabel("Game rules", objectName="H1"))
        sub = QLabel("While a program runs, its device switches to the chosen preset. "
                     "Checked top to bottom — the first running one wins; “Nothing "
                     "else running” is the fallback.", objectName="Muted")
        sub.setWordWrap(True)
        titles.addWidget(sub)
        head.addLayout(titles, 1)
        self.add_device = QPushButton("Add a device…")
        self.add_device.clicked.connect(self.add_device_rules)
        head.addWidget(self.add_device, 0, Qt.AlignmentFlag.AlignTop)
        self.revert = QPushButton("Revert")
        self.revert.setToolTip("Reload config.txt from disk, dropping unsaved changes")
        self.revert.clicked.connect(self.reload)
        head.addWidget(self.revert, 0, Qt.AlignmentFlag.AlignTop)
        self.save_button = QPushButton("Save", objectName="Primary")
        self.save_button.setEnabled(False)
        self.save_button.clicked.connect(self.save)
        head.addWidget(self.save_button, 0, Qt.AlignmentFlag.AlignTop)
        v.addLayout(head)

        self.problems = QLabel()
        self.problems.setWordWrap(True)
        v.addWidget(self.problems)

        scroll = QScrollArea(widgetResizable=True)
        self.body = QWidget()
        self.body_layout = QVBoxLayout(self.body)
        self.body_layout.setContentsMargins(0, 0, 8, 0)
        self.body_layout.setSpacing(14)
        scroll.setWidget(self.body)
        self.scroll = scroll
        v.addWidget(scroll, 1)
        self.sections = {}

    # data -----------------------------------------------------------------
    def reload(self):
        if self.dirty and QMessageBox.question(
                self, "Revert", "Drop your unsaved rule changes?") \
                != QMessageBox.StandardButton.Yes:
            return
        self.rules = []
        if CONFIG_FILE.is_file():
            for line in CONFIG_FILE.read_text().splitlines():
                line = line.split("#", 1)[0].strip()
                if not line:
                    continue
                parts = [p.strip() for p in line.split("|")]
                while len(parts) < 3:
                    parts.append("")
                self.rules.append(parts[:3])
        self.set_dirty(False)
        self.rebuild()

    def devices(self):
        return list(dict.fromkeys(r[1] for r in self.rules if r[1]))

    def set_dirty(self, dirty):
        self.dirty = dirty
        self.save_button.setEnabled(dirty)
        self.save_button.setText("Save" + (" •" if dirty else ""))
        self.changed.emit()

    def touch(self):
        self.set_dirty(True)
        self.check()

    def ordered(self, device):
        """A device's rules, DEFAULT moved to the end where it reads right."""
        rows = [r for r in self.rules if r[1] == device]
        return [r for r in rows if r[0] != DEFAULT_KEY] + \
            [r for r in rows if r[0] == DEFAULT_KEY]

    def check(self):
        problems, seen = [], set()
        for proc, device, preset in self.rules:
            if not proc or not preset:
                problems.append(f"{short_name(device)}: a rule is incomplete and is "
                                "skipped")
            elif not preset_exists(device, preset):
                problems.append(f"{short_name(device)}: preset “{preset}” doesn't exist")
            key = (proc.lower(), device)
            if proc and key in seen:
                problems.append(f"{short_name(device)}: “{proc}” is listed twice — the "
                                "first one wins")
            seen.add(key)
        if problems:
            more = f" (+{len(problems) - 5} more)" if len(problems) > 5 else ""
            self.problems.setText(f"<span style='color:{BAD}'>⚠ "
                                  + "<br>⚠ ".join(problems[:5]) + more + "</span>")
            self.problems.show()
        else:
            self.problems.hide()

    # building -------------------------------------------------------------
    def rebuild(self):
        clear_layout(self.body_layout)
        self.sections = {}
        for device in self.devices():
            self.body_layout.addWidget(self.section(device))
        if not self.rules:
            empty = QLabel("No rules yet. Use “Add a device…” to start.", objectName="Muted")
            self.body_layout.addWidget(empty)
        self.body_layout.addStretch(1)
        self.check()

    def section(self, device):
        card = QFrame(objectName="Card")
        v = QVBoxLayout(card)
        v.setContentsMargins(14, 10, 14, 12)
        v.setSpacing(6)
        head = QHBoxLayout()
        name = QPushButton(short_name(device), objectName="Ghost")
        name.setStyleSheet(f"font-size: 12pt; font-weight: 600; color: {TEXT};")
        name.setToolTip(f"{device}\nOpen this device")
        name.clicked.connect(lambda _c=False, d=device: self.win.show_device(d))
        head.addWidget(name)
        head.addStretch(1)
        add = QPushButton("＋ Add game")
        menu = QMenu(add)
        menu.addAction("From Steam library…", lambda d=device: self.add_from_steam(d))
        menu.addAction("From a running program…", lambda d=device: self.add_from_process(d))
        menu.addAction("Type a program name", lambda d=device: self.add_rule(d, ""))
        if not any(r[0] == DEFAULT_KEY for r in self.rules if r[1] == device):
            menu.addSeparator()
            menu.addAction("Add “Nothing else running” fallback",
                           lambda d=device: self.add_default(d))
        add.setMenu(menu)
        head.addWidget(add)
        v.addLayout(head)
        for rule in self.ordered(device):
            v.addLayout(self.rule_row(rule))
        self.sections[device] = card
        return card

    def rule_row(self, rule):
        proc, device, preset = rule
        row = QHBoxLayout()
        row.setSpacing(6)
        if proc == DEFAULT_KEY:
            label = QLabel("Nothing else running", objectName="Muted")
            label.setMinimumWidth(300)
            row.addWidget(label, 1)
        else:
            edit = QLineEdit(proc)
            edit.setPlaceholderText("program name or part of its command line")
            edit.setProperty("bad", not proc)
            edit.setToolTip("Matched against each running program's full command "
                            "line, ignoring case — a distinctive part is enough")

            def proc_edited(text, r=rule, e=edit):
                r[0] = text.strip()
                e.setProperty("bad", not r[0])
                e.style().unpolish(e); e.style().polish(e)
                self.touch()
            edit.textEdited.connect(proc_edited)
            row.addWidget(edit, 1)
        combo = NoScrollComboBox()     # the wheel scrolls the page, not the preset
        combo.setMinimumWidth(200)
        presets = presets_for(device)
        combo.addItems(presets)
        if preset and preset not in presets:
            combo.addItem(preset)
        combo.setCurrentText(preset)
        missing = bool(preset) and not preset_exists(device, preset)
        combo.setProperty("bad", missing or not preset)
        if missing:
            combo.setToolTip(f"“{preset}” doesn't exist for this device yet")

        def preset_picked(text, r=rule, c=combo):
            r[2] = text
            c.setProperty("bad", not preset_exists(r[1], text))
            c.style().unpolish(c); c.style().polish(c)
            self.touch()
        combo.currentTextChanged.connect(preset_picked)
        row.addWidget(combo)
        edit_preset = QPushButton("✎", objectName="Ghost")
        edit_preset.setToolTip("Open this preset")
        edit_preset.clicked.connect(
            lambda _c=False, r=rule: self.win.show_device(r[1], r[2]))
        row.addWidget(edit_preset)
        movable = proc != DEFAULT_KEY
        for text, delta, tip in (("▲", -1, "Move up"), ("▼", 1, "Move down")):
            button = QPushButton(text, objectName="Ghost")
            button.setToolTip(tip)
            button.setEnabled(movable)
            button.clicked.connect(lambda _c=False, r=rule, d=delta: self.move(r, d))
            row.addWidget(button)
        remove = QPushButton("✕", objectName="Ghost")
        remove.setToolTip("Remove this rule")
        remove.clicked.connect(lambda _c=False, r=rule: self.remove(r))
        row.addWidget(remove)
        return row

    # editing --------------------------------------------------------------
    def move(self, rule, delta):
        peers = [r for r in self.ordered(rule[1]) if r[0] != DEFAULT_KEY]
        i = next(n for n, r in enumerate(peers) if r is rule)
        j = i + delta
        if not 0 <= j < len(peers):
            return
        other = peers[j]
        a = next(n for n, r in enumerate(self.rules) if r is rule)
        b = next(n for n, r in enumerate(self.rules) if r is other)
        self.rules[a], self.rules[b] = self.rules[b], self.rules[a]
        self.touch()
        self.rebuild()

    def insert(self, rule):
        """Add above the device's fallback, so DEFAULT stays the last resort."""
        self.rules.append(rule)
        self.touch()

    def add_rule(self, device, proc):
        preset = preset_for_process(device, proc)
        if proc and preset and not preset_exists(device, preset):
            base = choose_base_preset(self, device, f"“{preset}”")
            if base is not None:
                ok, message = create_preset_from(device, preset, base)
                self.win.notify(message)
                self.win.presets_changed(device)
        self.insert([proc, device, preset])
        self.rebuild()

    def add_default(self, device):
        if not preset_exists(device, DEFAULT_PRESET):
            write_empty_preset(PRESET_DIR / device / f"{DEFAULT_PRESET}.json", device)
            self.win.presets_changed(device)
        self.insert([DEFAULT_KEY, device, DEFAULT_PRESET])
        self.rebuild()

    def add_from_process(self, device):
        dialog = ProcessPicker(self)
        if dialog.exec() and dialog.choice:
            self.add_rule(device, dialog.choice)

    def add_from_steam(self, device):
        dialog = SteamPicker([r[0] for r in self.rules], self, presets_for(device), device)
        if not dialog.exec() or not dialog.chosen:
            return
        by_norm = {normalize(p): p for p in presets_for(device)}
        wanted = [by_norm.get(normalize(game), safe_preset_name(game))
                  for game, _process in dialog.chosen]
        needed = [p for p in wanted if not preset_exists(device, p)]
        base = DEFAULT_PRESET
        if needed and dialog.create_presets.isChecked():
            base = choose_base_preset(self, device, f"{len(needed)} new preset(s)"
                                      if len(needed) > 1 else f"“{needed[0]}”")
            if base is None:
                return
        created, failed, missing = [], [], []
        for game, process in dialog.chosen:
            preset = by_norm.get(normalize(game), safe_preset_name(game))
            if not preset_exists(device, preset):
                if dialog.create_presets.isChecked():
                    ok, message = create_preset_from(device, preset, base)
                    (created if ok else failed).append(message)
                else:
                    missing.append(preset)
            self.rules.append([process, device, preset])
        self.touch()
        self.win.presets_changed(device)
        self.rebuild()
        parts = [f"Added {len(dialog.chosen)} game(s)"]
        if created:
            parts.append(f"{len(created)} preset(s) copied from “{base}”")
        if failed:
            parts.append(f"{len(failed)} failed: " + "; ".join(failed[:3]))
        if missing:
            parts.append("still need presets: " + ", ".join(missing[:5]))
        if dialog.reload_after.isChecked():
            parts.append(self.save() or "")
        self.win.notify(" — ".join(p for p in parts if p))

    def remove(self, rule):
        device, preset = rule[1], rule[2]
        others = [r for r in self.rules if r is not rule and r[1] == device and r[2] == preset]
        orphan = (preset and preset != DEFAULT_PRESET and not others
                  and preset_exists(device, preset))
        box = QMessageBox(self)
        box.setWindowTitle("Remove rule")
        who = "the fallback" if rule[0] == DEFAULT_KEY else f"“{rule[0] or '(empty)'}”"
        box.setText(f"Remove {who} from {short_name(device)}?")
        box.setStandardButtons(QMessageBox.StandardButton.Yes
                               | QMessageBox.StandardButton.No)
        checkbox = None
        if orphan:
            checkbox = QCheckBox(f"Also delete the preset “{preset}” (nothing else uses it)")
            checkbox.setToolTip(f"Moved to {trash_dir()}, so it can be put back")
            box.setCheckBox(checkbox)
        if box.exec() != QMessageBox.StandardButton.Yes:
            return
        self.rules = [r for r in self.rules if r is not rule]
        if checkbox and checkbox.isChecked():
            ok, message = delete_preset(device, preset)
            self.win.notify(message)
            self.win.presets_changed(device)
        self.touch()
        self.rebuild()

    def add_device_rules(self):
        have = set(self.devices())
        candidates = [d for d in all_device_names() if d not in have]
        if not candidates:
            QMessageBox.information(self, "Add a device",
                                    "Every device with presets already has rules.")
            return
        labels = [short_name(d) for d in candidates]
        label, ok = QInputDialog.getItem(self, "Add a device",
                                         "Add rules for:", labels, 0, False)
        if not ok:
            return
        self.add_default(candidates[labels.index(label)])

    def save(self):
        """Write config.txt (keeping config.txt.bak) and restart the switcher.
        Returns a short message, or None when nothing was written."""
        incomplete = [r for r in self.rules if not (r[0] and r[1] and r[2])]
        if incomplete and QMessageBox.question(
                self, "Incomplete rules",
                f"{len(incomplete)} incomplete rule(s) will be dropped. Save anyway?") \
                != QMessageBox.StandardButton.Yes:
            return None
        if CONFIG_FILE.is_file():
            shutil.copy2(CONFIG_FILE, CONFIG_FILE.with_suffix(".txt.bak"))
        lines = [HEADER]
        for device in sorted({r[1] for r in self.rules if r[1]}):
            entries = [r for r in self.ordered(device) if r[0] and r[2]]
            if not entries:
                continue
            lines.append(f"\n# {device}\n")
            for proc, _device, preset in entries:
                if proc == DEFAULT_KEY:
                    lines.append("# fallback when nothing above is running:\n")
                lines.append(f"{proc}|{device}|{preset}\n")
        CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        CONFIG_FILE.write_text("".join(lines))
        self.rules = [r for r in self.rules if r not in incomplete]
        self.set_dirty(False)
        self.rebuild()
        message = f"Saved {CONFIG_FILE.name} — " + reload_switcher()
        self.win.notify(message)
        self.win.rules_changed()
        return message

    def scroll_to(self, device):
        card = self.sections.get(device)
        if card:
            QTimer.singleShot(0, lambda: self.scroll.ensureWidgetVisible(card, 0, 40))


class HiddenPage(QWidget):
    """Devices hidden from the sidebar, with a way to bring each one back."""

    def __init__(self, window):
        super().__init__(objectName="Page")
        self.win = window
        v = QVBoxLayout(self)
        v.setContentsMargins(26, 22, 26, 18)
        v.setSpacing(10)
        v.addWidget(QLabel("Hidden devices", objectName="H1"))
        sub = QLabel("Hidden devices are only left out of the list — they still switch "
                     "presets as usual. Right-click a device in the list to hide it.",
                     objectName="Muted")
        sub.setWordWrap(True)
        v.addWidget(sub)
        self.body = QVBoxLayout()
        self.body.setSpacing(8)
        v.addLayout(self.body)
        v.addStretch(1)
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)

    def refresh(self):
        # Hold focus here while the cards are replaced: if a deleted button had
        # it, Qt hands focus on — possibly to the device list, which then
        # selects its first device by itself and the page flips away.
        self.setFocus()
        clear_layout(self.body)
        hidden = sorted(self.win.hidden, key=short_name)
        if not hidden:
            self.body.addWidget(QLabel("Nothing is hidden.", objectName="Muted"))
            return
        for device in hidden:
            card = QFrame(objectName="Card")
            row = QHBoxLayout(card)
            row.setContentsMargins(14, 8, 10, 8)
            name, sub, color = self.win.device_text(device)
            label = QLabel(f"<b>{name}</b><br><span style='color:{color}'>●</span> "
                           f"<span style='color:{MUTED}'>{sub}</span>")
            label.setToolTip(device)
            row.addWidget(label, 1)
            show = QPushButton("Show again")
            show.clicked.connect(lambda _c=False, d=device: self.win.unhide_device(d))
            row.addWidget(show)
            self.body.addWidget(card)


class StatusPage(QWidget):
    """The two services, their controls, and their logs."""

    def __init__(self, window):
        super().__init__(objectName="Page")
        self.win = window
        self.procs = {}
        v = QVBoxLayout(self)
        v.setContentsMargins(26, 22, 26, 18)
        v.setSpacing(12)
        head = QHBoxLayout()
        head.addWidget(QLabel("Status", objectName="H1"))
        head.addStretch(1)
        self.version = QLabel(f"TuxSwitch {ENGINE.VERSION}", objectName="Muted")
        self.version.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        head.addWidget(self.version)
        v.addLayout(head)

        self.access = QFrame(objectName="Banner")
        b = QHBoxLayout(self.access)
        b.setContentsMargins(12, 8, 8, 8)
        self.access_text = QLabel()
        self.access_text.setWordWrap(True)
        b.addWidget(self.access_text, 1)
        self.access_fix = QPushButton()
        self.access_fix.clicked.connect(self.fix_access)
        b.addWidget(self.access_fix)
        self.access_later = QPushButton("Not now", objectName="Ghost")
        self.access_later.setToolTip("Stop offering OpenRazer (the installer still offers it)")
        self.access_later.clicked.connect(self.dismiss_openrazer)
        b.addWidget(self.access_later)
        self.access.hide()
        v.addWidget(self.access)

        cards = QHBoxLayout()
        cards.setSpacing(12)

        sw = QFrame(objectName="Card")
        s = QVBoxLayout(sw)
        s.setContentsMargins(16, 14, 16, 14)
        s.addWidget(QLabel("<b>Auto-switch</b>"))
        self.sw_state = QLabel()
        s.addWidget(self.sw_state)
        hint = QLabel("Watches running programs and applies the matching preset. "
                      f"User service {SERVICE}.", objectName="Muted")
        hint.setWordWrap(True)
        s.addWidget(hint)
        row = QHBoxLayout()
        for label, args in (("Start", ("start",)), ("Stop", ("stop",)),
                            ("Restart", ("restart",))):
            button = QPushButton(label)
            button.clicked.connect(lambda _c=False, a=args: self.service(a))
            row.addWidget(button)
        s.addLayout(row)
        self.login = QCheckBox("Start at login")
        self.login.clicked.connect(
            lambda on: self.service(("enable", "--now") if on else ("disable",)))
        s.addWidget(self.login)
        s.addStretch(1)
        cards.addWidget(sw, 1)

        en = QFrame(objectName="Card")
        e = QVBoxLayout(en)
        e.setContentsMargins(16, 14, 16, 14)
        e.addWidget(QLabel("<b>Remapping engine</b>"))
        self.en_state = QLabel()
        self.en_state.setWordWrap(True)
        e.addWidget(self.en_state)
        hint = QLabel(f"Grabs the devices and runs the mappings. System service "
                      f"{ENGINE_SERVICE}.", objectName="Muted")
        hint.setWordWrap(True)
        e.addWidget(hint)
        row = QHBoxLayout()
        restart = QPushButton("Restart engine")
        restart.setToolTip("Only needed if something misbehaves. Needs root"
                           + (" (passwordless sudo is set up)." if passwordless_sudo()
                              else ": your desktop will ask for a password."))
        restart.clicked.connect(self.restart_engine)
        row.addWidget(restart)
        release = QPushButton("Release all keys")
        release.setToolTip("Send a key-up for everything the engine is holding down")
        release.clicked.connect(lambda: self.win.notify(
            "released every key the engine held" if release_all_keys()
            else "the engine didn't answer"))
        row.addWidget(release)
        unstick = QPushButton("Unstick keys…")
        unstick.setToolTip("A key whose release never arrived stays down in every "
                           "application. This makes the device disconnect and come "
                           "back, which clears it.")
        unstick.clicked.connect(self.unstick_keys)
        row.addWidget(unstick)
        e.addLayout(row)
        e.addStretch(1)
        cards.addWidget(en, 1)
        v.addLayout(cards)

        logs = QHBoxLayout()
        logs.addWidget(QLabel("<b>Log</b>"))
        self.which = QComboBox()
        self.which.addItems(["Auto-switch", "Engine"])
        self.which.currentIndexChanged.connect(self.show_log)
        logs.addWidget(self.which)
        logs.addStretch(1)
        v.addLayout(logs)
        self.logs = QStackedWidget()
        for unit, user in ((SERVICE, True), (ENGINE_SERVICE, False)):
            view = QPlainTextEdit(readOnly=True)
            view.setMaximumBlockCount(800)
            self.logs.addWidget(view)
            self.follow(unit, user, view)
        v.addWidget(self.logs, 1)

    def follow(self, unit, user, view):
        proc = QProcess(self)
        proc.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        proc.readyReadStandardOutput.connect(
            lambda: [view.appendPlainText(line) for line in
                     bytes(proc.readAllStandardOutput()).decode("utf-8", "replace")
                     .splitlines()])
        proc.start("journalctl", (["--user"] if user else [])
                   + ["-u", unit, "-n", "80", "-f", "--no-pager", "-o", "short"])
        self.procs[unit] = proc

    def show_log(self, index):
        self.logs.setCurrentIndex(index)

    def refresh_access(self, report):
        offer = report["offer_openrazer"] and not load_gui_state().get("openrazer_dismissed")
        lines = []
        if offer:
            lines.append(
                f"<b>Razer gear found</b> ({', '.join(report['razer'])}). OpenRazer, the "
                "open-source Razer driver for lighting, DPI, polling rate and battery "
                "(Polychromatic, RazerGenie), isn't installed. TuxSwitch works without it.")
        for group in report["missing"]:
            why = ("OpenRazer only works" if group == openrazer_group()
                   else "Recording keys and learning layouts only work")
            lines.append(f"{why} if you are in the <tt>{group}</tt> group.")
        if report["relogin"]:
            lines.append("Log out and back in to finish: you were added to "
                         + ", ".join(f"<tt>{g}</tt>" for g in report["relogin"]) + ".")
        if not lines:
            self.access.hide()
            return
        self.access_text.setText("<br>".join(lines))
        self.access_fix.setText("Install OpenRazer…" if offer else "Fix groups…")
        self.access_fix.setVisible(offer or bool(report["missing"]))
        self.access_later.setVisible(offer)
        self.access_offer = offer
        self.access.show()

    def fix_access(self):
        # Clicking the button is the yes, so the installer doesn't ask again
        # (the package manager and sudo still do).
        args = ("--openrazer",) if getattr(self, "access_offer", False) else ()
        self.win.notify("the setup opened in a terminal window" if launch_access_setup(*args)
                        else f"install.sh is missing from {SCRIPT_DIR}")

    def dismiss_openrazer(self):
        save_gui_state({"openrazer_dismissed": True})
        self.win.update_access_hint()

    def refresh(self, status):
        active = systemctl("is-active", SERVICE, check_output=True)
        enabled = systemctl("is-enabled", SERVICE, check_output=True)
        color = GOOD if active == "active" else BAD
        self.sw_state.setText(f"<span style='color:{color}; font-size:13pt'>● {active}</span>")
        self.login.setChecked(enabled == "enabled")
        running = status.get("version")
        self.version.setText(f"TuxSwitch {ENGINE.VERSION}" + (
            f" · engine {running}" if running and running != ENGINE.VERSION else ""))
        if status.get("ok"):
            paused = status.get("paused")
            devices = status.get("devices") or []
            lines = "<br>".join(
                f"{short_name(d['device'])}: <b>{d['preset']}</b> "
                f"<span style='color:{MUTED}'>({len(d['nodes'])} interface(s)"
                f"{', Razer driver mode' if d.get('driver_mode') else ''})</span>"
                for d in devices) or f"<span style='color:{MUTED}'>no preset applied yet</span>"
            state = ("paused", WARN) if paused else ("running", GOOD)
            self.en_state.setText(f"<span style='color:{state[1]}; font-size:13pt'>● "
                                  f"{state[0]}</span><br>{lines}")
        else:
            self.en_state.setText(
                f"<span style='color:{BAD}; font-size:13pt'>● not answering</span><br>"
                f"<span style='color:{MUTED}'>{status.get('error', '')}</span>")

    def service(self, args):
        code, out = systemctl(*args, SERVICE)
        self.win.notify(f"auto-switch {' '.join(args)}: " + ("ok" if code == 0 else out))
        self.win.refresh_status()

    def restart_engine(self):
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            code, out, how = run_privileged(["systemctl", "restart", ENGINE_SERVICE])
        finally:
            QApplication.restoreOverrideCursor()
        self.win.notify("engine restarted" if code == 0 else
                        "engine NOT restarted (authorization declined)" if how == "denied"
                        else f"engine restart failed: {(out or '').strip()[:120]}")
        QTimer.singleShot(1500, self.win.refresh_status)

    def unstick_keys(self):
        devices = [d for d in all_device_names() if device_nodes(d)]
        if not devices:
            QMessageBox.information(self, "No devices", "No input devices were found.")
            return
        every = "All devices"
        choices = devices + ([every] if len(devices) > 1 else [])
        current = self.win.device if self.win.device in choices else choices[0]
        choice, ok = QInputDialog.getItem(
            self, "Unstick keys",
            "A key whose release never arrived stays down for the whole session, in "
            "every application.\n\nKey state belongs to the device that sent it, so "
            "the fix is to make it disconnect and come back. It will be unavailable "
            "for a second or two.\n\nWhich device has the stuck key?",
            choices, choices.index(current), False)
        if not ok:
            return
        targets = devices if choice == every else [choice]
        paused = bool(engine_send("pause", seconds=30).get("ok"))
        release_all_keys()
        done, failed = [], []
        try:
            for name in targets:
                good, message = reset_input_device(name)
                (done if good else failed).append(message)
            time.sleep(2.5)
        finally:
            if paused:
                engine_send("resume")
        self.win.notify("; ".join(done + [f"failed: {f}" for f in failed]))
        if failed and not done:
            QMessageBox.warning(self, "Could not reset the device", "\n".join(failed))

    def stop(self):
        for proc in self.procs.values():
            proc.kill()
            proc.waitForFinished(1000)


# ---------------- main window ----------------

class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(DISPLAY_NAME)
        self.resize(1320, 800)
        self.device = None
        self.preset_name = None
        self.data = None
        self.dirty = False
        self.generated = False
        self.connected = set()
        self.status_cache = {}
        self.declined_defaults = set()
        self.watcher = None
        # Hidden from the sidebar only; switching is unaffected.
        self.hidden = set(load_gui_state().get("hidden_devices") or [])

        root = QWidget()
        h = QHBoxLayout(root)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(0)

        side = QFrame(objectName="Sidebar")
        side.setFixedWidth(250)
        s = QVBoxLayout(side)
        s.setContentsMargins(0, 8, 0, 12)
        brand_row = QHBoxLayout()
        brand_row.setContentsMargins(18, 10, 0, 6)
        brand_row.setSpacing(10)
        logo = QLabel()
        logo_icon = QIcon(str(SCRIPT_DIR / "icons" / f"{APP_NAME}.svg"))
        if not logo_icon.isNull():
            logo.setPixmap(logo_icon.pixmap(28, 28))
            brand_row.addWidget(logo)
        brand_row.addWidget(QLabel("TuxSwitch", objectName="H2"))
        brand_row.addStretch(1)
        s.addLayout(brand_row)
        s.addWidget(QLabel("DEVICES", objectName="Section"))
        self.devices = QListWidget()
        self.devices.setItemDelegate(DeviceDelegate(self.devices))
        self.devices.setMouseTracking(True)
        self.devices.currentRowChanged.connect(self.device_chosen)
        self.devices.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.devices.customContextMenuRequested.connect(self.device_menu)
        s.addWidget(self.devices, 1)
        s.addWidget(QLabel("SWITCHING", objectName="Section"))
        self.nav = QListWidget()
        self.nav.addItems(["Game rules", "Status", "Hidden devices"])
        self.nav.setFixedHeight(124)
        self.nav.currentRowChanged.connect(self.nav_chosen)
        s.addWidget(self.nav)
        self.engine_dot = QPushButton(objectName="Ghost")
        self.engine_dot.setStyleSheet("text-align: left; padding-left: 18px;")
        self.engine_dot.clicked.connect(lambda: self.nav.setCurrentRow(1))
        s.addWidget(self.engine_dot)
        h.addWidget(side)

        self.center = QStackedWidget()
        self.page = DevicePage()
        self.rules = RulesPage(self)
        self.status_page = StatusPage(self)
        self.hidden_page = HiddenPage(self)
        for widget in (self.page, self.rules, self.status_page, self.hidden_page):
            self.center.addWidget(widget)
        h.addWidget(self.center, 1)

        self.panel = MappingPanel()
        h.addWidget(self.panel)
        self.setCentralWidget(root)

        p = self.page
        p.preset.currentTextChanged.connect(self.preset_chosen)
        p.canvas.selected.connect(self.key_chosen)
        p.canvas.changed.connect(self.layout_changed)
        p.learn.clicked.connect(self.learn_layout)
        p.arrange.toggled.connect(self.toggle_arrange)
        p.save.clicked.connect(self.save_preset)
        p.preset_menu.clicked.connect(self.preset_actions)
        self.dpi_mouse = None
        self.panel.dpi_save.clicked.connect(self.save_dpi_steps)
        self.panel.dpi_steps.returnPressed.connect(self.save_dpi_steps)
        self.panel.dpi_notify.toggled.connect(self.toggle_dpi_notify)
        self.panel.edited.connect(self.output_edited)
        self.rules.changed.connect(self.update_nav)
        QShortcut(QKeySequence.StandardKey.Save, self, activated=self.save_current)

        self.rules.reload()
        self.refresh_status()
        self.fill_devices()
        self.warn_about_other_configs()
        report = self.update_access_hint()
        if report["offer_openrazer"] and not load_gui_state().get("openrazer_dismissed"):
            self.notify("Razer gear found: OpenRazer can be installed from the Status page")
        elif report["missing"]:
            self.notify("Not every input device is readable: see the Status page to fix it")
        self.timer = QTimer(self, interval=3000, timeout=self.refresh_status)
        self.timer.start()

    def notify(self, message):
        if message:
            self.statusBar().showMessage(message, 12000)

    def update_access_hint(self):
        """Mark the Status entry while device access needs something done."""
        report = access_report()
        offer = report["offer_openrazer"] and not load_gui_state().get("openrazer_dismissed")
        self.nav.item(1).setText("Status  ●" if offer or report["missing"] else "Status")
        self.status_page.refresh_access(report)
        return report

    # sidebar --------------------------------------------------------------
    def refresh_status(self):
        status = engine_send("status")
        self.status_cache = {d["device"]: d for d in status.get("devices") or []}
        if status.get("ok"):
            state, color = (("paused", WARN) if status.get("paused") else ("running", GOOD))
        else:
            state, color = "not running", BAD
        self.engine_dot.setText(f"●  Engine {state}")
        self.engine_dot.setStyleSheet(f"text-align: left; padding-left: 18px; color: {color};")
        for row in range(self.devices.count()):
            item = self.devices.item(row)
            item.setData(Qt.ItemDataRole.UserRole + 1,
                         self.device_text(item.data(Qt.ItemDataRole.UserRole)))
        if self.device and self.center.currentWidget() is self.page:
            self.update_device_status()
        if self.watcher:
            self.watcher.ensure()
        if self.center.currentWidget() is self.status_page:
            self.status_page.refresh(status)
            self.update_access_hint()

    def device_text(self, device):
        live = self.status_cache.get(device)
        if live:
            return short_name(device), live["preset"], GOOD
        if device in self.connected:
            return short_name(device), "connected", MUTED
        return short_name(device), "not connected", BORDER

    def fill_devices(self, select=None):
        kinds = dict(ENGINE.mappable_devices())
        self.connected = set(kinds)
        with_presets = [d for d in known_devices() if presets_for(d)]
        in_rules = [d for d in self.rules.devices() if d not in with_presets]
        useful = {n for n, k in kinds.items() if set(k) & {"keyboard", "mouse", "gamepad"}}
        names = with_presets + in_rules + sorted(useful - set(with_presets) - set(in_rules))
        names = [n for n in names if n not in self.hidden]
        select = select or self.device or load_gui_state().get("device")
        self.devices.blockSignals(True)
        self.devices.clear()
        for name in names:
            item = QListWidgetItem()
            item.setData(Qt.ItemDataRole.UserRole, name)
            item.setData(Qt.ItemDataRole.UserRole + 1, self.device_text(name))
            item.setToolTip(name)
            self.devices.addItem(item)
        self.devices.blockSignals(False)
        if names:
            self.devices.setCurrentRow(names.index(select) if select in names else 0)

    def update_nav(self):
        item = self.nav.item(0)
        item.setText("Game rules" + ("  •" if self.rules.dirty else ""))
        hidden = len(getattr(self, "hidden", ()))
        self.nav.item(2).setText("Hidden devices" + (f"  ({hidden})" if hidden else ""))

    def nav_chosen(self, row):
        if row < 0:
            return
        self.nav.setFocus()   # never leave focus to drift into the device list
        self.devices.blockSignals(True)
        self.devices.setCurrentRow(-1)
        self.devices.clearSelection()
        self.devices.blockSignals(False)
        self.center.setCurrentWidget(
            (self.rules, self.status_page, self.hidden_page)[row])
        if row == 2:
            self.hidden_page.refresh()
        self.panel.hide()
        if row == 1:
            self.refresh_status()

    def device_menu(self, pos):
        item = self.devices.itemAt(pos)
        if item is None:
            return
        device = item.data(Qt.ItemDataRole.UserRole)
        menu = QMenu(self)
        hide = menu.addAction(f"Hide “{short_name(device)}” from the list")
        if menu.exec(self.devices.viewport().mapToGlobal(pos)) is hide:
            self.hide_device(device)

    def hide_device(self, device):
        if device == self.device and not self.confirm_discard():
            return
        self.hidden.add(device)
        save_gui_state({"hidden_devices": sorted(self.hidden)})
        if device == self.device:
            if self.watcher:
                self.watcher.stop()
                self.watcher = None
            self.device = None
            self.preset_name = None
            self.data = None
        self.fill_devices()
        self.update_nav()
        if self.devices.count() == 0:
            self.nav.setCurrentRow(2)
        self.notify(f"Hid “{short_name(device)}” — it still switches presets; "
                    "Hidden devices brings it back")

    def unhide_device(self, device, open_it=True):
        self.hidden.discard(device)
        save_gui_state({"hidden_devices": sorted(self.hidden)})
        self.fill_devices(select=self.device)
        self.update_nav()
        if self.center.currentWidget() is self.hidden_page:
            self.hidden_page.refresh()
        if open_it:
            self.show_device(device)

    def show_device(self, device, preset=None):
        """Jump to a device (and preset) from elsewhere, e.g. a rule."""
        if device in self.hidden:          # asked for by name: bring it back
            self.unhide_device(device, open_it=False)
            self.notify(f"“{short_name(device)}” is shown in the list again")
        for row in range(self.devices.count()):
            if self.devices.item(row).data(Qt.ItemDataRole.UserRole) == device:
                if self.devices.currentRow() == row:
                    self.device_chosen(row)      # no signal when already current
                else:
                    self.devices.setCurrentRow(row)
                if self.device != device:        # change refused (unsaved edits)
                    return
                if preset and preset in presets_for(device):
                    self.page.preset.setCurrentText(preset)
                return

    def device_chosen(self, row):
        if row < 0:
            return
        device = self.devices.item(row).data(Qt.ItemDataRole.UserRole)
        if device != self.device and not self.confirm_discard():
            self.devices.blockSignals(True)
            for r in range(self.devices.count()):
                if self.devices.item(r).data(Qt.ItemDataRole.UserRole) == self.device:
                    self.devices.setCurrentRow(r)
            self.devices.blockSignals(False)
            return
        self.nav.blockSignals(True)
        self.nav.setCurrentRow(-1)
        self.nav.clearSelection()
        self.nav.blockSignals(False)
        self.center.setCurrentWidget(self.page)
        self.panel.show()
        self.device = device
        save_gui_state({"device": device})
        if self.watcher is None or self.watcher.device != device:
            if self.watcher:
                self.watcher.stop()
            self.page.canvas.held.clear()
            self.watcher = KeyWatcher(device, self)
            self.watcher.key.connect(self.physical_key)
        p = self.page
        p.title.setText(short_name(device))
        p.title.setToolTip(device)
        p.arrange.setChecked(False)
        self.show_dpi_settings()
        self.fill_presets()
        self.update_device_status()

    # DPI -----------------------------------------------------------------
    def show_dpi_settings(self):
        """DPI steps of the mouse on show, or else of the connected Razer mouse
        — DPI actions on a keypad change that one."""
        panel = self.panel
        if is_razer_mouse(self.device):
            mouse = self.device
        else:
            mouse = next(iter(sorted(set(ENGINE.razer_mice().values()))), None)
        self.dpi_mouse = mouse
        panel.dpi_box.setVisible(mouse is not None)
        if mouse is None:
            return
        panel.dpi_steps_label.setText(f"Steps for {short_name(mouse)}")
        panel.dpi_steps.setText(", ".join(str(d) for d in dpi_steps_for(mouse)))
        panel.dpi_notify.blockSignals(True)
        panel.dpi_notify.setChecked(load_devices().get("dpi_notifications", True) is not False)
        panel.dpi_notify.blockSignals(False)

    def save_dpi_steps(self):
        if not self.dpi_mouse:
            return
        text = self.panel.dpi_steps.text()
        try:
            values = [int(part) for part in re.split(r"[,\s]+", text.strip()) if part]
        except ValueError:
            values = None
        steps = ENGINE.valid_dpi_steps(values) if values else None
        if not steps:
            QMessageBox.warning(self, "DPI steps",
                                "Enter whole numbers from "
                                f"{ENGINE.DPI_MIN} to {ENGINE.DPI_MAX}, separated by "
                                "commas — for example 800, 1800, 4500.")
            return
        data = load_devices()
        devices = data.setdefault("devices", {})
        devices.setdefault(self.dpi_mouse, {})["dpi_steps"] = list(steps)
        try:
            save_devices(data)
        except OSError as exc:
            QMessageBox.warning(self, "DPI steps", f"Could not save: {exc}")
            return
        self.panel.dpi_steps.setText(", ".join(str(d) for d in steps))
        live = engine_send("dpi-steps", steps=ENGINE.dpi_steps_of(data)).get("ok")
        self.notify("DPI steps saved" + ("" if live else
                                         " (the engine picks them up on the next apply)"))

    def toggle_dpi_notify(self, on):
        data = load_devices()
        data["dpi_notifications"] = bool(on)
        try:
            save_devices(data)
        except OSError as exc:
            self.notify(f"could not save: {exc}")

    def fill_presets(self, select=None):
        p = self.page
        presets = presets_for(self.device)
        live = self.status_cache.get(self.device, {}).get("preset")
        for candidate in (select, live, DEFAULT_PRESET):
            if candidate in presets:
                select = candidate
                break
        p.preset.blockSignals(True)
        p.preset.clear()
        p.preset.addItems(presets)
        if select in presets:
            p.preset.setCurrentText(select)
        p.preset.blockSignals(False)
        self.preset_chosen(p.preset.currentText())

    def physical_key(self, code, down):
        canvas = self.page.canvas
        canvas.key_event(code, down)
        if down and canvas.arrange and not canvas.has_key(code):
            self.notify(f"{key_label(code)} ({ENGINE.code_name(code)}) isn't in the "
                        "layout — Learn layout adds every key you press")

    def update_device_status(self):
        live = self.status_cache.get(self.device)
        if live:
            text = (f"Active preset: <b>{live['preset']}</b> · "
                    f"{len(live['nodes'])} interface(s) held by the engine")
            if live.get("driver_mode"):
                text += " · Razer driver mode on, so the tilt is told apart from the wheel"
        elif self.device in self.connected:
            text = "Connected · no preset applied"
        else:
            text = "Not connected"
        self.page.status.setText(text)

    # preset ---------------------------------------------------------------
    def preset_chosen(self, name):
        if name and name != self.preset_name and self.data is not None \
                and not self.confirm_discard():
            self.page.preset.blockSignals(True)
            self.page.preset.setCurrentText(self.preset_name)
            self.page.preset.blockSignals(False)
            return
        self.panel.show_nothing()
        self.page.canvas.current = None
        self.preset_name = name or None
        self.data, notes = None, []
        if name:
            try:
                self.data, notes = read_preset(PRESET_DIR / self.device / f"{name}.json",
                                               self.device)
            except (OSError, ValueError) as exc:
                notes = [f"could not read it: {exc}"]
        if self.data is None:
            self.data = ENGINE.new_preset(self.device)
        self.set_dirty(False)
        self.refresh_used_by()
        self.refresh_layout(notes)

    def refresh_used_by(self):
        name = self.preset_name
        rules = [r[0] for r in self.rules.rules if r[1] == self.device and r[2] == name]
        chips = []
        for process in rules[:4]:
            chip = QPushButton("When nothing else runs" if process == DEFAULT_KEY
                               else process, objectName="Chip")
            chip.setToolTip("Open in Game rules")
            chip.clicked.connect(self.open_rules_for_device)
            chips.append(chip)
        if len(rules) > 4:
            more = QPushButton(f"+{len(rules) - 4}", objectName="Chip")
            more.clicked.connect(self.open_rules_for_device)
            chips.append(more)
        if not rules and name:
            hint = QPushButton("no game uses this preset — add one", objectName="Chip")
            hint.clicked.connect(self.open_rules_for_device)
            chips.append(hint)
        clear_layout(self.page.used_by)
        for chip in chips:
            self.page.used_by.addWidget(chip)

    def open_rules_for_device(self):
        if not self.confirm_discard():
            return
        self.nav.setCurrentRow(0)
        self.rules.scroll_to(self.device)

    def single_key_mappings(self):
        out = {}
        for index, entry in enumerate(self.data.get("mappings") or []):
            trigger = trigger_list(entry)
            if len(trigger) == 1 and ENGINE.symbol_code(trigger[0]):
                out[ENGINE.symbol_code(trigger[0])] = index
        return out

    def refresh_layout(self, notes=()):
        p = self.page
        layout = load_layout(self.device)
        mapped = self.single_key_mappings()
        entries = self.data.get("mappings") or []
        self.generated = layout is None
        if layout is None:
            layout = grid_layout(self.device, sorted(mapped), 5)

        if not presets_for(self.device):
            p.set_banner(f"“{short_name(self.device)}” has no presets yet.",
                         f"Create {DEFAULT_PRESET}", self.create_default_preset)
        elif notes:
            p.set_banner(" · ".join(notes))
        elif self.generated:
            p.set_banner("No layout for this device yet — showing only its mapped keys. "
                         "Learn it by pressing every key once.",
                         "Learn layout…", self.learn_layout)
        elif self.device not in self.declined_defaults and \
                not any(r[0] == DEFAULT_KEY and r[1] == self.device
                        for r in self.rules.rules):
            p.set_banner("Nothing switches this device back when no game is running.",
                         "Add fallback", self.add_fallback)
        else:
            p.set_banner(None)

        canvas = p.canvas
        canvas.mapped = {code: summarize_output(entries[i].get("output"))
                         for code, i in mapped.items()}
        canvas.defaults = dict(zip(razer_dpi_buttons(self.device), ("DPI ↑", "DPI ↓")))
        self.panel.defaults = {c: f"steps the DPI {'up' if t == 'DPI ↑' else 'down'}"
                               for c, t in canvas.defaults.items()}
        canvas.problems = set()
        for code, i in mapped.items():
            try:
                ENGINE.compile_output(entries[i].get("output"))
            except ENGINE.MacroError:
                canvas.problems.add(code)
        canvas.set_layout(layout)

        in_layout = {canvas.tile_code(t) for t in canvas.tiles()}
        chips = []
        for entry in entries:
            codes = [ENGINE.symbol_code(t) for t in trigger_list(entry)]
            if len(codes) == 1 and codes[0] in in_layout:
                continue
            label = " + ".join(key_label(c) if c else "?" for c in codes)
            button = QPushButton(f"{label}  →  {summarize_output(entry.get('output'))}")
            if len(codes) == 1 and codes[0]:
                button.setToolTip("Not in the layout — click to edit, or add it with "
                                  "Learn layout")
                button.clicked.connect(lambda _c=False, c=codes[0]: self.key_chosen(c))
            else:
                button.setToolTip("Key combinations are edited in the classic editor")
                button.clicked.connect(self.open_classic_editor)
            chips.append(button)
        p.extra_title.setVisible(bool(chips))
        clear_layout(p.extra)
        for chip in chips:
            p.extra.addWidget(chip)
        p.extra.addStretch(1)
        for widget in (p.learn, p.arrange, p.save, p.preset, p.preset_menu):
            widget.setEnabled(True)
        p.save.setEnabled(self.dirty)
        p.learn.setEnabled(self.device in self.connected)
        p.learn.setToolTip("Press every key on the device to build its layout"
                           if self.device in self.connected else "Plug the device in first")

    def key_chosen(self, code):
        canvas = self.page.canvas
        canvas.current = code
        canvas.update()
        label = next((t.get("label") for t in canvas.tiles()
                      if canvas.tile_code(t) == code), key_label(code))
        index = self.single_key_mappings().get(code)
        output = self.data["mappings"][index].get("output") if index is not None else ""
        self.panel.show_key(code, label, output)

    def output_edited(self, code, text):
        mappings = self.data.setdefault("mappings", [])
        index = self.single_key_mappings().get(code)
        if text and index is None:
            mappings.append({"trigger": [ENGINE.code_name(code)], "output": text})
        elif text:
            mappings[index]["output"] = text
        elif index is not None:
            del mappings[index]
        self.set_dirty(True)
        canvas = self.page.canvas
        if text:
            canvas.mapped[code] = summarize_output(text)
            try:
                ENGINE.compile_output(text)
                canvas.problems.discard(code)
            except ENGINE.MacroError:
                canvas.problems.add(code)
        else:
            canvas.mapped.pop(code, None)
            canvas.problems.discard(code)
        canvas.update()

    def set_dirty(self, dirty):
        self.dirty = dirty
        self.page.save.setEnabled(dirty)
        self.page.save.setText("Save" + (" •" if dirty else ""))

    def confirm_discard(self):
        if not self.dirty:
            return True
        answer = QMessageBox.question(
            self, "Unsaved changes", f"Save your changes to “{self.preset_name}” first?",
            QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Discard
            | QMessageBox.StandardButton.Cancel)
        if answer == QMessageBox.StandardButton.Cancel:
            return False
        if answer == QMessageBox.StandardButton.Save:
            return self.save_preset()
        self.set_dirty(False)
        return True

    def save_current(self):
        if self.center.currentWidget() is self.rules:
            if self.rules.dirty:
                self.rules.save()
        elif self.dirty:
            self.save_preset()

    def save_preset(self):
        """Write the preset (backup first) and re-apply it if it is in use."""
        if not self.preset_name:
            return False
        problems = ENGINE.check_preset(self.data)
        if problems:
            QMessageBox.warning(self, "Not saved", "\n".join(
                f"Mapping {i + 1}: {e}" if i is not None else e for i, e in problems[:6]))
            return False
        entries = self.data.get("mappings") or []
        left = ENGINE.symbol_code("BTN_LEFT")
        takes_click = any([ENGINE.symbol_code(t) for t in trigger_list(e)] == [left]
                          for e in entries)
        gives_click = any("btn_left" in (e.get("output") or "").lower() for e in entries)
        if takes_click and not gives_click and QMessageBox.warning(
                self, "This would disable left click",
                "This preset remaps the left mouse button and nothing in it produces a "
                "left click — while it's applied you couldn't click anything, including "
                "this window.\n\nSave anyway?",
                QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel) != QMessageBox.StandardButton.Save:
            return False
        path = PRESET_DIR / self.device / f"{self.preset_name}.json"
        if path.is_file():
            target = backup_dir() / self.device
            try:
                target.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, target / f"{path.name}.{time.strftime('%Y%m%d-%H%M%S')}")
            except OSError:
                pass
        try:
            ENGINE.write_preset(path, self.data)
        except OSError as exc:
            QMessageBox.critical(self, "Could not save", str(exc))
            return False
        self.set_dirty(False)
        note = ""
        if active_preset(self.device) == self.preset_name:
            _ok, note = apply_now(self.device, self.preset_name)
        self.notify(f"Saved “{self.preset_name}”" + (f" and {note}" if note else ""))
        return True

    def preset_actions(self):
        p = self.page
        menu = QMenu(self)
        new = menu.addAction("New preset…")
        rename = menu.addAction("Rename…")
        delete = menu.addAction("Delete…")
        rename.setEnabled(bool(self.preset_name) and self.preset_name != DEFAULT_PRESET)
        delete.setEnabled(bool(self.preset_name) and self.preset_name != DEFAULT_PRESET)
        menu.addSeparator()
        apply_ = menu.addAction("Apply now")
        apply_.setEnabled(bool(self.preset_name) and self.device in self.connected)
        apply_.setToolTip("Until a game rule switches it again")
        classic = menu.addAction("Open in classic editor (key combinations)…")
        classic.setEnabled(bool(self.preset_name))
        chosen = menu.exec(p.preset_menu.mapToGlobal(p.preset_menu.rect().bottomLeft()))
        if chosen is new:
            self.new_preset()
        elif chosen is rename:
            self.rename_preset()
        elif chosen is delete:
            self.delete_current_preset()
        elif chosen is apply_:
            if self.dirty and not self.save_preset():
                return
            _ok, message = apply_now(self.device, self.preset_name)
            self.notify(message)
            self.refresh_status()
        elif chosen is classic:
            self.open_classic_editor()

    def new_preset(self):
        if not self.confirm_discard():
            return
        name, ok = QInputDialog.getText(self, "New preset", "Name:")
        if not ok or not name.strip():
            return
        name = safe_preset_name(name)
        if preset_exists(self.device, name):
            QMessageBox.warning(self, "Already exists", f"“{name}” already exists.")
            return
        if presets_for(self.device):
            base = choose_base_preset(self, self.device, f"“{name}”")
            if base is None:
                return
            ok, message = create_preset_from(self.device, name, base)
        else:
            write_empty_preset(PRESET_DIR / self.device / f"{name}.json", self.device)
            ok, message = True, f"created “{name}”"
        self.notify(message)
        if ok:
            self.presets_changed(self.device, select=name)

    def rename_preset(self):
        if not self.confirm_discard():
            return
        old = self.preset_name
        name, ok = QInputDialog.getText(self, "Rename preset", "New name:", text=old)
        if not ok or not name.strip() or safe_preset_name(name) == old:
            return
        name = safe_preset_name(name)
        if preset_exists(self.device, name):
            QMessageBox.warning(self, "Already exists", f"“{name}” already exists.")
            return
        try:
            (PRESET_DIR / self.device / f"{old}.json").rename(
                PRESET_DIR / self.device / f"{name}.json")
        except OSError as exc:
            QMessageBox.critical(self, "Could not rename", str(exc))
            return
        renamed = 0
        for rule in self.rules.rules:
            if rule[1] == self.device and rule[2] == old:
                rule[2] = name
                renamed += 1
        if renamed:
            self.rules.save()
        self.presets_changed(self.device, select=name)
        self.notify(f"renamed “{old}” to “{name}”"
                    + (f" and updated {renamed} rule(s)" if renamed else ""))

    def delete_current_preset(self):
        name = self.preset_name
        users = [r[0] for r in self.rules.rules if r[1] == self.device and r[2] == name]
        warning = (f"\n\n{len(users)} game rule(s) still point at it and will stop "
                   "working until changed." if users else "")
        if QMessageBox.question(
                self, "Delete preset",
                f"Delete “{name}”? It is moved to {trash_dir()}, so it can be put back."
                + warning) != QMessageBox.StandardButton.Yes:
            return
        self.set_dirty(False)
        ok, message = delete_preset(self.device, name)
        self.notify(message)
        self.presets_changed(self.device)

    def create_default_preset(self):
        write_empty_preset(PRESET_DIR / self.device / f"{DEFAULT_PRESET}.json", self.device)
        self.presets_changed(self.device, select=DEFAULT_PRESET)
        self.add_fallback()

    def add_fallback(self):
        if not preset_exists(self.device, DEFAULT_PRESET):
            write_empty_preset(PRESET_DIR / self.device / f"{DEFAULT_PRESET}.json",
                               self.device)
            self.presets_changed(self.device, select=DEFAULT_PRESET)
        if not any(r[0] == DEFAULT_KEY and r[1] == self.device for r in self.rules.rules):
            self.rules.insert([DEFAULT_KEY, self.device, DEFAULT_PRESET])
            self.rules.rebuild()
            message = self.rules.save()
            self.notify(f"added the fallback for {short_name(self.device)}"
                        + (f" — {message}" if message else ""))
        self.refresh_layout()

    def presets_changed(self, device, select=None):
        """Preset files were added/removed: refresh whatever shows them."""
        if device == self.device:
            if select is None and self.preset_name not in presets_for(device):
                self.preset_name = None
                self.data = None
            self.fill_presets(select)
        if device not in [self.devices.item(r).data(Qt.ItemDataRole.UserRole)
                          for r in range(self.devices.count())]:
            self.fill_devices(select=self.device)
        self.rules.rebuild()

    def rules_changed(self):
        if self.device:
            self.refresh_used_by()

    def open_classic_editor(self):
        if not self.preset_name or not self.confirm_discard():
            return
        editor = PresetEditor(self.device, self.preset_name, self)
        editor.exec()
        current = self.preset_name
        self.preset_name = None
        self.data = None
        self.fill_presets(current)

    # layout ---------------------------------------------------------------
    def learn_layout(self):
        if not self.device:
            return
        if self.device not in self.connected:
            QMessageBox.information(self, "Not connected",
                                    f"Plug in “{short_name(self.device)}” first.")
            return
        if load_layout(self.device) and QMessageBox.question(
                self, "Learn layout",
                "This device already has a layout. Learning it again replaces it — "
                "continue?") != QMessageBox.StandardButton.Yes:
            return
        dialog = LearnDialog(self.device, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        save_layout(self.device, dialog.learned_layout())
        self.refresh_layout()
        self.page.arrange.setChecked(True)

    def toggle_arrange(self, on):
        canvas = self.page.canvas
        if on and self.generated:
            # Arranging the placeholder grid makes it the device's layout.
            save_layout(self.device, canvas.layout_data)
            self.generated = False
            self.page.set_banner(None)
        canvas.arrange = on
        canvas.updateGeometry()
        canvas.update()
        self.page.arrange.setText("Done arranging" if on else "Arrange")

    def layout_changed(self):
        if not self.generated:
            save_layout(self.device, self.page.canvas.layout_data)
        self.refresh_layout()

    # config ---------------------------------------------------------------
    def warn_about_other_configs(self):
        """Say so when mappings live in a config file we're not using."""
        others = [(path, count) for path, count in config_candidates()
                  if path != CONFIG_FILE and count > 0]
        if not others:
            return
        listing = "\n".join(f"  • {path}  ({count} line(s))" for path, count in others)
        QMessageBox.warning(
            self, "Another config file was found",
            f"This window is editing:\n  {CONFIG_FILE}\n\nBut these also contain "
            f"rules:\n{listing}\n\nOnly the first file in the search order is used. "
            "Point both halves at one file: pass --config, set $AUTOSWITCH_CONFIG, or "
            "delete the one you don't want.")

    def closeEvent(self, event):
        if not self.confirm_discard():
            event.ignore()
            return
        if self.rules.dirty:
            answer = QMessageBox.question(
                self, "Unsaved game rules", "Save your game rule changes before closing?",
                QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Discard
                | QMessageBox.StandardButton.Cancel)
            if answer == QMessageBox.StandardButton.Cancel:
                event.ignore()
                return
            if answer == QMessageBox.StandardButton.Save and self.rules.save() is None:
                event.ignore()
                return
        self.status_page.stop()
        if self.watcher:
            self.watcher.stop()
        event.accept()


USAGE = f"""{DISPLAY_NAME} — configuration GUI

Usage: autoswitch-gui.py [--config FILE]

Without --config the file is located exactly as auto-switch.sh locates it:
  $AUTOSWITCH_CONFIG, then $AUTOSWITCH_CONFIG_DIR/config.txt, otherwise
  config.txt beside this script — so the folder is self-contained wherever you
  put it. Presets live in presets/ and device layouts in layouts/ beside
  config.txt; set preset_dir in settings.conf or $AUTOSWITCH_PRESET_DIR to keep
  presets elsewhere. --accent '#rrggbb' (or accent= in settings.conf) sets the
  window's accent colour.
"""


def apply_app_icon(app):
    """Give the window the same icon as the menu entry.

    On Wayland the compositor takes a window's icon from the .desktop file whose
    basename matches the app id, which Qt sets from setDesktopFileName() — without
    it KDE shows the generic placeholder. setWindowIcon covers X11 and anywhere
    the theme icon is used directly.
    """
    app.setDesktopFileName(APP_NAME)

    icon = QIcon.fromTheme(APP_ICON)
    if icon.isNull():
        # Not installed into the icon theme (running from a checkout, or the
        # cache hasn't caught up) — load the file we ship directly.
        for candidate in (SCRIPT_DIR / "icons" / f"{APP_NAME}.svg",
                          XDG_DATA_HOME / "icons/hicolor/scalable/apps"
                          / f"{APP_NAME}.svg"):
            if candidate.is_file():
                icon = QIcon(str(candidate))
                break
    if icon.isNull():
        for fallback in ("input-gaming", "input-keyboard", "input-tablet",
                         "preferences-desktop-keyboard"):
            icon = QIcon.fromTheme(fallback)
            if not icon.isNull():
                break
    if not icon.isNull():
        app.setWindowIcon(icon)
    return icon


def main():
    if "--help" in sys.argv or "-h" in sys.argv:
        print(USAGE)
        return
    app = QApplication(sys.argv)
    app.setApplicationName(DISPLAY_NAME)
    # Qt appends applicationDisplayName to every window title, and it defaults to
    # applicationName — so leaving it set repeats the name in the title bar.
    app.setApplicationDisplayName("")
    apply_app_icon(app)
    app.setStyle("Fusion")          # the stylesheet is drawn on top of Fusion
    app.setStyleSheet(app_stylesheet())
    font = QFont(app.font())
    font.setFamilies(["Inter", "Noto Sans", font.family()])
    app.setFont(font)
    window = MainWindow()
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
