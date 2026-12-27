# SPDX-License-Identifier: GPL-3.0-or-later
"""Final safety corrections, 2026-12-24: the findings of the recheck of 8cd70a47 (X1, N1, N2,
N3, N5, X2; F30 to F34 and F18).

Hermetic like tests/test_safety2.py, whose stand-in machine these tests use: a folder for
/sys/class/hwmon, a stand-in for the card's NVML, the app's list of held fans in a file of its own,
and a stand-in for pkexec that refuses or runs the root helpers as shipped on that folder. Nothing
here reaches a fan, the pump, the lights or the real config.
"""
import logging
import signal
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from test_safety import _take_the_fans, _the_app_without_its_window
from test_safety2 import CPU_HEADER, _machine, _only_the_release, _page

BOARD = (CPU_HEADER, "it8689_900a090a:2")  # the two board headers _take_the_fans takes


def _quit_done():
    """QApplication.exit() called where no exec() of the application runs (as in these tests,
    where main()'s own is a stand-in) leaves Qt telling every event loop after it to end at once.
    One short exec() of the application's own clears that again, for the tests after this one."""
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance()
    QTimer.singleShot(0, lambda: app.exit(0))
    app.exec()


def _board_modes(m):
    return {key: m.mode(*key.split(":")) for key in BOARD}


def _cooler_gone(m, folder):
    """The cooler drops off USB: its hwmon folder goes, for the app and for the root helpers."""
    cooler = m.chips.pop("kraken2023elite")
    cooler.rename(folder / "cooler-off-usb")
    return cooler


def _cooler_back(m, folder, cooler):
    (folder / "cooler-off-usb").rename(cooler)
    m.chips["kraken2023elite"] = cooler


@contextmanager
def _main_runs_here():
    """main() registers its exit for the interpreter's end as well (in a test that would run it
    after the test, on the real module), and leaves its signal handlers in place when its exit
    raises. Here the hooks go into a list, and the handlers are put back afterwards."""
    hooks, handlers = [], {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}
    try:
        with patch("atexit.register", hooks.append), \
                patch("atexit.unregister", lambda hook: hooks.remove(hook) if hook in hooks else None):
            yield hooks
    finally:
        for sig, handler in handlers.items():
            signal.signal(sig, handler)


# ---------------------------------------------------------------------------
# X1 / F30: a release counts only for the fans it reached
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("helper", ["installed", "not installed"])
def test_a_release_counts_only_for_the_fans_whose_chip_was_there_and_reached(tmp_path, helper):
    """The release-only helper skips a part that is not there and still ends well. The app took
    that for every fan handed back: it struck all of them off its list and stopped watching them,
    the pump among them, which runs on at its old speed once the cooler is back on USB (X1,
    F30)."""
    with _machine(tmp_path) as m:
        hw = m.hardware
        _take_the_fans(hw)  # pump 40, radiator fan 30, card 45, two board headers
        cooler = _cooler_gone(m, tmp_path)
        (tmp_path / "nvidia").rmdir()  # and the card's driver is not loaded
        if helper == "not installed":  # as on a machine set up before it
            (tmp_path / "libexec" / "release_fans.sh").unlink()
        m.pkexec = _only_the_release  # the ordinary way refused: another user in front, a logout
        left = hw.hand_back()
        if helper == "installed":
            assert ("release_fans.sh",) in m.asked and _board_modes(m) == dict.fromkeys(BOARD, "2")  # reached: released
            assert left == ["fan", "gpu", "pump"] and hw.held() == dict.fromkeys(left)  # not reached: state not known
        else:  # nothing could run: the list stands (it did before too)
            assert set(hw.held()) == {"fan", "gpu", "pump", *BOARD}
        assert set(m.on_file()) == set(hw.held())  # on file, for the service's hand-back and for the next start
        # the cooler is back and the card's driver loaded: the next try reaches them, and only now are they off the list
        _cooler_back(m, tmp_path, cooler)
        (tmp_path / "nvidia").mkdir()
        if helper == "not installed":
            m.pkexec = "run"
        assert hw.hand_back() == [] and hw.held() == {} and not m.held_file.exists()
        assert (m.mode("kraken2023elite", 1), m.mode("kraken2023elite", 2)) == ("0", "0") and m.card()[-1] == "auto"


def test_a_fan_the_release_did_not_reach_stays_listed_on_every_path(tmp_path, caplog):
    """At exit, after a crash (run.sh --hand-back), at the next start and in the fail-safe: a
    cooler that is off USB is not counted as handed back, the board headers and the card are."""
    from hardware_hub import handback, main_window
    with _machine(tmp_path) as m, _main_runs_here():
        hw = m.hardware

        def session():
            _take_the_fans(hw)
            m.cooler = _cooler_gone(m, tmp_path)
            m.pkexec = _only_the_release

        # 1. exit: the app says it could not hand them back, and they stay on file
        with _the_app_without_its_window(main_window, session) as app, pytest.raises(RuntimeError, match="Cooling restoration failed"):
            main_window.main()
        assert hw.held() == {"pump": None, "fan": None} and set(m.on_file()) == {"pump", "fan"}
        assert _board_modes(m) == dict.fromkeys(BOARD, "2") and m.card()[-1] == "auto"
        app.lock.unlock.assert_not_called()  # no handoff claimed as verified
        # 2. the service's hand-back after the app has ended (a crash: the process is gone, its list on file)
        hw._held.clear()
        with caplog.at_level(logging.INFO):
            assert handback.main() == 1
        assert "Could not hand back: fan, pump" in caplog.text and set(m.on_file()) == {"pump", "fan"}
        # 3. the next start: they are taken up again, kept, and no fixed speed is set meanwhile
        hw._held.clear()
        built = []
        with _the_app_without_its_window(main_window, window_built=lambda: built.append(hw.held())):
            with pytest.raises(RuntimeError):  # its exit still cannot reach the cooler
                main_window.main()
        assert built == [{"pump": None, "fan": None}] and hw._left == {"pump", "fan"}
        m.asked.clear()
        assert not hw.motherboard_set(CPU_HEADER, 80) and m.asked == []  # blocked while they are not back
    # 4. the fail-safe, which falls back to the release-only helper when a fan takes neither full speed nor the hand-back
    with _machine(tmp_path / "fail-safe") as m, _page(m, {"cpu": 95.0, "gpu": 50.0}) as t:
        assert m.hardware.kraken_set_pump(40) and m.hardware.gpu_set_fan(45)
        _cooler_gone(m, tmp_path / "fail-safe")
        m.pkexec = _only_the_release
        t.checks(5)
        assert ("release_fans.sh",) in m.asked and m.card()[-1] == "auto"
        assert m.hardware.held() == {"pump": None} and t.page.unverified == {"pump"}  # the window's cooling alert


