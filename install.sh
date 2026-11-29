#!/bin/sh
# Installer for TuxSwitch — app-aware macro system.
#
# POSIX sh on purpose: it has to run before we know anything about the machine.
# The program, config and presets are per-user. The one part that needs root is
# the remapping engine, a small system service that grabs input devices; it is
# copied to /usr/local/lib so that what root runs is not writable by the user.
#
#   ./install.sh                 set up from this folder: nothing is copied and
#                                config.txt is created here, so the whole thing
#                                stays self-contained and can be moved
#   ./install.sh --prefix DIR    copy the program into DIR and run it from there;
#                                the config lives in DIR too. Everything the
#                                program needs is always in one folder.
#   ./install.sh --no-service    skip the systemd user unit
#   ./install.sh --no-desktop    skip the application menu entry
#   ./install.sh --no-start      install but don't enable/start anything
#   ./install.sh --no-engine     skip the root parts (engine service)
#   ./install.sh --no-install-deps  never offer to install missing packages
#   ./install.sh --yes           don't ask for confirmation
#   ./install.sh --check         only report what's missing, change nothing
#   ./install.sh --openrazer     install OpenRazer without asking (Razer gear)
#   ./install.sh --no-openrazer  never offer OpenRazer
#   ./install.sh --access-only   only the user groups and the OpenRazer offer;
#                                the GUI runs this when something is missing

set -eu

# --- reopen in a terminal when launched from a file manager ------------------
# Dolphin (and most file managers) run scripts with no terminal attached, so the
# dependency report and the confirmation prompt would go nowhere and the user
# would see nothing happen at all. Re-exec inside a terminal emulator once.
SELF="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)/$(basename -- "$0")"

if [ -z "${AUTOSWITCH_IN_TERMINAL:-}" ] && [ ! -t 1 ] \
   && [ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]; then
  AUTOSWITCH_IN_TERMINAL=1
  export AUTOSWITCH_IN_TERMINAL
  # $TERMINAL first if the user set one, then the desktop's usual choice.
  for term in ${TERMINAL:-} konsole gnome-terminal ptyxis xfce4-terminal \
              mate-terminal tilix alacritty kitty foot x-terminal-emulator xterm; do
    command -v "$term" >/dev/null 2>&1 || continue
    case "$term" in
      gnome-terminal|ptyxis|tilix) exec "$term" -- /bin/sh "$SELF" "$@" ;;
      kitty|foot)                  exec "$term" /bin/sh "$SELF" "$@" ;;
      *)                           exec "$term" -e /bin/sh "$SELF" "$@" ;;
    esac
  done
  # Nothing to reopen in — carry on without a prompt rather than doing nothing.
  echo "No terminal emulator found; continuing without prompting." >&2
fi

# Keep the window up at the end so the result is readable, however we exit.
if [ -n "${AUTOSWITCH_IN_TERMINAL:-}" ]; then
  trap 'printf "\nPress Enter to close this window… "; read -r _ 2>/dev/null </dev/tty || true' EXIT
fi

APP_NAME="tuxswitch"
LEGACY_NAME="input-remapper-autoswitch"   # before the rename; migrated below
DISPLAY_NAME="TuxSwitch"
SRC_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)

XDG_CONFIG_HOME=${XDG_CONFIG_HOME:-$HOME/.config}
XDG_DATA_HOME=${XDG_DATA_HOME:-$HOME/.local/share}

PREFIX=""            # resolved below: an existing install, --prefix, or here
CONFIG_DIR=""        # always the same as PREFIX
BIN_DIR="$HOME/.local/bin"
UNIT_DIR="$XDG_CONFIG_HOME/systemd/user"
DESKTOP_DIR="$XDG_DATA_HOME/applications"
ICON_DIR="$XDG_DATA_HOME/icons/hicolor/scalable/apps"
AUTOSTART_DIR="$XDG_CONFIG_HOME/autostart"

WANT_SERVICE=1; WANT_DESKTOP=1; WANT_START=1; CHECK_ONLY=0; WANT_ENGINE=1
ENGINE_LIB="/usr/local/lib/$APP_NAME"
ENGINE_UNIT="/etc/systemd/system/$APP_NAME-engine.service"
ENGINE_CONF_DIR="/etc/$APP_NAME"
# In place by default: the folder stays self-contained wherever the user put it,
# and both halves read the config.txt sitting beside them.
ASSUME_YES=0; PREFIX_SET=0; WANT_DEPS=1; FOLLOWED_EXISTING=0
WANT_OPENRAZER=1     # 0 never, 1 offer, 2 install without asking
ACCESS_ONLY=0

while [ $# -gt 0 ]; do
  case "$1" in
    --here|--in-place) PREFIX="$SRC_DIR"; PREFIX_SET=1; shift ;;
    --no-install-deps) WANT_DEPS=0; shift ;;
    --yes|-y) ASSUME_YES=1; shift ;;
    --prefix) PREFIX="$2"; PREFIX_SET=1; shift 2 ;;
    --prefix=*) PREFIX="${1#*=}"; PREFIX_SET=1; shift ;;
    --no-service) WANT_SERVICE=0; shift ;;
    --no-desktop) WANT_DESKTOP=0; shift ;;
    --no-start) WANT_START=0; shift ;;
    --no-engine) WANT_ENGINE=0; shift ;;
    --check) CHECK_ONLY=1; shift ;;
    --openrazer) WANT_OPENRAZER=2; shift ;;
    --no-openrazer) WANT_OPENRAZER=0; shift ;;
    --access-only) ACCESS_ONLY=1; shift ;;
    -h|--help) sed -n '2,/^$/p' "$0" | sed 's/^#\{0,1\} \{0,1\}//'; exit 0 ;;
    *) echo "Unknown option: $1" >&2; exit 1 ;;
  esac
done

# An existing install wins over the default: re-running this should update what
# is already there, never quietly relocate it and orphan the config.
EXISTING_WRAPPER=""
for w in "$BIN_DIR/$APP_NAME" "$BIN_DIR/$LEGACY_NAME"; do
  [ -r "$w" ] && { EXISTING_WRAPPER="$w"; break; }
