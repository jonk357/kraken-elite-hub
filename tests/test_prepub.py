# SPDX-License-Identifier: GPL-3.0-or-later
"""Pre-publication corrections, 2026-12-25: the findings of the review of the release candidate
(F12/F39, N1 with the rest of F34, N3/F32, N5, X2, F10, F23/F36, L1, L2, F35, F37).

Hermetic like tests/test_final.py, whose stand-in machine and installer stand-ins these tests use.
Nothing here reaches a fan, the pump, the lights or the real config.
"""
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from test_final import BOARD, _board_modes, _installer_here, _main_runs_here, _sudo_said
from test_safety import ROOT, _take_the_fans, _the_app_without_its_window
from test_safety2 import CPU_HEADER, _machine, _only_the_release


# ---------------------------------------------------------------------------
# F12 / F39: uninstall.sh removes nothing while a fan it held may not be back on its own control
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("why", ["the hand-back fails", "the service is still running"])
def test_uninstall_stops_before_it_removes_anything_while_a_fan_may_still_be_held(tmp_path, why):
    """It warned and went on: the helpers, the policy and the rules that could still give the fan back
    were removed, and the fan stayed at its fixed speed with nothing to watch it (F39, F12)."""
    hh, env, notes, given = _installer_here(tmp_path)
    if why == "the hand-back fails":
        (hh / "run.sh").write_text(f'#!/bin/bash\necho "run.sh $*" >> "{notes}/run.log"\nexit 1\n')
    else:  # its stop failed: systemd still has it running
        (notes / "active").touch()
    home = tmp_path / "home"
    unit = home / ".config/systemd/user/hardware-hub.service"
    unit.parent.mkdir(parents=True)
    unit.write_text("[Service]\n")
    run = subprocess.run(["bash", str(hh / "uninstall.sh")], env=env, capture_output=True, text=True, timeout=60)
    assert run.returncode == 1
    assert _sudo_said(notes) == [] and unit.exists()  # nothing of root's removed, nor the user's files
    if why == "the hand-back fails":
        assert "nothing was removed" in run.stderr and "off and on" in run.stderr
    else:
        assert "still running" in run.stderr and not (notes / "run.log").exists()


# ---------------------------------------------------------------------------
# N1 and the rest of F34: each cooler channel on its own, every read-back bounded, a write that may
# still land keeps its fan on the list, and the card's library is started after the cooler and headers
# ---------------------------------------------------------------------------
def _hanging_read(hw, path, stuck):
    """hardware._read, except that a read of `path` waits until `stuck` is set (a driver that does not answer)."""
    real = hw._read
    return patch.object(hw, "_read", lambda p: (stuck.wait(6), real(p))[1] if str(p) == str(path) else real(p))


def _settle(stuck):
    """Let what hung go, and wait for the threads the app left to end by themselves (hardware._bounded),
    while the test's stand-ins are still in place: none may write after the test, where the real list is."""
    stuck.set()
    for worker in threading.enumerate():
        if worker.name.startswith("bounded"):
            worker.join(8)


def test_one_cooler_channel_that_hangs_keeps_neither_the_other_nor_the_rest(tmp_path):
    """The pump and the radiator fan went back in one call, the pump first: a pump whose mode did not read
    back held the radiator fan where the app had put it, and the read after the release-only helper had
    no limit at all (N1)."""
    stuck = threading.Event()
    with _machine(tmp_path) as m, patch.object(m.hardware, "FAN_BACK_S", 1.0), patch.object(m.hardware, "READ_S", 0.3, create=True), \
            patch.object(m.hardware, "HANDBACK_WAIT_S", 0.2):  # the radiator fan's wait for the pump's lock, which the pump keeps
        hw = m.hardware
        _take_the_fans(hw)
        m.asked.clear()
        try:
            with _hanging_read(hw, m.chips["kraken2023elite"] / "pwm1_enable", stuck):
                started = time.monotonic()
                left = hw.hand_back()
                took, on_file = time.monotonic() - started, m.on_file()
        finally:
            _settle(stuck)
        assert took < 4 and left == ["pump"] and on_file == {"pump": 0}  # kept, its state not known
        assert ("kraken_hwmon_set.sh", "pwm2_enable", "0") in m.asked  # the radiator fan went back on its own way
        assert m.mode("kraken2023elite", 2) == "0" and _board_modes(m) == dict.fromkeys(BOARD, "2")
        assert m.card()[-1] == "auto"


