# Third-party notices

Hardware Hub is licensed under the GNU General Public License, version 3 or later (see `LICENSE`).
This file lists the work of others that it contains, and the programs and libraries it uses.

## Code in this repository that comes from other projects

### OpenKraken (MIT License)

Portions of `app/hardware_hub/kraken_ring.py` are ported from OpenKraken
(https://github.com/davidboulay/OpenKraken, `openkraken/backend/device.py`): the persistent driver
session, the bucket upload and its retry and recovery logic, and several of its constants and
comments. The two-cadence self-heal timer in `app/hardware_hub/nzxt_display_tab.py` and the
warning and critical thresholds (`THRESHOLDS`) in `app/hardware_hub/lcd_render.py` follow
OpenKraken's `engine.py` and `_THRESHOLDS`. The changes made to them, and the rest of Hardware Hub,
are under the GNU General Public License, version 3 or later.

```
MIT License

Copyright (c) 2026 David Boulay

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## Python packages it uses

None of these is included in this repository. `install_local.sh` fetches them from PyPI, at the
exact versions and hashes in `requirements.txt`.

| Package | Version | Used for | License |
|---|---|---|---|
| liquidctl | 1.16.0 | talks to the pump (imported, and its `KrakenZ3` driver extended in-process) | GPL-3.0-or-later |
| PySide6, PySide6-Essentials, PySide6-Addons, shiboken6 (Qt for Python) | 6.11.2 | the window | LGPL-3.0-only OR GPL-2.0-only OR GPL-3.0-only |
| pillow | 13.0.0 | draws the pictures for the pump display | MIT-CMU |
| pyusb | 1.3.1 | the pump display's USB connection | BSD-3-Clause |
| hidapi | 0.15.0 | HID access, for liquidctl | BSD-3-Clause OR GPL-3.0 |
| nvidia-ml-py | 13.610.43 | reads the graphics card | BSD-3-Clause |
| colorlog | 6.12.0 | for liquidctl | MIT |
| crcmod | 1.7 | for liquidctl | MIT |
| docopt | 0.6.2 | for liquidctl | MIT |
| smbus | 1.1.post2 | for liquidctl (not imported by Hardware Hub) | GPL-2.0 / LGPL-2.1 |
| pytest, iniconfig, pluggy | 9.1.1, 2.3.1, 1.7.0 | the tests only | MIT |
| packaging | 26.3 | the tests only | Apache-2.0 OR BSD-2-Clause |
| Pygments | 2.21.0 | the tests only | BSD-2-Clause |

## Programs and drivers it uses

None of these is included in this repository; they come from your Linux distribution or their makers.

- **OpenRGB** (`openrgb`, GPL-2.0-or-later): sets the lights. Hardware Hub starts it as a separate
  program and talks to it over its command line.
- **The NVIDIA driver** (`libnvidia-ml.so.1`, NVIDIA's own licence): `gpu_fan_set.sh` loads it to set
  and release the card's fans.
- **The Linux kernel's hwmon drivers** (`nzxt-kraken3`, and the `it87` driver for the board's fan
  chips): Hardware Hub reads and writes their files under `/sys/class/hwmon`.
- **Fonts**: the window names fonts installed on your system; the pump display uses your own font
  files if you put them in `~/.config/hardware-hub/fonts/`, else Noto Sans or DejaVu Sans if
  installed. No font file is included.