done
if [ "$PREFIX_SET" -eq 0 ] && [ -n "$EXISTING_WRAPPER" ]; then
  OLD_PREFIX=$(sed -n 's|^exec "\(.*\)/auto-switch.sh".*|\1|p' "$EXISTING_WRAPPER" | head -1)
  if [ -n "$OLD_PREFIX" ] && [ -d "$OLD_PREFIX" ]; then
    PREFIX="$OLD_PREFIX"
    FOLLOWED_EXISTING=1
  fi
fi

# The program and its config are always in the same folder — the script looks
# for config.txt beside itself and nowhere else, so splitting them would leave
# it reading a file nobody edits.
[ -n "${PREFIX:-}" ] || PREFIX="$SRC_DIR"
CONFIG_DIR="$PREFIX"

say()  { printf '%s\n' "$*"; }
ok()   { printf '  \033[32m✓\033[0m %s\n' "$*"; }
warn() { printf '  \033[33m!\033[0m %s\n' "$*"; }
bad()  { printf '  \033[31m✗\033[0m %s\n' "$*"; }
have() { command -v "$1" >/dev/null 2>&1; }

# ---------------------------------------------------------------- dependencies
# Identify the distro family from os-release (authoritative), then confirm with
# the package manager that is actually present. Probing binaries alone is
# unreliable — plenty of systems carry a stray one.
distro_id() {
  [ -r /etc/os-release ] || { echo unknown; return; }
  # shellcheck disable=SC1091
  . /etc/os-release
  echo "${ID_LIKE:-${ID:-unknown}}" | cut -d' ' -f1
}

detect_pm() {
  case "$(distro_id)" in
    arch*|manjaro*|cachyos*|endeavouros*) have pacman && { echo pacman; return; } ;;
    debian*|ubuntu*)   have apt-get && { echo apt; return; } ;;
    fedora*|rhel*|centos*) have dnf && { echo dnf; return; }; have yum && { echo yum; return; } ;;
    suse*|opensuse*)   have zypper && { echo zypper; return; } ;;
    alpine*)           have apk && { echo apk; return; } ;;
    void*)             have xbps-install && { echo xbps; return; } ;;
    gentoo*)           have emerge && { echo emerge; return; } ;;
    solus*)            have eopkg && { echo eopkg; return; } ;;
  esac
  # Unknown or mismatched distro: fall back to whatever is installed.
  for probe in pacman apt-get dnf yum zypper apk xbps-install emerge eopkg; do
    if have "$probe"; then
      case "$probe" in
        apt-get) echo apt ;; xbps-install) echo xbps ;; *) echo "$probe" ;;
      esac
      return
    fi
  done
  echo unknown
}

PM="$(detect_pm)"

# Package names per manager. Verified on Arch; the rest are best-known names —
# the exact command is always shown before it runs, so a wrong guess is visible
# and correctable rather than silent.
pkg_name() {
  case "$PM:$1" in
    pacman:pyqt6)      echo python-pyqt6 ;;
    pacman:evdev)      echo python-evdev ;;
    pacman:procps)     echo procps-ng ;;
    pacman:libnotify)  echo libnotify ;;
    pacman:python)     echo python ;;

    apt:pyqt6)         echo python3-pyqt6 ;;
    apt:evdev)         echo python3-evdev ;;
    apt:procps)        echo procps ;;
    apt:libnotify)     echo libnotify-bin ;;
    apt:python)        echo python3 ;;

    dnf:pyqt6|yum:pyqt6)         echo python3-pyqt6 ;;
    dnf:evdev|yum:evdev)         echo python3-evdev ;;
    dnf:procps|yum:procps)       echo procps-ng ;;
    dnf:libnotify|yum:libnotify) echo libnotify ;;
    dnf:python|yum:python)       echo python3 ;;

    zypper:pyqt6)      echo python3-qt6 ;;
    zypper:evdev)      echo python3-evdev ;;
    zypper:procps)     echo procps ;;
    zypper:libnotify)  echo libnotify-tools ;;
    zypper:python)     echo python3 ;;

    apk:pyqt6)         echo py3-qt6 ;;
    apk:evdev)         echo py3-evdev ;;
    apk:procps)        echo procps-ng ;;
    apk:libnotify)     echo libnotify ;;
    apk:python)        echo python3 ;;

    xbps:pyqt6)        echo python3-PyQt6 ;;
    xbps:evdev)        echo python3-evdev ;;
    xbps:procps)       echo procps-ng ;;
    xbps:libnotify)    echo libnotify ;;
    xbps:python)       echo python3 ;;

    emerge:pyqt6)      echo dev-python/PyQt6 ;;
    emerge:evdev)      echo dev-python/python-evdev ;;
    emerge:procps)     echo sys-process/procps ;;
    emerge:libnotify)  echo x11-libs/libnotify ;;
    emerge:python)     echo dev-lang/python ;;

    eopkg:pyqt6)       echo python3-pyqt6 ;;
    eopkg:evdev)       echo python3-evdev ;;
    eopkg:procps)      echo procps-ng ;;
    eopkg:libnotify)   echo libnotify ;;
    eopkg:python)      echo python3 ;;

    *) echo "" ;;
  esac
}

install_command() {   # $* = package names
  case "$PM" in
    pacman) echo "pacman -S --needed $*" ;;
    apt)    echo "apt-get install -y $*" ;;
    dnf)    echo "dnf install -y $*" ;;
    yum)    echo "yum install -y $*" ;;
    zypper) echo "zypper --non-interactive install $*" ;;
    apk)    echo "apk add $*" ;;
    xbps)   echo "xbps-install -Sy $*" ;;
    emerge) echo "emerge --noreplace $*" ;;
    eopkg)  echo "eopkg install -y $*" ;;
    *)      echo "" ;;
  esac
}

# How to become root, if we aren't already.
ROOT_PREFIX=""
if [ "$(id -u)" -eq 0 ]; then
  ROOT_PREFIX=""
