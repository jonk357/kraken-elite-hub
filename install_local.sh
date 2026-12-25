#!/bin/bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Hardware Hub — local install (no sudo needed for this part)
# Sets up the venv, installs Python deps, verifies imports.
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"

echo "=== Hardware Hub Local Install ==="

# 1. Create venv if missing (requirements.txt is made for Python 3.11 or newer)
if [ ! -d ".venv" ]; then
    python -c 'import sys; sys.exit(sys.version_info < (3, 11))' || { echo "Python 3.11 or newer is needed." >&2; exit 1; }
    echo "Creating Python venv..."
    python -m venv .venv
fi

# 2. Install deps: the exact versions in requirements.txt and nothing else. pip checks every file
#    it fetches against the hashes written there and stops if one does not match. Not covered: the
#    setuptools pip fetches by itself to build crcmod, docopt and smbus (requirements.txt says so).
echo "Installing Python dependencies..."
.venv/bin/pip install --quiet --require-hashes -r requirements.txt
echo "Dependencies installed."

# 3. Verify imports (the names the app imports: pillow is PIL, nvidia-ml-py is pynvml, pyusb is usb,
#    hidapi is hid)
echo "Verifying imports..."
.venv/bin/python -c "
import sys
mods = ['PySide6', 'PIL', 'liquidctl', 'pynvml', 'usb', 'hid']
failed = []
for m in mods:
    try:
        __import__(m)
        print(f'  {m}: OK')
    except Exception as e:
        print(f'  {m}: FAIL ({e})')
        failed.append(m)
if failed:
    print(f'Failed: {failed}')
    sys.exit(1)
print('All imports OK.')
"

# 4. Make launcher executable
chmod +x "$DIR/run.sh"

# 5. The launcher's icon (the HH mark) for this user. No password needed. The launcher itself names
#    this folder: setup_permissions.sh fills that in and installs it.
install -Dm644 "$DIR/app/hardware_hub/logo/hh-mark.svg" "$HOME/.local/share/icons/hicolor/scalable/apps/hardware-hub.svg"
gtk-update-icon-cache -q -t "$HOME/.local/share/icons/hicolor" 2>/dev/null || true

echo
echo "=== Local install complete ==="
echo "Next steps:"
echo "  1. Run: $DIR/setup_permissions.sh  (one-time, as yourself: it asks for your password where it needs root)"
echo "  2. Log out and back in"
echo "  3. Launch: $DIR/run.sh"
