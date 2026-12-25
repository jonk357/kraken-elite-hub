#!/bin/bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Privileged Z790 AORUS MASTER X ITE write: reject other chips, nodes and values.
# No header is set below its lower limit, whoever asks: 70 percent for the processor fan, 30 percent
# for the others; the second chip's headers (the pump headers among them) take no fixed speed at all.
# hardware.py holds the same numbers (floor(), NO_FIXED_SPEED).
set -euo pipefail
# The signals a caller can still send it are ignored: from its terminal, and the timers and limits a
# program can set before it starts the helper (F32). That narrows the gap between the steps
# below; it does not close it (a CPU-time limit ends in SIGKILL, which nothing can ignore). A header
# a step was cut short on stays in manual mode or full speed: the app reads the mode back and keeps a
# header it cannot confirm as one whose state is not known, which the fail-safe goes on trying.
trap '' INT TERM HUP QUIT TSTP TTIN TTOU ALRM VTALRM PROF XCPU XFSZ
path=${1-}
value=${2-}
[[ $# == 2 && $path =~ ^/sys/class/hwmon/hwmon[0-9]+/(pwm([1-5])(_enable)?)$ ]] || exit 2
node=${BASH_REMATCH[1]}
number=${BASH_REMATCH[2]}
base=${path%/*}
name=$(<"$base/name")
# The header's lower limit as a duty of 255, as the app rounds it: 70 % is 178, 30 % is 76. The
# it87952 starts manual mode from what its duty register holds, which may be below the limit, and
# changes a fixed duty by itself afterwards: no fixed speed is safe there, so its headers are only
# ever put back on the BIOS curve (N3).
case $name:$number in
    it8689_900a090a:1) min=178 ;;        # CPU_FAN
    it8689_900a090a:[2-5]) min=76 ;;     # SYS_FAN1, SYS_FAN2, SYS_FAN3, CPU_OPT
    it87952_900a090a:[123]) min=none ;;  # SYS_FAN5_PUMP, SYS_FAN6_PUMP, SYS_FAN4
    *) exit 2 ;;
esac
[[ -w $path && $value =~ ^[0-9]{1,3}$ ]] || exit 2
value=$((10#$value))  # "077" is seventy-seven, here as in the kernel
if [[ $min == none ]]; then
    [[ $node == *_enable ]] && (( value == 2 )) || exit 2
elif [[ $node == *_enable ]]; then
    (( value == 1 || value == 2 )) || exit 2
else
    (( value >= min && value <= 255 )) || exit 2
fi
# Manual mode (1) goes through full speed (0) first (F32); if that write fails, the script ends
# here (set -e) and manual mode is not asked for. What mode 1 then starts from, in the it87 driver:
# on the it8689 (Gigabyte, the driver's "conventional override") mode 0 writes 255 into the duty
# register and mode 1 takes the duty from there, so it starts at full speed. The duty is still read
# after mode 1 and lifted at once if it is below the limit; the order cannot be turned round (it87
# refuses a duty while the header is on the BIOS curve). If the lift fails the header goes back to
# the BIOS curve, and the call fails; if that fails too, the call fails with the header in manual
# mode, which the app reads back and keeps as one whose state is not known (N3).
if [[ $node == *_enable ]] && (( value == 1 )); then
    printf '0' > "$path"
fi
printf '%s' "$value" > "$path"
if [[ $node == *_enable ]] && (( value == 1 )); then
    duty=$(<"$base/pwm$number") || duty=0
    [[ $duty =~ ^[0-9]+$ ]] && (( 10#$duty >= min )) && exit 0
    printf '%s' "$min" > "$base/pwm$number" && exit 0
    printf '2' > "$path"
    exit 1
fi
