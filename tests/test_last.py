# SPDX-License-Identifier: GPL-3.0-or-later
"""The last targeted round, 2026-12-25: refuse, do not recover. Where the app cannot be sure a fan is
safe it does not take or keep it (F12/F40, N1/F34, N3, F35, N5/X2, F10, F23/F36, L2).

Hermetic like tests/test_final.py and tests/test_prepub.py, whose stand-in machine and installer
stand-ins these tests use. Nothing here reaches a fan, the pump, the lights or the real config.
"""
import fcntl
import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from test_final import _installer_here, _sudo_said
from test_safety import ROOT, _fake_machine, _the_app_without_its_window
from test_safety2 import CPU_HEADER, _machine, _only_the_release


# ---------------------------------------------------------------------------
# F12 / F40: a list of held fans that cannot be read counts as held; the uninstaller holds the app's
# lock from before the hand-back to after the last removal, and needs no .venv when nothing is held
# ---------------------------------------------------------------------------
BOOT = open("/proc/sys/kernel/random/boot_id").read().strip()


@pytest.mark.parametrize("text", ["{not json", "", "[]", f'{{"boot": "{BOOT}"}}', f'{{"boot": "{BOOT}", "fans": {{"pump2": 50}}}}',
                                  f'{{"boot": "{BOOT}", "fans": {{"pump": "x"}}}}', f'{{"fans": {{"pump": 50}}}}'],
                         ids=["not json", "empty", "not an object", "no fans", "a fan not known", "a speed not a number", "no boot"])
def test_a_list_of_held_fans_that_cannot_be_read_counts_as_held_never_as_none(tmp_path, text):
    """It was removed and counted as nothing held: the hand-back after a crash said all was given back,
    and the uninstaller went on to remove the helpers that could still give the fans back (F12)."""
    from hardware_hub import handback
    with _machine(tmp_path) as m:
        hw = m.hardware
        m.held_file.write_text(text)
        assert hw.left_behind() is True
        assert hw.hand_back() != []  # not given back: which fans it named is not known
        assert handback.main() == 1  # the service's hand-back, and the uninstaller's, say so
        assert not hw.motherboard_set(CPU_HEADER, 80) and m.mode("it8689_900a090a", 1) == "2"  # and no fan is taken
        assert m.held_file.read_text() == text  # the list stays as it was, for the next process to find


def test_a_list_from_before_the_computer_was_started_is_still_void(tmp_path):
    """The one list that counts as nothing: nothing is held after a restart."""
    with _machine(tmp_path) as m:
        m.held_file.write_text('{"boot": "another", "fans": {"pump": 50}}')
        assert m.hardware.left_behind() is False and not m.held_file.exists()
        assert m.hardware.motherboard_set(CPU_HEADER, 80)


def test_the_window_says_so_while_something_is_not_settled(tmp_path):
    """The cooling alert stands while the app refuses every fan for what it cannot settle (F12)."""
    from test_safety2 import _page
    with _machine(tmp_path) as m:
        m.held_file.write_text("{not json")
        m.hardware.left_behind()
        with _page(m, {"cpu": 40, "gpu": 40}) as p:
            p.checks(1)
            assert p.page.cooling_uncertain and p.said


def _probe(notes, lock):
    """A line of bash that notes whether the app's lock is held by someone else, as a Hardware Hub
    starting at that moment would find it (it opens the file anew and asks for the lock)."""
    return f'flock -n "{lock}" true && echo free >> "{notes}/lock.log" || echo held >> "{notes}/lock.log"'


