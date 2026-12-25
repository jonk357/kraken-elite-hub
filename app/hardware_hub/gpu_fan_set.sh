#!/bin/bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Privileged GPU fan control using system Python + NVML, never user-writable venv code.
# The fan is never set below 30 percent, whoever asks: hardware.py holds the same number (FLOOR_GPU).
set -euo pipefail
arg=${1-}
[[ $# == 1 && ( $arg == auto || $arg =~ ^([0-9]|[1-9][0-9]|100)$ ) ]] || exit 2
[[ $arg == auto ]] || (( arg >= 30 )) || exit 2
exec /usr/bin/python -I -S - "$arg" <<'PY'
import ctypes
import sys

# Bind only the NVML calls needed for fan 0; raise on any driver error.
lib = ctypes.CDLL('libnvidia-ml.so.1')
lib.nvmlDeviceGetHandleByIndex_v2.argtypes = [ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p)]
lib.nvmlDeviceSetFanSpeed_v2.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint]
lib.nvmlDeviceSetDefaultFanSpeed_v2.argtypes = [ctypes.c_void_p, ctypes.c_uint]
def check(code):
    if code:
        raise RuntimeError(f'NVML error {code}')

check(lib.nvmlInit_v2())
try:
    handle = ctypes.c_void_p()
    check(lib.nvmlDeviceGetHandleByIndex_v2(0, ctypes.byref(handle)))
    if sys.argv[1] == 'auto':
        check(lib.nvmlDeviceSetDefaultFanSpeed_v2(handle, 0))
    else:
        check(lib.nvmlDeviceSetFanSpeed_v2(handle, 0, int(sys.argv[1])))
finally:
    lib.nvmlShutdown()
PY