elif have sudo;   then ROOT_PREFIX="sudo"
elif have doas;   then ROOT_PREFIX="doas"
elif have run0;   then ROOT_PREFIX="run0"
elif have pkexec; then ROOT_PREFIX="pkexec"
fi

pkg_hint() {
  name="$(pkg_name "$1")"
  if [ -z "$name" ]; then
    case "$1" in
      pyqt6)    echo "install PyQt6 for python3 (pip install --user PyQt6)" ;;
      evdev)    echo "install python-evdev (pip install --user evdev)" ;;
      *)        echo "install $1" ;;
    esac
    return
  fi
  echo "${ROOT_PREFIX:+$ROOT_PREFIX }$(install_command "$name")"
}

# Ask on the terminal; $2 is the answer when Enter is pressed (or nobody can be
# asked). Returns 0 for yes.
ask_yn() {
  printf '%s ' "$1"
  a=""
  if [ -r /dev/tty ] && [ -c /dev/tty ] && read -r a 2>/dev/null </dev/tty; then :
  elif [ -t 0 ]; then read -r a || a=""; fi
  [ -n "$a" ] || a="$2"
  case "$a" in [Yy]*) return 0 ;; *) return 1 ;; esac
}

as_root() { ${ROOT_PREFIX:+$ROOT_PREFIX }"$@"; }

# ------------------------------------------------- user groups and OpenRazer
# The GUI reads input devices itself (recording, learning layouts, lighting up
# keys), so the user needs the group that owns /dev/input. OpenRazer's daemon
# refuses to start unless the user is in the group its udev rule hands the
# devices to — "plugdev" on Debian/Ubuntu, "openrazer" on Arch — so that group
# is read from the installed rule rather than guessed.
ME="$(id -un)"
in_group_db()      { id -nG "$ME" 2>/dev/null | tr ' ' '\n' | grep -qx "$1"; }
in_group_session() { id -nG 2>/dev/null | tr ' ' '\n' | grep -qx "$1"; }

razer_products() {     # one line per Razer USB device that is plugged in
  for v in /sys/bus/usb/devices/*/idVendor; do
    [ -r "$v" ] && [ "$(cat "$v" 2>/dev/null)" = 1532 ] || continue
    d="${v%/idVendor}"
    cat "$d/product" 2>/dev/null || echo "Razer device $(cat "$d/idProduct" 2>/dev/null)"
  done | sort -u
}

have_openrazer() { have openrazer-daemon || [ -x /usr/bin/openrazer-daemon ]; }

openrazer_group() {
  for r in /etc/udev/rules.d/99-razer.rules /usr/lib/udev/rules.d/99-razer.rules \
           /lib/udev/rules.d/99-razer.rules; do
    [ -r "$r" ] || continue
    g=$(sed -n 's/.*GROUP:\{0,1\}="\([^"]*\)".*/\1/p' "$r" | head -1)
    [ -n "$g" ] && { echo "$g"; return 0; }
  done
  return 0
}

input_group() {        # the group that owns the input nodes, if any are unreadable
  for n in /dev/input/event*; do
    [ -e "$n" ] || continue
    [ -r "$n" ] && continue
    g=$(stat -c %G "$n" 2>/dev/null)
    [ -n "$g" ] && [ "$g" != root ] && [ "$g" != UNKNOWN ] && { echo "$g"; return 0; }
  done
  return 0
}

pkg_available() {
  case "$PM" in
    pacman) pacman -Si "$1" >/dev/null 2>&1 ;;
    apt)    apt-cache policy "$1" 2>/dev/null | grep -q 'Candidate: [^(]' ;;
    dnf|yum) "$PM" -q info "$1" >/dev/null 2>&1 ;;
    zypper) zypper -q info "$1" 2>/dev/null | grep -q '^Name' ;;
    *)      return 1 ;;
  esac
}

pkg_installed() {
  case "$PM" in
    pacman) pacman -Q "$1" >/dev/null 2>&1 ;;
    apt)    dpkg -s "$1" 2>/dev/null | grep -q '^Status: install ok installed' ;;
    dnf|yum|zypper) rpm -q "$1" >/dev/null 2>&1 ;;
    *)      return 1 ;;
  esac
}

# The driver is a DKMS module, so it needs headers for the running kernel.
kernel_headers_pkg() {
  case "$PM" in
    pacman)
      k=$(pacman -Qqo "/usr/lib/modules/$(uname -r)/vmlinuz" 2>/dev/null) || return 0
      echo "$k-headers" ;;
    apt)    echo "linux-headers-$(uname -r)" ;;
    dnf|yum) echo "kernel-devel-$(uname -r)" ;;
    zypper) echo "kernel-default-devel" ;;
  esac
}

# Packages for OpenRazer here, or nothing if the distro's sources don't have it.
openrazer_pkgs() {
  case "$PM" in
    pacman) main="openrazer-daemon python-openrazer" ;;
    apt|dnf|yum|zypper) main="openrazer-meta" ;;
    *) return 0 ;;
  esac
  for p in $main; do pkg_available "$p" || return 0; done
  h=$(kernel_headers_pkg)
  if [ -n "$h" ] && ! pkg_installed "$h" && pkg_available "$h"; then main="$h $main"; fi
  echo "$main"
}

openrazer_manual_steps() {
  . /etc/os-release 2>/dev/null || true
  say "    OpenRazer isn't in this system's package sources. To add it:"
  case "${ID:-} ${ID_LIKE:-}" in
    *ubuntu*|*pop*|*linuxmint*)
      say "      sudo add-apt-repository ppa:openrazer/stable"
      say "      sudo apt update && sudo apt install openrazer-meta" ;;
    *fedora*)
      say "      sudo dnf install kernel-devel"
      say "      sudo dnf config-manager addrepo --from-repofile=https://openrazer.github.io/hardware:razer.repo"
      say "      sudo dnf install openrazer-meta" ;;
    *suse*)
      say "      add the hardware:razer repository from openrazer.github.io, then"
      say "      sudo zypper install openrazer-meta" ;;
  esac
  say "    Instructions for every distro: https://openrazer.github.io/#download"
  say "    Then run ./install.sh --access-only to set up the groups."
}

