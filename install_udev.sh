#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Install udev rules for NZXT Kraken devices.
set -euo pipefail
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
sudo install -o root -g root -m 0644 -- "$root/app/udev/50-kraken-lcd.rules" /etc/udev/rules.d/50-kraken-lcd.rules
sudo udevadm control --reload-rules
# Trigger USB device (for autosuspend rules) and hidraw (for permissions).
sudo udevadm trigger --subsystem-match=usb --attr-match=idVendor=1e71 --attr-match=idProduct=2021
sudo udevadm trigger --subsystem-match=hidraw --attr-match=idVendor=1e71 --attr-match=idProduct=2021
# Also trigger the Genesys hub (05e3:0608) for the autosuspend rule.
sudo udevadm trigger --subsystem-match=usb --attr-match=idVendor=05e3 --attr-match=idProduct=0608
udevadm settle --timeout=10