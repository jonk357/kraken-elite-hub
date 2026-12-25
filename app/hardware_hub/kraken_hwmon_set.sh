#!/bin/bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Privileged Kraken write: verify the current chip, node, and value before sysfs access.
# The pump is never set below 20 percent, whoever asks: PUMP_MIN is that limit as a duty of 255,
# as the app rounds it, and hardware.py holds the same number (FLOOR_PUMP).
#   kraken_hwmon_set.sh <hwmon>/pwmN <duty>            store a duty (the driver applies it in mode 1 only)
#   kraken_hwmon_set.sh <hwmon>/pwmN_enable 0          the driver's full speed; it stops managing
#   kraken_hwmon_set.sh <hwmon>/pwmN_enable 1 <duty>   a fixed duty: the duty first, then mode 1
# Mode 1 is taken only with its duty in the same call (N3, F32): the driver starts
# mode 1 with the duty stored last, and pwmN reads the duty the cooler reports, not that one, so
# nothing else could show it is not below the limit.
set -euo pipefail
PUMP_MIN=51
path=${1-}
value=${2-}
[[ ($# == 2 || $# == 3) && $path =~ ^/sys/class/hwmon/hwmon[0-9]+/(pwm[12])(_enable)?$ ]] || exit 2
channel=${BASH_REMATCH[1]}
base=${path%/*}
[[ $(<"$base/name") == kraken2023elite && -w $path && $value =~ ^[0-9]{1,3}$ ]] || exit 2
value=$((10#$value))  # "077" is seventy-seven, here as in the kernel

# A duty for this channel: up to three digits, at most 255, and for the pump not below PUMP_MIN.
duty_ok() {
    [[ $1 =~ ^[0-9]{1,3}$ ]] || return 1
    case $channel in
        pwm1) (( 10#$1 >= PUMP_MIN && 10#$1 <= 255 )) ;;   # the pump
        pwm2) (( 10#$1 <= 255 )) ;;                         # the radiator fan: no lower limit
    esac
}

if [[ $path == */"$channel" ]]; then
    (( $# == 2 )) && duty_ok "$value" || exit 2
elif (( value == 1 )); then
    (( $# == 3 )) && duty_ok "$3" || exit 2
    printf '%s' "$((10#$3))" > "$base/$channel"
else
    # 0: full speed, the driver stops managing it. 2 would put the channel on the driver's curve,
    # which this helper cannot see: all zeros until root fills it, and without the full speed at
    # 59 C coolant that the other two modes keep. Refused for the pump and the fan.
    (( value == 0 && $# == 2 )) || exit 2
fi
printf '%s' "$value" > "$path"