# ---------------------------------------------------------------------------
# N1 / F34: the cooling waits for nothing else, and each fan's hand-back is bounded on its own
# ---------------------------------------------------------------------------
def test_a_quit_while_a_device_call_hangs_hands_every_fan_back_and_soon(tmp_path):
    """The service stops the app while a display call hangs on the device worker. The window's
    thread waited for that call without limit, so the hand-back never started (N1,
    F34). Now a call under way at the quit is waited for QUIT_WAIT_S at most."""
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication
    from hardware_hub import device_worker, main_window
    stuck, seen = threading.Event(), {}
    with _machine(tmp_path) as m, _main_runs_here(), patch.object(device_worker, "QUIT_WAIT_S", 0.3, create=True), \
            patch.object(device_worker, "_quit_by", None, create=True):
        def session():
            _take_the_fans(m.hardware)
            QTimer.singleShot(100, lambda: QApplication.instance().exit(0))  # main()'s SIGTERM handler: quit
            try:
                device_worker.off_ui(stuck.wait, 8)  # the display call that hangs, on the window's thread
            except TimeoutError as e:
                seen["error"] = str(e)
            seen["took"] = time.monotonic() - started

        started = time.monotonic()
        try:
            with _the_app_without_its_window(main_window, session):
                assert main_window.main() == 0
        finally:
            stuck.set()
            _quit_done()
        assert seen["took"] < 2 and "not waited for any longer" in seen["error"]
        assert m.hardware.held() == {} and not m.held_file.exists()  # every fan back
        assert _board_modes(m) == dict.fromkeys(BOARD, "2") and m.card()[-1] == "auto"
        assert (m.mode("kraken2023elite", 1), m.mode("kraken2023elite", 2)) == ("0", "0")


def test_the_fail_safe_does_not_wait_for_a_display_or_lights_call_that_hangs(tmp_path):
    """All device calls shared one thread, so a display call that hung kept the fail-safe's writes
    too; and a lights call that hung holding the pump kept the cooler's write (F34)."""
    from hardware_hub import device_worker
    stuck = threading.Event()
    with _machine(tmp_path) as m, patch.object(m.hardware, "HANDBACK_WAIT_S", 0.3):
        hw = m.hardware
        assert hw.kraken_set_pump(40) and hw.motherboard_set(CPU_HEADER, 80)
        threading.Thread(target=hw.pump_io(stuck.wait), args=(5,), daemon=True).start()  # holds the pump
        device_worker.later(stuck.wait, 5)  # and the device worker
        try:
            with _page(m, {"cpu": 95.0, "gpu": 50.0}, workers=True) as t:
                started = time.monotonic()
                t.checks(5)
                took = time.monotonic() - started
        finally:
            stuck.set()
        assert took < 3 and hw.held() == {"pump": 100, CPU_HEADER: 100}


@pytest.mark.parametrize("hangs", ["helper", "driver"])
def test_a_fan_whose_hand_back_hangs_keeps_neither_the_others_nor_its_place_for_the_next_try(tmp_path, hangs):
    """The card's hand-back hangs: its root helper, which the app cannot kill once it runs as root
    (subprocess.run then waits for it without limit), or the driver call in the app itself. The
    card stood before the board headers, so they were not handed back either, not even by the
    service afterwards (F34, N1). Now each fan's hand-back is bounded on its own, the
    card goes last, and the card stays on file for the next try."""
    stuck = threading.Event()
    with _machine(tmp_path) as m, patch.object(m.hardware, "HELPER_S", 0.3, create=True), \
            patch.object(m.hardware, "FAN_BACK_S", 1.5, create=True):
        hw = m.hardware
        _take_the_fans(hw)
        m.asked.clear()

        def hang(*args):
            stuck.wait(8)
            raise Exception("Insufficient Permissions")  # then on through the helper, which is refused below

        if hangs == "helper":
            m.pkexec = lambda helper, args: helper not in ("gpu_fan_set.sh", "release_fans.sh") or stuck.wait(8) and False
        else:
            m.pkexec = lambda helper, args: helper not in ("gpu_fan_set.sh", "release_fans.sh")
            m.nvml.nvmlDeviceSetDefaultFanSpeed_v2.side_effect = hang
        started = time.monotonic()
        try:
            left = hw.hand_back()
            took = time.monotonic() - started
        finally:
            stuck.set()
            for worker in threading.enumerate():  # what was left to end by itself ends here, on this stand-in
                if worker.name.startswith("bounded"):
                    worker.join(5)
        # the card stays held; a helper left running as root is not settled either, for the rest of
        # this process (N1, 2026-12-25): the card's own, and in the first case the release-only helper too
        assert took < 5 and set(m.on_file()) == {"gpu"}
        assert left == ["gpu"] + (["the release-only helper"] if hangs == "helper" else []) and "gpu" in hw.unresolved()
        assert _board_modes(m) == dict.fromkeys(BOARD, "2")
        assert (m.mode("kraken2023elite", 1), m.mode("kraken2023elite", 2)) == ("0", "0")
        helpers = [call[0] for call in m.asked]
        assert "gpu_fan_set.sh" not in helpers or helpers.index("gpu_fan_set.sh") > max(
            i for i, name in enumerate(helpers) if name == "mb_hwmon_set.sh")  # the card after the board headers
        # the next start (a new process, nothing unresolved) takes it up again and hands it back
        m.nvml.nvmlDeviceSetDefaultFanSpeed_v2.side_effect = Exception("Insufficient Permissions")
        m.pkexec = "run"
        hw._held.clear()
        hw._unresolved.clear()
        assert hw.left_behind() and hw.hand_back() == [] and m.card()[-1] == "auto" and not m.held_file.exists()


