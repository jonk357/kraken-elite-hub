#!/bin/bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Hardware Hub, the release-only root helper (F25). It takes no argument and can only give the
# fans back to their own control: the pump and the radiator fan to the driver's full speed (mode 0),
# the board headers to the BIOS curve (2), the card's fan to the card. Its polkit action is granted
# to the user in any session (polkit/91-hardware-hub-release.rules), so it goes through where the
# fixed-speed helpers are refused: another user in front, a logout. A program that calls it gains
# nothing from it but noise. A part this machine does not have is skipped.
# Exit 0: every fan there is released. 1: a write failed. 2: called with an argument.
# On its output it names each fan it has handed back in this run, as it goes: a cooler channel or a
# board header by the mode file it wrote, the card as "card". The app counts only what it names here as
# handed back; a fan it skipped (not there when it looked) or failed to write is not named (F30, F35).
set -uo pipefail
(( $# == 0 )) || exit 2
failed=0
for base in /sys/class/hwmon/hwmon*; do
    case $(<"$base/name") in
        kraken2023elite) mode=0 ;;
        it8689_900a090a | it87952_900a090a) mode=2 ;;
        *) continue ;;
    esac
    for enable in "$base"/pwm[1-5]_enable; do
        [[ -e $enable ]] || continue
        printf '%s' "$mode" > "$enable" && echo "$enable" || failed=1
    done
done
# The card, if its driver is loaded: gpu_fan_set.sh makes the NVML call. Named by its full path,
# root's folder, never by where this script was started from (F33: started with sudo through
# a link in a user's folder, root would have run a file from there).
# ponytail: a loaded driver without a card fails here every time; check for a card if that ever matters
if [[ -d /sys/module/nvidia ]]; then
    /usr/local/libexec/hardware-hub/gpu_fan_set.sh auto && echo card || failed=1
fi
exit $failed
