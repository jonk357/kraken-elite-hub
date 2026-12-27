![Hardware Hub, an unofficial Linux app for the NZXT Kraken Elite (2023), with an app-drawn temperature preview.](docs/assets/banner.png)

[**Quickstart**](#quickstart) · [**Supported hardware**](#supported-hardware) · [**Requirements**](#requirements) · [**Warnings**](#hardware-risk-warning) · [**Known limitations**](#known-limitations) · [**Issues**](https://github.com/jonk357/kraken-elite-hub/issues) · [**Contributing**](CONTRIBUTING.md)

[![License: GPL-3.0-or-later](https://img.shields.io/badge/license-GPL--3.0--or--later-blue.svg)](LICENSE)
![Platform: Linux](https://img.shields.io/badge/platform-Linux-informational.svg)
![Python: 3.11–3.14](https://img.shields.io/badge/python-3.11%E2%80%933.14-informational.svg)

# Hardware Hub — for the NZXT Kraken Elite (2023) on Linux: LCD, fan, pump and RGB control

**A Linux desktop utility for pump LCD screens, fan and pump speeds, RGB lighting, and motherboard fan headers on the tested setup.**

Hardware Hub displays gauges, big numbers, clocks, or your own picture or GIF on the round 640 × 640 pump screen of the NZXT Kraken Elite (2023). It can set fixed speeds on supported cooling channels or leave them to their own control, and manages lighting on compatible devices through OpenRGB or, for the cooler's RGB controller, liquidctl. It was built and tested on a single machine: Arch Linux with the NZXT Kraken Elite (2023) (USB `1e71:300c`, firmware `2.01`), a Gigabyte Z790 AORUS MASTER X, and an NVIDIA GeForce RTX 3090. On exit, Hardware Hub attempts to hand back the fans it still holds (see [Known limitations](#known-limitations)).

**Unofficial project: Hardware Hub writes directly to cooling hardware and can damage it — read the [hardware risk warning](#hardware-risk-warning) and [known limitations](#known-limitations) before installing.**

![Hardware Hub's Fans page beside its round LCD preview, showing CPU and GPU temperatures.](docs/assets/01-hero.png)
*The Fans page beside an enlarged preview of the round pump screen.*

![Demonstration: switch pages, stage and undo a fan edit, preview LCD faces and an original GIF, then view RGB controls.](docs/assets/demo.gif)
*A 15.8-second walkthrough: the Fans page, a fan edit staged and undone, temperature and clock faces, a GIF preview, and RGB lighting.*

## Right for you if

- You run **Linux** with Python 3.11–3.14 with the current pins, `polkit` (`pkexec`), a C compiler, and `make`, and run the app as a `systemd` user service.
- You own an **NZXT Kraken Elite (2023)** (USB `1e71:300c`, firmware `2.01`) and want to control its pump, radiator fan and round 640 × 640 display on Linux, plus cooler lighting if you have a compatible NZXT RGB controller.
- You have a **Gigabyte Z790 AORUS MASTER X** (first fan chip via `it87`), an **Intel CPU** (`coretemp`), and optionally an **NVIDIA GPU** for fan control.
- Read the operational warnings first: initializing the physical pump display sends commands to erase all 16 onboard media slots, deleting any images or GIFs stored there. Do not run Hardware Hub alongside other hardware-control tools.

*Other cooler models, firmware revisions, motherboards, GPUs, and Linux distributions are untested. CPU temperature comes from Intel's `coretemp` driver. A missing reading counts toward the best-effort fail-safe only while Hardware Hub holds a fan below full speed or at an unknown speed.*

## Features

| | | |
| --- | --- | --- |
| **🌀 Fans and pump**<br>Use fixed speeds or device control for the pump and radiator fan (`nzxt-kraken3`), the first board chip's five headers (`it87`), and optionally fan index 0 on NVIDIA GPU index 0. | **🖥️ Pump LCD**<br>Show gauges, big numbers, clocks, or your own picture or GIF on the round 640 × 640 screen (requires firmware `2.01`). | **💡 RGB lighting**<br>Manage lighting on detected, compatible devices: liquidctl for the NZXT RGB controller and OpenRGB for other supported devices. |
| **↩️ Exit hand-back**<br>On exit, attempts to return held board headers to the BIOS curve, held cooler channels to the driver's full speed, and the held GPU fan to automatic mode (see [Known limitations](#known-limitations)). | **🛡️ Limits and fail-safe**<br>Best-effort minimum speeds for Hardware Hub's fixed-speed requests (no minimum for the radiator fan). After five consecutive checks that each detect a fault, the app attempts to raise or hand back affected fans. Faults include a temperature at or above its limit or an unknown held fan speed; a missing CPU temperature reading counts only while Hardware Hub holds a fan below full speed or at an unknown speed. The checks take about 10 seconds under normal conditions; restoration is not guaranteed ([warnings 5 & 7](#hardware-risk-warning)). | **⚙️ Service and uninstall**<br>Run via `systemd --user` so `ExecStopPost` attempts hand-back after a crash or `SIGKILL`. `./uninstall.sh` removes system and launcher files only if its fan hand-back checks permit it; it leaves the checkout, `.venv`, and user settings. |

## Screenshots

The screenshots, banner preview and animated walkthrough were made offscreen using simulated readings, device states and lighting-service states. No physical hardware was used to make them.

| Fans | Pump display |
| --- | --- |
| ![Hardware Hub's Fans page with pump, radiator, NVIDIA GPU and Gigabyte motherboard-header readings and Auto (BIOS) states.](docs/assets/02-fans.png) | ![Pump-display setup with a dual-temperature face, metric and gradient selectors, screen controls and sensor readings.](docs/assets/03-pump-display.png) |
| **RGB lighting** | **Custom GIF preview** |
| ![RGB lighting controls for all devices and individual GPU, cooler, motherboard and RAM cards, with a static violet selection.](docs/assets/04-rgb-lighting.png) | ![An original orbit animation previewed in the app's round LCD area, with pending edits shown.](docs/assets/05-custom-gif.png) |

## Quickstart

Check [Requirements](#requirements) and read the [hardware risk warning](#hardware-risk-warning) before installing.

**1. Clone and run the setup scripts.** Run these in order as your regular desktop user with `sudo` access, not by prefixing them with `sudo`; stop if any command fails. The last two invoke `sudo` for privileged steps and may prompt for authentication. Have `git` and a compatible `python` with `venv` and `pip` available first.

```bash
git clone https://github.com/jonk357/kraken-elite-hub hardware-hub && cd hardware-hub
./install_local.sh        # installs the pinned requirements in .venv with pip --require-hashes (isolated build dependencies are not covered).
./install_udev.sh         # installs a udev rule disabling autosuspend for matching NZXT USB devices and all 05e3:0608 hubs (see warning 8).
./setup_permissions.sh    # group, udev access rules, polkit rules, root helpers, launcher, service
```

**2. Log out of all sessions and back in** so the service inherits the new `kraken` group membership. If the user manager stays running between logins, reboot before starting the service.

**3. From your graphical desktop session, start Hardware Hub as a `systemd` user service** (see [warning 6](#hardware-risk-warning)). The service starts with the window hidden; after it starts, open Hardware Hub from the application menu or system tray.

```bash
systemctl --user enable --now hardware-hub
```

Keep the checkout at the absolute path used during setup. The path may contain only ASCII letters, digits and `. _ / + -`.

## Supported hardware

Tested on a single configuration only (Super-I/O chips on the tested board: `it8689` / `it87952`). See [Requirements](#requirements) for full setup dependencies.

| Component | Tested / target hardware | Interface / driver | Status and notes |
| --- | --- | --- | --- |
| Cooler (pump, radiator fan, 640 × 640 LCD) | NZXT Kraken Elite (2023), USB `1e71:300c`, firmware `2.01` | Kernel `nzxt-kraken3` hwmon driver; USB display via liquidctl | Tested (one machine). Hardware Hub refuses display writes if the firmware it checks is unreadable or not `2.01`, or if it detects more than one matching pump. See [Known limitations](#known-limitations) for the multi-pump detection limit. Other models and firmware revisions are untested. |
| Board fan chip 1 (five headers) | Gigabyte Z790 AORUS MASTER X (first fan chip) | Out-of-tree `it87` driver (`mmio=off ignore_resource_conflict=1`) | Tested (one machine). Other motherboards are untested. |
| Board fan chip 2 (`SYS_FAN4`, `SYS_FAN5_PUMP`, `SYS_FAN6_PUMP`) | Gigabyte Z790 AORUS MASTER X (second fan chip) | `it87` | Not displayed or set to a fixed speed. Hand-back, including the release-only helper, can set these headers to BIOS-curve mode even if the app did not take them (see [Known limitations](#known-limitations)). |
| GPU fan control | NVIDIA GeForce RTX 3090 | NVIDIA driver (via privileged `polkit` helpers) | Optional; controls fan index 0 on NVIDIA GPU index 0. Tested only on the RTX 3090. |
| RGB lighting | Fan and pump lighting | OpenRGB (`openrgb`) and liquidctl | The OpenRGB path needs `openrgb` and its running server. Cooler RGB uses a compatible NZXT RGB controller through liquidctl. |
| CPU temperature | Intel CPUs | Kernel `coretemp` driver | Intel `coretemp` only. A missing CPU reading counts toward the fail-safe while Hardware Hub holds a fan below full speed or at an unknown speed. |
| Operating system | Arch Linux | Linux, Python 3.11–3.14 with the current pins, `polkit` (`pkexec`), C compiler & `make`, `systemd` | Tested on Arch Linux (`it87-dkms-git`). Other distributions are untested. |

## Requirements

- Linux with Python 3.11–3.14 with the current pins, `polkit` (`pkexec`), and a C compiler and
  `make` (three of the Python packages are built from source).
- OpenRGB (`openrgb`) from your distribution, for the lights.
- The kernel's `nzxt-kraken3` hwmon driver for the cooler.
- For the board's fan chips, the out-of-tree `it87` driver (on Arch: `it87-dkms-git`). On the
  Z790 AORUS MASTER X, `setup_permissions.sh` has it load at boot with
  `mmio=off ignore_resource_conflict=1`.
- The NVIDIA driver, for the card's fans (optional).

## Uninstall

```bash
./uninstall.sh
```

It stops the service (which hands the fans back), then removes every file the install scripts put
in place and takes you out of the group `kraken`. It leaves this folder and your settings in
`~/.config/hardware-hub`. If Hardware Hub still runs, or the hand-back check reports a fan it held as
not handed back, it removes nothing and says so: the helpers that can still hand the fan back stay.
Switch the computer off and on, then run it again. These checks have exceptions (see Known
limitations): a record of held fans whose start mark is damaged, a cooler that drops off USB while
the release-only helper gives it back, and a Hardware Hub started just as the uninstaller ends.

## Your own typeface and animation on the pump display

No font or animation comes with Hardware Hub. The pump display uses, in this order:

- `~/.config/hardware-hub/fonts/bold.otf` (or `.ttf`) and `regular.otf` (or `.ttf`), if you put them
  there; else Noto Sans or DejaVu Sans, if installed; else Pillow's own font.
- For the faces drawn over an animation, `~/.config/hardware-hub/media/background.gif`; else the GIF
  you pick for the face.

## Tests

```bash
.venv/bin/python -m pytest tests
```

The tests use stand-ins for the fans, the chips and the pump, and keep their own list of held fans.
They are not fully sealed off from your machine, though: run them from a checkout, as yourself, and
never while Hardware Hub is running.

---

> **Independent Project — Not Affiliated with NZXT:** Hardware Hub is an independent, unofficial
> open-source project and is **not** affiliated with, endorsed by, sponsored by, or supported by
> NZXT, Inc., NVIDIA Corporation, Gigabyte Technology Co., Ltd., or any other hardware manufacturer.
> "NZXT", "Kraken", and "NZXT CAM" are trademarks or registered trademarks of NZXT, Inc. Other product
> and company names mentioned herein are trademarks of their respective owners and are used solely
> for descriptive hardware-compatibility identification.

<a id="hardware-risk-warning"></a>

## ⚠️ HARDWARE RISK WARNING, OPERATIONAL LIMITS, AND DISCLAIMER OF WARRANTY

**READ BEFORE INSTALLING OR RUNNING HARDWARE HUB.** This software writes directly to CPU
liquid-cooler pump controls, radiator and motherboard Super-I/O (`it87`) fan headers, NVIDIA GPU fan
controls (via privileged `polkit` helpers), and USB microcontroller display interfaces. Bugs,
misconfiguration, kernel/driver differences, permission refusals, or software crashes **can stop or
slow cooling fans/pumps, cause severe overheating, corrupt or wear device memory, void manufacturer
hardware warranties, or permanently damage your computer hardware.**

### Mandatory Operational Warnings & Tested Limits

1. **Tested on One Hardware Configuration Only:** Hardware Hub was built and tested on a single Linux
   machine (NZXT Kraken Elite (2023), USB `1e71:300c`, firmware 2.01; Gigabyte Z790 AORUS MASTER X
   with `it8689` / `it87952` Super-I/O chips; NVIDIA GeForce RTX 3090; Arch Linux). Behavior on other
   motherboards, GPUs, cooler models, or firmware revisions is **untested**. Hardware Hub keeps the
   display off and says why if the firmware it checks is unreadable or is not 2.01. This check does not
   prove both display connections reach the same pump if a second pump is not counted; see Known
   limitations. Fans and lights do not depend on it.
2. **Independent Project — Manufacturer Warranties:** Hardware Hub is **not** made, endorsed,
   sponsored, or supported by NZXT, Inc., NVIDIA Corporation, or Gigabyte Technology Co., Ltd. Using
   third-party fan, pump, Super-I/O, or USB control software may void your hardware warranties.
3. **Destructive On-Device Picture Wipe (`1e71:300c`):** Starting the pump display sends
   initialization commands that **delete all 16 stored images/GIFs in the pump's onboard memory**.
   Any media previously uploaded to the cooler with other software will be erased.
4. **Never Run Alongside Other Hardware-Control Software:** Do **not** run Hardware Hub at the same
   time as NZXT CAM (e.g., via VM USB passthrough), CoolerControl, standalone `liquidctl` loops,
   `fancontrol`, or GPU fan utilities. Concurrent writes cause USB bus contention, protocol
   desynchronization, and erratic fan/pump behavior.
5. **The Limits Bind Hardware Hub Only:** Hardware Hub never sets the pump below 20 percent, the
   processor fan and pump headers below 70 percent, or other headers below 30 percent, and its
   root helpers refuse lower values. The radiator fan has no lower limit: Hardware Hub lets you set
   it as low as 0 percent. Other programs that talk to the pump or the fan chips directly
   (`liquidctl`, for one) are not bound by these limits. And any program you run may ask the
   release-only helper to hand the fans back to their own control. `setup_permissions.sh` puts you
   in the group `kraken` and opens the pump's USB device to it: from then on any program you run can
   send the pump any command, a speed of zero included. On the board's second fan chip (SYS_FAN4,
   SYS_FAN5_PUMP, SYS_FAN6_PUMP) the firmware changes a fixed speed by itself, so Hardware Hub sets
   no speed there, and all it ever writes to those headers is the BIOS curve (see Known limitations):
   do not rely on Hardware Hub for a pump on those headers.
6. **Run via the `systemd` User Service for Post-Crash Fan Hand-Back:** Automatic restoration of pump,
   motherboard, and GPU fans to hardware/BIOS control **after an application crash or `SIGKILL`**
   relies on `ExecStopPost` in `hardware-hub.service`. If you launch the window directly without the
   service and the process crashes or is killed, fans may stay at their last manual speed until
   Hardware Hub starts again, a reboot, or a manual reset.
7. **Intel-Only CPU Temperature Reading & Best-Effort Fail-Safe:** Processor temperature monitoring
   reads the Linux `coretemp` driver (**Intel CPUs only**). Hardware Hub attempts to raise or hand back
   affected fans after five consecutive checks that each detect a fault (about 10 seconds under normal
   conditions, not a deadline); a missing CPU temperature reading counts as a fault only while Hardware
   Hub holds a fan below full speed or at an unknown speed. The fail-safe watches only temperatures
   relevant to cooling channels Hardware Hub holds below full speed or at an unknown speed: CPU
   temperature (90 °C limit) for any such channel, coolant temperature (50 °C limit) for the pump or
   radiator fan, and GPU temperature (85 °C limit) for the GPU fan. A watched temperature counts as a
   fault if the reading is missing or at or above its limit; an unknown held fan speed is also a fault.
   The minimum speeds and the fail-safe are **best-effort aids only**; they can be delayed, blocked by
   session/polkit policy, or defeated by kernel/driver hangs, and **do not replace BIOS/firmware
   thermal protection**. Fixed fan speeds are granted only to your active local desktop session.
8. **USB Power-Saving Disabled Globally for Matching Hubs:** `install_udev.sh` installs
   `50-kraken-lcd.rules`, which disables Linux USB autosuspend (`power/control=on`) for all attached
   `1e71:*` devices and for **every Genesys Logic `05e3:0608` USB 2.0 hub** on the host, increasing
   idle USB power draw on those buses.

### Legal Disclaimer of Warranty and Limitation of Liability

THIS SOFTWARE IS PROVIDED **"AS IS"** AND **"WITH ALL FAULTS"**, FREE OF CHARGE, **WITHOUT WARRANTY OF
ANY KIND**, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO ANY IMPLIED WARRANTIES OF
**MERCHANTABILITY**, **FITNESS FOR A PARTICULAR PURPOSE**, **TITLE**, **NON-INFRINGEMENT**, OR **SAFETY
OF HARDWARE OPERATION**. THE ENTIRE RISK AS TO THE QUALITY, PERFORMANCE, AND PHYSICAL OR THERMAL
EFFECTS OF THE SOFTWARE ON YOUR COMPUTER HARDWARE IS SOLELY WITH YOU.

TO THE MAXIMUM EXTENT PERMITTED BY APPLICABLE LAW (AND AS FURTHER SET FORTH IN SECTIONS 15, 16, AND 17
OF THE GNU GENERAL PUBLIC LICENSE VERSION 3.0), IN NO EVENT SHALL THE AUTHOR(S), COPYRIGHT HOLDER(S),
OR CONTRIBUTORS BE LIABLE FOR ANY CLAIM, DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, PUNITIVE, OR
CONSEQUENTIAL DAMAGES (INCLUDING, WITHOUT LIMITATION, OVERHEATING, HARDWARE FAILURE OR BRICKING,
VOIDING OF WARRANTIES, LOSS OF DATA, OR SYSTEM DOWNTIME), HOWEVER CAUSED AND ON ANY THEORY OF
LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE), ARISING
IN ANY WAY OUT OF THE INSTALLING, RUNNING, OR USE OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY
OF SUCH DAMAGE.

## Known limitations

Hardware Hub cannot rule out the cases below.

- **A fan helper that hangs.** If a helper that sets a fan as root does not finish in time (in a
  hung driver, say), Hardware Hub sets no fan speed until it is started again, and its window shows
  the cooling alert. It cannot tell whether that helper still writes later, even after Hardware Hub
  has restarted. The helpers refuse any speed below the limits of warning 5, so such a write can only
  set a speed within them, or hand the fan back to its own control.
- **A hand-back that hangs.** If handing a fan back does not finish in time (in a hung driver, say),
  Hardware Hub counts that fan as not given back and asks the release-only helper to give the fans
  back. If that helper gives this fan back, Hardware Hub takes the fan off its record of held fans,
  although the first hand-back may still be running; if that one still writes, it can only give the
  fan back as well. If the release-only helper does not confirm release, Hardware Hub keeps the fan
  on record for retry, but the original hand-back may still finish. If the release-only helper
  clears the record, the next start may have nothing to retry. Either way the log names the fan as
  not handed back, and until Hardware Hub starts again it sets no fan speed and its window shows the
  cooling alert. Check that fan.
- **An unreadable record of held fans.** Hardware Hub notes the fans it holds in `hardware-hub.held`
  in your session's runtime folder (`$XDG_RUNTIME_DIR`). If that file cannot be read, which fans an
  earlier run held is not known: Hardware Hub keeps the file as it is, sets no fan speed and its
  window shows the cooling alert until the file is gone. Check the fans and temperatures, then
  restart the computer (which empties that folder) or remove the file.
- **A record of held fans with a damaged start mark.** That record also notes which start of the
  computer it was written in, as no fan is held any more after a restart. If the record is readable
  but its start mark is malformed, Hardware Hub can mistake it for a record from before the last
  restart and delete it without handing back the fans it lists. Those fans stay as they are: the
  hand-back after a crash and the uninstaller go on as if nothing were held, and the uninstaller
  removes the helpers. Nothing on the screen says so; the log says the list "is from before this
  machine was started". Leave the file alone; if it was changed, check every fan before you uninstall.
- **A Hardware Hub started just as the uninstaller ends.** The uninstaller holds the lock that lets
  only one Hardware Hub run, so that none can start while it works, and it deletes that lock's file
  as it ends. A Hardware Hub started in that very moment (one that has opened the file but not yet
  locked it) and another started after it can then both run, each with a lock of its own, and both
  may drive the pump display and the lights at once (warning 4). The root helpers are gone by then,
  so on a machine set up by these install scripts neither can set a fan. You see two Hardware Hubs
  (two tray icons, say). Do not start Hardware Hub while the uninstaller runs; if two run, quit both.
- **The board's second fan chip (left on the BIOS curve by design).** By design, Hardware Hub
  keeps `SYS_FAN4`, `SYS_FAN5_PUMP`, and `SYS_FAN6_PUMP` out of the app — it neither displays them
  nor sets a speed on them. That chip starts a fixed speed from whatever speed it last held (which
  can be below the limits) before Hardware Hub can set it, and it changes a fixed speed on its own,
  so leaving those headers on the BIOS curve is a deliberate safety boundary. The only thing Hardware
  Hub ever writes to them is the BIOS curve: the release-only helper puts every board header on the
  BIOS curve, these three included, whether Hardware Hub holds it or not (just as it puts the cooler
  on its driver's full speed and the card's fan on the card's own control), and any hold left on one
  of them by an earlier version of Hardware Hub is handed back to that curve. Hardware Hub calls that
  helper when handing a fan back, or the fail-safe, is refused or fails; any program you run may call
  it too (warning 5). Nothing on the screen says so. If the BIOS has one of those headers set to
  anything other than its curve (full speed for a pump, say), that helper puts it on the curve.
- **A permission refusal while taking a header.** To take one of the first fan chip's
  headers, Hardware Hub first puts it at full speed and only then gives it a fixed speed, because
  that chip starts a fixed speed from an old speed it keeps, which can be below the limits. When the
  header's files are root's, as these install scripts leave them, the root helper takes both steps.
  If the full-speed step is denied for lack of permission but the next direct write to enter fixed
  mode succeeds, the header can enter fixed mode at its old speed, possibly below the limits.
  If setting its speed then fails, and putting it back on the BIOS curve fails too, it stays so; the
  window shows the cooling alert and the fail-safe keeps trying it. Leave the permissions of the fan
  files as the install scripts leave them.
- **A cooler that drops off USB while the release-only helper gives it back.** Hardware Hub counts a
  cooler channel as given back by that helper only if the helper names it as written and the channel
  then reads the driver's full speed. If the cooler reconnects between the write and the check and
  the new channel reuses the same Linux control-file path, its default mode can look like full-speed
  confirmation. Hardware Hub can then clear the hold even though the helper wrote only to the old
  connection. Nothing on the screen says so. If the system log shows the cooler reconnecting while
  Hardware Hub gives the fans back, check that the pump and the radiator fan run at full speed.
- **A pump connection that is not let go.** If a call to the pump hangs, or Hardware Hub cannot
  release its connection to the pump, the pump display gets nothing new until Hardware Hub restarts,
  and the display page says so. Fans and lights are not affected.
- **More than one pump of this model.** The pump display then stays off and says why. Hardware Hub
  counts these pumps in the system's list of USB devices each time before it connects to the
  display. Two cases get past that count: a second pump plugged in between the count and the
  connection, and one already connected whose USB model number cannot be read from that list at that
  moment (one that is just connecting or disconnecting, say), which is not counted. The display then
  opens beside it, and nothing proves that its commands and its pictures reach the same pump:
  liquidctl opens the display's two connections one after the other, the one for the pictures by
  model and serial number only. Nothing on the screen says so. Use the pump display with one pump of
  this model connected; if a second is connected and the display page does not say that more than
  one is, quit Hardware Hub.
- **A GIF whose later frames are larger than its first.** For the pump's own GIF mode, Hardware Hub
  reads the GIF whole (64 MiB at most) and checks all of it before anything is sent: at most 1000
  frames, the first at most 25 megapixels, all frames together at most 250 megapixels. A later frame
  can exceed 25 megapixels while still passing the total-pixel limit, so decoding it can use
  substantial memory. Pick only GIFs you trust.
- **Quitting while a GIF is being sent.** Each GIF for the pump's own GIF mode is sent from a copy of
  its own, deleted once it has been sent. If Hardware Hub quits (from its tray icon, or as the
  service stops) while an Apply is still sending such a GIF, it waits at most 2 seconds for that
  Apply, then deletes the copy, even if the sender, still running, has not opened it yet. That GIF is
  then not sent, and the pump display does not show it. Apply it again after the next start.
- **Short GIF frame delays.** Where Hardware Hub draws a GIF itself (the faces drawn over an
  animation, and a GIF in the carousel), each frame shows for at least 20 ms: a frame stored with a
  shorter delay is shown for 20 ms, so such a GIF runs slower than its file says. The pump's own GIF
  mode is not affected.

## Contributing

Bug reports and focused fixes are welcome: see [CONTRIBUTING.md](CONTRIBUTING.md) for how to report a
bug or a security issue, run the tests and open a pull request.

## License

Hardware Hub is free software under the GNU General Public License, version 3 or later (`LICENSE`).
Parts of it come from OpenKraken under the MIT License; see `THIRD_PARTY_NOTICES.md`.
