# SPDX-License-Identifier: GPL-3.0-or-later
"""Fix round 2026-12-16: live sensors, upright preview, RGB detection, Apply off the UI thread and the
smooth display. Hermetic: every device call is a stand-in, so nothing here reaches the pump, the fans,
OpenRGB or the real config, with or without the isolating runner."""
import json
import math
import os
import tempfile
import threading
import time
import subprocess
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ["QT_QPA_PLATFORMTHEME"] = ""
from PIL import Image
from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QAction, QCloseEvent, QColor, QImage, QPainter
from PySide6.QtWidgets import QApplication, QComboBox, QLabel, QPushButton, QWidget

from hardware_hub import config
from hardware_hub import kraken_cam_stream as cs
from hardware_hub import kraken_ring_integration as integ
from hardware_hub import nzxt_display_tab as display
from hardware_hub import fans_tab, kraken_lighting, main_window, openrgb_daemon, rgb_control, rgb_tab


def _lcd_stand_ins(sensors, frames, sync_due=False):
    """Stand-ins for everything the display tab reads from or sends to a device."""
    return {
        "cpu_temp": lambda: sensors["cpu_temp"], "gpu_temp": lambda: sensors["gpu_temp"],
        "gpu_load": lambda: sensors["gpu_load"], "gpu_mem_percent": lambda: 30.0,
        "sys_ram_percent": lambda: 40.0, "gpu_available": lambda: True,
        "kraken_status": lambda: {"coolant_temp_c": sensors["liquid"]},
        "kraken_available": lambda: True,
        "kraken_lcd_connection": lambda: ["test-enumeration"], "kraken_lcd_sync_due": lambda: sync_due,
        "kraken_apply_display_base": lambda *a, **k: (True, 80),
        "kraken_set_screen": lambda *a, **k: True,
        "kraken_set_brightness": lambda *a: True, "kraken_set_orientation": lambda *a: True,
        "initialize_kraken_ring": lambda: True, "shutdown_kraken_ring": lambda: True,
        "set_lighting_repaint_hook": lambda hook: None, "request_lcd_reinit": lambda: None,
        "set_lcd_sensor_frame": lambda path: frames.append(Path(path).read_bytes()) or True,
    }


@contextmanager
def display_tab(sync_due=False, **nzxt):
    """A real display tab on a private config. Sensors come from `sensors`; every frame handed to
    the LCD lands in `frames` (the PNG bytes at that moment). Tests drive each tick themselves.
    sync_due=True makes the very first refresh, inside the constructor, push a frame."""
    app = QApplication.instance() or QApplication([])
    with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as temp, ExitStack() as mocks:
        mocks.enter_context(patch.object(config, "FILE", Path(temp) / "config.json"))
        mocks.enter_context(patch.object(display.lcd_render, "DEV_SHM", Path(temp) / "lcd"))
        cfg = deepcopy(config.DEFAULT)
        cfg["nzxt_display"].update({"mode": "cam_triple", **nzxt})
        config.save(cfg)
        sensors = {"cpu_temp": 45.0, "gpu_temp": 51.0, "gpu_load": 20.0, "liquid": 35.0}
        frames = []
        for name, stand_in in _lcd_stand_ins(sensors, frames, sync_due).items():
            mocks.enter_context(patch.object(display, name, side_effect=stand_in))
        tab = display.NzxtDisplayTab()
        for timer in tab.findChildren(QTimer):
            timer.stop()
        try:
            yield SimpleNamespace(app=app, tab=tab, sensors=sensors, frames=frames)
        finally:
            tab.shutdown()
            tab.close()
            tab.deleteLater()
            app.processEvents()


# ---------------------------------------------------------------------------
# Fix 1: the LIVE SENSORS panel
# ---------------------------------------------------------------------------
def test_live_sensors_panel_shows_readings_and_alarm():
    with display_tab() as t:
        t.tab._refresh()
        shown = {key: label.text() for key, label in t.tab._sensor_values.items()}
        assert shown == {"cpu": "45 °C", "liquid": "35 °C", "gpu": "51 °C", "load": "20 %"}
        assert t.tab._sensor_alarms["cpu"].isHidden()
        t.sensors["cpu_temp"] = 93.0  # above the CPU critical threshold
        t.tab._sensor_read_tick()
        t.tab._refresh()
        assert not t.tab._sensor_alarms["cpu"].isHidden()  # the alarm follows the reading at once
        t.tab._eased_at -= 30  # the shown temperature eases there (fix 5); half a minute is plenty
        t.tab._refresh()
        assert t.tab._sensor_values["cpu"].text() == "93 °C"
        t.sensors["gpu_load"] = 0.0  # zero load is a reading, not a missing sensor
        t.tab._refresh()
        assert t.tab._sensor_values["load"].text() == "0 %"


def test_staged_display_edits_stay_in_the_preview_until_apply():
    with display_tab() as t:
        t.app.processEvents()  # startup replay sends the applied face
        applied = t.frames[-1]
        t.tab.thickness_slider.setValue(110)  # staged, not applied
        staged_preview = t.tab._source_image.copy()
        t.tab._sensor_tick()
        t.tab._refresh()
        assert t.frames[-1] == applied  # the glass keeps the applied look
        assert t.tab._source_image == staged_preview and "Preview" in t.tab.push_status.text()
        t.tab.changes.discard()
        t.tab.restore_applied()
        t.tab._sensor_tick()
        assert t.frames[-1] == applied and "Preview" not in t.tab.push_status.text()


# ---------------------------------------------------------------------------
# Fix 2: orientation turns the glass, never the preview
# ---------------------------------------------------------------------------
def _left_red_right_blue():
    """640x640 probe picture: any quarter turn moves its colours to other corners."""
    image = QImage(640, 640, QImage.Format_RGBA8888)
    image.fill(QColor(0, 0, 255))
    painter = QPainter(image)
    painter.fillRect(0, 0, 320, 640, QColor(255, 0, 0))
    painter.end()
    return image