# Install OpenRazer if Razer gear is plugged in and it's missing. Optional, so
# --yes alone never does it (it builds a kernel module); --openrazer opts in.
RAZER_FOUND=""; OPENRAZER_NEW=0
offer_openrazer() {
  RAZER_FOUND="$(razer_products)"
  [ -n "$RAZER_FOUND" ] || return 0
  say ""
  say "Razer devices found:"
  printf '%s\n' "$RAZER_FOUND" | sed 's/^/    /'
  if have_openrazer; then
    ok "OpenRazer is installed"
    return 0
  fi
  say "  OpenRazer (open-source Razer driver: lighting, DPI, polling rate and"
  say "  battery, for Polychromatic or RazerGenie) isn't installed. TuxSwitch"
  say "  works without it."
  [ "$WANT_OPENRAZER" -eq 0 ] && { say "  (skipped: --no-openrazer)"; return 0; }
  [ "$CHECK_ONLY" -eq 1 ] && return 0
  pkgs="$(openrazer_pkgs)"
  if [ -z "$pkgs" ]; then
    openrazer_manual_steps
    return 0
  fi
  if [ -z "$ROOT_PREFIX" ] && [ "$(id -u)" -ne 0 ]; then
    warn "no sudo/doas/run0/pkexec — install it as root: $(install_command $pkgs)"
    return 0
  fi
  if [ "$WANT_OPENRAZER" -ne 2 ]; then
    if [ "$ASSUME_YES" -eq 1 ]; then
      say "  (not installed with --yes alone; add --openrazer to install it)"
      return 0
    fi
    say "  Would run: ${ROOT_PREFIX:+$ROOT_PREFIX }$(install_command $pkgs)"
    ask_yn "  Install OpenRazer now? [y/N]" n || { say "  OpenRazer skipped."; return 0; }
  fi
  [ "$PM" = apt ] && as_root apt-get update >/dev/null || true
  # shellcheck disable=SC2046
  if as_root $(install_command $pkgs); then
    ok "OpenRazer installed"
    OPENRAZER_NEW=1
  else
    warn "installing OpenRazer did not succeed — TuxSwitch carries on without it"
  fi
}

# Join the groups the GUI and OpenRazer need. Changes take effect at the next
# login, so a group that is set up but not yet active only gets a note.
RELOGIN=0
fix_groups() {
  wanted=""
  g=$(input_group); [ -n "$g" ] && wanted="$g"
  if have_openrazer; then
    g=$(openrazer_group)
    [ -n "$g" ] && wanted="$wanted $g"
  fi
  [ -n "$wanted" ] || return 0
  say ""
  say "User groups"
  for g in $wanted; do
    if in_group_session "$g"; then ok "$ME is in $g"; continue; fi
    if in_group_db "$g"; then
      ok "$ME is in $g (active after you log out and back in)"; RELOGIN=1; continue
    fi
    [ "$CHECK_ONLY" -eq 1 ] && { warn "$ME is not in $g"; continue; }
    if [ -z "$ROOT_PREFIX" ] && [ "$(id -u)" -ne 0 ]; then
      warn "no sudo/doas/run0/pkexec — run as root: usermod -aG $g $ME"; continue
    fi
    getent group "$g" >/dev/null 2>&1 || as_root groupadd -r "$g" || true
    if as_root usermod -aG "$g" "$ME" 2>/dev/null || as_root gpasswd -a "$ME" "$g" >/dev/null; then
      ok "added $ME to $g"; RELOGIN=1
    else
      warn "could not add $ME to $g — run as root: usermod -aG $g $ME"
    fi
  done
  if have_openrazer && [ "$HAVE_SYSTEMD" -eq 1 ] && [ "$CHECK_ONLY" -eq 0 ] \
     && systemctl --user cat openrazer-daemon.service >/dev/null 2>&1 \
     && ! systemctl --user is-enabled --quiet openrazer-daemon.service 2>/dev/null; then
    systemctl --user enable openrazer-daemon.service >/dev/null 2>&1 \
      && ok "openrazer-daemon enabled (starts at login)" || true
  fi
}

missing_groups() {     # groups fix_groups would add, for the summary
  g=$(input_group)
  [ -n "$g" ] && ! in_group_db "$g" && printf '%s ' "$g"
  if have_openrazer; then
    g=$(openrazer_group)
    [ -n "$g" ] && ! in_group_db "$g" && printf '%s ' "$g"
  fi
  return 0
}

access_summary() {
  if [ "$OPENRAZER_NEW" -eq 1 ]; then
    say ""
    say "Reboot to finish setting up OpenRazer: that loads its driver and the new"
    say "group membership."
  elif [ "$RELOGIN" -eq 1 ]; then
    say ""
    say "Log out and back in for the new group membership to apply."
  fi
}

if [ "$ACCESS_ONLY" -eq 1 ]; then
  HAVE_SYSTEMD=0
  have systemctl && systemctl --user show-environment >/dev/null 2>&1 && HAVE_SYSTEMD=1
  say "$DISPLAY_NAME: device access"
  offer_openrazer
  fix_groups
  [ -n "$RAZER_FOUND$(input_group)" ] || { say ""; ok "nothing to set up"; }
  access_summary
  exit 0
fi

MISSING_REQUIRED=0
say ""
say "Checking dependencies"

NEED=""        # components we could install for them
need_add() { NEED="$NEED $1"; }

if have bash; then ok "bash"; else bad "bash is required"; MISSING_REQUIRED=1; fi
if have pgrep; then ok "pgrep"; else bad "pgrep is required"; need_add procps; MISSING_REQUIRED=1; fi

if have python3; then
  if python3 -c "import PyQt6.QtWidgets" 2>/dev/null; then
    ok "python3 + PyQt6 (GUI available)"
  else
    warn "PyQt6 missing — the GUI won't start, the switcher still will"
    need_add pyqt6
  fi
  if python3 -c "import evdev" 2>/dev/null; then
    ok "python-evdev (the engine and recording)"
  else
    bad "python-evdev is required — the remapping engine is built on it"
    need_add evdev
    MISSING_REQUIRED=1
  fi
