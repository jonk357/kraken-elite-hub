# SPDX-License-Identifier: GPL-3.0-or-later
"""Hardware Hub — give back the fans a process left held when it ended without doing so itself.

The service runs this once the app has ended, however it ended (ExecStopPost in
hardware-hub.service, through `run.sh --hand-back`). After a clean exit the app has handed
everything back itself, nothing is listed and nothing is done here. After a crash or a kill the
fans the dead process held go back to their own control: the pump and the radiator fan to the
driver's full speed, the card's fan to the card, the board headers to the BIOS curve. Where polkit
refuses that (another user in front, a logout), through the release-only helper, which it grants
in any session (hardware.release_everything).

No window and no Qt: only hardware.py.
"""
import logging
import sys

from . import hardware


def main() -> int:
    logging.basicConfig(level=logging.INFO)
    log = logging.getLogger(__name__)
    if not hardware.left_behind():
        return 0
    failed = hardware.hand_back()
    if failed:
        log.critical("Could not hand back: %s. Check pump/fan RPM and temperatures.", ", ".join(failed))
        return 1
    log.warning("The fans the ended process held are handed back.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
