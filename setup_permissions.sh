#!/bin/bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Hardware Hub — ONE-TIME setup script. Run it as yourself, not with sudo: it asks for root itself
# where it needs it (F18: with sudo in front it wrote into the home folder as root).
# Installs udev rules, polkit policy and rules, the group, desktop entry and systemd user unit, filled
# in for you and for this folder (F12). uninstall.sh takes all of it away again.
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"

if [ "$(id -u)" -eq 0 ]; then
    echo "Run this as yourself, not as root or with sudo: it asks for your password where it needs root." >&2
    exit 1
fi
_REAL_USER="$(id -un)"
_REAL_HOME="$(getent passwd "$_REAL_USER" | cut -d: -f6)"
# The name and the folder go into root's polkit rules and into the unit and the launcher: only
# plain ones, so that neither can change what those files say.
if ! [[ $_REAL_USER =~ ^[a-z_][a-z0-9_-]{0,31}$ ]]; then
    echo "Your user name '$_REAL_USER' has characters this script does not put into a polkit rule." >&2
    exit 1
fi
if ! [[ $DIR =~ ^/[A-Za-z0-9._/+-]+$ && -d $_REAL_HOME ]]; then
    echo "Move Hardware Hub to a folder whose path has only letters, digits and . _ / + - in it (no spaces)." >&2
    exit 1
fi
echo "=== Hardware Hub Setup (for user: $_REAL_USER, folder: $DIR) ==="
echo

# The files that name the user or the folder, filled in, in a folder of their own: all four before
# anything is changed, so a failure here changes nothing.
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT
for file in polkit/90-hardware-hub.rules polkit/91-hardware-hub-release.rules app/hardware-hub.desktop app/hardware-hub.service; do
    sed -e "s|@USER@|$_REAL_USER|g" -e "s|@DIR@|$DIR|g" "$DIR/$file" > "$STAGE/${file##*/}"
done

# 1. Create groups. A system group (F37): udev means to stop letting device rules name ordinary
#    groups, and then the display and the lights would stop. A group that exists already stays as it is.
for g in kraken; do
    if ! getent group "$g" >/dev/null; then
        echo "Creating group: $g"
        sudo groupadd --system "$g"
    else
        echo "Group exists: $g"
    fi
done

# 2. Add real user to groups
for g in kraken; do
    if ! id -nG "$_REAL_USER" | grep -qw "$g"; then
        echo "Adding $_REAL_USER to group $g"
        sudo usermod -aG "$g" "$_REAL_USER"
    else
        echo "$_REAL_USER already in $g"
    fi
done

# 3. Install udev rules: the pump's HID node and its USB device node (the display's picture stream)
echo "Installing udev rules..."
sudo install -o root -g root -m 644 "$DIR/app/udev/99-hardware-hub-kraken.rules" /etc/udev/rules.d/99-hardware-hub-kraken.rules
# The fan files stay root's: every fan write goes through the root helpers, which hold the lower
# limits and refuse the pump's unseen curve. Earlier versions gave the pump's control files to the
# group hwmon, a way round both for any program of the user (F11); that rule goes.
sudo rm -f /etc/udev/rules.d/99-hardware-hub-hwmon.rules

sudo udevadm control --reload-rules
sudo udevadm trigger --subsystem-match=hidraw --action=add 2>/dev/null || true
sudo udevadm trigger --subsystem-match=usb --attr-match=idVendor=1e71 --attr-match=idProduct=300c 2>/dev/null || true
echo "udev rules installed and reloaded"

# 4. Install polkit policy + JS rules, filled in for this user
echo "Installing polkit policy + JS rules..."
sudo mkdir -p /usr/share/polkit-1/actions
sudo install -o root -g root -m 644 "$DIR/app/com.hardwarehub.policy" /usr/share/polkit-1/actions/com.hardwarehub.policy
# Earlier versions installed the policy under this name; it also declared an NVIDIA driver install action.
sudo rm -f /usr/share/polkit-1/actions/com.hardwarehub.install-nvidia.policy
sudo mkdir -p /etc/polkit-1/rules.d
# The fixed-speed helpers: this user's active local seat only
sudo install -o root -g root -m 644 "$STAGE/90-hardware-hub.rules" /etc/polkit-1/rules.d/90-hardware-hub.rules
# The release-only helper, in any session (it can only hand the fans back)
sudo install -o root -g root -m 644 "$STAGE/91-hardware-hub-release.rules" /etc/polkit-1/rules.d/91-hardware-hub-release.rules
echo "polkit policy + JS rules installed"

# 4b. Load both board LPC chips at boot with the tested legacy I/O override.
if [ "$(cat /sys/class/dmi/id/board_name 2>/dev/null)" = "Z790 AORUS MASTER X" ]; then
    sudo install -o root -g root -m 644 "$DIR/polkit/hardware-hub-it87.conf" /etc/modprobe.d/hardware-hub-it87.conf
    sudo install -o root -g root -m 644 "$DIR/polkit/hardware-hub-it87.modules" /etc/modules-load.d/hardware-hub-it87.conf
    sudo modprobe it87
fi

# 5. Install desktop entry
echo "Installing desktop entry..."
install -Dm644 "$STAGE/hardware-hub.desktop" "$_REAL_HOME/.local/share/applications/hardware-hub.desktop"
update-desktop-database "$_REAL_HOME/.local/share/applications/" 2>/dev/null || true
echo "desktop entry installed"

# 6. Install systemd user unit
echo "Installing systemd user unit..."
install -Dm644 "$STAGE/hardware-hub.service" "$_REAL_HOME/.config/systemd/user/hardware-hub.service"
systemctl --user daemon-reload
echo "systemd unit installed (enable with: systemctl --user enable --now hardware-hub)"

# 7. Executables with passwordless polkit grants MUST live outside a user-writable tree.
sudo install -d -o root -g root -m 755 /usr/local/libexec/hardware-hub
for helper in gpu_fan_set.sh kraken_hwmon_set.sh mb_hwmon_set.sh release_fans.sh; do
    sudo install -o root -g root -m 755 "$DIR/app/hardware_hub/$helper" "/usr/local/libexec/hardware-hub/$helper"
done
# The NVIDIA driver install helper of earlier versions is gone; so is the copy it left here.
sudo rm -f /usr/local/libexec/hardware-hub/install_nvidia.sh
# Old user-writable helpers must not remain usable via outdated policies.
rm -f "$_REAL_HOME/.config/hardware-hub/gpu_fan_set.sh" \
      "$_REAL_HOME/.config/hardware-hub/kraken_hwmon_set.sh" \
      "$_REAL_HOME/.config/hardware-hub/install_nvidia.sh"

echo
echo "=== Setup complete ==="
echo "Log out and back in (or: newgrp kraken) for group membership to take effect."
echo "Then launch with: $DIR/run.sh"