@pytest.mark.parametrize("where", ["exit", "crash recovery", "start"])
def test_the_read_back_after_the_release_only_helper_is_bounded_everywhere(tmp_path, where):
    """With the ordinary way refused the release-only helper runs, and then every fan's mode is read back
    from its chip. That read had no limit: a chip that did not answer held the exit, the service's
    hand-back after a crash and the next start (N1)."""
    from hardware_hub import handback, main_window
    stuck = threading.Event()
    with _machine(tmp_path) as m, patch.object(m.hardware, "READ_S", 0.2, create=True), patch.object(m.hardware, "FAN_BACK_S", 0.5), \
            _main_runs_here():
        hw = m.hardware
        header = m.chips["it8689_900a090a"] / "pwm1_enable"  # CPU_HEADER's mode
        started = time.monotonic()
        try:
            with _hanging_read(hw, header, stuck):
                if where == "exit":
                    def session():
                        _take_the_fans(hw)
                        m.pkexec = _only_the_release
                    with _the_app_without_its_window(main_window, session), pytest.raises(RuntimeError):
                        main_window.main()
                else:
                    _take_the_fans(hw)
                    hw._held.clear()  # a crash: the process that set them is gone, its list is on file
                    m.pkexec = _only_the_release
                    if where == "crash recovery":
                        assert handback.main() == 1
                    else:
                        with _the_app_without_its_window(main_window), pytest.raises(RuntimeError):
                            main_window.main()  # its start hands back what was left, and so does its exit
            took, on_file = time.monotonic() - started, m.on_file()
        finally:
            _settle(stuck)
        assert took < 5
        assert CPU_HEADER in on_file and "it8689_900a090a:2" not in on_file  # kept; the other released


def test_a_privileged_write_that_lands_after_the_hand_back_keeps_its_fan_on_file(tmp_path):
    """A fan write whose root helper is still running when the app quits: the hand-back put the header
    back on the BIOS curve, read it back, let it go and called the exit good; the helper, which runs as
    root and which nothing can stop, then set it to a fixed speed with nothing on file for the service's
    hand-back (N1). Now the fan stays on file while the helper runs, and the exit does not call it good."""
    from hardware_hub import handback, main_window
    entered, go = threading.Event(), threading.Event()
    with _machine(tmp_path) as m, _main_runs_here():
        hw = m.hardware

        def slow_takeover(helper, args):  # the helper of the header's manual mode waits, as one under load
            if helper == "mb_hwmon_set.sh" and args[0].endswith("/pwm1_enable") and args[1] == "1":
                entered.set()
                go.wait(10)
            return True

        def session():
            _take_the_fans(hw)
            m.pkexec = slow_takeover
            threading.Thread(target=hw.motherboard_set, args=(CPU_HEADER, 90), daemon=True).start()
            assert entered.wait(5)

        try:
            with _the_app_without_its_window(main_window, session) as app, pytest.raises(RuntimeError, match="Cooling"):
                main_window.main()
            app.lock.unlock.assert_not_called()
            assert m.on_file() == {CPU_HEADER: 0}  # still on file, its state not known
        finally:
            go.set()
        deadline = time.monotonic() + 5
        while m.on_file().get(CPU_HEADER) != 90 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert m.on_file() == {CPU_HEADER: 90} and m.mode("it8689_900a090a", 1) == "1"  # it landed, and is on file
        hw._held.clear()  # the app has ended; the service's hand-back finds the header on file
        m.pkexec = "run"
        assert handback.main() == 0 and m.mode("it8689_900a090a", 1) == "2" and not m.held_file.exists()


