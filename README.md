# TuxSwitch

**App-aware macro system for Linux.**

*Formerly "Saito's AutoSwitcher/Recorder for Input Remapper".*

Key remapping for Linux, built around two things
[Input Remapper](https://github.com/sezanzeb/input-remapper) didn't do on its
own. It began as an add-on for Input Remapper and now has its own remapping
engine, so Input Remapper is no longer needed (existing presets are imported):

**Auto-switching.** Presets change automatically based on which program is
running, so your keypad, mouse or keyboard gets the right layout the moment a
game starts and goes back to your default when it exits — per device, and
independently for each.

**Macro recording.** A preset editor that records both halves of a mapping from
real hardware: press the key to bind, then press the sequence it should produce.
Keys, chords, mouse clicks and the pauses between them become a macro, instead
of typing symbol names by hand.

Plus a GUI for the switching rules and importing games straight from your Steam
libraries.

![TuxSwitch: a learned Tartarus layout, mapped keys glowing, a key held down](docs/screenshot.png)

## What's new in 2.2

- **Any key can change the DPI.** New actions for a key's output — `dpi_up()`,
  `dpi_down()`, `dpi(800)` to jump to a value, and `dpi_hold(400)` for a sniper
  button (that DPI while held, then back) — from the **DPI** section of the key
  panel. They work from any device, keypad or keyboard included, and change
  every connected openrazer mouse.
- **A Naga Chroma's DPI buttons are remappable.** Left unmapped they step the
  DPI as before (their tiles say `DPI ↑`/`DPI ↓`); map them to anything else
  and that wins.
- **DPI steps per mouse.** Set in the key panel's DPI section (default 800,
  1800, 4500, 9000, 16000), saved in `devices.json` beside `config.txt`.
- **The new DPI on screen.** Each change shows the new DPI in Plasma's
  on-screen display (the volume popup), or as a notification on other
  desktops; a checkbox in the same DPI section turns it off.

## What's new in 2.1