else
  bad "python3 is required"
  need_add python
  MISSING_REQUIRED=1
fi

have flock       && ok "flock" || warn "flock missing — single-instance locking disabled"
if have notify-send; then ok "notify-send"; else
  warn "notify-send missing — desktop notifications off"
  need_add libnotify
fi

HAVE_SYSTEMD=0
if have systemctl && systemctl --user show-environment >/dev/null 2>&1; then
  HAVE_SYSTEMD=1; ok "systemd user session"
else
  warn "no systemd user session — will install an XDG autostart entry instead"
fi

# Input Remapper grabs the same devices, so it has to be off for the engine to
# get them. Its presets are imported once, below.
REMAPPER_ON=0
if have systemctl && { systemctl is-active --quiet input-remapper.service 2>/dev/null \
    || systemctl is-enabled --quiet input-remapper.service 2>/dev/null; }; then
  REMAPPER_ON=1
  warn "Input Remapper's service is on — it will be stopped and masked so it"
  warn "  can't hold the devices (undo: sudo systemctl unmask input-remapper)"
fi

# ---------------------------------------------------------- install missing
if [ -n "$NEED" ] && [ "$CHECK_ONLY" -eq 0 ] && [ "$WANT_DEPS" -eq 1 ]; then
  PKGS=""; UNAVAILABLE=""
  for component in $NEED; do
    name="$(pkg_name "$component")"
    if [ -n "$name" ]; then PKGS="$PKGS $name"; else UNAVAILABLE="$UNAVAILABLE $component"; fi
  done
  PKGS="${PKGS# }"; UNAVAILABLE="${UNAVAILABLE# }"

  if [ -n "$PKGS" ] && [ -n "$(install_command $PKGS)" ]; then
    say ""
    say "Missing packages can be installed for you with:"
    say "    ${ROOT_PREFIX:+$ROOT_PREFIX }$(install_command $PKGS)"
    if [ -z "$ROOT_PREFIX" ] && [ "$(id -u)" -ne 0 ]; then
      warn "no sudo/doas/run0/pkexec found — run that command as root yourself"
    else
      do_it=1
      if [ "$ASSUME_YES" -eq 0 ]; then
        printf 'Install them now? [Y/n] '
        if [ -r /dev/tty ] && [ -c /dev/tty ] && read -r a 2>/dev/null </dev/tty; then :
        elif [ -t 0 ]; then read -r a || a=""; else a=""; fi
        case "$a" in [Nn]*) do_it=0 ;; esac
      fi
      if [ "$do_it" -eq 1 ]; then
        say ""
        # apt needs its lists refreshed or install can fail on a fresh system.
        [ "$PM" = apt ] && ${ROOT_PREFIX:+$ROOT_PREFIX }apt-get update || true
        if ${ROOT_PREFIX:+$ROOT_PREFIX }$(install_command $PKGS); then
          ok "packages installed"
        else
          warn "the package install did not succeed — carrying on"
          warn "you may need to install these by hand: $PKGS"
        fi
        say ""
        say "Re-checking"
        MISSING_REQUIRED=0
        have pgrep || { bad "pgrep still missing"; MISSING_REQUIRED=1; }
        python3 -c "import PyQt6.QtWidgets" 2>/dev/null && ok "PyQt6" || \
          warn "PyQt6 still missing — the GUI won't start"
        if python3 -c "import evdev" 2>/dev/null; then ok "python-evdev"
        else bad "python-evdev still missing"; MISSING_REQUIRED=1; fi
      fi
    fi
  fi

fi

if [ "$MISSING_REQUIRED" -eq 1 ]; then
  say ""
  say "Required dependencies are still missing."
  say "Install them and run this again — or use --no-install-deps to skip this step."
  exit 1
fi

if [ "$CHECK_ONLY" -eq 1 ]; then
  offer_openrazer
  fix_groups
  say ""
  say "Check only; nothing was installed."
  exit 0
fi

# ---------------------------------------------------------------- confirm
say ""
say "This will set up $DISPLAY_NAME as follows:"
say ""
if [ "$PREFIX" = "$SRC_DIR" ]; then
  say "  Program files   $PREFIX"
  say "                  (run from here — nothing is copied)"
else
  say "  Program files   $PREFIX"
  say "                  (copied from $SRC_DIR)"
fi
say "  Config          $CONFIG_DIR/config.txt"
say "  Presets         $CONFIG_DIR/presets"
if [ ! -d "$CONFIG_DIR/presets" ]; then
  for d in "$XDG_CONFIG_HOME/input-remapper-2/presets" "$XDG_CONFIG_HOME/input-remapper/presets"; do
    [ -d "$d" ] && { say "                  (imported once from $d, which is left as it is)"; break; }
  done
fi
if [ "$FOLLOWED_EXISTING" -eq 1 ]; then
  say ""
  say "  (matching the install already set up — --here or --prefix moves it)"
fi
if [ "$WANT_SERVICE" -eq 1 ] && [ "$HAVE_SYSTEMD" -eq 1 ]; then
  say "  Service         $UNIT_DIR/$APP_NAME.service"
  [ "$WANT_START" -eq 1 ] && say "                  (enabled and started now)"
elif [ "$WANT_SERVICE" -eq 1 ]; then
  say "  Autostart       $AUTOSTART_DIR/$APP_NAME.desktop"
fi
[ "$WANT_DESKTOP" -eq 1 ] && say "  Menu entry      $DESKTOP_DIR/$APP_NAME.desktop"
say "  Commands        $BIN_DIR/$APP_NAME, $BIN_DIR/$APP_NAME-gui"
if [ "$WANT_ENGINE" -eq 1 ]; then
  say ""
  say "With root (${ROOT_PREFIX:-as root}), for the remapping engine:"
  say "  Engine          $ENGINE_LIB/remap-engine.py"
  say "  Service         $ENGINE_UNIT"
  say "  Allowed users   $ENGINE_CONF_DIR/engine.conf  (adds $(id -un))"
  [ "$REMAPPER_ON" -eq 1 ] && say "  Input Remapper  input-remapper.service stopped, disabled and masked"
  say "  python-evdev    kept as an explicit package, so removing Input Remapper"
  say "                  later can't take it with it"