def test_the_cards_library_is_started_after_the_cooler_and_the_headers_are_back(tmp_path):
    """The NVIDIA library was started when the hardware module was imported, without a limit: a driver
    that hung kept the service's hand-back after a crash from starting at all (F34)."""
    from hardware_hub import handback
    stuck = threading.Event()
    with _machine(tmp_path) as m, patch.object(m.hardware, "FAN_BACK_S", 1.0), \
            patch.object(m.hardware, "NVML_S", 0.3, create=True):
        hw = m.hardware
        _take_the_fans(hw)
        for hangs in (False, True):
            hw._held.clear()  # a crash: a new process, the card's library not started in it yet
            m.asked.clear()
            if hangs:  # and no release-only helper, as on a machine set up before it: the card stays on file
                (tmp_path / "libexec" / "release_fans.sh").unlink()
            m.nvml.nvmlInit.side_effect = lambda: m.asked.append(("nvmlInit",)) or (hangs and stuck.wait(6))
            with patch.object(hw, "_nvml_ok", None):
                try:
                    started = time.monotonic()
                    code, took = handback.main(), time.monotonic() - started
                finally:
                    stuck.set() if hangs else None
            helpers = [call[0] for call in m.asked]
            assert helpers.index("nvmlInit") > max(i for i, name in enumerate(helpers) if name.endswith("hwmon_set.sh"))
            assert (m.mode("kraken2023elite", 1), m.mode("kraken2023elite", 2)) == ("0", "0")
            assert _board_modes(m) == dict.fromkeys(BOARD, "2")
            if hangs:
                assert code == 1 and took < 4 and m.on_file() == {"gpu": 0}
            else:
                assert code == 0 and m.card()[-1] == "auto" and not m.held_file.exists()
                m.pkexec = "run"
                _take_the_fans(hw)


# ---------------------------------------------------------------------------
# N3 / F32: a board takeover goes through full speed and never starts below the header's limit; one
# whose speed and way back both fail stays held with its state not known
# ---------------------------------------------------------------------------
# The processor fan's header, limit 178 of 255. The test began on the it87952, which starts manual mode from the
# old duty; that chip takes no fixed speed any more (N3, 2026-12-25: tests/test_last.py).


@pytest.mark.parametrize("fails", [False, True])
@pytest.mark.parametrize("path", ["direct", "helper"])
def test_a_board_takeover_never_leaves_a_header_manual_below_its_limit_unseen(tmp_path, path, fails):
    """The direct path (a machine whose fan files are the user's) put the header in manual mode without
    going through full speed, and a chip that starts that mode from the duty its register holds started
    it at 40 here, far below the header's limit. N3: both paths, the old duty below the limit, and
    both the speed (or the helper's lift) and the way back to the BIOS curve failing."""
    with _machine(tmp_path, direct=(path == "direct")) as m:
        hw, chip = m.hardware, m.chips["it8689_900a090a"]
        (chip / "pwm1").write_text("40\n")  # what the BIOS curve last gave it; the stand-in keeps it in manual mode
        writes, between, real_write = [], [], hw._write

        def direct(where, data):  # the direct path's writes, in order; with `fails`, the speed and the way back fail
            writes.append((Path(where).name, data.decode()))
            if fails and Path(where).parent == chip and (Path(where).name, data) in (("pwm1", b"204"), ("pwm1_enable", b"2")):
                raise OSError(5, "Input/output error")
            return real_write(where, data)

        def helper(name, args):  # the root helper's calls; with `fails`, its lift and its way back fail inside it
            if args[0] == str(chip / "pwm1"):
                between.append(m.duty("it8689_900a090a", 1))  # what the header ran at between the two calls
            if fails and args == [str(chip / "pwm1_enable"), "1"]:
                (chip / "pwm1_enable").write_text("1\n")  # manual mode went through, at the duty the register held
                return False  # and the helper failed
            return True

        if path == "direct":
            patch.object(hw, "_write", direct).start()
        else:
            m.pkexec = helper
        try:
            assert hw.motherboard_set(CPU_HEADER, 80) is (not fails)
        finally:
            patch.stopall()
        if path == "direct":
            assert writes[:3] == [("pwm1_enable", "0"), ("pwm1_enable", "1"), ("pwm1", "204")]  # full speed first
            assert writes[3:] == ([("pwm1_enable", "2")] if fails else [])  # the way back, which failed too
        elif not fails:
            assert between == [178]  # lifted to the limit inside the helper, before the app's speed
        assert m.mode("it8689_900a090a", 1) == "1"
        if fails:  # manual at a duty nobody has confirmed: held, its state not known, so the fail-safe goes on trying it
            assert hw.held() == {CPU_HEADER: None} and m.on_file() == {CPU_HEADER: 0}
        else:
            assert m.duty("it8689_900a090a", 1) == 204 and hw.held() == {CPU_HEADER: 80}