def test_a_fan_write_that_lands_after_the_hand_back_is_handed_back_too(tmp_path):
    """A fan write still under way as the app quit (its wait is bounded now) can land after the
    hand-back took that fan off the list: the app has set it, so it is on the list again, and the
    exit hands it back once more."""
    from hardware_hub import main_window
    with _machine(tmp_path) as m, _main_runs_here():
        hw = m.hardware
        hw._release(CPU_HEADER)
        hw._note(CPU_HEADER, 50)  # a write that went through for a fan no longer on the list
        assert hw.held() == {CPU_HEADER: 50} and m.on_file() == {CPU_HEADER: 50}
        assert hw.hand_back() == []

        def late_write():  # lands while the display closes, after the hand-back
            assert hw.motherboard_set(CPU_HEADER, 80) is True

        with _the_app_without_its_window(main_window, lambda: _take_the_fans(hw) and None, close_display=late_write) as app:
            assert main_window.main() == 0
        assert hw.held() == {} and not m.held_file.exists() and m.mode("it8689_900a090a", 1) == "2"
        app.lock.unlock.assert_called_once()


# ---------------------------------------------------------------------------
# N2: per fan, what the fail-safe did; one it could not reach stays under watch
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("release", ["refused", "runs"])
def test_a_fan_the_fail_safe_cannot_reach_is_never_covered_by_the_notice_and_stays_under_watch(tmp_path, release):
    """The cooler drops off USB while the pump is held at 40 and the processor is hot. The setters
    returned before they touched the pump's entry, so it stayed listed at 40: the notice then spoke
    for the board header that did go to full speed ("fans at full speed", or "fans handed back"
    once the release-only helper had run) as if for all, and once the processor cooled down nothing
    tried the pump again (N2)."""
    from hardware_hub import fans_tab
    temps = {"cpu": 95.0, "gpu": 50.0}
    with _machine(tmp_path) as m, _page(m, temps) as t:
        hw = m.hardware
        assert hw.kraken_set_pump(40) and hw.motherboard_set(CPU_HEADER, 80)
        cooler = _cooler_gone(m, tmp_path)
        if release == "refused":
            m.pkexec = lambda helper, args: helper != "release_fans.sh"
        t.checks(5)
        assert hw.held().get("pump", "back") is None and t.page.unverified == {"pump"}  # the cooling alert
        assert t.said[-1] == "⚠ CPU too hot · cooling unverified"
        assert t.chips()["pump"] == fans_tab.FAILED
        assert t.chips()[CPU_HEADER] == (fans_tab.FULL_SPEED if release == "refused" else fans_tab.HANDED_BACK)
        # the processor cools down; the pump is tried again all the same, and once the cooler is back it is reached
        temps["cpu"] = 50.0
        _cooler_back(m, tmp_path, cooler)
        t.checks(5)
        assert hw.held()["pump"] == 100 and m.duty("kraken2023elite", 1) == 255 and t.page.unverified == set()
        assert t.said[-1] == "⚠ CPU too hot · " + ("fans at full speed" if release == "refused" else "fans at full speed or handed back")


# ---------------------------------------------------------------------------
# N3 / F32: no manual mode without a safe speed, and a hand-back counts once the chip confirms it
# ---------------------------------------------------------------------------
def _helper_here(folder, name):
    """A root helper as shipped, run on the stand-in folder `folder` (test_safety._run_helper's swap)."""
    from test_safety import ROOT
    text = (ROOT / "app" / "hardware_hub" / name).read_text()
    swapped = text.replace("^/sys/class/hwmon/", f"^{folder}/")
    assert swapped.count(str(folder)) == 1
    (folder / name).write_text(swapped)
    return folder / name


def test_the_pump_takes_manual_mode_only_with_its_speed_in_the_same_call(tmp_path):
    """The pump's helper took a manual mode on its own, which starts with whatever duty the driver
    stored last; nothing showed it was not below the limit (N3). Now the app sends the duty
    along and the helper writes it first (the helper's own limits: test_safety)."""
    with _machine(tmp_path) as m:
        assert m.hardware.kraken_set_pump(40) and m.hardware.kraken_set_fan(30)
        assert m.asked == [("kraken_hwmon_set.sh", "pwm1", "102"), ("kraken_hwmon_set.sh", "pwm1_enable", "1", "102"),
                           ("kraken_hwmon_set.sh", "pwm2", "76"), ("kraken_hwmon_set.sh", "pwm2_enable", "1", "76")]
        assert (m.duty("kraken2023elite", 1), m.mode("kraken2023elite", 1)) == (102, "1")
        # with the pump's helper of before (as installed on a machine set up before these) a
        # start at full speed goes as it did: that helper does not know the duty argument and refuses it
        (tmp_path / "libexec" / "kraken_hwmon_set.sh").write_text('#!/bin/bash\n(( $# == 2 )) || exit 2\nprintf "%s" "$2" > "$1"\n')
        m.asked.clear()
        assert m.hardware.kraken_set_pump(100) and m.hardware.held()["pump"] == 100
        assert m.asked[1:] == [("kraken_hwmon_set.sh", "pwm1_enable", "1", "255"), ("kraken_hwmon_set.sh", "pwm1_enable", "1")]