else
  say ""
  say "The engine service is skipped (--no-engine); nothing outside your home"
  say "directory is touched."
fi
GROUPS_TO_ADD="$(missing_groups)"
if [ -n "$GROUPS_TO_ADD" ]; then
  say ""
  say "  Groups          adds $ME to ${GROUPS_TO_ADD% } (to read input devices)"
fi
if [ -n "$(razer_products)" ] && ! have_openrazer && [ "$WANT_OPENRAZER" -ne 0 ]; then
  say "  OpenRazer       Razer gear found; offered separately (optional)"
fi
if [ "$PREFIX" != "$SRC_DIR" ]; then
  say "Tip: --here installs into this folder instead, so you can keep the whole"
  say "     thing wherever you like and move it later."
fi

if [ "$ASSUME_YES" -eq 0 ]; then
  say ""
  printf 'Continue? [Y/n] '
  # Prefer the terminal so `curl … | sh` doesn't swallow the script as input;
  # fall back to stdin, and only assume yes when there is no way to ask.
  if [ -r /dev/tty ] && [ -c /dev/tty ] && read -r answer 2>/dev/null </dev/tty; then
    :
  elif [ -t 0 ]; then
    read -r answer || answer=""
  else
    answer=""
    say "(no terminal to ask on — continuing; use --yes to silence this)"
  fi
  case "$answer" in
    [Nn]*) say ""; say "Nothing was changed."; exit 0 ;;
  esac
fi

# ---------------------------------------------------------------- install
say ""
say "Installing"

# ---------------------------------------------- migrate from the old name
# Until 2026-11 this was "Saito's AutoSwitcher/Recorder", with ids
# input-remapper-autoswitch. Take its place cleanly: stop and remove the old
# user unit, launchers and menu entry, and carry backups and window state over.
# (The old engine service is swapped out in the root step below.)
STATE_HOME=${XDG_STATE_HOME:-$HOME/.local/state}
if [ -e "$BIN_DIR/$LEGACY_NAME" ] || [ -e "$UNIT_DIR/$LEGACY_NAME.service" ] \
   || [ -d "$XDG_DATA_HOME/$LEGACY_NAME" ] || [ -d "$STATE_HOME/$LEGACY_NAME" ]; then
  if [ "$HAVE_SYSTEMD" -eq 1 ]; then
    systemctl --user disable --now "$LEGACY_NAME.service" >/dev/null 2>&1 || true
  fi
  rm -f "$UNIT_DIR/$LEGACY_NAME.service" "$BIN_DIR/$LEGACY_NAME" "$BIN_DIR/$LEGACY_NAME-gui" \
        "$DESKTOP_DIR/$LEGACY_NAME.desktop" "$ICON_DIR/$LEGACY_NAME.svg" \
        "$AUTOSTART_DIR/$LEGACY_NAME.desktop"
  [ "$HAVE_SYSTEMD" -eq 1 ] && systemctl --user daemon-reload >/dev/null 2>&1 || true
  for base in "$XDG_DATA_HOME" "$STATE_HOME"; do
    [ -d "$base/$LEGACY_NAME" ] || continue
    if [ ! -e "$base/$APP_NAME" ]; then
      mv "$base/$LEGACY_NAME" "$base/$APP_NAME"
    else
      cp -an "$base/$LEGACY_NAME/." "$base/$APP_NAME/" && rm -rf "$base/$LEGACY_NAME"
    fi
  done
  ok "moved over from the old name ($LEGACY_NAME): old service, commands and menu entry removed, backups kept"
fi

mkdir -p "$PREFIX" "$CONFIG_DIR" "$BIN_DIR"

for f in auto-switch.sh autoswitch-gui.py remap-engine.py; do
  [ -f "$SRC_DIR/$f" ] || { bad "missing source file: $f"; exit 1; }
  [ "$SRC_DIR" = "$PREFIX" ] || cp -f "$SRC_DIR/$f" "$PREFIX/$f"
  chmod +x "$PREFIX/$f"
done
if [ "$SRC_DIR" = "$PREFIX" ]; then
  ok "running in place from $PREFIX"
else
  # Take the whole lot so the destination is self-contained and can update
  # or uninstall itself without needing the folder it came from.
  for f in install.sh uninstall.sh config.example.txt README.md LICENSE; do
    [ -f "$SRC_DIR/$f" ] && cp -f "$SRC_DIR/$f" "$PREFIX/$f"
  done
  [ -d "$SRC_DIR/icons" ] && { mkdir -p "$PREFIX/icons"; cp -f "$SRC_DIR/icons/"* "$PREFIX/icons/" 2>/dev/null; }
  chmod +x "$PREFIX/install.sh" "$PREFIX/uninstall.sh" 2>/dev/null || true
  ok "program files -> $PREFIX"
fi

# Config: never clobber an existing one; migrate a legacy in-place config.
if [ -f "$CONFIG_DIR/config.txt" ]; then
  ok "kept existing config -> $CONFIG_DIR/config.txt"
elif [ -f "$SRC_DIR/config.txt" ]; then
  cp "$SRC_DIR/config.txt" "$CONFIG_DIR/config.txt"
  ok "migrated config -> $CONFIG_DIR/config.txt"
elif [ -f "$PREFIX/config.example.txt" ]; then
  cp "$PREFIX/config.example.txt" "$CONFIG_DIR/config.txt"
  ok "starter config from the example -> $CONFIG_DIR/config.txt"
else
  cat > "$CONFIG_DIR/config.txt" <<'EOF'
# process_name_or_unique_fragment | device name | preset name (without .json)
# Checked top to bottom; the first running process wins.
# DEFAULT applies when nothing else matches.
EOF
  ok "created starter config -> $CONFIG_DIR/config.txt"
