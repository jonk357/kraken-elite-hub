# SPDX-License-Identifier: GPL-3.0-or-later
"""Shared by every test in this folder."""
import sys
from pathlib import Path

import pytest

# The app's package, for a plain `python -m pytest tests` in a checkout (the runners set PYTHONPATH too).
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))


@pytest.fixture(autouse=True)
def own_list_of_held_fans(tmp_path, monkeypatch):
    """The app notes the fans it holds in a list and in a file in the runtime folder
    (hardware.HELD_FILE). Each test gets its own of both: none inherits a fan another test took,
    and none can touch the file of a Hardware Hub that is running on this machine. Nor can a test
    reach a root helper installed on this machine: the folder they are looked for in is empty."""
    from hardware_hub import hardware
    monkeypatch.setattr(hardware, "HELD_FILE", tmp_path / "hardware-hub.held", raising=False)
    monkeypatch.setattr(hardware, "_held", {}, raising=False)
    monkeypatch.setattr(hardware, "_left", set(), raising=False)
    monkeypatch.setattr(hardware, "_writing", {}, raising=False)
    monkeypatch.setattr(hardware, "_unresolved", set(), raising=False)
    monkeypatch.setattr(hardware, "_card_off_window", False, raising=False)  # main() turns it on; tests start without
    monkeypatch.setattr(hardware, "HELPERS", str(tmp_path / "no-root-helpers"), raising=False)
    # Nor does a test see the pump of this machine on USB (the display's firmware check reads it).
    from hardware_hub import kraken_lighting
    (tmp_path / "no-usb-devices").mkdir()
    monkeypatch.setattr(kraken_lighting, "USB_DEVICES", str(tmp_path / "no-usb-devices"), raising=False)
    monkeypatch.setattr(kraken_lighting, "INSTANCE_FD", None, raising=False)  # a test's instance lock ends with it
    # Nor a quarantine another test left (kraken_ring._unreleased: a teardown not confirmed).
    from hardware_hub import kraken_ring
    monkeypatch.setattr(kraken_ring, "_unreleased", set(), raising=False)
    # Nor the user's own fonts and animation for the glass (lcd_render.LOCAL_FONTS, LOCAL_MEDIA).
    from hardware_hub import lcd_render
    monkeypatch.setattr(lcd_render, "LOCAL_FONTS", tmp_path / "no-local-fonts", raising=False)
    monkeypatch.setattr(lcd_render, "LOCAL_MEDIA", tmp_path / "no-local-media", raising=False)


@pytest.fixture(autouse=True)
def no_pump_display_page_outlives_its_test():
    """A test that fails half-way never reaches its own clean-up, and a pump display page left
    alive keeps its clocks running. In a later test that stands in for the pump it then finds the
    pump "reconnected" and sends brightness, orientation and a face in that test's name
    (tests/test_phase30.py::test_bucket_wipe_and_error_pill did, at random: 2026-12-23)."""
    yield
    widgets, display = sys.modules.get("PySide6.QtWidgets"), sys.modules.get("hardware_hub.nzxt_display_tab")
    app = widgets and widgets.QApplication.instance()
    if not (app and display):
        return
    for page in app.allWidgets():
        if isinstance(page, display.NzxtDisplayTab) and not page._stopping:
            page.shutdown()