- **The scroll wheel and its tilt can be mapped.** Tilt left/right and wheel
  up/down are trigger keys like any other: learn them into a layout, or capture
  them with **Record input**. A tilt counts as held for as long as it is tilted,
  so repeat-while-held, toggle and turbo work on it; each wheel notch is a
  single tap. In presets they are `TILT_LEFT`, `TILT_RIGHT`, `WHEEL_UP` and
  `WHEEL_DOWN` (triggers only — they can't be sent).
- **Razer mice via openrazer.** In its normal mode a Razer Naga's firmware sends
  a tilt as ordinary up/down scrolling, so it can't be told from the wheel. While
  a preset maps the wheel or tilt, the engine switches the mouse into openrazer's
  driver mode, where the tilt is reported as its own sideways scroll, and back
  to normal mode afterwards. The DPI buttons keep changing the DPI meanwhile.
  See [Notes](#notes).
- Input Remapper presets with wheel or tilt triggers now import them instead of
  leaving them out.

## What's new in 2.0

2.0 is a different program under the hood, and has a new name to match.

- **No more Input Remapper.** Remapping is done by TuxSwitch's own engine, a
  small root service. Your Input Remapper presets are imported on install, and
  Input Remapper can be uninstalled afterwards.
- **Presets follow the device, not a device node.** The old "keys mapped but do
  nothing after a reboot or kernel update" problem is gone, and so are the
  per-node copies and the profile-repair tool that existed to work around it.
- **No stuck keys on a switch.** Changing presets swaps the mapping table while
  the device stays grabbed, and a device is never grabbed while one of its keys
  is down.
- **A new window.** Your devices on the left, each device's real key layout in
  the middle (learned by pressing every key once, then arranged by dragging),
  and the selected key's mapping on the right. Keys glow as you press them.
- **Game rules and status pages** replace the old table and service panel.
- **Renamed from "Saito's AutoSwitcher/Recorder for Input Remapper".** Re-running
  `install.sh` moves an existing install over by itself — services, commands,
  menu entry and backups.

## Why this exists

This was one of my frustrations when I switched to Linux: there was no software
that covered everything Razer Synapse did. Input Remapper came close, but it was
missing automatic switching and macro recording for ease of use.

I gradually started tinkering to bridge that gap for myself. After a lot of
testing it is in a decent enough state that others might find it useful, so I
decided to make it available. It began as just my own switching script — it
worked, but it was not in a good state for anyone else to use — and Claude Code
was used as a helper to fix a lot of things and get it to where it is now.

This is in no way affiliated with Input Remapper; it is just something I started
to fit my own needs. But if it stops someone having to switch back to Windows
over gaps like this, then great.

## What it does

A small shell loop checks the process list every few seconds. For **each device
independently**, the first rule whose process is running wins and its preset is
applied; when nothing matches, that device's optional `DEFAULT` rule is used. A
preset is only re-applied when the target actually changes, so it stays quiet and
cheap.

The remapping itself is done by **`remap-engine.py`**, a small root system
service. It grabs the device, runs each mapping and macro, and sends the result
from its own virtual keyboard and mouse; anything not mapped is passed straight
through. The switcher and the GUI talk to it over a local socket that only the
users listed in `/etc/tuxswitch/engine.conf` may use.

## Requirements

- Linux, `python3` and `python-evdev` (the engine is built on it — installed
  for the system Python, since the engine runs as root)
- root once, at install time, to set up the engine service (sudo, doas, run0 or
  pkexec)
- `bash`, `pgrep` (procps), `flock` (util-linux, optional)
- `PyQt6` — for the GUI only; the switcher and engine run without it
- systemd user session for autostart — an XDG autostart entry is used otherwise
- `notify-send` (libnotify) for desktop notifications, optional

`./install.sh --check` reports exactly what's missing and the install command for
your distro.

## Install

```sh
git clone https://github.com/TakeyaSaito/tuxswitch.git
cd tuxswitch
./install.sh
```

**Everything lives in one folder.** The scripts, `config.txt` and the `presets/`
folder sit together, because each half looks for its config beside itself and
nowhere else — so the
whole thing can be moved, kept on another drive, or tracked as a git checkout
and updated with `git pull`. By default that folder is the one you ran
`install.sh` from, and nothing is copied.

`./install.sh --prefix ~/Apps/autoswitch` copies the program *and* its config
there and runs it from there instead. Either way the rule is the same: one
folder, program and config together.

Only these small integration points go elsewhere in `$HOME`, all pointing back
at that folder:

| What | Where |
|------|-------|
| Program + config | *one folder — where you installed it* |
| Commands | `~/.local/bin/tuxswitch{,-gui}` |
| Service | `$XDG_CONFIG_HOME/systemd/user/tuxswitch.service` |
| Menu entry + icon | `$XDG_DATA_HOME/applications/`, `.../icons/hicolor/` |
| Preset backups | `$XDG_DATA_HOME/tuxswitch/preset-backups/` |

The engine is the one part outside `$HOME`, and it is set up with root:

| What | Where |
|------|-------|
| Engine (a root-owned copy, so what root runs can't be changed by your user) | `/usr/local/lib/tuxswitch/remap-engine.py` |
| Engine service | `/etc/systemd/system/tuxswitch-engine.service` |
| Who may use it | `/etc/tuxswitch/engine.conf` (`allowed_users = you`) |

If Input Remapper's service is running, the installer stops and masks it — both
can't hold the same device — and says how to undo that. Input Remapper itself
can then be uninstalled: the installer marks `python-evdev` as explicitly
installed (pacman, apt, dnf), because it usually came in as Input Remapper's
dependency and "remove with unneeded dependencies" would otherwise take it too. On the first install,
your Input Remapper presets are imported into `presets/`; the originals in
`~/.config/input-remapper-2` are left exactly as they were. Re-running `install.sh`
after an update replaces the engine copy and restarts it.

Re-running `install.sh` also follows the install you already have rather than relocating it; pass `--here` or
`--prefix` to move it deliberately. If you move the folder yourself, re-run
`./install.sh` from its new home so the launchers follow.

It shows exactly what it will do and where, then asks before touching anything.
Double-clicking `install.sh` in a file manager works too — it reopens itself in a
terminal so you can read the report and answer the prompt.

Options: `--prefix DIR`, `--here`, `--yes`, `--no-service`, `--no-desktop`,
`--no-start`, `--no-engine`, `--no-install-deps`, `--check`, `--openrazer`,
`--no-openrazer`, `--access-only`.

**User groups and Razer gear.** The GUI reads input devices itself (recording,
learning layouts), so if any `/dev/input` node is unreadable the installer adds
you to the group that owns them (usually `input`). If a Razer device is plugged
in and [OpenRazer](https://openrazer.github.io) isn't installed, it offers to
install it (optional: TuxSwitch works without it). It also adds the kernel
headers its DKMS driver needs, adds you to the group OpenRazer's udev rule uses
(`plugdev` on Debian/Ubuntu, `openrazer` on Arch), and enables its daemon.
This only happens where your distro's package sources carry OpenRazer. Ubuntu's PPA
and Fedora/openSUSE's OBS repository are never added for you: the installer
prints the steps instead. `--yes` alone never installs OpenRazer; add
`--openrazer` for that. `./install.sh --access-only` does just this part, and
the GUI's Status page offers it when it notices something missing.

Missing dependencies are detected and, with your confirmation, installed for you
— it maps package names across pacman, apt, dnf, zypper, apk, xbps, emerge and
eopkg, and escalates with sudo, doas, run0 or pkexec.

Uninstall with `./uninstall.sh` (add `--purge` to drop the config and presets
too). It reads the installed launcher to find where everything went, so it works
whichever layout you chose, removes the engine service, and never deletes the
folder it is running from. Input Remapper's own presets are never touched.

### Running from a checkout, or anywhere

You don't have to install the user parts. Put the folder wherever you like and
run it in place — both halves use the `config.txt` beside them, so the folder
stays self-contained and can be moved without breaking. The engine still has to
run as root (`./install.sh --no-service --no-desktop` sets up just that, or run
`sudo python3 remap-engine.py daemon --allow-uid $(id -u)` by hand):

```sh
cp config.example.txt config.txt     # optional; the GUI creates it on save
python3 remap-engine.py import       # once: copy your Input Remapper presets
./auto-switch.sh start
python3 autoswitch-gui.py
```

`remap-engine.py` on its own is also a small command line tool:
`status`, `apply DEVICE PRESET`, `stop DEVICE`, `pause`, `resume`, `devices`,
`check FILE` and `import`.

## Usage

```sh
tuxswitch-gui                      # configure
tuxswitch {start|stop|status|restart|paths}
journalctl --user -u tuxswitch -f  # watch it switch
```

`paths` prints every path and setting in effect — the first thing to check when
something isn't being picked up.

## The GUI

A dark, modern window in three parts. The accent colour is blue by default;
set `accent=#D97757` (any colour) in `settings.conf`, or pass `--accent`.

**Sidebar.** Your devices, each with its live state from the engine — the preset
it is on right now, "connected", or "not connected". Right-click a device to hide
it from the list (it still switches presets as usual); **Hidden devices** lists
them and brings each one back. Below them, **Game rules**, **Status** and
**Hidden devices**, and a dot that shows whether the engine is running.

**Device page.** The device's keys drawn as its real layout. Mapped keys glow
and say what they do at a glance — `Esc`, `⟳ F` for a key repeated while held,
`⇄` for a toggle, `⚡` for turbo; a mapping that won't load glows red. Above it:
the preset picker, a **⋯** menu (new, rename, delete, apply now, and the
classic editor for key combinations), and chips naming the games that use the
preset — click one to jump to its rules.

- **Learn layout…** builds the layout: press every key on the device once. Each
  key appears as you press it, in order, so going row by row gives the right
  grid; set the number of columns to match. Remapping is paused meanwhile. On a
  mouse the pointer keeps working — only its buttons are learned, plus the
  wheel and tilt directions you scroll or tilt.
- **Arrange** lets you drag keys into place (they snap to half-key steps);
  right-click a key to rename its label, make it wider or taller, or remove it.
- The key panel's **DPI** section also holds the DPI steps that DPI up/down
  step through — for the mouse on show, or on any other device for the
  connected openrazer mouse it names — and whether each change is shown on
  screen. Both are kept in `devices.json` beside `config.txt`; the
  engine is sent the steps with every preset it applies.
- Layouts are saved per device in `layouts/` beside `config.txt`. A device
  without one shows just its mapped keys until you learn it.
- Keys mapped in the preset but not in the layout, and key combinations, are
  listed underneath.

**Key panel** (right). The selected key's output — a key name, a `+`
combination, or a macro — checked as you type. **Record key** captures one key
or chord from any device; **Record macro** opens the macro editor. **Repeat**
picks once, while held, toggle on/off, or turbo, with the delay between
repeats. Saving (**Save** or Ctrl+S) keeps a timestamped backup, and if the
preset is the one in use it is re-applied at once.

**Game rules.** One card per device: a row per program with the preset it
switches to, in the order they are checked, and "Nothing else running" — the
fallback — last. **＋ Add game** adds from your Steam libraries (it finds each
game's real executable — for Unreal Engine games the
`…/Binaries/Win64/<Game>-Win64-Shipping.exe` the process list actually shows),
from a running program, or by typing a name; a preset that doesn't exist yet can
be created from an existing one. ▲/▼ reorder, ✎ opens the preset, ✕ removes a
rule (and optionally a preset nothing else uses). **Save** writes `config.txt`
and restarts the switcher so it applies straight away.

**Status.** The auto-switch service (start, stop, restart, start at login) and
the engine (what each device is on, restart, release all keys, and **Unstick
keys…**, which makes a device disconnect and come back to clear a key stuck
down), with both logs.

### The macro editor

Records a whole sequence — keys, chords and the pauses between them — and turns
it into macro text:

```
key(KEY_1).wait(600).hold_keys(KEY_2, KEY_3)
```

- It opens **idle**; press **Start recording** when you're ready. Stop, edit, and
  press it again to append more.
- An existing macro is loaded as editable steps, so you continue where you left
  off. Anything it can't represent is left alone rather than mangled.
- Steps can be removed (select and press Delete) and waits retimed.
- **Fixed delay** inserts the same pause between every step instead of recording
  how long you actually took.
- Mouse clicks are recorded too. Clicks keep working normally, and the click that
  presses **Stop** is removed from the macro along with the pause before it.

### Macro language

The same syntax Input Remapper uses, so macros written for it keep working:
`key`, `key_down`, `key_up`, `wait` (with an optional random range), `repeat`,
`hold` (no argument, a key, or a macro to loop), `hold_keys`, `modify`, `toggle`,
`event`, `set`/`add`/`if_eq` with `$variables` (shared by every macro, as in
Input Remapper), `if_tap`, `if_single`, `parallel`, `mouse`, `mouse_xy` and
`wheel`, plus TuxSwitch's own `dpi_up()`, `dpi_down()`, `dpi(value)` and
`dpi_hold(value)` for openrazer mice, plus the old one-letter forms (`k`, `w`, `h`, …). A plain output is a
key or a `+` combination held for as long as the input is; `disable` swallows
the key. `if_numlock`, `if_capslock` and `mod_tap` are not supported yet, and
inputs are keys and buttons only — no analog axes for now.

Every mapping is checked by the engine's own parser when you edit it, so a typo
shows up in the editor rather than as a key that silently does nothing.

### Safeguard: left click

A preset that consumes `BTN_LEFT` without producing one anywhere would leave you
unable to click — including on the window you'd need to undo it. That's warned
about when recorded, flagged while editing, and confirmed before saving (default
Cancel). An auto-fire like `BTN_LEFT → hold(key(BTN_LEFT).wait(50))` is fine,
because the click still comes out.

## Config format

`config.txt`, one rule per line, `|`-separated. See
[`config.example.txt`](config.example.txt).

```
process_fragment | device name | preset name (without .json)
```

```
Palworld-Win64-Shipping.exe|Razer Razer Tartarus V2|Palworld
tModLoader|Razer Razer Tartarus V2|Terraria
DEFAULT|Razer Razer Tartarus V2|Default
```

- **process fragment** — matched against the full command line with `pgrep -fi`,
  so a distinctive substring is enough. Case-insensitive.
- **device name** — exactly as the device names itself
  (`python3 remap-engine.py devices`, or pick it from the GUI).
- **preset name** — the preset file without `.json`.
- Order matters within a device: first match wins. `#` starts a comment.
- `DEFAULT` is that device's fallback. Optional, and each device has its own.

### Settings

`settings.conf`, next to `config.txt`. It is parsed, never executed.

```ini
check_interval=5        # seconds between process checks
reload_interval=60      # seconds between config reloads
notifications=1         # 0 to silence desktop notifications
preset_dir=             # empty = presets/ beside config.txt
```

### Where the config is looked up

Both the switcher and the GUI resolve it identically, first hit wins:

1. `--config FILE`
2. `$AUTOSWITCH_CONFIG`
3. `$AUTOSWITCH_CONFIG_DIR/config.txt`
4. **`config.txt` next to the script** — the default

That last rule is what makes the folder self-contained: drop it on a USB stick or
anywhere in `$HOME`, and both halves read the `config.txt` sitting beside them.
Nothing is searched for elsewhere, so there is no way to end up with the GUI and
the switcher quietly editing different files.

Presets are in `presets/<device>/<preset>.json` beside `config.txt`;
`preset_dir` or `$AUTOSWITCH_PRESET_DIR` moves them.

## Presets bind to a device by name

Input Remapper tied each mapping to one exact `/dev/input/eventXX` node through
an `origin_hash`, and which node a multi-interface device sends its key presses
from can change between boots and after kernel or firmware updates — leaving
keys that are assigned but never fire. Presets here name the device instead, and
the engine grabs every node of it that can report the preset's keys, whichever
one that is today. Unplugging and replugging is picked up by itself.

A preset file looks like this:

```json
{
  "format": "tuxswitch-preset",
  "version": 1,
  "device": "Razer Razer Tartarus V2",
  "mappings": [
    {"trigger": ["KEY_1"], "output": "KEY_F"},
    {"trigger": ["KEY_LEFTSHIFT", "KEY_2"], "output": "hold(key(KEY_E).wait(50))"}
  ]
}
```

## Notes

- **The engine must be running.** `systemctl status tuxswitch-engine`
  and `journalctl -u tuxswitch-engine` show what it is doing;
  `python3 remap-engine.py status` lists every device, the preset on it and the
  nodes it holds. "another program has it grabbed" in its log usually means
  Input Remapper's service is still running.
- **No stuck keys on a switch.** Switching presets only swaps the mapping table;
  the device stays grabbed throughout, and a key held at that moment is still
  released properly. The engine never grabs a device while one of its keys is
  down, and releases everything it holds before letting a device go.
- **Saving a preset needs no restart.** The switcher reads a preset each time it
  applies one, and the window re-applies the preset in use when you save it.
- **Wheel and tilt triggers.** A mapped wheel direction or tilt no longer
  scrolls; directions left unmapped scroll as normal. A held tilt is released
  once its repeats stop, so its release lands a fraction of a second after you
  let go (the repeat delay openrazer reports, 250 ms by default, plus a little).
  On mice without openrazer the tilt usually arrives as sideways scroll already.
- **DPI actions** change every openrazer mouse that's connected, and do nothing
  (with a note in the engine log) when there is none. DPI set this way isn't
  stored on the mouse, which starts from its own default after a replug. The
  new DPI is shown by a small helper the auto-switch service runs
  (`remap-engine.py watch-dpi --notify`), as the engine itself can't reach the
  desktop. It uses Plasma's on-screen display, because Plasma refuses a quick
  burst of notifications as spam; elsewhere it falls back to a notification.
  `notifications=0` in `settings.conf` turns it off along with the rest.
- **Razer driver mode.** For a mouse driven by openrazer, the engine writes
  `device_mode` (driver mode) while the active preset maps the wheel or tilt,
  and while the window is learning or recording from that mouse, and restores
  normal mode when the preset changes, remapping is paused or the engine stops.
  Meanwhile an unmapped tilt scrolls sideways rather than up/down. Driver mode
  also stops the firmware handling the DPI buttons (they would arrive as
  back/forward mouse buttons), so on a Naga Chroma the engine steps the DPI
  itself — through its DPI steps, stopping at either end — unless the
  preset maps those buttons. If the
  engine is killed outright, unplugging the mouse restores normal mode. Only a
  mouse the engine switched is switched back.
- **The GUI writes `config.txt.bak`** before every save, and timestamped copies of
  presets to `preset-backups/` before changing them.

## Tested on

CachyOS (Arch) with Python 3.14, python-evdev, PyQt6 and KDE Plasma 6; presets
were imported from Input Remapper 2.2.1. The installer detects Arch,
Debian/Ubuntu, Fedora and openSUSE for its dependency hints and otherwise falls
back to generic advice. Reports from other setups — especially other desktops —
are welcome.

## Reporting issues

It works on our setup — but that is one distro, one desktop and a handful of
devices, so there are bound to be cases we have not run into. If something does
not work, please open an issue and we will try to fix it.

What helps most:

- `tuxswitch paths` — every path and setting in effect
- `journalctl --user -u tuxswitch -n 50` — what the switcher did
- `journalctl -u tuxswitch-engine -n 50` — what the engine did
- your distro and desktop environment
- what you expected, and what happened instead

Nothing is too small to report. If something was confusing rather than broken,
that is worth knowing too.

## License

MIT — see [LICENSE](LICENSE). Copyright © 2026 Takeya Saito.

### Relationship to Input Remapper

This is a separate project, not affiliated with or endorsed by
[Input Remapper](https://github.com/sezanzeb/input-remapper), which is
GPL-3.0-or-later.

No code of Input Remapper's is included, and nothing imports it. The engine is
an independent implementation; its macro language follows Input Remapper's
syntax on purpose, so that people's existing macros keep working, and its
importer reads Input Remapper's preset files to convert them.
