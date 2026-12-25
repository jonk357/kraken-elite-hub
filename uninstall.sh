#!/bin/bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Hardware Hub — uninstall. Takes away every file install_local.sh, setup_permissions.sh and
# install_udev.sh put in place, and you from the group kraken (F19). Run it as yourself, not
# with sudo: it asks for root where it needs it. Left in place: this folder (with its .venv) and your
# settings in ~/.config/hardware-hub; delete them yourself if you want them gone.
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"

if [ "$(id -u)" -eq 0 ]; then
    echo "Run this as yourself, not as root or with sudo: it asks for your password where it needs root." >&2
    exit 1
fi
_REAL_USER="$(id -un)"
_REAL_HOME="$(getent passwd "$_REAL_USER" | cut -d: -f6)"

# 1. The fans first, while the helpers are still there. Stopping the service hands back what the app
#    held (ExecStopPost); an app started by hand must be quit first, or it could not hand them back.
#    From here to its end this script holds Hardware Hub's own instance lock (F12): while it runs no
#    Hardware Hub can start, so none can take a fan between the checks below and the last removal.
#    Nothing below runs while Hardware Hub still does, or while a fan it held is not confirmed back on
#    its own control: the helpers and rules that can still give it back stay (F39, F12).
systemctl --user disable --now hardware-hub.service 2>/dev/null || true
RUNTIME="${XDG_RUNTIME_DIR:-$HOME/.local/state/hardware-hub}"  # the app's lock and its list of held fans
mkdir -p -m 700 "$RUNTIME"
exec 9>>"$RUNTIME/hardware-hub.lock"
if ! flock -n 9 || systemctl --user is-active --quiet hardware-hub.service ||
        pgrep -u "$_REAL_USER" -f -- "-m hardware_hub$" >/dev/null; then
    echo "Hardware Hub is still running. Quit it first (tray icon, Quit), then run this again." >&2
    exit 1
fi
# What a crashed run may have left held: the hand-back, which needs the app's own Python in .venv.
# Without it (F40): a list of held fans, readable or not, stops the uninstall here; no list means
# nothing is held (the app removes it once it holds nothing), and the uninstall goes on.
if [ -x "$DIR/.venv/bin/python" ]; then
    if ! "$DIR/run.sh" --hand-back; then
        echo "Not every fan Hardware Hub held could be handed back to its own control, so nothing was removed:" >&2
        echo "the helpers that can still do it stay. Check your fans. Switch the computer off and on, then run this" >&2
        echo "again (the list of held fans does not outlive a restart)." >&2
        exit 1
    fi
elif [ -e "$RUNTIME/hardware-hub.held" ]; then
    echo "Hardware Hub may still hold a fan ($RUNTIME/hardware-hub.held), and without its .venv it cannot" >&2
    echo "hand it back, so nothing was removed. Run ./install_local.sh again, then run this again." >&2
    exit 1
fi

# 2. Root's files: helpers, policy, rules, udev rules, the board's module settings, and what older
#    versions left.
sudo rm -f /usr/local/libexec/hardware-hub/gpu_fan_set.sh /usr/local/libexec/hardware-hub/kraken_hwmon_set.sh \
    /usr/local/libexec/hardware-hub/mb_hwmon_set.sh /usr/local/libexec/hardware-hub/release_fans.sh \
    /usr/local/libexec/hardware-hub/install_nvidia.sh
sudo rmdir /usr/local/libexec/hardware-hub 2>/dev/null || true
sudo rm -f /usr/share/polkit-1/actions/com.hardwarehub.policy \
    /usr/share/polkit-1/actions/com.hardwarehub.install-nvidia.policy \
    /etc/polkit-1/rules.d/90-hardware-hub.rules /etc/polkit-1/rules.d/91-hardware-hub-release.rules \
    /etc/udev/rules.d/99-hardware-hub-kraken.rules /etc/udev/rules.d/50-kraken-lcd.rules \
    /etc/udev/rules.d/99-hardware-hub-hwmon.rules \
    /etc/modprobe.d/hardware-hub-it87.conf /etc/modules-load.d/hardware-hub-it87.conf
sudo udevadm control --reload-rules

# 3. The group: you leave it, and it goes once nobody is in it.
if getent group kraken >/dev/null; then
    if id -nG "$_REAL_USER" | grep -qw kraken; then
        sudo gpasswd -d "$_REAL_USER" kraken
    fi
    if [ -z "$(getent group kraken | cut -d: -f4)" ]; then
        sudo groupdel kraken || echo "The group kraken stays: it is still some account's own group." >&2
    fi
fi

# 4. Your files: the service unit, the launcher and its icon.
rm -f "$_REAL_HOME/.config/systemd/user/hardware-hub.service" \
    "$_REAL_HOME/.local/share/applications/hardware-hub.desktop" \
    "$_REAL_HOME/.local/share/icons/hicolor/scalable/apps/hardware-hub.svg"
systemctl --user daemon-reload
update-desktop-database "$_REAL_HOME/.local/share/applications/" 2>/dev/null || true
gtk-update-icon-cache -q -t "$_REAL_HOME/.local/share/icons/hicolor" 2>/dev/null || true

# 5. Last, the lock file held since step 1 (the lock itself goes as this script ends).
rm -f "$RUNTIME/hardware-hub.lock"

echo
echo "=== Hardware Hub is uninstalled ==="
echo "Left in place: $DIR (with its .venv) and your settings in $_REAL_HOME/.config/hardware-hub."
echo "Log out and back in for the group change to take effect."