fi

if [ ! -f "$CONFIG_DIR/settings.conf" ]; then
  cat > "$CONFIG_DIR/settings.conf" <<'EOF'
# Optional settings. Delete a line to use its default.
check_interval=5
reload_interval=60
notifications=1
# Leave empty to keep presets in the presets/ folder beside config.txt
preset_dir=
EOF
  ok "created settings -> $CONFIG_DIR/settings.conf"
fi

# Wrappers so both halves are on PATH and always see the same config.
cat > "$BIN_DIR/$APP_NAME" <<EOF
#!/bin/sh
exec "$PREFIX/auto-switch.sh" --config "$CONFIG_DIR/config.txt" "\$@"
EOF
chmod +x "$BIN_DIR/$APP_NAME"

cat > "$BIN_DIR/$APP_NAME-gui" <<EOF
#!/bin/sh
exec python3 "$PREFIX/autoswitch-gui.py" --config "$CONFIG_DIR/config.txt" "\$@"
EOF
chmod +x "$BIN_DIR/$APP_NAME-gui"
ok "commands -> $BIN_DIR/$APP_NAME, $BIN_DIR/$APP_NAME-gui"

case ":$PATH:" in
  *":$BIN_DIR:"*) ;;
  *) warn "$BIN_DIR is not on your PATH — add it to your shell profile" ;;
esac

# ---------------------------------------------------------------- presets
if [ ! -d "$CONFIG_DIR/presets" ]; then
  IMPORTED=0
  for d in "$XDG_CONFIG_HOME/input-remapper-2/presets" "$XDG_CONFIG_HOME/input-remapper/presets"; do
    [ -d "$d" ] || continue
    if python3 "$PREFIX/remap-engine.py" --preset-dir "$CONFIG_DIR/presets" import --from "$d" \
        | sed 's/^/    /'; then
      ok "imported Input Remapper presets from $d"
      IMPORTED=1
    else
      warn "importing presets from $d failed"
    fi
    break
  done
  [ "$IMPORTED" -eq 1 ] || { mkdir -p "$CONFIG_DIR/presets"; ok "preset folder -> $CONFIG_DIR/presets"; }
else
  ok "kept existing presets -> $CONFIG_DIR/presets"
fi

# ---------------------------------------------------------------- engine
if [ "$WANT_ENGINE" -eq 1 ]; then
  if [ -z "$ROOT_PREFIX" ] && [ "$(id -u)" -ne 0 ]; then
    bad "no sudo/doas/run0/pkexec found — install the engine as root:"
    bad "  re-run this installer as root, or use --no-engine"
  else
    # One escalation for all of it, so at most one password prompt.
    # shellcheck disable=SC2016
    if ${ROOT_PREFIX:+$ROOT_PREFIX }sh -c '
      set -e
      app="$1"; src="$2"; lib="$3"; unit="$4"; confdir="$5"; user="$6"; remapper="$7"
      legacy="$8"; pm="$9"
      # python-evdev usually arrived as a dependency of Input Remapper. Once
      # that is uninstalled, "remove with unneeded dependencies" (pacman -Rs,
      # apt autoremove, dnf autoremove) would take evdev too and the engine
      # would stop working, so record it as something the user wants.
      case "$pm" in
        pacman)
          if pacman -Qqd python-evdev >/dev/null 2>&1; then
            pacman -D --asexplicit python-evdev >/dev/null && echo "    kept python-evdev: marked explicitly installed"
          fi ;;
        apt)
          if apt-mark showauto 2>/dev/null | grep -qx python3-evdev; then
            apt-mark manual python3-evdev >/dev/null && echo "    kept python3-evdev: marked manually installed"
          fi ;;
        dnf|yum)
          if rpm -q python3-evdev >/dev/null 2>&1; then
            { dnf mark user python3-evdev || dnf mark install python3-evdev; } >/dev/null 2>&1 \
              && echo "    kept python3-evdev: marked user-installed"
          fi ;;
      esac
      python3 -c "import evdev" 2>/dev/null || {
        echo "    root cannot import python-evdev (installed with pip --user?)" >&2; exit 1; }
      # The engine under its old name: stop it, keep its allowed users.
      if [ -e "/etc/systemd/system/$legacy-engine.service" ] || [ -d "/usr/local/lib/$legacy" ] \
         || [ -d "/etc/$legacy" ]; then
        systemctl disable --now "$legacy-engine.service" >/dev/null 2>&1 || true
        rm -f "/etc/systemd/system/$legacy-engine.service"
        rm -rf "/usr/local/lib/$legacy"
        if [ -f "/etc/$legacy/engine.conf" ] && [ ! -f "$confdir/engine.conf" ]; then
          mkdir -p "$confdir"
          mv "/etc/$legacy/engine.conf" "$confdir/engine.conf"
        fi
        rm -rf "/etc/$legacy"
        echo "    replaced the engine service $legacy-engine"
      fi
      install -D -m 0755 "$src" "$lib/remap-engine.py"
      chown root:root "$lib" "$lib/remap-engine.py"
      mkdir -p "$confdir"
      conf="$confdir/engine.conf"
      if [ ! -f "$conf" ]; then
        printf "%s\n" "# Users allowed to tell the engine what to remap (names or uids)." \
          "allowed_users = $user" > "$conf"
      elif ! grep -Eq "^[[:space:]]*allowed_users[[:space:]]*=.*([[:space:]=,]|^)$user([[:space:],]|\$)" "$conf"; then
        if grep -q "^[[:space:]]*allowed_users" "$conf"; then
          sed -i "s/^\([[:space:]]*allowed_users[[:space:]]*=.*\)\$/\1 $user/" "$conf"
        else
          printf "allowed_users = %s\n" "$user" >> "$conf"
        fi
      fi
      chmod 0644 "$conf"
      cat > "$unit" <<UNIT
[Unit]
Description=TuxSwitch remapping engine
After=systemd-udevd.service