def test_preview_stays_upright_whatever_the_orientation():
    with display_tab(orientation=90) as t:  # the developer's setting
        assert t.tab.orient_combo.currentIndex() == 1
        t.tab._source_image = _left_red_right_blue()
        for index in (1, 0, 2, 3):
            t.tab.orient_combo.setCurrentIndex(index)
            t.tab._paint_preview()
            shown = t.tab.preview_label.pixmap().toImage()
            w, h = shown.width(), shown.height()
            low_left, top_right = shown.pixelColor(w // 4, 3 * h // 4), shown.pixelColor(3 * w // 4, h // 4)
            assert low_left.red() > 150 and low_left.blue() < 50, index
            assert top_right.blue() > 150 and top_right.red() < 50, index
        assert t.tab.changes.pending["display.orientation"] == 270  # still staged for the glass


def test_orientation_still_turns_what_is_sent_to_the_glass(tmp_path):
    """Pins the wire picture: CAM's own for 0, and for the developer's 90 the picture as drawn."""
    picture = Image.new("RGB", (640, 640), (0, 0, 255))
    picture.paste((255, 0, 0), (0, 0, 320, 640))
    picture.paste((0, 255, 0), (0, 0, 320, 100))
    assert cs.encode_frame(picture, 0) == picture.transpose(Image.Transpose.ROTATE_90).tobytes("raw", "BGR")
    assert cs.encode_frame(picture, 90) == picture.tobytes("raw", "BGR")
    stream = cs.CamStream(ring=None, rotate_deg=90)
    stream.set_rotation(180)
    assert stream._rotate == 180


def test_a_saved_profile_does_not_turn_the_glass_back():
    with display_tab(orientation=90) as t:
        profile = {**t.tab.changes.applied["nzxt_display"], "orientation": 0, "thickness": 100}
        t.tab.stage_settings(profile)
        assert t.tab.orient_combo.currentIndex() == 1 and t.tab.settings["orientation"] == 90
        assert "display.orientation" not in t.tab.changes.pending
        assert t.tab.changes.pending["display.thickness"] == 100  # the rest of the profile is staged


# ---------------------------------------------------------------------------
# Fix 3: the RGB tab says what is really there
# ---------------------------------------------------------------------------
OPENRGB = "/usr/bin/openrgb"
# `openrgb --nodetect --list-detailed` from this machine's own server, 2026-12-21 18:20, as printed
# (the broken Location lines are OpenRGB's), except that the long LED lists are cut short and the four
# serial numbers are made up: a device's real one has no place in a file that is shared.
LISTING = """0: ENE DRAM
  Type:           DRAM
  Description:    ENE SMBus Device
  Version:        AUDA0-E6K5-0101
  Location:       I2C: SMBus I801 adapter at 0000:00:1f.4 (/dev/i2c-21), address 0x71
  Modes: Direct Off [Static] Breathing Flashing 'Spectrum Cycle' Rainbow 'Chase Fade' Chase 'Random Flicker'
  Zones: DRAM
  LEDs: 'DRAM LED 1' 'DRAM LED 2' 'DRAM LED 3' 'DRAM LED ...

1: ENE DRAM
  Type:           DRAM
  Description:    ENE SMBus Device
  Version:        AUDA0-E6K5-0101
  Location:       I2C: SMBus I801 adapter at 0000:00:1f.4 (/dev/i2c-21), address 0x73
  Modes: Direct Off [Static] Breathing Flashing 'Spectrum Cycle' Rainbow 'Chase Fade' Chase 'Random Flicker'
  Zones: DRAM
  LEDs: 'DRAM LED 1' 'DRAM LED 2' 'DRAM LED 3' 'DRAM LED ...

2: EVGA GeForce RTX 3090 XC3 Ultra Hybrid
  Type:           GPU
  Description:    EVGA Ampere RGB GPU Device
  Version:        1.01.08
  Location:       I2C: NVIDIA i2c adapter 1 at 1:00.0
 (/dev/i2c-16), address 0x2D
  Modes: [Off] Direct Breathing 'Spectrum Cycle' 'Color Cycle' 'Rainbow Wave' Wave Star 'Color Stack'
  Zones: 'Front Logo' 'Back Logo'
  LEDs: 'Front Logo' 'Back Logo'

3: Tunable RGB Gaming Mouse G502
  Type:           Mouse
  Description:    Logitech HID++ 2.0 Device
  Version:        U1  3.2.00018
  Location:       HID: /dev/hidraw8
  Serial:         12345678
  Modes: Direct Off [Static] Breathing 'Spectrum Cycle'
  Zones: Primary Logo
  LEDs: Primary Logo

4: Tunable RGB Gaming Mouse G502
  Type:           Mouse
  Description:    Logitech Wireless Lightspeed Device
  Location:       HID: /dev/hidraw8 (Receiver) 
Wireless Index: 255
  Modes: Off Direct [Static] Breathing 'Spectrum Cycle'
  Zones: 'Primary Zone' 'Logo Zone'
  LEDs: 'Primary LED' 'Logo LED'

5: NZXT RGB Controller
  Type:           LED Strip
  Description:    NZXT Hue 2 Device
  Version:        1.5.0
  Location:       HID: /dev/hidraw2
  Serial:         0123456789ABCDEF0123456789ABCDEF
  Modes: Direct [Static] Fading 'Rainbow Wave' Marquee 'Cover Marquee' Alternating Pulsing Breathing Candle 'Starry Night' 'Super Rainbow' 'Rainbow Pulse' 'Rainbow Flow'
  Zones: 'Hue 2 Channel 1' 'Hue 2 Channel 2' 'Hue 2 Channel 3'
  LEDs: 'Hue 2 Channel 1, LED 1' 'Hue 2 Channel 1, LED 2' ...

6: Z790 AORUS MASTER X
  Type:           Motherboard
  Description:    IT5701-GIGABYTE V7.0.18.1
  Version:        7.0.18.1
  Location:       HID: /dev/hidraw1
  Serial:         0x00000001
  Modes: [Direct] Static Breathing Flashing 'Color Cycle' 'Double Flash' Random 'Wave 1' 'Wave 2' 'Wave 3' 'Wave 4'
  Zones: ARGB_V2_1/ARGB_V2_3 ARGB_V2_2 LED_C
  LEDs: LED_C

7: Z790 AORUS MASTER X
  Type:           Motherboard
  Description:    IT5702-Z490XE   V1.11.1.0
  Version:        1.11.1.0
  Location:       HID: /dev/hidraw0
  Serial:         0x00000002
  Modes: [Direct] Static Breathing Flashing 'Color Cycle' 'Double Flash' Random 'Wave 1' 'Wave 2' 'Wave 3' 'Wave 4'
  Zones: 'I/O Cover'
  LEDs: 'I/O Cover'

"""
LIQUIDCTL = [{"type": "liquidctl", "id": f"Device #{i}: {name}", "name": name} for i, name in enumerate((
    "NZXT 2023 RGB Controller", "NZXT Kraken 2023 Elite (broken)",
    "Gigabyte RGB Fusion 2.0 5702 Controller", "Gigabyte RGB Fusion 2.0 5702 Controller"))]


@contextmanager
def openrgb(listing=LISTING, listening=True, restart=False):
    """rgb_control against a stand-in CLI: `calls` gets every command line; a listing command is
    answered with `listing` (a text, or a function giving the next one), a write with silence."""
    calls = []

    def cli(argv, **kwargs):
        calls.append(list(argv))
        text = (listing() if callable(listing) else listing) if "--list-detailed" in argv or "--list-devices" in argv else ""
        return subprocess.CompletedProcess(argv, 0, text, "")

    with ExitStack() as mocks:
        for name, value in {"openrgb_path": OPENRGB, "openrgb_server_running": listening, "liquidctl_path": None,
                            "get_liquidctl_rgb_devices": LIQUIDCTL, "restart_openrgb_daemon": restart}.items():
            mocks.enter_context(patch.object(rgb_control, name, return_value=value, create=True))
        mocks.enter_context(patch.object(rgb_control.subprocess, "run", side_effect=cli))
        yield calls


def test_looking_for_the_openrgb_server_makes_no_connection(tmp_path):
    """The server is looked for in the kernel's socket table. A connection that is closed at once is
    what deadlocked OpenRGB 1.1 on 2026-12-16."""
    table = tmp_path / "tcp"
    head = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
    listening = "   0: 0100007F:1A56 00000000:0000 0A 00000000:00000000 00:00000000 00000000  1000        0 9 1 0 100 0 0 10 0\n"
    a_client = "   1: 0100007F:1A56 0100007F:C350 01 00000000:00000000 00:00000000 00000000  1000        0 8 1 0 20 4 30 10 -1\n"
    other_port = listening.replace(":1A56", ":1A57")
    with patch.object(openrgb_daemon, "_SOCKET_TABLES", (str(table), str(tmp_path / "none")), create=True), \
         patch.object(openrgb_daemon, "openrgb_server_installed", return_value=True), \
         patch("socket.create_connection") as connect, patch.object(openrgb_daemon.subprocess, "run") as cli:
        for rows, expected in ((listening, True), (a_client + other_port, False), ("", False)):
            table.write_text(head + rows)
            assert openrgb_daemon.openrgb_server_running() is expected, rows
        table.unlink()
        assert openrgb_daemon.openrgb_server_running() is False  # no table to read: not running, no error
        connect.assert_not_called()
        cli.assert_not_called()
    assert not hasattr(openrgb_daemon, "socket")


def test_listing_reads_type_and_modes_through_the_server():
    with openrgb() as calls:
        devices = rgb_control.get_openrgb_devices()
    assert calls == [[OPENRGB, "--nodetect", "--list-detailed"]]
    assert [(d["id"], d["name"], d["kind"]) for d in devices] == [
        ("0", "ENE DRAM", "dram"), ("1", "ENE DRAM", "dram"),
        ("2", "EVGA GeForce RTX 3090 XC3 Ultra Hybrid", "gpu"),
        ("3", "Tunable RGB Gaming Mouse G502", "mouse"), ("4", "Tunable RGB Gaming Mouse G502", "mouse"),
        ("5", "NZXT RGB Controller", "led strip"),
        ("6", "Z790 AORUS MASTER X", "motherboard"), ("7", "Z790 AORUS MASTER X", "motherboard")]
    gpu, ram = devices[2]["modes"], devices[0]["modes"]
    assert gpu == ["off", "direct", "breathing", "spectrum cycle", "color cycle", "rainbow wave", "wave", "star",
                   "color stack"]  # no Static on this card
    assert ram[:3] == ["direct", "off", "static"] and "chase fade" in ram
    assert rgb_control._parse_modes("Off ['Spectrum Cycle'] Direct") == ["off", "spectrum cycle", "direct"]


def test_cards_hold_what_was_found_and_the_state_of_the_server():
    with openrgb():
        found = rgb_control.detect_rgb_devices()
    assert found["service"] == "on"
    ids = lambda card: [d["id"] for d in found[card]]
    assert (ids("gpu"), ids("ram"), ids("motherboard"), ids("other")) == (["2"], ["0", "1"], ["6", "7"], ["3", "4"])
    assert [d["name"] for d in found["cooler"]] == ["NZXT 2023 RGB Controller"]  # the one its card writes to
    assert {rgb_control.card_state(found[card]) for card in ("gpu", "cooler", "motherboard", "ram")} == {"connected"}
    assert rgb_control.card_state([]) == "not_detected"
    assert rgb_control.card_state([{"type": "openrgb", "name": "Effects only", "modes": ["breathing", "wave"]}]) == "cant_set"
    with openrgb(listing=""):  # a hung server listens and lists nothing: that is not "no GPU, no RAM"
        found = rgb_control.detect_rgb_devices()
    assert found["service"] == "stuck" and found["cooler"]
    assert not (found["gpu"] or found["ram"] or found["motherboard"])
    with openrgb(listening=False) as calls:
        assert rgb_control.detect_rgb_devices()["service"] == "off" and calls == []


def test_gpu_gets_direct_ram_gets_static_and_nothing_is_sent_on_a_guess():
    with openrgb() as calls:
        assert rgb_control.set_group_color("gpu", "#ff0000", "static") == (True, "")
        assert rgb_control.set_group_color("ram", "#ff0000", "static") == (True, "")
    assert [c for c in calls if "--device" in c] == [
        [OPENRGB, "--nodetect", "--device", "2", "--color", "ff0000", "--mode", "direct"],
        [OPENRGB, "--nodetect", "--device", "0", "--color", "ff0000", "--mode", "static"],
        [OPENRGB, "--nodetect", "--device", "1", "--color", "ff0000", "--mode", "static"]]
    # With no device list the old code sent "--device ram" (which a CLI without a server happened to
    # match to "ENE DRAM") and "--device gpu" (which matched nothing). Now it says why and sends nothing.
    with openrgb(listing="") as calls:
        ok, why = rgb_control.set_group_color("ram", "#ff0000", "static")
    assert not ok and "not answering" in why and not [c for c in calls if "--device" in c]
    with openrgb() as calls:  # "set all": every device in a mode it has
        assert rgb_control.set_all_rgb("#ff0000", "static") == (True, "")
    assert [(c[3], c[-1]) for c in calls if "--device" in c] == [
        ("0", "static"), ("1", "static"), ("2", "direct"), ("3", "static"), ("4", "static"), ("5", "static"),
        ("6", "direct"), ("7", "direct")]
    assert all(c[1] == "--nodetect" for c in calls)  # the CLI never scans or writes hardware on its own
    gpu = ["off", "direct", "breathing", "spectrum cycle", "color cycle", "rainbow wave"]
    effect = rgb_control._map_effect_to_openrgb
    assert (effect("rainbow", gpu), effect("spectrum_cycle", gpu), effect("pulse", gpu)) == (
        "rainbow wave", "spectrum cycle", "breathing")
    assert effect("rainbow", ["direct", "static", "rainbow"]) == "rainbow"
    assert effect("pulse", ["direct", "static"]) == "direct"  # no such effect: the plain colour
    assert effect("static", ["breathing"]) is None and effect("off", ["direct"]) == "direct"


def test_a_hung_server_is_restarted_and_asked_again():
    answers = iter(["", LISTING])
    with openrgb(listing=lambda: next(answers), restart=True) as calls:
        assert len(rgb_control.get_openrgb_devices()) == 8
        rgb_control.restart_openrgb_daemon.assert_called_once_with()
    assert len(calls) == 2


def test_only_our_own_hung_server_is_ended_and_by_force_if_it_must_be():
    hung = MagicMock()
    hung.poll.return_value = None
    hung.wait.side_effect = [subprocess.TimeoutExpired("openrgb", 2), 0]  # deaf to SIGTERM, gone after SIGKILL
    with patch.object(openrgb_daemon, "_server", hung, create=True), \
         patch.object(openrgb_daemon, "_restarted_at", None, create=True), \
         patch.object(openrgb_daemon, "openrgb_server_running", return_value=False), \
         patch.object(openrgb_daemon, "ensure_openrgb_daemon", return_value=True) as start:
        assert openrgb_daemon.restart_openrgb_daemon()
        hung.terminate.assert_called_once_with()
        hung.kill.assert_called_once_with()
        start.assert_called_once_with()
        assert openrgb_daemon._server is None
        openrgb_daemon._server = hung  # "started again", and it lists nothing again within the hold
        assert not openrgb_daemon.restart_openrgb_daemon()
        start.assert_called_once_with()
    with patch.object(openrgb_daemon, "_server", None, create=True), \
         patch.object(openrgb_daemon, "ensure_openrgb_daemon") as start:
        assert not openrgb_daemon.restart_openrgb_daemon()  # somebody else's server is left alone
        start.assert_not_called()


def test_a_new_server_is_ready_only_when_its_device_list_has_settled():
    """The port opens at once; the devices arrive over the next two seconds."""
    lists = iter(["", "0: A\n", "0: A\n1: B\n", "0: A\n1: B\n", "0: A\n1: B\n", "0: A\n1: B\n", "0: late\n"])
    server = MagicMock()
    server.poll.return_value = None
    with patch.object(openrgb_daemon, "openrgb_server_installed", return_value=True), \
         patch.object(openrgb_daemon, "openrgb_server_running", side_effect=[False] + [True] * 20), \
         patch.object(openrgb_daemon.subprocess, "Popen", return_value=server) as spawn, \
         patch.object(openrgb_daemon, "_device_list", side_effect=lambda: next(lists), create=True), \
         patch.object(openrgb_daemon, "_server", None, create=True), \
         patch.object(openrgb_daemon.time, "sleep") as nap:
        assert openrgb_daemon.ensure_openrgb_daemon()
        assert spawn.call_args.args[0][1:] == ["--server", "--server-host", "127.0.0.1"]
        assert nap.call_count == 6  # nothing, A, then A and B four times: unchanged for three half seconds


@contextmanager
def lighting_tab(found):
    """The real RGB tab on a private config, showing one detection result."""
    app = QApplication.instance() or QApplication([])
    with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as temp, ExitStack() as mocks:
        mocks.enter_context(patch.object(config, "FILE", Path(temp) / "config.json"))
        config.save(deepcopy(config.DEFAULT))
        mocks.enter_context(patch.object(rgb_tab, "detect_rgb_devices", return_value=found))
        mocks.enter_context(patch.object(rgb_tab, "openrgb_server_running",
                                         return_value=found["service"] in ("on", "stuck")))
        tab = rgb_tab.RgbTab()
        tab._redetect_timer.stop()
        deadline = time.monotonic() + 5
        while tab._detecting and time.monotonic() < deadline:  # its first look, off the window's thread (2026-12-24, N5)
            app.processEvents()
        card = lambda key: SimpleNamespace(
            texts=[label.text() for label in tab._device_boxes[key].findChildren(QLabel) if not label.isHidden()],
            state=tab._card_states[key], chip=tab._row_statuses[key].text(), tip=tab._row_statuses[key].toolTip(),
            look=tab._device_boxes[key].property("state") or "default",
            buttons=[b.text().strip() for b in tab._device_boxes[key].findChildren(QPushButton) if not b.isHidden()],
            effect_hidden=tab._device_boxes[key].findChild(QComboBox).isHidden())
        try:
            yield tab, card
        finally:
            tab.close()
            tab.deleteLater()
            app.processEvents()


def test_rgb_cards_show_what_is_really_there():
    with openrgb():
        found = rgb_control.detect_rgb_devices()
    found["cooler"] = []  # as if the cooler's controller were unplugged
    with lighting_tab(found) as (tab, card):
        assert tab.daemon_label.text() == "● Lighting service on" and tab.start_daemon_btn.isHidden()
        gpu, ram, cooler = card("gpu_rgb"), card("ram_rgb"), card("cooler_rgb")
        # A device that is there shows no chip until something is applied; what was found is the tooltip.
        assert (gpu.state, gpu.chip, gpu.tip) == ("connected", "", "Detected: EVGA GeForce RTX 3090 XC3 Ultra Hybrid")
        assert (ram.state, ram.chip, ram.tip) == ("connected", "", "Detected: ENE DRAM (2)")
        assert gpu.buttons == ["#9B30E0"] and not gpu.effect_hidden  # the colour button shows its colour's value
        assert (cooler.state, cooler.chip, cooler.look) == ("not_detected", "Not detected", "notDetected")
        assert cooler.buttons == ["Look again"] and cooler.effect_hidden
        assert "Hardware Hub can't see this device, so its lights can't be set from here." in cooler.texts
        assert [key for key in tab._device_boxes if key.startswith("other_")] == ["other_Tunable RGB Gaming Mouse G502"]
        with patch.object(rgb_tab, "set_group_color", return_value=(True, ""), create=True) as write:
            assert tab._apply_device("ram_rgb") and tab._apply_device("other_Tunable RGB Gaming Mouse G502")
        assert [call.args[0] for call in write.call_args_list] == ["ram", "Tunable RGB Gaming Mouse G502"]
        write.assert_called_with(ANY, ANY, mode="static")
    with openrgb(listing=""):
        hung = rgb_control.detect_rgb_devices()
    with lighting_tab(hung) as (tab, card):  # 2026-12-16 to 12-21: this showed "Not detected" for GPU and RAM
        assert tab.daemon_label.text() == "⚠ Lighting service not answering"
        assert not tab.start_daemon_btn.isHidden() and tab.start_daemon_btn.text() == "Restart it"
        for key in ("gpu_rgb", "ram_rgb", "mobo_rgb"):
            unknown = card(key)
            assert (unknown.state, unknown.chip) == ("unknown", "Unknown") and "Not detected" not in unknown.texts, key
            assert any("not answering" in text for text in unknown.texts) and unknown.buttons == [], key
        assert card("cooler_rgb").state == "connected"  # found by liquidctl, whatever OpenRGB does


# ---------------------------------------------------------------------------
# Fix 4: device work off the Qt thread, in the order it was asked for, with a busy state
# ---------------------------------------------------------------------------
@contextmanager
def whole_window(slow=None, settle=True, saved=True, switch=None, parts=None, clock=False, **nzxt):
    """The real main window and its three tabs on a private config. Every device function is a
    stand-in that notes its name and its thread in `calls` and takes `slow[name]` seconds, so a
    test sees what the window did while a device was busy. No clock starts anything: the test
    calls `startup()` (the start-up apply) and `window.apply_changes()` itself.
    settle=False leaves the display tab's own start-up LCD restore still to come.
    The config is one an Apply saved before the start-up switch existed (no word about the switch
    or the applied parts), as on the developer's machine. switch=True/False and parts=[...] write those
    two keys into it; saved=False is a machine without settings (no config file). clock=True leaves
    the window's own start-up clock in place: the start-up apply then comes half a second after
    the window is built, if it comes."""
    app = QApplication.instance() or QApplication([])
    slow, calls = slow or {}, []

    def device(name, result):
        def call(*args, **kwargs):
            calls.append(SimpleNamespace(name=name, args=args, thread=threading.current_thread().name))
            time.sleep(slow.get(name, 0))
            return result
        return call

    with openrgb():
        found = rgb_control.detect_rgb_devices()
    cooling = {"pump_rpm": 2800, "fan_rpm": 1500, "coolant_temp_c": 35.0, "pump_pwm": 255, "fan_pwm": 255,
               "pump_enable": 1, "fan_enable": 1}
    writes = {  # what a device would be asked to do: recorded, and as slow as the test wants
        main_window: {"kraken_set_pump": True, "kraken_set_fan": True, "gpu_set_fan": True, "motherboard_set": True,
                      "kraken_set_brightness": True, "kraken_set_orientation": True, "ensure_openrgb_daemon": True},
        fans_tab: {"kraken_set_pump": True, "kraken_set_fan": True, "gpu_set_fan": True, "motherboard_set": True,
                   "kraken_set_auto": True, "gpu_set_auto": True},
        rgb_tab: {"set_all_rgb": (True, ""), "set_group_color": (True, ""), "ensure_openrgb_daemon": True,
                  "restart_openrgb_daemon": True},
        rgb_control: {"set_all_rgb": (True, "")},  # the start-up apply takes it from here
        kraken_lighting: {"kraken_set_ring_color": True, "kraken_set_logo_color": True},
        display: {"kraken_apply_display_base": (True, 80), "kraken_set_screen": True, "kraken_set_brightness": True,
                  "kraken_set_orientation": True, "set_lcd_sensor_frame": True, "request_lcd_reinit": None,
                  "kraken_reset_lcd_buckets": True},
    }
    reads = {
        main_window: {"kraken_available": True, "motherboard_channels": [],
                      "system_status": {}},
        fans_tab: {"kraken_available": True, "kraken_status": cooling, "gpu_available": True, "gpu_fan_percent": 100,
                   "gpu_name": "GPU", "gpu_temp": 50.0, "motherboard_channels": []},
        rgb_tab: {"detect_rgb_devices": found, "openrgb_server_running": True},
    }
    with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as temp, ExitStack() as mocks:
        mocks.enter_context(patch.object(config, "FILE", Path(temp) / "config.json"))
        mocks.enter_context(patch.object(display.lcd_render, "DEV_SHM", Path(temp) / "lcd"))
        cfg = deepcopy(config.DEFAULT)
        cfg["nzxt_display"].update({"mode": "cam_triple", **nzxt})
        cfg["last_preset"] = "full"
        if switch is not None:
            cfg["apply_on_start"] = switch
        if parts is not None:
            cfg["applied_parts"] = parts
        if saved:
            config.save(cfg)
        sensors = {"cpu_temp": 45.0, "gpu_temp": 51.0, "gpu_load": 20.0, "liquid": 35.0}
        for name, stand_in in _lcd_stand_ins(sensors, []).items():
            if name not in writes[display]:
                mocks.enter_context(patch.object(display, name, side_effect=stand_in))
        for module, values in reads.items():
            for name, value in values.items():
                mocks.enter_context(patch.object(module, name, return_value=value))
        for module, results in writes.items():
            for name, result in results.items():
                mocks.enter_context(patch.object(module, name, side_effect=device(name, result)))
        built = time.monotonic()
        if clock:
            window = main_window.MainWindow()
        else:
            with patch.object(main_window.MainWindow, "_apply_startup_settings"):  # its 500 ms clock goes nowhere
                window = main_window.MainWindow()
        for timer in window.findChildren(QTimer):
            timer.stop()
        if settle:
            app.processEvents()  # the display tab's start-up restore sends the applied face
            calls.clear()
        try:
            yield SimpleNamespace(app=app, window=window, calls=calls, sensors=sensors, startup=window._apply_startup_settings,
                                  names=lambda: [call.name for call in calls])
        finally:
            while clock and time.monotonic() - built < 0.7:  # the start-up clock runs out while the stand-ins still stand
                app.processEvents()
                time.sleep(0.01)
            window.display_tab.shutdown()
            window.hide()
            window.deleteLater()
            app.processEvents()


@contextmanager
def heartbeat(on_beat=None, every_ms=10):
    """A 10 ms Qt clock: `beats` gets a time for every tick the Qt thread was free to handle."""
    beats = []

    def beat():
        beats.append(time.monotonic())
        if on_beat:
            on_beat()

    clock = QTimer()
    clock.timeout.connect(beat)
    clock.start(every_ms)
    try:
        yield beats
    finally:
        clock.stop()


def _longest_gap(beats):
    return max(b - a for a, b in zip(beats, beats[1:]))


def test_a_slow_device_call_leaves_the_qt_thread_answering():
    from hardware_hub import device_worker
    app = QApplication.instance() or QApplication([])

    def slow(value):
        time.sleep(0.3)
        return value, threading.current_thread().name

    inside = []
    with heartbeat(lambda: inside.append(device_worker.waiting())) as beats:
        value, thread = device_worker.off_ui(slow, 7)
    assert value == 7 and thread.startswith("device")  # the call ran on the device worker and came back
    assert len(beats) >= 15 and _longest_gap(beats) < 0.1  # the Qt thread went on ticking through the 0.3 s
    assert all(inside) and not device_worker.waiting()  # clocks can tell that they run inside a wait
    try:
        device_worker.off_ui(lambda: 1 / 0)
        raise AssertionError("the device call's error was swallowed")
    except ZeroDivisionError:
        pass
    order = []
    QTimer.singleShot(5, lambda: device_worker.off_ui(order.append, "asked second, during the first"))
    device_worker.off_ui(lambda: (time.sleep(0.05), order.append("asked first")))
    app.processEvents()
    assert order == ["asked first", "asked second, during the first"]  # one worker: first come, first served
    box = []
    other = threading.Thread(target=lambda: box.append(device_worker.off_ui(slow, 8)))
    other.start()
    other.join()
    assert box == [(8, other.name)]  # off the Qt thread there is nobody to keep alive: it runs right there


def test_apply_keeps_the_window_alive_and_locked_and_writes_in_order():
    with whole_window(slow={"gpu_set_fan": 0.15, "set_all_rgb": 0.15, "kraken_set_brightness": 0.15}) as w:
        window = w.window
        window.fans_tab.gpu_row["slider"].setValue(60)
        window.fans_tab._on_slider("gpu")
        window.rgb_tab.stage_all("#00ff00", "static")
        window.display_tab.bright_slider.setValue(55)
        assert {"fans.gpu", "rgb.all.color", "display.brightness"} <= set(window.changes.pending)
        seen = []

        def during():
            seen.append((window.apply_btn.isEnabled(), window.apply_btn.text(), window.stack.isEnabled(),
                         window.profile_combo.isEnabled(), window.reset_btn.isHidden()))
            window.apply_changes()  # Apply again while the first run is under way
            window.closeEvent(QCloseEvent())  # and close the window: neither may drop or repeat a change

        with heartbeat(during) as beats:
            window.apply_changes()
        # every change went out once, in the order of the tabs, and nothing slow ran on the Qt thread
        assert w.names() == ["gpu_set_fan", "set_all_rgb", "kraken_set_brightness", "kraken_apply_display_base",
                             "set_lcd_sensor_frame"]
        assert [call.args[0] for call in w.calls[:3]] == [60, "#00ff00", 55]
        # the fan write on the fans' own thread, the rest on the device worker (F34)
        assert [call.thread.split("_")[0] for call in w.calls[:4]] == ["cooling", "device", "device", "device"]
        # the window answered all the way through (three writes of 0.15 s each)
        assert len(beats) >= 20 and _longest_gap(beats) < 0.1
        # and was busy: Apply off and saying so, the pages and the profile box locked, Undo hidden
        assert seen and set(seen) == {(False, "Applying…", False, False, True)}
        # afterwards it is free again and everything is applied and saved
        assert window.apply_btn.isEnabled() and window.apply_btn.text() == "Apply" and window.stack.isEnabled()
        assert not window.changes.pending
        saved = config.load()
        assert (saved["fan_manual"]["gpu"], saved["rgb_last_color"], saved["nzxt_display"]["brightness"]) == \
               (60, "#00ff00", 55)


def test_start_up_writes_cooling_first_and_the_window_goes_on_answering():
    with whole_window(slow={"gpu_set_fan": 0.15, "ensure_openrgb_daemon": 0.2, "set_all_rgb": 0.15}) as w:
        busy = []
        with heartbeat(lambda: busy.append(w.window._busy)) as beats:
            w.startup()
        # cooling first, then the OpenRGB server, the lights, and the LCD base last
        assert w.names() == ["kraken_set_pump", "kraken_set_fan", "gpu_set_fan",
                             "ensure_openrgb_daemon", "set_all_rgb",
                             "kraken_set_brightness", "kraken_set_orientation"]
        # the fan writes on the fans' own thread, the rest on the device worker (F34)
        assert [call.thread.split("_")[0] for call in w.calls] == ["cooling"] * 3 + ["device"] * 4
        assert len(beats) >= 25 and _longest_gap(beats) < 0.1  # half a second of device time, never a stop
        assert busy and all(busy) and not w.window._busy and w.window.apply_btn.isEnabled()  # busy meanwhile


def test_an_lcd_restore_that_comes_due_during_a_device_call_waits_for_its_end():
    from hardware_hub import device_worker
    with display_tab() as t:
        t.app.processEvents()  # startup replay
        base, sent = display.kraken_apply_display_base, len(t.frames)
        base.reset_mock()
        QTimer.singleShot(20, t.tab._restore_display)  # say, the pump came back while the lights were being set
        device_worker.off_ui(time.sleep, 0.15)
        assert base.call_count == 0 and len(t.frames) == sent  # not inside that call's wait
        end = time.monotonic() + 2
        while not base.call_count and time.monotonic() < end:
            t.app.processEvents()
        assert base.call_count == 1 and len(t.frames) == sent + 1  # right after it: base, then the face


def test_no_second_lcd_writer_while_an_apply_talks_to_the_lcd(tmp_path):
    picture = tmp_path / "picture.png"
    Image.new("RGB", (640, 640), "#204060").save(picture)
    with whole_window(slow={"kraken_set_screen": 0.3}) as w:
        tab = w.window.display_tab
        assert tab._active_mode == "cam_triple"  # the sensor face is live
        with patch.object(display.QFileDialog, "getOpenFileName", return_value=(str(picture), "")):
            tab._browse_file()  # the user picks a still picture; it is staged, not sent
        assert tab.mode_combo.currentData() == "static" and "display.mode" in w.window.changes.pending
        clocks = []

        def during():  # every clock of the tab comes due while the picture is being uploaded
            clocks.append(tab._applying)
            tab._sensor_tick()
            tab._stream_frame_wanted()
            tab._tick_lcd_selfheal()
            tab._animation_tick()
            tab._refresh()
            tab._queue_display_base()
            tab._check_usb_reconnect()
            assert tab.reset_applied_lcd() is False

        with heartbeat(during) as beats:
            w.window.apply_changes()
        assert len(beats) >= 15 and all(clocks)  # the clocks did come due during the upload
        # the upload was the only thing sent to the LCD: no sensor frame beside it, no other job started
        assert w.names() == ["kraken_apply_display_base", "kraken_set_screen"]
        assert not tab._base_running and not tab._frame_running and not tab._applying
        assert tab._active_mode == "static" and not w.window.changes.pending


def test_looking_for_the_lights_leaves_the_window_answering():
    with openrgb():
        found = rgb_control.detect_rgb_devices()
    with lighting_tab(found) as (tab, card):
        looks = []

        def look():
            looks.append(threading.current_thread().name)
            time.sleep(0.25)
            return found

        with patch.object(rgb_tab, "detect_rgb_devices", side_effect=look), \
             patch.object(rgb_tab, "openrgb_server_running", return_value=False):  # "changed", says the tab's clock
            with heartbeat(tab._check_daemon_changed) as beats:
                tab._detect()  # "Look again"
        assert len(beats) >= 12 and _longest_gap(beats) < 0.1
        assert len(looks) == 1 and looks[0].startswith("device")  # one look, on the worker; the clock started none


# ---------------------------------------------------------------------------
# Fix 5: smooth display (a fresh, eased picture for every frame; cadence behind a setting)
# ---------------------------------------------------------------------------
def _until(cond, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.005)
    return False


def test_stream_asks_for_a_fresh_picture_after_every_frame(tmp_path):
    pump = cs.EchoPump()
    ring = SimpleNamespace(_lock=threading.RLock(), _dev=pump, is_connected=True, disconnect=MagicMock())
    asked = []

    def next_picture():
        path = tmp_path / "frame.png"
        Image.new("RGB", (640, 640), (len(asked) * 40 % 256, 10, 200)).save(path)
        return str(path)

    def frame_sent():  # runs on the stream thread, as the display tab's hook does
        asked.append(len(pump.bulk_out) // 2)
        stream.submit(next_picture())
        if len(asked) == 2:
            raise RuntimeError("a failing hook must not end the stream")

    stream = cs.CamStream(ring, interval_s=0.01, on_frame=frame_sent)
    stream.SETTLE_S = 0
    stream.submit(next_picture())
    assert _until(lambda: len(pump.bulk_out) >= 12)
    stream.stop()
    pictures = [data for _, data in pump.bulk_out[1::2]]
    assert asked[:5] == [1, 2, 3, 4, 5]  # asked once after every frame sent
    assert all(a != b for a, b in zip(pictures, pictures[1:]))  # so every frame carries a new picture
    assert stream.frames_new == stream.frames_ok == len(pictures)
    assert stream.RESEND_S == 0.01 and cs.CamStream.RESEND_S == 1.0  # the default stays CAM's 1.0 s
    assert all(len(data) == cs.FRAME_BYTES for data in pictures)


def test_frame_interval_setting_defaults_to_cam_and_rejects_nonsense(tmp_path):
    def base(**nzxt):
        cfg = deepcopy(config.DEFAULT)
        cfg["nzxt_display"].update(nzxt)
        with patch.object(config, "FILE", tmp_path / "config.json"):
            config.save(cfg)
            return integ._display_base_from_config()

    assert cs.CamStream(ring=None, **base()).RESEND_S == 1.0
    assert cs.CamStream(ring=None, **base(lcd_stream_interval_ms=500)).RESEND_S == 0.5
    # the journal summary stays at about one a minute whatever the interval
    assert [cs.CamStream(ring=None, **base(lcd_stream_interval_ms=ms)).SUMMARY_EVERY
            for ms in (1000, 500, 250, 100)] == [60, 120, 240, 600]
    for bad in (50, 2000, 0, -250, "fast", True, 333.3, None):
        assert cs.CamStream(ring=None, **base(lcd_stream_interval_ms=bad)).RESEND_S == 1.0, bad


def test_each_stream_frame_gets_a_fresh_eased_picture():
    draw = display.lcd_render.render_cam_triple
    with display_tab() as t, patch.object(display.lcd_render, "render_cam_triple", wraps=draw) as drawn:
        t.app.processEvents()  # startup replay: the first picture shows the readings as they are
        cpu = lambda: dict(drawn.call_args.kwargs["metrics"])["cpu_temp"]
        assert cpu() == 45.0 and integ._on_cam_frame is not None
        t.sensors["cpu_temp"] = 85.0  # a jump, as this CPU does at idle
        t.tab._sensor_read_tick()
        shown, threads = [], []
        with patch.object(display, "set_lcd_sensor_frame", side_effect=lambda path: (
                threads.append(threading.current_thread()), t.frames.append(Path(path).read_bytes())) and True):
            for second in range(1, 5):
                t.tab._eased_at -= 1.0  # one second, one CAM frame, later
                sent = len(t.frames)
                worker = threading.Thread(target=integ._cam_frame_sent)  # what the stream thread does
                worker.start()
                worker.join()
                assert len(t.frames) == sent  # nothing is drawn on the stream's thread
                t.app.processEvents()
                assert len(t.frames) == sent + 1  # one fresh picture per frame sent
                shown.append(cpu())
                expected = 85 - 40 * math.exp(-second / t.tab.EASE_TAU_S)
                assert abs(shown[-1] - expected) < 1.0, (second, shown)
        assert 45 < shown[0] < shown[1] < shown[2] < shown[3] < 85  # eased toward the reading, not snapped
        assert set(threads) == {threading.main_thread()}
        assert len(set(t.frames[-4:])) == 4  # four different pictures
    assert integ._on_cam_frame is None  # a closed tab is no longer called by the stream


def test_fallback_timer_leaves_drawing_to_a_running_stream():
    with display_tab() as t:
        t.app.processEvents()
        sent = len(t.frames)
        with patch.object(display, "cam_stream_active", return_value=SimpleNamespace(RESEND_S=1.0)):
            t.tab._sensor_tick()
            assert len(t.frames) == sent  # the stream's own clock draws
        with patch.object(display, "cam_stream_active", return_value=None):
            t.tab._sensor_tick()
            assert len(t.frames) == sent + 1  # no stream thread: the timer (re)starts it


def test_easing_holds_its_values_when_the_clock_reads_earlier():
    """Tests elsewhere replace time.monotonic (root-level test_phase33 broke on this in 0628f363)."""
    with display_tab() as t:
        t.tab._refresh()
        t.sensors["cpu_temp"] = 85.0
        t.tab._sensor_read_tick()
        t.tab._eased_at += 1e6  # as if the clock now read a million seconds earlier
        t.tab._refresh()
        assert t.tab._sensor_values["cpu"].text() == "45 °C"  # held, no OverflowError
        t.tab._eased_at -= 30
        t.tab._refresh()
        assert t.tab._sensor_values["cpu"].text() == "85 °C"  # and it goes on from there


def test_first_refresh_can_push_before_the_timers_exist():
    """The constructor's own refresh pushes when an LCD sync is due, before any timer is built."""
    with display_tab(sync_due=True) as t:
        assert len(t.frames) == 1  # pushed inside the constructor, no event loop turn yet


# Window helpers shared with test_units.py and test_design.py.
def _on_disk():
    return json.loads(config.FILE.read_text())


@contextmanager
def reopened(app):
    """A second window on the config file that is there now, as after closing and opening the app."""
    with patch.object(main_window.MainWindow, "_apply_startup_settings"):
        window = main_window.MainWindow()
    for timer in window.findChildren(QTimer):
        timer.stop()
    try:
        yield window
    finally:
        window.display_tab.shutdown()
        window.hide()
        window.deleteLater()
        app.processEvents()


def _seen(root):
    """Every text a user can meet on these widgets: labels, buttons, list rows, titles, tooltips, spoken names."""
    found = []
    for item in [root, *root.findChildren(QWidget)]:
        for read in ("text", "title", "toolTip", "accessibleName", "accessibleDescription", "statusTip", "whatsThis",
                     "windowTitle", "placeholderText"):
            try:
                value = getattr(item, read)()
            except (AttributeError, TypeError):
                continue
            if isinstance(value, str):
                found.append(value)
        if isinstance(item, QComboBox):
            for row in range(item.count()):
                found += [item.itemText(row), str(item.itemData(row, Qt.ItemDataRole.ToolTipRole) or "")]
    for action in root.findChildren(QAction):
        found += [action.text(), action.toolTip()]
    return [text for text in found if text]