def test_the_board_helper_ignores_the_signals_a_caller_can_still_send_it(tmp_path):
    """It ignored those of its terminal only. A program can set a timer or a CPU-time limit before it starts
    the helper, and so stop it between manual mode and the lift (F32)."""
    hwmon = tmp_path / "hwmon7"
    hwmon.mkdir()
    os.mkfifo(hwmon / "name")  # the helper waits here, after its first lines, while the test signals it
    (hwmon / "pwm1").write_text("40\n")
    (hwmon / "pwm1_enable").write_text("2\n")
    helper = tmp_path / "mb_hwmon_set.sh"
    helper.write_text((ROOT / "app/hardware_hub/mb_hwmon_set.sh").read_text().replace("/sys/class/hwmon", str(tmp_path)))
    run = subprocess.Popen(["bash", str(helper), str(hwmon / "pwm1_enable"), "1"])
    try:
        with open(hwmon / "name", "w") as name:  # opens once the helper reads it
            for sig in (signal.SIGALRM, signal.SIGVTALRM, signal.SIGPROF, signal.SIGXCPU, signal.SIGXFSZ):
                run.send_signal(sig)
            time.sleep(0.2)
            name.write("it8689_900a090a\n")
        assert run.wait(10) == 0
    finally:
        run.kill() if run.poll() is None else None
    assert (hwmon / "pwm1_enable").read_text() == "1" and (hwmon / "pwm1").read_text() == "178"


# ---------------------------------------------------------------------------
# N5 / X2: no second pump connection once the pump is held back, retries included; the instance lock
# stays held while a native call on the pump may still run, however the app ended
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("writer", ["display base read-back", "screen upload"])
def test_no_native_call_opens_the_pump_once_it_is_held_back_retries_included(writer):
    """The pump was asked once, before the first try: a call of the app's own that timed out during the
    tries (quarantine) did not stop the next try from opening a second connection beside it (N5)."""
    from hardware_hub import kraken_lighting as lighting, kraken_ring
    held, opened = [False], []

    def native(argv, **kwargs):  # each native call that opens the pump; meanwhile the app's own call times out
        opened.append(argv)
        held[0] = True
        return SimpleNamespace(returncode=1, stdout="", stderr="busy")

    with patch.object(kraken_ring, "pump_held_back", lambda: held[0]), \
            patch.object(lighting, "liquidctl_path", return_value="MOCK_ONLY"), \
            patch.object(lighting.subprocess, "run", side_effect=native), patch.object(lighting.time, "sleep"):
        if writer == "screen upload":
            assert lighting.kraken_set_screen("cpu_temp") is False
        else:
            assert lighting.kraken_apply_display_base({"nzxt_display": {"brightness": 50, "orientation": 0}})[0] is False
    assert len(opened) == 1


def test_the_instance_lock_stays_held_while_a_native_call_on_the_pump_still_runs(tmp_path):
    """The app ended (os._exit, a crash, a kill) while liquidctl still talked to the pump: the kernel freed
    the instance lock with the process, and the next launch took the pump beside that call (X2)."""
    from PySide6.QtWidgets import QApplication
    from hardware_hub import kraken_lighting as lighting, main_window
    QApplication.instance() or QApplication([])
    started, liquidctl = tmp_path / "started", tmp_path / "liquidctl"
    liquidctl.write_text(f'#!/bin/sh\ntouch "{started}"\nsleep 4\n')  # a slow call on the pump
    liquidctl.chmod(0o755)
    runtime = Path(tempfile.mkdtemp(prefix="hh-", dir=os.environ.get("XDG_RUNTIME_DIR") or "/tmp"))  # a socket path is short
    try:
        lock, server = main_window._claim_instance(lambda: None, runtime)
        with patch.object(lighting, "liquidctl_path", return_value=str(liquidctl)):
            call = threading.Thread(target=lighting.kraken_set_brightness, args=(50,))
            call.start()
            deadline = time.monotonic() + 5
            while not started.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert started.exists()
            server.close()  # the app ends: its server and its own hold on the lock go, the call runs on
            lock.unlock()
            try:
                with pytest.raises(RuntimeError, match="locked but cannot reach"):
                    main_window._claim_instance(lambda: None, runtime)  # the next launch does not take over
            finally:
                call.join(10)
        lock, server = main_window._claim_instance(lambda: None, runtime)  # the call has ended: now it does
        server.close()
        lock.unlock()
    finally:
        shutil.rmtree(runtime, ignore_errors=True)


