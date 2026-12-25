#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Hardware Hub — entry point."""
import sys, os

# Ensure app dir is in path when launched as script
import sys
from pathlib import Path
app_dir = Path(__file__).resolve().parent.parent
if str(app_dir) not in sys.path:
    sys.path.insert(0, str(app_dir))

from hardware_hub.main_window import main

if __name__ == "__main__":
    main()