def test_the_board_helper_goes_through_full_speed_before_manual_mode(tmp_path):
    """Manual mode first and the lift second: stopped in between, the header stayed at the speed
    the BIOS had just given it (F32). Mode 0 now comes first; what the chip's mode node is
    sent, in order, is the helper's own output here."""
    from test_safety import _fake_hwmon
    import subprocess
    cpu = _fake_hwmon(tmp_path, duty=40)["it8689_900a090a"]
    (cpu / "pwm1_enable").unlink()
    (cpu / "pwm1_enable").symlink_to("/proc/self/fd/1")
    run = subprocess.run(["bash", str(_helper_here(tmp_path, "mb_hwmon_set.sh")), str(cpu / "pwm1_enable"), "1"],
                         capture_output=True, text=True, timeout=20)
    assert (run.returncode, run.stdout) == (0, "01") and (cpu / "pwm1").read_text() == "178"  # and lifted to the limit


def test_the_board_helper_cannot_be_stopped_half_way(tmp_path):
    """Whoever starts the helper could stop it from its own terminal between its steps (F32)."""
    import os
    import subprocess
    from test_safety import _fake_hwmon
    cpu = _fake_hwmon(tmp_path)["it8689_900a090a"]
    (cpu / "pwm1").unlink()
    os.mkfifo(cpu / "pwm1")  # the helper waits here, after manual mode, to read the duty it then has
    helper = subprocess.Popen(["bash", str(_helper_here(tmp_path, "mb_hwmon_set.sh")), str(cpu / "pwm1_enable"), "1"],
                              start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 5
        while (cpu / "pwm1_enable").read_text() != "1" and time.monotonic() < deadline:
            time.sleep(0.01)
        time.sleep(0.2)
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT, signal.SIGTSTP):
            os.killpg(helper.pid, sig)  # what a terminal or its caller can send it
        time.sleep(0.2)
        try:
            duty = os.open(cpu / "pwm1", os.O_WRONLY | os.O_NONBLOCK)  # fails at once if nobody reads any more
        except OSError:
            pytest.fail("the helper was stopped half-way")
        os.write(duty, b"200\n")
        os.close(duty)
        assert helper.wait(5) == 0
    finally:
        if helper.poll() is None:
            helper.kill()


def test_a_hand_back_or_rollback_the_chip_does_not_confirm_leaves_the_fan_unverified(tmp_path):
    """The write going through was taken for the fan being back on its own control (N3)."""
    with _machine(tmp_path) as m:
        hw, real_read = m.hardware, m.hardware._read
        board, cooler = m.chips["it8689_900a090a"], m.chips["kraken2023elite"]
        assert hw.motherboard_set(CPU_HEADER, 80) and hw.kraken_set_pump(40)
        # the writes go through, but the chips go on saying a fixed speed (the firmware took them back, say)
        stays = {str(board / "pwm1_enable"): b"1", str(cooler / "pwm1_enable"): b"1"}
        with patch.object(hw, "_read", lambda path: stays.get(str(path)) or real_read(path)):
            assert not hw.motherboard_set(CPU_HEADER, None) and not hw.kraken_set_auto()
            assert hw.held() == {CPU_HEADER: None, "pump": None}
            # inside a fixed speed: the speed refused, the BIOS curve written, the chip not saying so
            m.pkexec = lambda helper, args: not args[0].endswith("/pwm1")
            assert not hw.motherboard_set(CPU_HEADER, 90) and hw.held()[CPU_HEADER] is None
        # where the chips do say so, the same calls hand back
        m.pkexec = "run"
        assert hw.motherboard_set(CPU_HEADER, None) and hw.kraken_set_auto() and hw.held() == {}


# ---------------------------------------------------------------------------
# N5: every pump display writer respects the quarantine, and the window says so
# ---------------------------------------------------------------------------
@contextmanager
def _pump_in_quarantine():
    """A call on the app's connection to the pump timed out and still runs (kraken_ring._still_running)."""
    from hardware_hub import kraken_ring
    stuck = threading.Event()
    work = threading.Thread(target=stuck.wait, args=(10,), daemon=True)
    work.start()
    try:
        with patch.dict(kraken_ring._still_running, {object(): work}):
            yield
    finally:
        stuck.set()
        work.join(5)


def test_no_display_writer_opens_a_connection_beside_a_call_that_has_not_ended(tmp_path):
    """The native liquidctl paths checked only that the picture stream had stopped, so they opened a
    second connection to the pump while a timed-out call still ran on the first (N5)."""
    from hardware_hub import kraken_lighting as lighting
    started = []

    def run(command, *args, **kwargs):
        started.append(command)
        return SimpleNamespace(returncode=0, stdout="[80, 0]", stderr="")

    with patch.object(lighting, "liquidctl_path", lambda: "liquidctl"), patch.object(lighting, "_cam_stream", lambda: None), \
            patch("hardware_hub.kraken_ring_integration.stop_cam_stream", lambda: True), \
            patch.object(lighting.subprocess, "run", run), patch.object(lighting, "time", SimpleNamespace(sleep=lambda s: None,
                                                                                                         monotonic=time.monotonic)):
        writers = (lambda: lighting.kraken_set_screen("blank"), lambda: lighting.kraken_reset_lcd_buckets("static", "x.png"),
                   lambda: lighting.kraken_set_brightness(50), lambda: lighting.kraken_set_orientation(90),
                   lambda: lighting.kraken_apply_display_base({"nzxt_display": {"brightness": 80, "orientation": 0}})[0])
        with _pump_in_quarantine():
            assert [writer() for writer in writers] == [False] * 5 and started == []
        assert lighting.kraken_set_brightness(50) and started  # out of quarantine they go out as before