# ---------------------------------------------------------------------------
# F10: every display writer opens only a pump with the firmware the display was proven on
# ---------------------------------------------------------------------------
def test_every_display_writer_opens_only_a_pump_with_the_proven_firmware(tmp_path):
    """The firmware was read from sysfs beside the writers, and a pump whose USB identity could not be read
    there was let through (F10, F10). Now liquidctl, which opens the device, is told which
    firmware it may open, and compares it with that very device: the command-line writers, the native
    scripts' device list and the app's own connection (kraken_ring)."""
    from hardware_hub import kraken_lighting as lighting, kraken_ring
    argvs = []
    with patch.object(lighting, "liquidctl_path", return_value="MOCK_ONLY"), \
            patch.object(lighting.subprocess, "run",
                         side_effect=lambda argv, **kwargs: argvs.append(argv) or SimpleNamespace(returncode=0, stdout="", stderr="")):
        assert lighting.kraken_set_brightness(50) and lighting.kraken_set_orientation(90)
        assert lighting.kraken_set_screen("cpu_temp")
    assert len(argvs) == 3
    for argv in argvs:
        assert argv[1:7] == ["--vendor", "0x1e71", "--product", "0x300c", "--release", "0201"], argv
    asked = []
    pump = tmp_path / "usb" / "1-12"  # the pump as sysfs shows it, which the native scripts start from
    pump.mkdir(parents=True)
    for name, value in (("idVendor", "1e71"), ("idProduct", "300c"), ("busnum", "1"), ("devnum", "12")):
        (pump / name).write_text(value + "\n")
    with patch.dict(os.environ, {"KRAKEN_SYSFS_DEVICES": str(pump.parent)}):
        exec(lighting._SYSFS_LOCATOR, {"find_liquidctl_devices": lambda **kwargs: asked.append(kwargs) or []})
    with patch("liquidctl.find_liquidctl_devices", side_effect=lambda **kwargs: asked.append(kwargs) or []):
        assert kraken_ring.KrakenRing().connect() is False
    assert asked == [{"vendor": 0x1e71, "product": 0x300c, "release": 0x0201}] * 2


# ---------------------------------------------------------------------------
# F23 / F36: a GIF the check refuses goes to no other decoder; one allowlist for every path
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("wait", [True, False])  # Apply, and the replay at a start or a reconnect
def test_a_gif_the_check_refuses_is_sent_to_no_other_decoder(tmp_path, wait):
    """The pump's own GIF mode was given the user's file as it was, also when the preview had just refused
    it, and liquidctl opened it once more with Pillow and none of the app's checks (F23, F36).
    Now a file the check refuses is not sent at all, and one it takes goes as the checked copy."""
    from PIL import Image
    from hardware_hub import lcd_render
    from test_safety2 import _display_page
    good, tiff, long = tmp_path / "good.gif", tmp_path / "tiff.gif", tmp_path / "long.gif"
    Image.new("RGB", (64, 64), (200, 40, 40)).save(good, format="GIF")
    Image.new("RGB", (64, 64), (200, 40, 40)).save(tiff, format="TIFF")  # called .gif, a TIFF inside
    frames = [Image.new("L", (8, 8), index % 250) for index in range(1001)]  # one frame over the limit
    frames[0].save(long, format="GIF", save_all=True, append_images=frames[1:])
    with Image.open(long) as check:
        assert check.n_frames == 1001
    with _display_page("gif") as (app, tab, base, push):
        sent_bytes = []
        push.side_effect = lambda mode, value=None, reset=False: sent_bytes.append(Path(value).read_bytes()) or True
        for refused in (tiff, long):
            tab._selected_file = str(refused)
            assert tab._apply_mode(wait=wait) is False, refused.name
        push.assert_not_called()
        tab._selected_file = str(good)
        assert tab._apply_mode(wait=wait)
        if not wait:
            tab._frame_thread.join(5)
            tab._finish_frame()
        mode, sent = push.call_args.args[:2]
        assert mode == "gif" and sent != str(good) and Path(sent).parent == lcd_render.DEV_SHM  # the page's private folder
        assert sent_bytes == [good.read_bytes()]  # the file checked, byte for byte
        assert not Path(sent).exists()  # and, since 2026-12-25 (F36), gone once sent


