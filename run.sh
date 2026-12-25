#!/bin/bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Hardware Hub launcher — only unprivileged code; setup_permissions.sh installs root-owned helpers.
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"
export PYTHONPATH="$DIR/app${PYTHONPATH:+:$PYTHONPATH}"

if [ -d ".venv" ]; then
    # After the app has ended (the service's ExecStopPost): give back any fan it still held.
    if [ "${1-}" = "--hand-back" ]; then
        exec .venv/bin/python -m hardware_hub.handback
    fi
    exec .venv/bin/python -m hardware_hub
else
    echo "ERROR: .venv not found. Run setup first." >&2
    exit 1
fi