def test_the_display_page_says_when_the_pump_display_is_held_back():
    """A refused write showed as an ordinary failed push; nothing said why, or for how long."""
    from hardware_hub import nzxt_display_tab as display
    shown = []
    page = SimpleNamespace(_lcd_base_failures=0, _frame_running=False,
                           push_status=SimpleNamespace(set=lambda text, kind, tooltip="": shown.append((text, kind, tooltip))),
                           push_status_changed=SimpleNamespace(emit=lambda *said: None))
    with _pump_in_quarantine():
        display.NzxtDisplayTab._set_push_status(page, "LCD push failed · preview only", "statusErr")
        display.NzxtDisplayTab._set_push_status(page, "USB transfer queued · glass unverified", "statusWarn")
    display.NzxtDisplayTab._set_push_status(page, "LCD push failed · preview only", "statusErr")
    assert shown[0][:2] == ("Pump display held back", "statusErr") and "has not ended" in shown[0][2]
    assert shown[1][0] == "USB transfer queued · glass unverified" and shown[2][0] == "LCD push failed · preview only"


# ---------------------------------------------------------------------------
# X2: the instance lock goes only with the process while a pump call may still be under way
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("left", ["a display job", "a call in quarantine", "a device call", "nothing"])
def test_the_instance_stays_locked_while_a_pump_call_may_still_be_under_way(tmp_path, left):
    """The display's close is bounded and could come back with one of its USB jobs still running;
    main() gave up the instance lock all the same, so a second launch could take the pump beside it
    (X2). Now the lock goes only with the process, which then ends at once (os._exit)."""
    from contextlib import ExitStack
    from hardware_hub import device_worker, main_window
    stuck = threading.Event()
    with _machine(tmp_path) as m, _main_runs_here(), ExitStack() as during:
        def session():
            _take_the_fans(m.hardware)
            if left == "a call in quarantine":
                during.enter_context(_pump_in_quarantine())
            elif left == "a device call":
                device_worker.later(stuck.wait, 5)

        try:
            with _the_app_without_its_window(main_window, session, close_display=lambda: left != "a display job") as app:
                assert main_window.main() == 0
        finally:
            stuck.set()
        assert m.hardware.held() == {} and _board_modes(m) == dict.fromkeys(BOARD, "2")  # the cooling back, as ever
        app.server.close.assert_called_once()
        if left == "nothing":
            app.lock.unlock.assert_called_once()
            app.end_now.assert_not_called()
        else:
            app.lock.unlock.assert_not_called()
            app.end_now.assert_called_once_with(0)


# ---------------------------------------------------------------------------
# F33, F18: the release-only helper runs no file a user put beside a link to it; no sudo before set-up
# ---------------------------------------------------------------------------
def test_the_release_helper_runs_the_cards_helper_from_root_s_folder_only(tmp_path):
    """It ran the card's helper found beside its own name. Started with sudo through a link in a
    user's folder, root would have run a file from that folder (F33)."""
    import subprocess
    with _machine(tmp_path) as m:
        user = tmp_path / "user"
        user.mkdir()
        (user / "release_fans.sh").symlink_to(tmp_path / "libexec" / "release_fans.sh")
        (user / "gpu_fan_set.sh").write_text(f'#!/bin/bash\necho planted >> "{tmp_path}/planted.log"\n')
        (user / "gpu_fan_set.sh").chmod(0o755)
        run = subprocess.run(["bash", str(user / "release_fans.sh")], capture_output=True, text=True, timeout=20)
        assert not (tmp_path / "planted.log").exists()
        assert run.returncode == 0 and run.stdout.split()[-1] == "card" and m.card() == ["auto"]  # root's own helper


def test_the_installer_does_not_tell_anyone_to_run_the_set_up_with_sudo():
    """install_local.sh said "sudo .../setup_permissions.sh"; with sudo in front that script writes
    into the home folder as root. It asks for root itself where it needs it (F18)."""
    import re
    from test_safety import ROOT
    assert not re.search(r"sudo\s+\S*setup_permissions\.sh", (ROOT / "install_local.sh").read_text())


# ---------------------------------------------------------------------------
# F10: the pump display runs only on the firmware it was proven on
# ---------------------------------------------------------------------------
def _usb(folder, firmware="0201", pump=True):
    """A stand-in /sys/bus/usb/devices with the pump (1e71:300c) and its USB release number."""
    from hardware_hub import kraken_lighting
    node = folder / "usb" / "1-12.2"
    node.mkdir(parents=True)
    (node / "idVendor").write_text("1e71\n")
    (node / "idProduct").write_text("300c\n" if pump else "2021\n")
    if firmware is not None:
        (node / "bcdDevice").write_text(firmware + "\n")
    return patch.object(kraken_lighting, "USB_DEVICES", str(folder / "usb"))


@pytest.mark.parametrize("firmware, said", [("0201", None), ("0202", "firmware 2.02"), ("0110", "firmware 1.10"),
                                            (None, "could not be read"), ("", "could not be read")])
def test_the_firmware_check_reads_the_pumps_own_release_number(tmp_path, firmware, said):
    """Any 2.x or later was taken, and an unreadable version too (F10)."""
    from hardware_hub import kraken_lighting
    with _usb(tmp_path, firmware):
        refusal = kraken_lighting.lcd_refusal()
    assert refusal is None if said is None else said in refusal and "Fans and lights work as usual" in refusal


def test_no_pump_on_usb_is_no_refusal_and_another_device_is_not_the_pump(tmp_path):
    from hardware_hub import kraken_lighting
    with _usb(tmp_path, "0999", pump=False):
        assert kraken_lighting.lcd_refusal() is None