def test_the_uninstaller_holds_the_apps_lock_from_before_the_hand_back_to_after_the_last_removal(tmp_path):
    """It checked once that no Hardware Hub ran, then removed: one started in between (by hand, or
    the service queued) could take a fan with nothing left to give it back (F12)."""
    hh, env, notes, given = _installer_here(tmp_path)
    runtime = tmp_path / "run"
    runtime.mkdir(mode=0o700)
    env["XDG_RUNTIME_DIR"] = str(runtime)
    probe = _probe(notes, runtime / "hardware-hub.lock")
    (hh / "run.sh").write_text(f'#!/bin/bash\necho "run.sh $*" >> "{notes}/run.log"\n{probe}\n')  # the hand-back
    for name in ("sudo", "gtk-update-icon-cache"):  # every removal of root's, and the step after the last of the user's
        stand_in = tmp_path / "bin" / name
        text = stand_in.read_text()
        assert text.endswith("exit 0\n")
        stand_in.write_text(text[:-len("exit 0\n")] + probe + "\nexit 0\n")
    run = subprocess.run(["bash", str(hh / "uninstall.sh")], env=env, capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stderr
    said = (notes / "lock.log").read_text().split()
    assert said == ["held"] * (2 + len(_sudo_said(notes)))  # the hand-back, each sudo call, and after the last removal
    assert not (runtime / "hardware-hub.lock").exists()  # the lock file goes last; the lock with the script


def test_a_hardware_hub_that_holds_its_lock_stops_the_uninstaller_before_anything_is_removed(tmp_path):
    """An app the process list does not show (another name, a launch under way) still holds its lock."""
    hh, env, notes, given = _installer_here(tmp_path)
    runtime = tmp_path / "run"
    runtime.mkdir(mode=0o700)
    env["XDG_RUNTIME_DIR"] = str(runtime)
    fd = os.open(runtime / "hardware-hub.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        run = subprocess.run(["bash", str(hh / "uninstall.sh")], env=env, capture_output=True, text=True, timeout=60)
    finally:
        os.close(fd)
    assert run.returncode == 1 and "still running" in run.stderr
    assert _sudo_said(notes) == [] and not (notes / "run.log").exists()


@pytest.mark.parametrize("held", [False, True])
def test_without_its_venv_the_uninstaller_finishes_if_nothing_is_held_and_stops_cleanly_if_something_may_be(tmp_path, held):
    """Without .venv the launcher ends in an error, which the uninstaller took for a fan that could not be
    given back: it removed nothing, ever, and said why not only by that error (F40)."""
    hh, env, notes, given = _installer_here(tmp_path)
    shutil.rmtree(hh / ".venv")
    shutil.copy2(ROOT / "run.sh", hh / "run.sh")  # the real launcher
    runtime = tmp_path / "run"
    runtime.mkdir(mode=0o700)
    env["XDG_RUNTIME_DIR"] = str(runtime)
    if held:
        (runtime / "hardware-hub.held").write_text("{not json")  # a list, readable or not
    run = subprocess.run(["bash", str(hh / "uninstall.sh")], env=env, capture_output=True, text=True, timeout=60)
    assert ".venv not found" not in run.stderr  # the launcher is not asked
    if held:
        assert run.returncode == 1 and "without its .venv" in run.stderr and "install_local.sh" in run.stderr
        assert _sudo_said(notes) == [] and (runtime / "hardware-hub.held").exists()
    else:
        assert run.returncode == 0, run.stderr
        assert any(line.startswith("rm -f /usr/local/libexec/hardware-hub/") for line in _sudo_said(notes))


# ---------------------------------------------------------------------------
# N1 / F34: every look-up and read-back of the hand-back inside its deadline; a root write that may
# still run leaves its fan unresolved and no fan is taken until the next start; the card's readings
# leave the window's thread
# ---------------------------------------------------------------------------
def _until(check, seconds):
    """Wait up to `seconds` for check() to come true; what it says then."""
    end = time.monotonic() + seconds
    while not check() and time.monotonic() < end:
        time.sleep(0.02)
    return check()


def test_finding_the_chip_after_the_release_only_helper_is_inside_the_read_backs_deadline(tmp_path):
    """Only the read of the mode was bounded: a look-up of the chip that did not end held the release
    fallback, and every fan after it, for as long as it took (N1)."""
    stuck = threading.Event()
    with _machine(tmp_path) as m, patch.object(m.hardware, "READ_S", 0.3):
        hw = m.hardware
        assert hw.kraken_set_pump(40) and hw.motherboard_set(CPU_HEADER, 80)
        m.pkexec = _only_the_release  # the ordinary way is refused: the release-only helper
        real = hw._hwmon
        try:
            with patch.object(hw, "_hwmon", lambda name: (stuck.wait(6), real(name))[1] if name == "it8689_900a090a"
                              else real(name)):
                took = time.monotonic()
                released = hw.release_everything()
                took = time.monotonic() - took
        finally:
            stuck.set()
        assert took < 3, took  # the look-up that hangs is given READ_S like the read, not six seconds
        assert not released and hw.held() == {CPU_HEADER: None}  # the header it could not look at stays held; the pump is back


def test_a_root_helper_left_running_leaves_its_fan_unresolved_and_no_fan_is_taken_until_the_next_start(tmp_path):
    """The app counted the write under way only while it ran itself: after its end, or for a takeover
    made afterwards, nothing knew of a helper still running as root (N1). Not followed across processes:
    refused instead."""
    hangs = threading.Event()
    with _machine(tmp_path) as m, patch.object(m.hardware, "HELPER_S", 0.3):
        hw = m.hardware
        m.pkexec = lambda helper, args: helper != "mb_hwmon_set.sh" or hangs.wait(5)
        try:
            assert not hw.motherboard_set(CPU_HEADER, 80)  # its helper does not end in time
            assert CPU_HEADER in hw.unresolved()
            assert not hw.kraken_set_pump(40) and m.mode("kraken2023elite", 1) == "2"  # no other fan is taken either
            assert CPU_HEADER in hw.hand_back()  # and the hand-back does not call it given back
        finally:
            hangs.set()
            for worker in threading.enumerate():
                if worker.name.startswith("bounded"):
                    worker.join(8)
        # a new process starts without it (the list on file names the header, for its hand-back)
        hw._unresolved.clear()
        hw._held.clear()
        assert hw.left_behind() and hw.hand_back() == []
        assert hw.kraken_set_pump(40)


def test_a_card_driver_that_hangs_never_keeps_the_windows_thread_waiting(tmp_path, monkeypatch):
    """The Fans page read the card on the window's thread every 2 s, the display page every 200 ms: a
    driver that hung stopped the window, and the temperature fail-safe with it (F34)."""
    gate = threading.Event()
    with _machine(tmp_path) as m:
        hw = m.hardware
        monkeypatch.setattr(hw, "CARD_FRESH_S", 0.5)
        monkeypatch.setattr(hw, "_card_values", {})
        m.nvml.nvmlDeviceGetTemperature.side_effect = lambda *args: 61 if gate.wait(10) else 0
        hw.card_readings_off_window()
        longest = 0.0

        def read():
            nonlocal longest
            took = time.monotonic()
            value = hw.gpu_temp()
            longest = max(longest, time.monotonic() - took)
            return value
        try:
            assert read() == 0.0  # no reading yet; the card's own thread is asked
            gate.set()  # the driver answers
            assert _until(lambda: read() == 61.0, 3)
            gate.clear()  # and now it hangs
            assert _until(lambda: read() == 0.0, 3)  # its last reading ages into \"no reading\"
            assert longest < 0.1, longest  # the window's thread never waited for it
            # any other thread reads the card itself, as before
            got = []
            gate.set()
            worker = threading.Thread(target=lambda: got.append(hw.gpu_temp()))
            worker.start()
            worker.join(5)
            assert got == [61.0]
        finally:
            gate.set()


def test_main_reads_the_card_off_the_windows_thread_from_when_the_window_is_built(tmp_path):
    from hardware_hub import hardware, main_window
    seen = []
    with _fake_machine(tmp_path):
        with _the_app_without_its_window(main_window, session=lambda: seen.append(hardware._card_off_window),
                                         window_built=lambda: seen.append(hardware._card_off_window)):
            assert main_window.main() == 0
    assert seen == [False, True]  # the window's build reads the card's name itself; from then on, not


# ---------------------------------------------------------------------------
# N3: no board takeover unless the stage at full speed went through; the chip that has no safe way
# into a fixed speed is not offered, and the app and its root helper refuse it
# ---------------------------------------------------------------------------
def test_no_board_takeover_unless_the_stage_at_full_speed_went_through(tmp_path):
    """A refused stage was passed over, and manual mode asked for all the same (N3)."""
    with _machine(tmp_path, direct=True) as m:
        hw, writes, real = m.hardware, [], m.hardware._write

        def direct(where, data):
            writes.append((Path(where).name, data.decode()))
            if (Path(where).name, data) == ("pwm1_enable", b"0"):
                raise OSError(5, "Input/output error")
            return real(where, data)
        with patch.object(hw, "_write", direct):
            assert not hw.motherboard_set(CPU_HEADER, 80)
        assert writes == [("pwm1_enable", "0")]  # nothing after the refused stage
        assert m.mode("it8689_900a090a", 1) == "2" and hw.held() == {} and m.on_file() == {}


def test_the_board_chip_with_no_safe_way_into_a_fixed_speed_is_left_to_the_bios(tmp_path):
    """The it87952 starts manual mode from the duty its register holds, which may be below the header's
    limit, and no duty can be set before (it87 refuses one on the BIOS curve): each takeover ran a moment
    at the old duty, and stayed there if the lift and the way back failed (N3)."""
    from test_safety import _fake_hwmon, _run_helper
    with _machine(tmp_path) as m:
        hw, chip = m.hardware, m.chips["it87952_900a090a"]
        (chip / "pwm1").write_text("40\n")
        assert {channel["name"] for channel in hw.motherboard_channels()} == {"it8689_900a090a"}  # not offered
        m.asked.clear()
        assert not hw.motherboard_set("it87952_900a090a:1", 100) and m.asked == []  # refused, nothing asked or written
        assert (m.mode("it87952_900a090a", 1), m.duty("it87952_900a090a", 1), hw.held()) == ("2", 40, {})
        # a hold an earlier version left on one is still handed back
        (chip / "pwm1_enable").write_text("1\n")
        m.held_file.write_text(json.dumps({"boot": BOOT, "fans": {"it87952_900a090a:1": 100}}))
        assert hw.left_behind() and hw.hand_back() == [] and m.mode("it87952_900a090a", 1) == "2"
    # its root helper puts it back on the BIOS curve, and does nothing else
    folder = tmp_path / "sys"
    node = _fake_hwmon(folder)["it87952_900a090a"]
    assert [_run_helper(folder, "mb_hwmon_set.sh", node / "pwm1_enable", mode) for mode in (0, 1, 2)] == [2, 2, 0]
    assert [_run_helper(folder, "mb_hwmon_set.sh", node / "pwm1", duty) for duty in (178, 255)] == [2, 2]
    assert ((node / "pwm1_enable").read_text(), (node / "pwm1").read_text()) == ("2", "128\n")


# ---------------------------------------------------------------------------
# F35: a channel counts as released only on the release-only helper's own word for it, in the same run
# ---------------------------------------------------------------------------
def test_the_release_only_helper_names_each_fan_it_handed_back_and_nothing_else(tmp_path):
    with _machine(tmp_path) as m:
        refused = m.chips["it8689_900a090a"] / "pwm3_enable"
        refused.chmod(0o444)  # one write that fails
        run = subprocess.run(["bash", str(tmp_path / "libexec" / "release_fans.sh")], capture_output=True, text=True,
                             timeout=20)
        written = {str(node) for chip in m.chips.values() for node in chip.glob("pwm[1-5]_enable")} - {str(refused)}
        assert run.returncode == 1 and sorted(run.stdout.split()) == sorted(written | {"card"})


def test_a_cooler_back_between_the_release_and_the_read_back_is_not_counted_as_released(tmp_path):
    """Skipped by the release-only helper (off USB while it looked), back a moment later with the driver's
    mode 0, which it shows after a reconnect whatever runs: counted as handed back, nothing written (F35)."""
    from test_final import _cooler_back, _cooler_gone
    with _machine(tmp_path) as m:
        hw = m.hardware
        assert hw.kraken_set_pump(40) and hw.kraken_set_fan(30) and hw.motherboard_set(CPU_HEADER, 80)
        m.pkexec = _only_the_release
        real = hw._root

        def root(*command, fan=None):  # the cooler is off USB while the helper runs, and back right after
            cooler = _cooler_gone(m, tmp_path)
            try:
                return real(*command, fan=fan)
            finally:
                _cooler_back(m, tmp_path, cooler)
                for node in ("pwm1_enable", "pwm2_enable"):
                    (cooler / node).write_text("0\n")
        with patch.object(hw, "_root", root):
            assert not hw.release_everything()
        assert hw.held() == {"pump": None, "fan": None}  # kept, state not known; the header it wrote is back
        assert m.mode("it8689_900a090a", 1) == "2"


# ---------------------------------------------------------------------------
# N5 / X2: the quarantine lasts until the old connection's teardown is confirmed; the lights page
# never has liquidctl build the pump's driver
# ---------------------------------------------------------------------------
def test_the_pump_stays_in_quarantine_until_its_old_connection_is_released(monkeypatch):
    """The quarantine ended with the timed-out call, before the teardown of its connection: a new pump
    call could open the pump while the old handles were still being let go, or never were (N5)."""
    from hardware_hub import kraken_ring
    call_ends, release_ends = threading.Event(), threading.Event()

    class Bulk:
        def release(self):
            release_ends.wait(5)

    class Driver:
        bulk_device = Bulk()

        def initialize(self):
            call_ends.wait(5)

        def disconnect(self):
            pass

    class Gone:  # a bulk interface whose release fails
        def release(self):
            raise OSError(19, "No such device")

    monkeypatch.setattr(kraken_ring, "_still_running", {})
    dev = Driver()
    try:
        with pytest.raises(TimeoutError):
            kraken_ring._run_with_timeout(dev.initialize, timeout=0.1)
        work = kraken_ring._still_running[dev]
        kraken_ring.KrakenRing._safe_release(dev)  # waits for the call, then lets the handles go
        call_ends.set()
        work.join(5)
        assert not work.is_alive() and kraken_ring.pump_held_back()  # the call has ended, the teardown has not
    finally:
        call_ends.set()
        release_ends.set()
    assert _until(lambda: not kraken_ring.pump_held_back(), 3)  # released: let go
    broken = Driver()
    broken.bulk_device = Gone()
    kraken_ring.KrakenRing._safe_release(broken)
    assert kraken_ring.pump_held_back()  # a teardown that failed keeps it for the rest of the process


def test_the_lights_page_never_has_liquidctl_build_the_pumps_driver(monkeypatch):
    """The lights page listed every liquidctl device, and liquidctl built the pump's driver for that,
    which opens the pump outside the app's quarantine and instance lock (N5, X2)."""
    from types import SimpleNamespace
    from liquidctl.driver.kraken3 import KrakenZ3
    from hardware_hub import kraken_lighting, rgb_control
    asked = []
    monkeypatch.setattr(rgb_control, "liquidctl_path", lambda: "liquidctl")
    monkeypatch.setattr(rgb_control.subprocess, "check_output", lambda command, **kwargs: asked.append(command) or b"")
    rgb_control.get_liquidctl_rgb_devices()
    assert asked == [["liquidctl", "--match", "rgb controller", "list"]]
    # liquidctl applies that filter before it builds a driver, and the pump's description does not match it
    pump = SimpleNamespace(vendor_id=0x1E71, product_id=0x300C, release_number=0x0201, serial_number=None)
    built = []
    monkeypatch.setattr(KrakenZ3, "__init__", lambda self, *args, **kwargs: built.append(args))
    assert list(KrakenZ3.probe(pump, match="rgb controller")) == [] and built == []
    assert len(list(KrakenZ3.probe(pump))) == 1 and len(built) == 1  # unfiltered, the same probe builds it
    assert not hasattr(kraken_lighting, "list_devices")  # the other unfiltered listing, used by nothing, is gone


# ---------------------------------------------------------------------------
# F10: no display write unless the pump's two handles can only be the one pump on firmware 2.01
# ---------------------------------------------------------------------------
def test_with_two_pumps_of_this_model_on_usb_the_display_stays_off_and_says_why(tmp_path):
    """liquidctl opens the display's HID handle by its firmware, and then the bulk handle by model and
    serial number only: with two such pumps and no readable serial numbers it took the other's (F10)."""
    from types import SimpleNamespace
    from hardware_hub import kraken_lighting as lighting, kraken_ring_integration as integration
    usb, started, opened = tmp_path / "usb", [], []
    for node in ("1-12.2", "3-4"):
        (usb / node).mkdir(parents=True)
        for name, value in (("idVendor", "1e71"), ("idProduct", "300c"), ("bcdDevice", "0201")):
            (usb / node / name).write_text(value + "\n")
    (usb / "1-12.2:1.0").mkdir()  # an interface of the first: not a device
    with patch.object(lighting, "USB_DEVICES", str(usb)), patch.object(lighting, "liquidctl_path", lambda: "liquidctl"), \
            patch.object(lighting, "_cam_stream", lambda: None), patch.object(integration, "stop_cam_stream", lambda: True), \
            patch.object(lighting.subprocess, "run", lambda command, *args, **kwargs: started.append(command) or
                         SimpleNamespace(returncode=0, stdout="", stderr="")), \
            patch.object(integration.KrakenRing, "connect", lambda ring: opened.append(ring) or True):
        refusal = lighting.lcd_refusal()
        assert refusal and "More than one pump" in refusal and "Fans and lights work as usual" in refusal
        assert "NZXT" not in refusal
        assert integration.initialize_kraken_ring() is False and opened == []  # the stream's connection: not opened
        assert lighting.kraken_set_screen("blank") is False and started == []  # nor any native writer
        shutil.rmtree(usb / "3-4")  # one of them goes: the one that is left is the one
        assert lighting.lcd_refusal() is None


# ---------------------------------------------------------------------------
# F23 / F36: a native GIF is decoded whole within fixed limits first, then sent from a fresh copy of
# its own that goes once sent; what fails is sent nowhere
# ---------------------------------------------------------------------------
def _gifs(folder):
    """A good five-frame GIF, and a damaged picture whose header is in order: a PNG cut in half, called
    .gif (the picker's types are read whatever a file is called)."""
    import random
    from PIL import Image
    good, damaged = folder / "good.gif", folder / "damaged.gif"
    frames = [Image.new("L", (64, 64), index * 40) for index in range(5)]  # distinct, or the writer merges them
    frames[0].save(good, format="GIF", save_all=True, append_images=frames[1:])
    noise = Image.frombytes("RGB", (256, 256), random.Random(7).randbytes(256 * 256 * 3))
    noise.save(damaged, format="PNG")
    damaged.write_bytes(damaged.read_bytes()[: damaged.stat().st_size // 2])
    return good, damaged


@pytest.mark.parametrize("wait", [True, False])  # Apply, and the replay at a start or a reconnect
def test_a_native_gif_is_decoded_whole_first_and_sent_from_a_copy_of_its_own_that_goes_afterwards(tmp_path, wait):
    """Only the header was checked: a damaged file went to liquidctl, which decodes it once more; and
    every transfer used one fixed copy, left in the frame folder afterwards (F23, F36)."""
    from hardware_hub import lcd_render
    from test_safety2 import _display_page
    good, damaged = _gifs(tmp_path)
    with _display_page("gif") as (app, tab, base, push):
        seen = []
        push.side_effect = lambda mode, value=None, reset=False: seen.append((value, Path(value).read_bytes())) or True

        def apply():
            done = tab._apply_mode(wait=wait)
            if done and not wait:
                tab._frame_thread.join(5)
                tab._finish_frame()
            return done
        tab._selected_file = str(damaged)
        assert apply() is False and seen == []  # sent nowhere
        tab._selected_file = str(good)
        assert apply() and apply()
        (first, sent_first), (second, sent_second) = seen
        assert first != second and sent_first == sent_second == good.read_bytes()  # a copy of its own each time
        assert not Path(first).exists() and not Path(second).exists()  # each gone once sent
        assert list(lcd_render.DEV_SHM.glob("nzxt_gif_*.gif")) == []


def test_a_native_gif_over_its_byte_or_pixel_budget_is_refused_and_leaves_nothing(tmp_path, monkeypatch):
    from hardware_hub import lcd_render
    monkeypatch.setattr(lcd_render, "DEV_SHM", tmp_path / "lcd")
    good, damaged = _gifs(tmp_path)
    for name, value in (("GIF_BYTES", good.stat().st_size - 1), ("GIF_PIXELS", 4 * 64 * 64)):  # one byte, one frame short
        with patch.object(lcd_render, name, value, create=True), pytest.raises(ValueError):
            lcd_render.prepare_gif(good)
    with pytest.raises(Exception):  # Pillow's own error for a damaged file, whichever it is
        lcd_render.prepare_gif(damaged)
    assert not (tmp_path / "lcd").exists() or list((tmp_path / "lcd").iterdir()) == []
    sent = Path(lcd_render.prepare_gif(good))  # within both: written, for its one transfer
    assert sent.read_bytes() == good.read_bytes() and sent.parent == tmp_path / "lcd"


# ---------------------------------------------------------------------------
# L2 and the README: the 20 ms floor stated where it is kept; every point this round could not remove
# is in the README's "Known limitations", in plain words
# ---------------------------------------------------------------------------
def test_the_readme_names_every_limit_this_round_could_not_remove(tmp_path):
    """Stored delays below 20 ms were lengthened without a word (L2); the README had no section for the
    corner cases that remain (last brief, 2026-12-25)."""
    from PIL import Image
    from hardware_hub import lcd_render
    readme = (ROOT / "README.md").read_text()
    assert "## Known limitations" in readme
    section = readme.split("## Known limitations", 1)[1].split("\n## ", 1)[0]
    for point in ("still writes later",                    # N1: a root helper the app stopped waiting for
                  "A hand-back that hangs",                # N1: on record, the next start hands it back
                  "hardware-hub.held",                     # F12: an unreadable record counts as held
                  "SYS_FAN5_PUMP",                         # N3: the second chip takes no fixed speed
                  "not let go",                            # N5: the quarantine until restart
                  "More than one pump",                    # F10
                  "at least 20 ms"):                       # L2
        assert point in section, point
    assert "NZXT" not in section
    # the floor the README states is the one the code keeps
    gif = tmp_path / "short.gif"
    frames = [Image.new("L", (8, 8), 0), Image.new("L", (8, 8), 255)]
    frames[0].save(gif, format="GIF", save_all=True, append_images=frames[1:], duration=[10, 100])
    info = gif.stat()
    assert lcd_render._gif_delays(str(gif), info.st_mtime_ns, info.st_size, 2) == (20, 100)