# ---------------------------------------------------------------------------
# L1, L2: a font file that cannot be read is passed over; an overlay keeps its animation's own timing
# ---------------------------------------------------------------------------
def test_a_font_file_that_cannot_be_read_is_passed_over(tmp_path):
    """A malformed font in the user's fonts folder raised, and no face could be drawn (L1)."""
    from PIL import ImageFont
    from hardware_hub import lcd_render
    fonts = tmp_path / "fonts"
    fonts.mkdir()
    (fonts / "bold.ttf").write_bytes(b"not a font at all")
    with patch.object(lcd_render, "LOCAL_FONTS", fonts):
        font = lcd_render._load_font(40)
    assert isinstance(font, (ImageFont.FreeTypeFont, ImageFont.ImageFont))
    assert getattr(font, "path", None) != str(fonts / "bold.ttf")  # the next one: a free font, or Pillow's own


def test_an_overlay_plays_its_animation_by_the_animations_own_frame_delays(tmp_path):
    """The face over a user's animation stepped through it every 20 ms whatever the file said (L2):
    an animation of 100 ms frames ran five times too fast."""
    from PIL import Image
    from hardware_hub import lcd_render
    colours = [(255, 0, 0), (0, 255, 0), (0, 0, 255)]
    animation = tmp_path / "three.gif"
    frames = [Image.new("RGB", (64, 64), colour) for colour in colours]
    frames[0].save(animation, format="GIF", save_all=True, append_images=frames[1:], duration=100, loop=0)
    face = tmp_path / "face.png"
    Image.new("RGB", (64, 64), lcd_render.BG).save(face)  # nothing drawn on it: the animation shows through
    with patch.object(lcd_render, "DEV_SHM", tmp_path / "shm"):
        for elapsed, colour in ((0, colours[0]), (40, colours[0]), (120, colours[1]), (250, colours[2]), (310, colours[0])):
            with Image.open(lcd_render.render_gif_overlay(str(face), elapsed, animation)) as shown:
                assert shown.convert("RGB").getpixel((32, 32)) == colour, elapsed


# ---------------------------------------------------------------------------
# F35: the cooler counts as given back only after a write of the app's own that went through
# ---------------------------------------------------------------------------
def test_the_cooler_counts_as_given_back_only_after_a_write_that_went_through(tmp_path):
    """After the cooler reconnects on USB its driver says mode 0, full speed, without having set it, and
    the pump runs on at the speed the app gave it. With the app's own writes refused (another console in
    front) the app took that 0 for the pump given back, and stopped watching it (F35)."""
    with _machine(tmp_path) as m:
        hw, cooler = m.hardware, m.chips["kraken2023elite"]

        def reconnect():  # the driver's word after a reconnect, whatever the pump runs at
            for n in (1, 2):
                (cooler / f"pwm{n}_enable").write_text("0\n")

        _take_the_fans(hw)
        reconnect()
        m.pkexec = lambda helper, args: helper not in ("kraken_hwmon_set.sh", "release_fans.sh")
        assert hw.hand_back() == ["fan", "pump"]  # the board headers and the card are back; the cooler is not
        assert m.on_file() == {"fan": 0, "pump": 0}
        reconnect()
        stuck = cooler / "pwm1_enable"  # the release-only helper runs, and its write to the pump fails
        stuck.chmod(0o444)
        m.pkexec = lambda helper, args: helper != "kraken_hwmon_set.sh"
        # only what it names as written counts (2026-12-25, F35: until then its exit 1 kept both channels)
        assert hw.hand_back() == ["pump"]
        stuck.chmod(0o644)
        assert hw.hand_back() == [] and not m.held_file.exists()  # its writes all went through: back
        reconnect()
        assert hw.kraken_set_pump(50) is False  # a takeover refused at a reconnect: held, its state not known
        assert hw.held() == {"pump": None}


# ---------------------------------------------------------------------------
# F37: the installer makes kraken a system group
# ---------------------------------------------------------------------------
def test_the_installer_makes_the_kraken_group_a_system_group(tmp_path):
    """An ordinary group: udev warns that it will stop letting device rules name those, and the display and
    the lights would then stop working, with every user to change his group by hand (F37)."""
    hh, env, notes, given = _installer_here(tmp_path)
    getent = tmp_path / "bin" / "getent"  # a machine without the group yet
    getent.write_text(getent.read_text().replace('exec /usr/bin/getent "$@"',
                                                 '[ "$1 $2" = "group kraken" ] && exit 2\nexec /usr/bin/getent "$@"'))
    run = subprocess.run(["bash", str(hh / "setup_permissions.sh")], env=env, capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stderr
    assert "groupadd --system kraken" in _sudo_said(notes)