def test_on_unproven_firmware_the_display_stays_off_and_says_why_and_fans_and_lights_go_on(tmp_path):
    """Nothing is opened for the display, no writer sends, the page says why; the lights still go out."""
    from hardware_hub import kraken_lighting as lighting, kraken_ring_integration as integration
    from hardware_hub import nzxt_display_tab as display
    started, opened, shown = [], [], []

    def run(command, *args, **kwargs):
        started.append(command)
        return SimpleNamespace(returncode=0, stdout="[80, 0]", stderr="")

    page = SimpleNamespace(_lcd_base_failures=0, _frame_running=False,
                           push_status=SimpleNamespace(set=lambda text, kind, tooltip="": shown.append((text, kind, tooltip))),
                           push_status_changed=SimpleNamespace(emit=lambda *said: None))
    with _usb(tmp_path, "0300"), patch.object(lighting, "liquidctl_path", lambda: "liquidctl"), \
            patch.object(lighting, "_cam_stream", lambda: None), patch.object(integration, "stop_cam_stream", lambda: True), \
            patch.object(lighting.subprocess, "run", run), \
            patch.object(integration.KrakenRing, "connect", lambda ring: opened.append(ring) or True):
        assert integration.initialize_kraken_ring() is False and opened == []
        writers = (lambda: lighting.kraken_set_screen("blank"), lambda: lighting.kraken_reset_lcd_buckets("static", "x.png"),
                   lambda: lighting.kraken_set_brightness(50), lambda: lighting.kraken_set_orientation(90),
                   lambda: lighting.kraken_apply_display_base({"nzxt_display": {"brightness": 80, "orientation": 0}})[0])
        assert [writer() for writer in writers] == [False] * 5 and started == []
        assert lighting.kraken_set_ring_color("ff0000") and len(started) == 1  # the lights are not asked
        display.NzxtDisplayTab._set_push_status(page, "Preview only · not sent to LCD", "statusWarn")
        display.NzxtDisplayTab._set_push_status(page, "LCD push failed · preview only", "statusErr")
    assert [text for text, kind, tip in shown] == [display.LCD_OFF] * 2 and "firmware 3.00" in shown[0][2]
    assert "NZXT" not in display.LCD_OFF + shown[0][2]


# ---------------------------------------------------------------------------
# F12: the installer fills in the user and the folder; uninstall.sh takes away all it put in place
# ---------------------------------------------------------------------------
TEMPLATES = ("polkit/90-hardware-hub.rules", "polkit/91-hardware-hub-release.rules", "app/hardware-hub.service",
             "app/hardware-hub.desktop")


def _fill(text, user, folder):
    return text.replace("@USER@", user).replace("@DIR@", folder)


def test_the_templates_name_whoever_installs():
    """The service, the launcher and both rules named the developer and the developer's folder (F12):
    now each names whoever installs."""
    from test_safety import ROOT
    for name in TEMPLATES:
        text = (ROOT / name).read_text()
        assert "/home/" not in text and ("@USER@" in text or "@DIR@" in text)  # nobody's name or folder as shipped
        theirs = _fill(text, "alice", "/opt/hardware-hub")
        assert "alice" in theirs or "/opt/hardware-hub/run.sh" in theirs
    rule = (ROOT / "polkit/90-hardware-hub.rules").read_text()
    assert 'subject.user == "@USER@" && subject.active && subject.local' in rule  # the seat only, as before


def _installer_here(tmp_path, folder="hh"):
    """The installer scripts and what they install, in a folder of their own, with sudo, systemctl,
    udevadm and the hand-back standing in: they note what they are asked and change nothing outside
    the test's folder. Returns (folder, environment, the stand-ins' notes, the files sudo was given)."""
    import shutil
    from test_safety import ROOT
    hh, bin_, notes, given = tmp_path / folder, tmp_path / "bin", tmp_path / "notes", tmp_path / "given"
    for path in (hh, bin_, notes, given, tmp_path / "home"):
        path.mkdir(parents=True, exist_ok=True)
    for name in ("setup_permissions.sh", "uninstall.sh", "install_udev.sh"):
        shutil.copy2(ROOT / name, hh / name)
    shutil.copytree(ROOT / "app", hh / "app", ignore=shutil.ignore_patterns("__pycache__", "*.png", "*.otf", "*.ttf",
                                                                             "*.gif", "*.lottie"))
    shutil.copytree(ROOT / "polkit", hh / "polkit")
    (hh / "run.sh").write_text(f'#!/bin/bash\necho "run.sh $*" >> "{notes}/run.log"\n')
    python = hh / ".venv" / "bin" / "python"  # as install_local.sh leaves it: the hand-back needs the app's Python (F40)
    python.parent.mkdir(parents=True)
    python.write_text("#!/bin/bash\n")
    python.chmod(0o755)
    stub = {"sudo": f'''#!/bin/bash
printf '%s\\n' "$*" >> "{notes}/sudo.log"
args=("$@")
if [ "$1" = install ] && [ -f "${{args[-2]}}" ]; then cp "${{args[-2]}}" "{given}/${{args[-1]##*/}}"; fi
exit 0''', "systemctl": f'''#!/bin/bash
echo "systemctl $*" >> "{notes}/user.log"
# is-active: as systemd answers it, from the file "active" in the notes (no file: the service is not running)
if [[ " $* " == *" is-active "* ]]; then [ -e "{notes}/active" ]; exit; fi''', "udevadm": "#!/bin/bash\nexit 0",
            "pgrep": "#!/bin/bash\nexit 1", "update-desktop-database": "#!/bin/bash\nexit 0",
            "gtk-update-icon-cache": "#!/bin/bash\nexit 0",
            # The scripts take the home folder from the user database, not from $HOME: this one gives
            # the test's own (the sandbox can write to the real one: 2026-12-24 a run without it did).
            "getent": f'''#!/bin/bash
if [ "$1" = passwd ]; then echo "$2:x:$(/usr/bin/id -u):$(/usr/bin/id -g)::{tmp_path / "home"}:/bin/bash"; exit 0; fi
exec /usr/bin/getent "$@"'''}
    for name, text in stub.items():
        (bin_ / name).write_text(text + "\n")
        (bin_ / name).chmod(0o755)
    for path in (hh / "run.sh", hh / "setup_permissions.sh", hh / "uninstall.sh", hh / "install_udev.sh"):
        path.chmod(0o755)
    env = {"PATH": f"{bin_}:/usr/bin:/bin", "HOME": str(tmp_path / "home"), "LANG": "C"}
    # Before any script runs: the home folder, sudo and systemctl they will meet are the test's own.
    import subprocess
    seen = subprocess.run(["bash", "-c", 'getent passwd "$(id -un)" | cut -d: -f6; command -v sudo systemctl'],
                          env=env, capture_output=True, text=True, timeout=10).stdout.split()
    assert seen == [str(tmp_path / "home"), str(bin_ / "sudo"), str(bin_ / "systemctl")], seen
    return hh, env, notes, given