[Service]
Type=simple
ExecStart=/usr/bin/env python3 $lib/remap-engine.py daemon
RuntimeDirectory=$app
Restart=on-failure
RestartSec=2
NoNewPrivileges=yes
ProtectHome=yes
ProtectSystem=full

[Install]
WantedBy=multi-user.target
UNIT
      if [ "$remapper" = 1 ]; then
        systemctl disable --now input-remapper.service >/dev/null 2>&1 || true
        systemctl mask input-remapper.service >/dev/null 2>&1 || true
      fi
      systemctl daemon-reload
      systemctl enable "$app-engine.service" >/dev/null 2>&1
      # restart, not start: an update must replace the code that is running
      systemctl restart "$app-engine.service"
    ' sh "$APP_NAME" "$PREFIX/remap-engine.py" "$ENGINE_LIB" "$ENGINE_UNIT" \
         "$ENGINE_CONF_DIR" "$(id -un)" "$REMAPPER_ON" "$LEGACY_NAME" "$PM"; then
      ok "engine -> $ENGINE_LIB/remap-engine.py"
      ok "engine service enabled and (re)started"
      [ "$REMAPPER_ON" -eq 1 ] && ok "input-remapper.service stopped and masked"
      if have input-remapper-control || have input-remapper-service; then
        say "    Input Remapper itself is no longer needed and can be uninstalled;"
        say "    python-evdev stays installed either way."
      fi
      i=0
      while [ $i -lt 20 ] && ! python3 "$PREFIX/remap-engine.py" hello >/dev/null 2>&1; do
        sleep 0.25; i=$((i+1))
      done
      python3 "$PREFIX/remap-engine.py" hello >/dev/null 2>&1 && ok "engine answering" \
        || warn "the engine isn't answering yet — check: journalctl -u $APP_NAME-engine"
    else
      bad "installing the engine failed — remapping will not work until it is in place"
    fi
  fi
fi

# ------------------------------------------------- OpenRazer and groups
offer_openrazer
fix_groups

# ---------------------------------------------------------------- autostart
if [ "$WANT_SERVICE" -eq 1 ] && [ "$HAVE_SYSTEMD" -eq 1 ]; then
  mkdir -p "$UNIT_DIR"
  # %t is XDG_RUNTIME_DIR — no hardcoded uid, unlike a literal /run/user/1000.
  cat > "$UNIT_DIR/$APP_NAME.service" <<EOF
[Unit]
Description=$DISPLAY_NAME
After=graphical-session.target

[Service]
Type=simple
Environment="DBUS_SESSION_BUS_ADDRESS=unix:path=%t/bus"
Environment="XDG_RUNTIME_DIR=%t"
ExecStart=$PREFIX/auto-switch.sh --config $CONFIG_DIR/config.txt run
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
EOF
  systemctl --user daemon-reload
  ok "systemd unit -> $UNIT_DIR/$APP_NAME.service"
  if [ "$WANT_START" -eq 1 ]; then
    # restart, not just start: an update must replace the code already running
    systemctl --user enable "$APP_NAME.service" >/dev/null 2>&1 && \
    systemctl --user restart "$APP_NAME.service" >/dev/null 2>&1 \
      && ok "service enabled and (re)started" \
      || warn "could not start the service — check: systemctl --user status $APP_NAME"
  fi
elif [ "$WANT_SERVICE" -eq 1 ]; then
  mkdir -p "$AUTOSTART_DIR"
  cat > "$AUTOSTART_DIR/$APP_NAME.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=$DISPLAY_NAME
Exec=$PREFIX/auto-switch.sh --config $CONFIG_DIR/config.txt start
Terminal=false
X-GNOME-Autostart-enabled=true
EOF
  ok "autostart entry -> $AUTOSTART_DIR/$APP_NAME.desktop"
  [ "$WANT_START" -eq 1 ] && "$PREFIX/auto-switch.sh" --config "$CONFIG_DIR/config.txt" start
fi

# ---------------------------------------------------------------- menu entry
if [ "$WANT_DESKTOP" -eq 1 ]; then
  mkdir -p "$DESKTOP_DIR"
  # Ship our own icon rather than relying on a theme having a suitable one —
  # icon names differ wildly between icon themes and distros.
  if [ -f "$PREFIX/icons/$APP_NAME.svg" ] || [ -f "$SRC_DIR/icons/$APP_NAME.svg" ]; then
    mkdir -p "$ICON_DIR"
    cp -f "$PREFIX/icons/$APP_NAME.svg" "$ICON_DIR/$APP_NAME.svg" 2>/dev/null || \
      cp -f "$SRC_DIR/icons/$APP_NAME.svg" "$ICON_DIR/$APP_NAME.svg"
    have gtk-update-icon-cache && \
      gtk-update-icon-cache -q -t "$XDG_DATA_HOME/icons/hicolor" 2>/dev/null || true
    ok "icon -> $ICON_DIR/$APP_NAME.svg"
  fi
  cat > "$DESKTOP_DIR/$APP_NAME.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=$DISPLAY_NAME
Comment=App-aware macro system: key layouts, macros and per-game presets
Exec=$BIN_DIR/$APP_NAME-gui
Icon=tuxswitch
Terminal=false
Categories=Settings;HardwareSettings;
EOF
  have update-desktop-database && update-desktop-database "$DESKTOP_DIR" 2>/dev/null || true
  ok "menu entry -> $DESKTOP_DIR/$APP_NAME.desktop"
fi

say ""
say "Done."
say "  Configure:  $APP_NAME-gui        (or the “$DISPLAY_NAME” menu entry)"
say "  Control:    $APP_NAME {start|stop|status|restart|paths}"
say "  Config:     $CONFIG_DIR/config.txt"
[ "$HAVE_SYSTEMD" -eq 1 ] && [ "$WANT_SERVICE" -eq 1 ] && \
  say "  Logs:       journalctl --user -u $APP_NAME -f"
[ "$WANT_ENGINE" -eq 1 ] && say "  Engine:     journalctl -u $APP_NAME-engine -f"
access_summary
say ""