def _sudo_said(notes):
    log = notes / "sudo.log"
    return log.read_text().splitlines() if log.exists() else []


def test_the_installer_fills_in_this_user_and_folder_and_the_uninstaller_takes_all_of_it_away(tmp_path):
    import getpass
    import subprocess
    hh, env, notes, given = _installer_here(tmp_path)
    user, home = getpass.getuser(), tmp_path / "home"
    for script in ("install_udev.sh", "setup_permissions.sh"):
        run = subprocess.run(["bash", str(hh / script)], env=env, capture_output=True, text=True, timeout=60)
        assert run.returncode == 0, run.stderr
    # root's files: the rules name this user, and nothing of the developer's is in any file it was given
    assert f'subject.user == "{user}"' in (given / "90-hardware-hub.rules").read_text()
    assert f'subject.user == "{user}"' in (given / "91-hardware-hub-release.rules").read_text()
    assert "@USER@" not in "".join(path.read_text() for path in given.iterdir())
    # the pump's udev rules: its HID node and its USB device node, for the group kraken
    assert "300c" in (given / "99-hardware-hub-kraken.rules").read_text()
    # this user's files: the unit and the launcher name this folder
    unit = (home / ".config/systemd/user/hardware-hub.service").read_text()
    assert f"ExecStart={hh}/run.sh\n" in unit and f"ExecStopPost={hh}/run.sh --hand-back\n" in unit
    assert f"Exec={hh}/run.sh\n" in (home / ".local/share/applications/hardware-hub.desktop").read_text()
    installed = {line.split()[-1] for line in _sudo_said(notes) if line.startswith("install ") and " -d " not in line}
    (home / ".local/share/icons/hicolor/scalable/apps").mkdir(parents=True)
    (home / ".local/share/icons/hicolor/scalable/apps/hardware-hub.svg").write_text("<svg/>")  # install_local.sh's
    (notes / "sudo.log").unlink()
    run = subprocess.run(["bash", str(hh / "uninstall.sh")], env=env, capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stderr
    removed = {word for line in _sudo_said(notes) if line.startswith("rm -f ") for word in line.split()[2:]}
    assert installed and installed <= removed  # every file root was given is taken away again
    assert [path for path in home.rglob("*") if path.is_file()] == []  # and every file of this user's
    assert (notes / "run.log").read_text() == "run.sh --hand-back\n"  # the fans are handed back first
    assert "systemctl --user disable --now hardware-hub.service" in (notes / "user.log").read_text()


@pytest.mark.parametrize("script", ["setup_permissions.sh", "uninstall.sh"])
def test_neither_script_runs_as_root(tmp_path, script):
    """With sudo in front the set-up wrote into the home folder as root (F18)."""
    import subprocess
    hh, env, notes, given = _installer_here(tmp_path)
    fake_id = tmp_path / "bin" / "id"
    fake_id.write_text('#!/bin/bash\n[ "$1" = -u ] && { echo 0; exit 0; }\nexec /usr/bin/id "$@"\n')
    fake_id.chmod(0o755)
    run = subprocess.run(["bash", str(hh / script)], env=env, capture_output=True, text=True, timeout=60)
    assert run.returncode == 1 and "not as root" in run.stderr and _sudo_said(notes) == []


def test_the_installer_refuses_a_folder_whose_path_could_change_what_its_files_say(tmp_path):
    import subprocess
    hh, env, notes, given = _installer_here(tmp_path, folder='hardware hub"')
    run = subprocess.run(["bash", str(hh / "setup_permissions.sh")], env=env, capture_output=True, text=True, timeout=60)
    assert run.returncode == 1 and "no spaces" in run.stderr and _sudo_said(notes) == []


# ---------------------------------------------------------------------------
# F23: the picture library at 13.0.0 or later, and a user's file read only as one of four types
# ---------------------------------------------------------------------------
def test_the_picture_library_is_pinned_at_13_or_later_with_hashes():
    """Pillow 12.3.0 had 43 advisories that 13.0.0 fixes (F23)."""
    import re
    from test_safety import ROOT
    text = (ROOT / "requirements.txt").read_text()
    version = re.search(r"^pillow==(\d+)\.(\d+)\.(\d+) \\$", text, re.M)
    assert version and tuple(map(int, version.groups())) >= (13, 0, 0)
    block = text[version.start():].split("\n# ")[0]
    assert len(re.findall(r"--hash=sha256:[0-9a-f]{64}", block)) >= 20  # a hash for every Linux file PyPI has


@pytest.mark.parametrize("kind", ["PNG", "JPEG", "BMP", "GIF", "TIFF", "WEBP", "ICO"])
def test_a_users_picture_is_read_only_as_png_jpeg_bmp_or_gif_whatever_it_is_called(tmp_path, kind):
    """The loader read any type Pillow knows, whatever the file was called: a prepared picture of
    another type, named .png, reached a decoder the app never meant to use (F23)."""
    from PIL import Image, UnidentifiedImageError, features
    from hardware_hub import lcd_render
    if kind == "WEBP" and not features.check("webp"):
        pytest.skip("this Pillow has no WebP")
    picture = tmp_path / "face.png"  # the name says PNG, whatever it is
    Image.new("RGB", (64, 64), (200, 40, 40)).save(picture, format=kind)
    with patch.object(lcd_render, "DEV_SHM", tmp_path / "shm"):
        if kind in ("PNG", "JPEG", "BMP", "GIF"):
            assert Path(lcd_render.prepare_static_image(str(picture), "test")).is_file()
        else:
            with pytest.raises(UnidentifiedImageError):
                lcd_render.prepare_static_image(str(picture), "test")


# ---------------------------------------------------------------------------
# licence review items 2 to 6: no vendor fonts or media, the user's own first, no AGPL code, own layouts
# ---------------------------------------------------------------------------
def test_no_font_or_vendor_media_file_is_in_the_repository():
    import subprocess
    from test_safety import ROOT
    # The app's tree (the working repository also keeps old evidence; it is never published)
    files = subprocess.run(["git", "-C", str(ROOT), "ls-files", "app"], capture_output=True, text=True,
                           check=True).stdout.split()
    assert len(files) > 20
    assert [name for name in files if name.lower().endswith((".otf", ".ttf", ".woff", ".woff2", ".lottie"))
            or "/fonts/" in name or "/assets/" in name] == []


def test_the_glass_uses_the_users_own_fonts_first_then_free_ones_then_pillows(tmp_path):
    from PIL import ImageFont
    from hardware_hub import lcd_render
    free = [path for path in lcd_render.FREE_FONTS[True] if Path(path).is_file()]
    if not free:
        pytest.skip("no free font of the list on this machine")
    fonts = tmp_path / "fonts"
    fonts.mkdir()
    with patch.object(lcd_render, "LOCAL_FONTS", fonts):
        assert str(lcd_render._load_font(40).path) == free[0]  # nothing of the user's: a free one
        (fonts / "bold.ttf").write_bytes(Path(free[-1]).read_bytes())  # the user's own
        assert str(lcd_render._load_font(40).path) == str(fonts / "bold.ttf")
        assert str(lcd_render._load_font(40, bold=False).path) != str(fonts / "bold.ttf")
        with patch.dict(lcd_render.FREE_FONTS, {False: ()}):
            assert isinstance(lcd_render._load_font(40, bold=False), (ImageFont.FreeTypeFont, ImageFont.ImageFont))


def test_an_animation_face_uses_the_users_background_else_the_gif_they_picked(tmp_path):
    from PIL import Image
    from hardware_hub import lcd_render
    face = tmp_path / "face.png"
    Image.new("RGB", (640, 640), (0, 0, 0)).save(face)
    picked = tmp_path / "picked.gif"
    Image.new("RGB", (320, 200), (0, 0, 200)).save(picked)  # any size: it is fitted to the face
    with patch.object(lcd_render, "DEV_SHM", tmp_path / "shm"), patch.object(lcd_render, "LOCAL_MEDIA", tmp_path / "media"):
        with pytest.raises(ValueError, match="Choose a GIF"):
            lcd_render.render_gif_overlay(face, 0)  # none ships with the app
        with Image.open(lcd_render.render_gif_overlay(face, 0, picked)) as frame:
            assert frame.getpixel((320, 320))[2] > 150 and frame.size == (640, 640)  # the picked one, fitted
        (tmp_path / "media").mkdir()
        Image.new("RGB", (640, 640), (200, 0, 0)).save(tmp_path / "media" / "background.gif")
        with Image.open(lcd_render.render_gif_overlay(face, 0, picked)) as frame:
            assert frame.getpixel((320, 320))[0] > 150  # the user's own background first
        tiff = tmp_path / "picked.tif"
        Image.new("RGB", (64, 64)).save(tiff, format="TIFF")
        (tmp_path / "media" / "background.gif").unlink()
        with pytest.raises(Exception):
            lcd_render.render_gif_overlay(face, 0, tiff)  # read as one of the four types only


def test_the_openkraken_port_carries_its_notice():
    from test_safety import ROOT
    head = (ROOT / "app/hardware_hub/kraken_ring.py").read_text()[:2000]
    assert "Copyright (c) 2026 David Boulay" in head and "Permission is hereby granted, free of charge" in head
    assert "THE SOFTWARE IS PROVIDED \"AS IS\"" in head




# ---------------------------------------------------------------------------
# Licence and README (brief item 12)
# ---------------------------------------------------------------------------
def test_the_licence_is_the_gpl_3_verbatim_and_every_source_file_says_so():
    import hashlib
    import subprocess
    from test_safety import ROOT
    assert hashlib.sha256((ROOT / "LICENSE").read_bytes()).hexdigest() == \
        "3972dc9744f6499f0f9b2dbf76696f2ae7ad8af9b23dde66d6af86c9dfb36986"  # gnu.org's gpl-3.0.txt
    sources = [ROOT / name for name in subprocess.run(["git", "-C", str(ROOT), "ls-files", "app", "tests"],
                                                      capture_output=True, text=True, check=True).stdout.split()
               if name.endswith((".py", ".sh")) and not name.endswith(("camera_verify.py", "test_design.py",
                                                                        "test_kraken_ring.py"))
               and "/test_phase" not in name]
    sources += [ROOT / name for name in ("run.sh", "install_local.sh", "install_udev.sh", "setup_permissions.sh", "uninstall.sh")]
    missing = [path.name for path in sources if "SPDX-License-Identifier: GPL-3.0-or-later" not in "".join(
        path.read_text().splitlines(True)[:3])]
    assert len(sources) > 30 and missing == []


def test_the_notices_and_the_readme_say_what_they_must():
    from test_safety import ROOT
    notices = (ROOT / "THIRD_PARTY_NOTICES.md").read_text()
    assert "Copyright (c) 2026 David Boulay" in notices and "Permission is hereby granted, free of charge" in notices
    for name in ("liquidctl", "PySide6", "OpenRGB", "pillow", "pyusb", "nvidia-ml-py"):
        assert name in notices, name
    readme = (ROOT / "README.md").read_text()
    top = readme[:readme.index("## Known limitations")]
    assert "not** affiliated with" in top and "DISCLAIMER OF WARRANTY" in top and '"AS IS"' in top
    for point in ("16 stored images", "firmware 2.01", "Intel CPUs only", "ExecStopPost", "05e3:0608",
                  "not bound by these limits", "release-only helper",
                  "a speed of zero included", "do not rely on Hardware Hub for a pump on those headers"):  # F31, F38
        assert point in top, point
    assert "./uninstall.sh" in readme and "~/.config/hardware-hub/fonts/" in readme
    assert "it removes nothing and says so" in readme  # F39: the uninstaller stops while a fan may still be held
