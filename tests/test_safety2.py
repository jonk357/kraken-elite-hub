# SPDX-License-Identifier: GPL-3.0-or-later
"""Safety net corrections, 2026-12-24: the findings of the final review of 271b95fe (N1 to
N8, F24 to F28 and the way round F11).

Hermetic like tests/test_safety.py, whose stand-in machine these tests use: a folder for
/sys/class/hwmon, a stand-in for the card's NVML, the app's list of held fans in a file of its own.
On top of it the real writers of hardware.py, and a stand-in for pkexec that either refuses or runs
the root helpers as shipped on that folder. Nothing here reaches a fan, the pump, the lights or the
real config.
"""
import json
import logging
import os
import signal
import subprocess
import threading
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from test_safety import HEADERS, ROOT, _fake_machine

HELPER_DIR = ROOT / "app" / "hardware_hub"
CPU_HEADER, CASE_HEADER = "it8689_900a090a:1", "it8689_900a090a:2"


def _modes(m):
    """test_safety._modes for the stand-in of _machine, whose second board chip has three headers."""
    from test_safety import _modes as modes
    with patch.dict("test_safety.HEADERS", {"it87952_900a090a": 3}):
        return modes(m.chips)


@contextmanager
def _machine(folder, direct=False, pkexec="run"):
    """The stand-in machine of tests/test_safety.py as the developer's is set up: the fan files are root's,
    so every write is refused directly (direct=True: they are the user's) and goes through pkexec.

    The pkexec here notes each call in `asked` and then does what `m.pkexec` says, which a test may
    change as it goes: "run" runs the root helper as shipped, on the stand-in folder; "refuse" is
    polkit saying no (exit 127, nothing written); a function(helper, args) -> bool decides per call.
    """
    with _fake_machine(folder) as m, ExitStack() as mocks:
        m.asked, m.pkexec = [], pkexec
        for n in (4, 5):  # the second board chip has three fan headers on the developer's board, and the helper serves three
            for node in (f"pwm{n}", f"pwm{n}_enable", f"fan{n}_input"):
                (m.chips["it87952_900a090a"] / node).unlink()
        helpers = folder / "libexec"
        helpers.mkdir()
        card = folder / "python"  # the system Python the card's helper hands its value to
        card.write_text(f'#!/bin/bash\necho "$4" >> "{folder}/gpu.log"\n')
        card.chmod(0o755)
        (folder / "nvidia").mkdir()  # the card's driver is loaded (the release-only helper looks)
        for script in HELPER_DIR.glob("*.sh"):  # as shipped, with the names that cannot stand here swapped
            text = script.read_text().replace("/sys/class/hwmon", str(folder)).replace("/usr/bin/python ", f"{card} ")
            text = text.replace("/usr/local/libexec/hardware-hub", str(helpers))  # where the helpers are installed
            (helpers / script.name).write_text(text.replace("/sys/module/nvidia", str(folder / "nvidia")))
            (helpers / script.name).chmod(0o755)  # as setup_permissions.sh installs them

        def run(command, **kwargs):
            assert command[0] == "pkexec" and Path(command[1]).parent == helpers, command
            name, args = Path(command[1]).name, [str(arg) for arg in command[2:]]
            m.asked.append((name, *[Path(arg).name if arg.startswith(str(folder)) else arg for arg in args]))
            allowed = m.pkexec(name, args) if callable(m.pkexec) else m.pkexec == "run"
            if not allowed:
                return subprocess.CompletedProcess(command, 127, "", "Error executing command as another user: Not authorized")
            return subprocess.run(["bash", command[1], *args], capture_output=True, text=True, timeout=20)

        def refused_directly(*args, **kwargs):
            raise PermissionError("the file is root's")

        mocks.enter_context(patch.object(m.hardware, "HELPERS", str(helpers)))
        mocks.enter_context(patch.object(m.hardware, "subprocess", SimpleNamespace(run=run)))  # only hardware.py's pkexec
        if not direct:
            mocks.enter_context(patch.object(m.hardware, "_write", refused_directly))
            for call in (m.nvml.nvmlDeviceSetFanSpeed_v2, m.nvml.nvmlDeviceSetDefaultFanSpeed_v2):
                call.side_effect = Exception("Insufficient Permissions")
        m.duty = lambda chip, n: int((m.chips[chip] / f"pwm{n}").read_text())
        m.mode = lambda chip, n: (m.chips[chip] / f"pwm{n}_enable").read_text().strip()
        m.card = lambda: (folder / "gpu.log").read_text().split() if (folder / "gpu.log").exists() else []
        m.on_file = lambda: json.loads(m.held_file.read_text())["fans"] if m.held_file.exists() else {}
        yield m


@contextmanager
def _page(m, temps, workers=False):
    """The real Fans page on the stand-in machine `m`: its fan writes are the real ones. `temps` is
    what the processor and the card read (the coolant's reading is the stand-in cooler's file).
    The fan writes run right there, unless workers=True: then through the app's own worker threads."""
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication
    from hardware_hub import config, fans_tab
    app = QApplication.instance() or QApplication([])
    stand_ins = {"cpu_temp": lambda: temps["cpu"], "gpu_temp": lambda: temps["gpu"], "gpu_name": lambda: "GPU",
                 "gpu_fan_percent": lambda: 45}
    if not workers:
        stand_ins.update(cooling_waiting=lambda: False, cooling=lambda call, *args, **kwargs: call(*args, **kwargs))
    with ExitStack() as mocks:
        mocks.enter_context(patch.object(config, "FILE", m.held_file.with_name("config.json")))
        for name, stand_in in stand_ins.items():
            mocks.enter_context(patch.object(fans_tab, name, stand_in, create=True))  # create: the names before F34
        page = fans_tab.FansTab()
        for timer in page.findChildren(QTimer):
            timer.stop()
        said = []
        page.alert.connect(lambda: said.append(page.failsafe))
        try:
            yield SimpleNamespace(page=page, said=said, checks=lambda times: [page._refresh() for _ in range(times)],
                                  chips=lambda: {fan: row["status"].text() for fan, row in page._rows().items()
                                                 if row["status"].text()})
        finally:
            page.deleteLater()
            app.processEvents()


# ---------------------------------------------------------------------------
# N2 / F24: the fail-safe cannot fool itself
# ---------------------------------------------------------------------------
def test_a_speed_is_noted_only_once_its_write_went_through(tmp_path):
    """The writers put the speed asked for on the list before they wrote. A refused "100" then stood
    on the list as 100 while the fan ran on as slowly as before, and nothing watched it any more."""
    with _machine(tmp_path) as m:
        hw = m.hardware
        assert hw.kraken_set_pump(40) and hw.kraken_set_fan(30) and hw.gpu_set_fan(45) and hw.motherboard_set(CPU_HEADER, 80)
        held = {"pump": 40, "fan": 30, "gpu": 45, CPU_HEADER: 80}
        assert hw.held() == held == m.on_file()
        m.pkexec = "refuse"  # another user in front, or a logout: polkit says no to every fan write
        assert not hw.kraken_set_pump(100) and not hw.kraken_set_fan(100)
        assert not hw.gpu_set_fan(100) and not hw.motherboard_set(CPU_HEADER, 100)
        # the fans run as before, and the list does not say 100 of any of them: it says "not known"
        assert (m.duty("kraken2023elite", 1), m.duty("kraken2023elite", 2), m.duty("it8689_900a090a", 1)) == (102, 76, 204)
        assert m.card() == ["45"]
        assert hw.held() == dict.fromkeys(held)
        assert set(m.on_file()) == set(held)  # all four still on file, for the hand-back after a crash
        assert all(isinstance(percent, int) for percent in m.on_file().values())  # the build before this one reads them with int()
        m.pkexec = "run"
        assert hw.kraken_set_pump(100) and hw.gpu_set_fan(100)
        assert hw.held() == {"pump": 100, "fan": None, "gpu": 100, CPU_HEADER: None} and m.on_file()["pump"] == 100
        # A fan the app never got hold of is not on the list at all: it still stands on the BIOS curve.
        m.pkexec = "refuse"
        assert m.mode("it8689_900a090a", 2) == "2" and not hw.motherboard_set(CASE_HEADER, 100)
        assert CASE_HEADER not in hw.held() and m.mode("it8689_900a090a", 2) == "2"


def test_what_a_dead_process_noted_is_not_taken_for_the_speed_of_its_fans(tmp_path):
    with _machine(tmp_path) as m:
        assert m.hardware.gpu_set_fan(100) and m.hardware.motherboard_set(CPU_HEADER, 100)
        m.hardware._held.clear()  # the process is gone; its file says 100 and 100
        m.pkexec = "refuse"
        assert m.hardware.left_behind() and m.hardware.held() == {"gpu": None, CPU_HEADER: None}


def test_the_fail_safe_goes_on_trying_a_fan_that_refused_full_speed(tmp_path):
    """With the real writers and a pkexec that refuses (the stand-in of the old test left the list
    alone on a refusal, which the real writers did not): after one refusal the fan was listed at 100,
    so the fail-safe took it for done and never came back to it."""
    from hardware_hub import fans_tab
    temps = {"cpu": 60.0, "gpu": 60.0}
    with _machine(tmp_path) as m, _page(m, temps) as t:
        hw = m.hardware
        assert hw.kraken_set_pump(40) and hw.gpu_set_fan(45)
        t.checks(20)
        assert sorted(m.asked) == [("gpu_fan_set.sh", "45"), ("kraken_hwmon_set.sh", "pwm1", "102"),
                                   ("kraken_hwmon_set.sh", "pwm1_enable", "1", "102")] and t.said == []  # all is well: it watches, no more
        m.asked.clear()
        temps["cpu"] = 99.0
        m.pkexec = "refuse"
        t.checks(5)
        tried = list(m.asked)
        assert ("gpu_fan_set.sh", "100") in tried and ("gpu_fan_set.sh", "auto") in tried  # full speed, then hand back
        assert tried[0][:2] in (("kraken_hwmon_set.sh", "pwm1"), ("kraken_hwmon_set.sh", "pwm1_enable")) or tried[0][0] == "gpu_fan_set.sh"
        assert ("kraken_hwmon_set.sh", "pwm1_enable", "0") in tried  # the pump too: full speed refused, then the hand-back
        assert hw.held() == {"pump": None, "gpu": None}  # neither is listed at 100
        assert t.page.unverified == {"pump", "gpu"}  # the window's cooling alert stands for them
        assert t.chips() == {"pump": fans_tab.FAILED, "gpu": fans_tab.FAILED}
        assert t.said[-1] == "⚠ CPU too hot · cooling unverified"
        for again in (1, 2):  # still refused: it tries both again every FAILSAFE_CHECKS checks
            m.asked.clear()
            t.checks(4)
            assert m.asked == []
            t.checks(1)
            assert sorted(m.asked) == sorted(tried), again
            assert t.page.unverified == {"pump", "gpu"}
        # the processor has cooled down meanwhile: the two are still not known to be safe, so it does not stop
        temps["cpu"] = 50.0
        m.asked.clear()
        t.checks(5)
        assert sorted(m.asked) == sorted(tried) and t.page.unverified == {"pump", "gpu"}
        # the user's desktop is in front again: the next try gets through, and the window says so
        m.pkexec = "run"
        t.checks(5)
        assert hw.held() == {"pump": 100, "gpu": 100} and m.duty("kraken2023elite", 1) == 255 and m.card()[-1] == "100"
        assert t.page.unverified == set() and t.said[-1] == "⚠ CPU too hot · fans at full speed"
        assert t.chips() == {"pump": fans_tab.FULL_SPEED, "gpu": fans_tab.FULL_SPEED}
        m.asked.clear()
        t.checks(20)
        assert m.asked == []  # verified at full speed: nothing more to do
        # Apply is the user's word again: back to the speeds the two were held at before the first refusal
        t.page.end_failsafe()
        assert hw.held() == {"pump": 40, "gpu": 45} and t.said[-1] == ""


@pytest.mark.parametrize("allowed, notice, now, chips", [
    (lambda helper, args: True, "fans at full speed", "now runs at full speed", ("⚠ Full speed", "⚠ Full speed")),
    # no speed is taken, modes and "auto" are: both fans can only be handed back
    (lambda helper, args: args[-1] == "auto" or args[0].endswith("_enable"), "fans handed back",
     "is handed back to its own control", ("⚠ Handed back", "⚠ Handed back")),
    # the card takes full speed, the cooler can only be handed back
    (lambda helper, args: helper == "gpu_fan_set.sh" or args[0].endswith("_enable"), "fans at full speed or handed back",
     "now runs at full speed or is handed back to its own control", ("⚠ Handed back", "⚠ Full speed")),
])
def test_the_notice_says_what_the_fans_do_now_not_what_was_asked_of_them(tmp_path, allowed, notice, now, chips):
    """It said "fans at full speed" whatever had happened: also for a fan that had only been handed
    back, and for one that had taken neither."""
    temps = {"cpu": 60.0, "gpu": 99.0}
    with _machine(tmp_path) as m, _page(m, temps) as t:
        assert m.hardware.kraken_set_pump(40) and m.hardware.gpu_set_fan(45)
        m.pkexec = allowed
        t.checks(5)
        assert t.said[-1] == f"⚠ GPU too hot · {notice}" and t.page.unverified == set()
        assert now in t.page.failsafe_tip and "the GPU temperature stayed too high" in t.page.failsafe_tip
        assert t.page.failsafe_tip.endswith("Apply sets them back.")
        assert (t.chips()["pump"], t.chips()["gpu"]) == chips
        held = m.hardware.held()
        assert {fan: held.get(fan, "back") for fan in ("pump", "gpu")} == {
            fan: 100 if chip == "⚠ Full speed" else "back" for fan, chip in zip(("pump", "gpu"), chips)}


def test_a_fan_whose_write_was_refused_at_the_start_is_tried_again_without_a_hot_sensor(tmp_path):
    """The developer's start at full speed with one write refused: the fan was listed at 100 and left alone.
    Now its state is unknown: the cooling alert stands from the first check, and it is tried again."""
    temps = {"cpu": 50.0, "gpu": 50.0}
    with _machine(tmp_path) as m, _page(m, temps) as t:
        m.pkexec = lambda helper, args: helper != "gpu_fan_set.sh"  # the card's helper is refused for a moment
        assert m.hardware.kraken_set_pump(100) and not m.hardware.gpu_set_fan(100)
        assert m.hardware.held() == {"pump": 100, "gpu": None}
        t.checks(1)
        assert t.page.unverified == {"gpu"}  # the window's cooling alert is up at once (MainWindow._show_alerts)
        t.checks(3)
        assert m.asked[-1] == ("gpu_fan_set.sh", "100") and len(m.asked) == 3 and set(t.said) == {""}
        m.pkexec = "run"
        t.checks(1)  # the fifth check, ten seconds after the refusal
        assert m.hardware.held() == {"pump": 100, "gpu": 100} and m.card() == ["100"]
        assert t.page.unverified == set() and t.page.failsafe == ""  # no temperature was the cause: no notice


def _start(page, caplog, **saved):
    """The start-up apply (MainWindow._apply_startup_settings) for the Fans page `page`, whose
    config is the window's, as in the app, with `saved` in it as an Apply saved it. Returns what it
    logged about the fan preset."""
    from hardware_hub import main_window
    page.changes.applied.update({"applied_parts": ["fans"], **saved})
    window = SimpleNamespace(changes=page.changes, fans_tab=page, _set_busy=lambda busy: None,
                             _start_daemon_bg=lambda: None, _start_header_clock=lambda: None)
    caplog.clear()
    with caplog.at_level(logging.INFO), \
            patch.object(main_window, "off_ui", lambda call, *args, **kwargs: call(*args, **kwargs)), \
            patch.object(main_window, "cooling", lambda call, *args, **kwargs: call(*args, **kwargs), create=True), \
            patch.object(main_window, "waiting", lambda: False), patch.object(main_window, "kraken_available", lambda: False):
        main_window.MainWindow._apply_startup_settings(window)
    return [record.getMessage() for record in caplog.records if "fan preset" in record.getMessage()]


def test_the_start_up_apply_says_applied_only_if_every_write_went_through(tmp_path, caplog):
    """F27: it logged "Applied fan preset" whatever the writers had answered."""
    temps = {"cpu": 50.0, "gpu": 50.0}
    with _machine(tmp_path) as m, _page(m, temps) as t:
        m.pkexec = lambda helper, args: helper != "gpu_fan_set.sh"
        assert _start(t.page, caplog, last_preset="full") == ["Startup fan preset full: not applied to gpu"]
        assert t.chips() == {"gpu": "✗ Couldn't apply"} and m.hardware.held()["gpu"] is None
        assert m.hardware.held()["pump"] == 100 and m.duty("kraken2023elite", 1) == 255  # the others are set as asked
        m.pkexec = "run"  # the developer's start as it goes today
        assert _start(t.page, caplog, last_preset="full") == ["Applied fan preset: full"]
        assert set(m.hardware.held().values()) == {100} and len(m.hardware.held()) == 3 + len(m.hardware.motherboard_channels())


def test_the_cooling_alert_stands_while_a_fan_is_unverified_and_goes_once_it_is_verified(tmp_path):
    """In the whole window, with the card's real writers: the alert was raised once and stood for
    good, and nothing came back to the fan it stood for."""
    from hardware_hub import fans_tab
    from test_fixlist_1216 import whole_window
    with _machine(tmp_path) as m, whole_window() as w, patch.object(fans_tab, "gpu_set_fan", m.hardware.gpu_set_fan), \
            patch.object(fans_tab, "gpu_set_auto", m.hardware.gpu_set_auto), patch.object(fans_tab, "cpu_temp", return_value=50.0):
        window, chip = w.window, w.window.apply_status
        assert m.hardware.gpu_set_fan(45)
        m.pkexec = "refuse"
        fans_tab.gpu_temp.return_value = 99.0
        for _ in range(5):
            window.fans_tab._refresh()
        assert m.card() == ["45"] and not chip.isHidden() and chip.text() == "⚠ COOLING UNVERIFIED — check RPM/temps now"
        m.pkexec = "run"
        for _ in range(5):
            window.fans_tab._refresh()
        assert m.card() == ["45", "100"] and m.hardware.held() == {"gpu": 100}  # it came back to the fan
        assert not chip.isHidden() and chip.text() == "⚠ GPU too hot · fans at full speed"  # and says what is true now


# ---------------------------------------------------------------------------
# N3: taking manual control is guarded
# ---------------------------------------------------------------------------
def test_the_cooler_gets_its_speed_before_its_mode(tmp_path):
    """Mode 1 written first starts the channel on the speed the driver was given last (it keeps a
    speed written outside mode 1 and starts mode 1 with it), which may be lower; if the speed after
    it failed, the channel stayed there."""
    with _machine(tmp_path) as m:
        hw, cooler = m.hardware, m.chips["kraken2023elite"]
        for node in ("pwm1_enable", "pwm2_enable"):
            (cooler / node).write_text("0\n")  # the driver's full speed, as a hand-back leaves the cooler
        assert hw.kraken_set_pump(100) and hw.kraken_set_fan(30)
        assert m.asked == [("kraken_hwmon_set.sh", "pwm1", "255"), ("kraken_hwmon_set.sh", "pwm1_enable", "1", "255"),
                           ("kraken_hwmon_set.sh", "pwm2", "76"), ("kraken_hwmon_set.sh", "pwm2_enable", "1", "76")]  # the mode with its duty (N3)
        # the mode refused after the speed: the channel stays in the mode it had; the app keeps it on its list,
        # its state not known, for the driver's 0 proves nothing after a reconnect (F35)
        hw.kraken_set_auto(force=True)
        m.asked.clear()
        m.pkexec = lambda helper, args: not args[0].endswith("_enable")
        assert not hw.kraken_set_pump(40)
        assert m.mode("kraken2023elite", 1) == "0" and hw.held() == {"pump": None}
        # the speed refused: no mode is asked for at all
        m.asked.clear()
        m.pkexec = lambda helper, args: args[0].endswith("_enable")
        assert not hw.kraken_set_pump(40)
        assert m.asked == [("kraken_hwmon_set.sh", "pwm1", "102")] and m.mode("kraken2023elite", 1) == "0"


def test_a_board_header_whose_speed_is_refused_goes_back_to_the_bios_curve(tmp_path):
    """On a board header the mode must go first (it87 takes no speed on the BIOS curve). If the
    speed after it was refused, the header stayed in manual mode on the duty the chip last had."""
    with _machine(tmp_path) as m:
        hw = m.hardware
        m.pkexec = lambda helper, args: args[0].endswith("_enable")  # modes go through, speeds are refused
        (m.chips["it8689_900a090a"] / "pwm1").write_text("40\n")  # what the chip last had, below the limit
        assert not hw.motherboard_set(CPU_HEADER, 80)
        assert m.asked == [("mb_hwmon_set.sh", "pwm1_enable", "1"), ("mb_hwmon_set.sh", "pwm1", "204"),
                           ("mb_hwmon_set.sh", "pwm1_enable", "2")]
        assert m.mode("it8689_900a090a", 1) == "2" and CPU_HEADER not in hw.held() and not m.on_file()
        # and when that is refused too, the header stays held with its state not known: watched, retried
        m.asked.clear()
        m.pkexec = lambda helper, args: args[-1] == "1"
        assert not hw.motherboard_set(CPU_HEADER, 80)
        assert m.mode("it8689_900a090a", 1) == "1" and hw.held() == {CPU_HEADER: None}


def test_the_board_helper_puts_a_header_back_on_the_bios_curve_when_it_cannot_lift_it(tmp_path):
    from test_safety import _fake_hwmon, _run_helper
    chips = _fake_hwmon(tmp_path)
    cpu = chips["it8689_900a090a"]
    (cpu / "pwm1").write_text("40\n")
    assert _run_helper(tmp_path, "mb_hwmon_set.sh", cpu / "pwm1_enable", 1) == 0  # lifted at once to 70 percent
    assert ((cpu / "pwm1_enable").read_text(), (cpu / "pwm1").read_text()) == ("1", "178")
    (cpu / "pwm1_enable").write_text("2\n")
    (cpu / "pwm1").write_text("40\n")
    (cpu / "pwm1").chmod(0o444)  # the lift cannot be written
    assert _run_helper(tmp_path, "mb_hwmon_set.sh", cpu / "pwm1_enable", 1) == 1
    assert ((cpu / "pwm1_enable").read_text(), (cpu / "pwm1").read_text()) == ("2", "40\n")  # back on the BIOS curve


def test_the_direct_pump_hand_back_uses_the_mode_the_helper_allows(tmp_path):
    """A pump found on the driver's curve went back to it on the direct path; the helper refuses
    that mode (the curve is all zeros until something fills it, without the 100 percent at 59 C)."""
    with _machine(tmp_path, direct=True) as m:
        hw, cooler = m.hardware, m.chips["kraken2023elite"]
        (cooler / "pwm1_enable").write_text("2\n")
        hw.kraken_status()  # the Fans page reads the cooler (at 271b95fe this noted "found on the curve")
        assert hw.kraken_set_pump(40) and hw.kraken_set_auto()
        assert m.mode("kraken2023elite", 1) == "0" and m.asked == []  # direct, and the driver's full speed


# ---------------------------------------------------------------------------
# F26: the radiator fan is refused mode 2 as the pump is; it is handed back with mode 0
# ---------------------------------------------------------------------------
def test_the_radiator_fan_is_refused_the_drivers_curve_and_handed_back_at_full_speed(tmp_path):
    """Mode 2 sends the driver's stored curve as it is: zeros until root fills it, and without the
    full speed at 59 C coolant. The helper let the radiator fan into it, and the hand-back put a fan
    found on that curve back onto it."""
    from test_safety import _fake_hwmon, _run_helper
    cooler = _fake_hwmon(tmp_path / "helper")["kraken2023elite"]
    assert [_run_helper(tmp_path / "helper", "kraken_hwmon_set.sh", cooler / "pwm2_enable", mode)
            for mode in (0, 1, 2)] == [0, 2, 2]  # mode 1 only with its duty (N3)
    with _machine(tmp_path / "app") as m:
        (m.chips["kraken2023elite"] / "pwm2_enable").write_text("2\n")  # found on the driver's curve
        m.hardware.kraken_status()  # the Fans page reads the cooler
        assert m.hardware.kraken_set_fan(30) and m.hardware.kraken_set_auto()
        assert m.mode("kraken2023elite", 2) == "0" and ("kraken_hwmon_set.sh", "pwm2_enable", "0") in m.asked


# ---------------------------------------------------------------------------
# N1 / F28: the hand-back is assured
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("ends", ["by itself", "on SIGTERM"])
@pytest.mark.parametrize("display", ["raises", "is slow"])
def test_the_fans_go_back_first_whatever_closing_the_display_and_the_lights_does(tmp_path, display, ends):
    """F28: on exit the display page was closed first. Its error (the deleted-QTimer error the code review
    reproduced) or a wait without end kept every fan where the app had put it. The app ends by
    itself, or as the service stops it: a real SIGTERM, whose handler asks the window to quit."""
    from hardware_hub import main_window
    from test_safety import _take_the_fans, _the_app_without_its_window
    seen = []
    with _machine(tmp_path, direct=True) as m:
        back = {**_modes(m), "pump": "0", "fan": "0"}  # board headers on the BIOS curve, the cooler at the driver's full speed

        def close_display():
            seen.append(("display", _modes(m)))
            if display == "raises":
                raise RuntimeError("libshiboken: Internal C++ object (PySide6.QtCore.QTimer) already deleted.")
            time.sleep(0.3)

        def close_lights():
            seen.append(("lights", _modes(m)))
            raise OSError("the lighting server would not end")

        def session():
            _take_the_fans(m.hardware)
            if ends == "on SIGTERM":  # main()'s handler, or the signal would end this run
                assert signal.getsignal(signal.SIGTERM) not in (signal.SIG_DFL, signal.SIG_IGN, None)
                os.kill(os.getpid(), signal.SIGTERM)
                deadline = time.monotonic() + 2
                while not app.qt.quit.called and time.monotonic() < deadline:
                    time.sleep(0.01)
                assert app.qt.quit.called  # the window was asked to quit: its loop returns, main() goes on to its exit

        with _the_app_without_its_window(main_window, session, close_display=close_display, close_lights=close_lights) as app:
            assert main_window.main() == 0
        assert [step for step, _ in seen] == ["display", "lights"]  # each closed, the lights after a display that failed
        assert all(modes == back for _, modes in seen)  # every fan was back before either began to close
        m.nvml.nvmlDeviceSetDefaultFanSpeed_v2.assert_called_once()
        assert m.hardware.held() == {} and not m.held_file.exists()
        app.server.close.assert_called_once()
        if display == "raises":  # it could not say its USB jobs had ended: the lock goes with the process (X2)
            app.lock.unlock.assert_not_called()
            app.end_now.assert_called_once_with(0)
        else:
            app.lock.unlock.assert_called_once()
            app.end_now.assert_not_called()


@contextmanager
def _display_page(mode):
    """A real display page on a private config, its pump calls standing in (test_phase31.py's
    tab_fixture, which the public copy does not carry)."""
    import tempfile
    from copy import deepcopy
    from PySide6.QtWidgets import QApplication
    from hardware_hub import config, nzxt_display_tab as display
    app = QApplication.instance() or QApplication([])
    with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as temp, ExitStack() as mocks:
        mocks.enter_context(patch.object(config, "FILE", Path(temp) / "config.json"))
        mocks.enter_context(patch.object(display.lcd_render, "DEV_SHM", Path(temp) / "lcd"))
        cfg = deepcopy(config.DEFAULT)
        cfg["nzxt_display"]["mode"] = mode
        config.save(cfg)
        for name, value in {"kraken_available": True, "kraken_status": {"coolant_temp_c": 35}, "cpu_temp": 45,
                            "gpu_temp": 51, "gpu_available": True, "gpu_load": 20}.items():
            mocks.enter_context(patch.object(display, name, return_value=value))
        base = mocks.enter_context(patch.object(display, "kraken_apply_display_base", return_value=(True, 80)))
        push = mocks.enter_context(patch.object(display, "kraken_set_screen", return_value=True))
        tab = display.NzxtDisplayTab()
        tab.timer.stop()
        try:
            yield app, tab, base, push
        finally:
            for timer in (tab.timer, tab._animation_timer, tab._base_timer, tab._base_poll):
                timer.stop()
            tab.shutdown()
            tab.close()
            tab.deleteLater()
            app.processEvents()


def test_closing_the_display_page_is_bounded_when_one_of_its_usb_jobs_hangs():
    """Its two USB jobs were waited for without end, and they were threads the process waits for
    at its exit too."""
    from hardware_hub import nzxt_display_tab as display
    stuck = threading.Event()
    with _display_page("base") as (app, tab, base, push), patch.object(display, "SHUTDOWN_JOIN_S", 0.3, create=True), \
            patch.object(display, "shutdown_kraken_ring") as ring_closed:
        app.processEvents()
        tab._base_timer.stop()
        deadline = time.monotonic() + 3
        while (tab._frame_running or tab._base_running) and time.monotonic() < deadline:  # the start-up face goes out first
            app.processEvents()
        base.side_effect = lambda *args, **kwargs: stuck.wait(5) and (True, 80)  # a keep-alive that does not come back
        tab._queue_display_base()
        assert tab._base_thread.is_alive()
        started = time.monotonic()
        ended = tab.shutdown()
        took = time.monotonic() - started
        stuck.set()
        assert took < 2 and tab._base_thread.daemon  # bounded, and the process does not wait for it at its exit
        assert ended is False  # and it says that a job still runs (X2)
        ring_closed.assert_not_called()  # the pump's connection is not closed under the job that still uses it


def test_a_fan_whose_hold_cannot_be_recorded_is_not_taken(tmp_path):
    """A failed write of the list was a warning, and the fan was taken anyway: after a crash
    nothing knew of it."""
    with _machine(tmp_path, direct=True) as m:
        hw, before = m.hardware, _modes(m)
        locked = tmp_path / "runtime"
        locked.mkdir()
        locked.chmod(0o500)  # the runtime folder cannot be written
        try:
            with patch.object(hw, "HELD_FILE", locked / "hardware-hub.held"):
                assert not hw.kraken_set_pump(40) and not hw.kraken_set_fan(30)
                assert not hw.gpu_set_fan(45) and not hw.motherboard_set(CPU_HEADER, 80)
                assert hw.held() == {} and _modes(m) == before
                m.nvml.nvmlDeviceSetFanSpeed_v2.assert_not_called()
        finally:
            locked.chmod(0o700)


def test_a_hand_back_that_failed_at_the_start_blocks_new_fixed_speeds_until_it_goes_through(tmp_path):
    """The start discarded a failed hand-back of the fans an ended process had left held, and then
    went on to set fans."""
    with _machine(tmp_path) as m:
        hw = m.hardware
        assert hw.gpu_set_fan(45) and hw.motherboard_set(CPU_HEADER, 80)
        hw._held.clear()  # the process that set them is gone; its list is on file
        m.pkexec = "refuse"  # and the next start's hand-back is refused (another user in front, say)
        assert hw.left_behind() and hw.hand_back() == ["gpu", CPU_HEADER]
        assert hw.held() == {"gpu": None, CPU_HEADER: None} and set(m.on_file()) == {"gpu", CPU_HEADER}  # kept
        m.pkexec = "run"
        m.asked.clear()
        assert not hw.kraken_set_pump(40) and not hw.motherboard_set(CASE_HEADER, 50) and not hw.gpu_set_fan(100)
        assert m.asked == []  # no new fixed speed meanwhile, not even full speed
        with _page(m, {"cpu": 50.0, "gpu": 50.0}) as t:  # the Fans page's check tries the hand-back again
            t.checks(1)
            assert t.page.unverified == {"gpu", CPU_HEADER}  # with the cooling alert up
            t.checks(4)
            assert hw.held() == {} and t.page.unverified == set()
        assert m.mode("it8689_900a090a", 1) == "2" and m.card()[-1] == "auto" and not m.held_file.exists()
        assert hw.kraken_set_pump(40)  # and now a fixed speed may be set again


# ---------------------------------------------------------------------------
# F25: the release-only helper, the way back when the ordinary one is refused
# ---------------------------------------------------------------------------
def _only_the_release(helper, args):
    """polkit with another user in front or after a logout: the fixed-speed helpers are refused
    (their rule wants the user's active local seat), the release-only helper is granted (its rule
    wants the user). test_the_rules_grant_the_release_in_any_session... shows the rules say so."""
    return helper == "release_fans.sh"


def _released(m):
    """Every fan of the stand-in machine on its own control: the board headers on the BIOS curve,
    the cooler at the driver's full speed."""
    return {**{key: "2" for key in _modes(m)}, "pump": "0", "fan": "0"}


def test_the_release_only_helper_takes_no_argument_and_only_releases(tmp_path):
    with _machine(tmp_path) as m:
        hw, helper = m.hardware, str(tmp_path / "libexec" / "release_fans.sh")
        assert hw.motherboard_set(CPU_HEADER, 80) and hw.kraken_set_pump(40) and hw.kraken_set_fan(30) and hw.gpu_set_fan(45)
        taken = _modes(m)
        for hostile in (["0"], ["x"], ["--help"], [""], [str(m.chips["kraken2023elite"] / "pwm1_enable"), "1"], ["$(id)"]):
            assert subprocess.run(["bash", helper, *hostile], capture_output=True).returncode == 2, hostile
        assert _modes(m) == taken and m.card() == ["45"]  # nothing written
        assert subprocess.run(["bash", helper], capture_output=True).returncode == 0
        assert _modes(m) == _released(m) and m.card() == ["45", "auto"]  # every header, held or not, and the card
        (tmp_path / "nvidia").rmdir()  # a machine without the card's driver: the card is skipped
        assert subprocess.run(["bash", helper], capture_output=True).returncode == 0 and m.card() == ["45", "auto"]
        stuck = m.chips["it8689_900a090a"] / "pwm2_enable"  # a write that fails: the others are made, and it says so
        stuck.write_text("1")
        stuck.chmod(0o444)
        (m.chips["kraken2023elite"] / "pwm1_enable").write_text("1")
        assert subprocess.run(["bash", helper], capture_output=True).returncode == 1
        assert m.mode("kraken2023elite", 1) == "0" and stuck.read_text() == "1"


def test_when_the_ordinary_way_is_refused_every_hand_back_goes_through_the_release_only_helper(tmp_path):
    """With another user in front or after a logout polkit refused every fan write, so the fans
    stayed at the low speeds the app gave them: on exit, at the next start, after a crash."""
    from hardware_hub import handback
    from test_safety import _take_the_fans
    with _machine(tmp_path) as m:
        hw = m.hardware
        _take_the_fans(hw)
        m.pkexec = _only_the_release  # on exit, and at a start for what an ended process left: hand_back()
        assert hw.hand_back() == [] and m.asked[-1] == ("release_fans.sh",)
        assert _modes(m) == _released(m) and m.card()[-1] == "auto" and hw.held() == {} and not m.held_file.exists()
        m.pkexec = "run"
        _take_the_fans(hw)
        hw._held.clear()  # a crash: the process that set them is gone, its list is on file
        m.pkexec = _only_the_release
        assert handback.main() == 0  # the service's `run.sh --hand-back`
        assert _modes(m) == _released(m) and not m.held_file.exists()
        m.pkexec = "run"
        taken = _take_the_fans(hw)
        (tmp_path / "libexec" / "release_fans.sh").unlink()  # not installed, as on a machine set up before it
        m.pkexec = _only_the_release
        assert hw.hand_back() and set(hw.held()) == set(taken)  # the list stands: watched, and tried again


def test_the_fail_safe_falls_back_to_the_release_only_helper(tmp_path):
    """With the session not in front the net could neither raise a fan nor give it back."""
    from hardware_hub import fans_tab
    with _machine(tmp_path) as m, _page(m, {"cpu": 95.0, "gpu": 50.0}) as t:  # the processor too hot
        hw = m.hardware
        assert hw.motherboard_set(CPU_HEADER, 80) and hw.kraken_set_pump(40) and hw.gpu_set_fan(100)
        m.pkexec = _only_the_release  # another user in front from now on
        t.checks(5)
        assert hw.held() == {} and t.page.unverified == set()
        assert _modes(m) == _released(m) and m.card()[-1] == "auto"
        assert {key: t.chips().get(key) for key in ("pump", "gpu", CPU_HEADER)} == dict.fromkeys(
            ("pump", "gpu", CPU_HEADER), fans_tab.HANDED_BACK)  # the card's row too: it went back with them
        assert t.page.failsafe == fans_tab.FAILSAFE["hot"].format(sensor="CPU", fans=fans_tab.FAILSAFE_FANS["back"])


def test_the_rules_grant_the_release_in_any_session_and_the_fixed_speeds_only_on_the_seat(tmp_path):
    """polkit's reading of the two rule files, in its order (by file name), for each kind of
    session. Read with node: polkit's rules are JavaScript. "default" is the action's own
    defaults, "no" for all four (com.hardwarehub.policy)."""
    import glob
    import re
    import shutil
    node = shutil.which("node") or next(iter(glob.glob(str(Path.home() / ".local/share/mise/installs/node/*/bin/node"))), None)
    if not node:
        pytest.skip("no JavaScript runtime here to read polkit rules with")
    script = """
const fs = require("fs"), rules = [];
const polkit = {Result: {YES: "yes", NO: "no"}, addRule: (rule) => rules.push(rule)};
for (const file of process.argv.slice(1).sort()) eval(fs.readFileSync(file, "utf8"));
const answer = (id, subject) => { for (const rule of rules) { const said = rule({id}, subject); if (said) return said; } return "default"; };
const sessions = {seat: {user: "alice", active: true, local: true}, inactive: {user: "alice", active: false, local: true},
                  remote: {user: "alice", active: true, local: false}, none: {user: "alice", active: false, local: false},
                  other: {user: "guest", active: true, local: true}};
const out = {};
for (const [name, subject] of Object.entries(sessions))
    out[name] = ["com.hardwarehub.kraken-fan", "com.hardwarehub.release-fans", "org.freedesktop.udisks2.filesystem-mount"]
        .map((id) => answer(id, subject));
console.log(JSON.stringify(out));
"""
    files = []
    for name in ("91-hardware-hub-release.rules", "90-hardware-hub.rules"):  # as setup_permissions.sh fills them in for a user (F12)
        (tmp_path / name).write_text((ROOT / "polkit" / name).read_text().replace("@USER@", "alice"))
        files.append(str(tmp_path / name))
    said = json.loads(subprocess.run([node, "-e", script, *files], capture_output=True, text=True, check=True).stdout)
    assert said == {"seat": ["yes", "yes", "default"], "inactive": ["default", "yes", "default"],
                    "remote": ["default", "yes", "default"], "none": ["default", "yes", "default"],
                    "other": ["default", "default", "default"]}
    policy = (ROOT / "app" / "com.hardwarehub.policy").read_text()
    assert re.findall(r"<defaults>(.*?)</defaults>", policy) == [
        "<allow_any>no</allow_any><allow_inactive>no</allow_inactive><allow_active>no</allow_active>"] * 4


# ---------------------------------------------------------------------------
# The way round F11: the set-up script no longer opens the pump's control files
# ---------------------------------------------------------------------------
def test_the_set_up_script_leaves_the_fan_files_to_root(tmp_path):
    """setup_permissions.sh gave the pump's pwm1, pwm2 and their modes to the group hwmon until
    the next restart, and wrote a udev rule meant to do the same: any program of the user could
    then skip the helper, and its limits, and put the pump on the driver's curve, all zeros until
    root fills it (security review, section 1). The app does not need it: on files that are root's, as on
    the developer's machine today, each write goes through the helpers."""
    import re
    from test_safety import _take_the_fans
    setup = (ROOT / "setup_permissions.sh").read_text()
    commands = [line for line in setup.splitlines() if not line.lstrip().startswith("#")]
    assert not [line for line in commands if re.search(r"chgrp|chmod.*pwm|GROUP=\"hwmon\"|\bhwmon;", line)]
    assert "for g in kraken; do" in setup and "sudo rm -f /etc/udev/rules.d/99-hardware-hub-hwmon.rules" in setup  # a re-run takes the old rule away
    with _machine(tmp_path) as m:  # every direct write refused: the files are root's
        _take_the_fans(m.hardware)
        assert set(_modes(m).values()) == {"1", "2"} and m.hardware.hand_back() == [] and _modes(m) == _released(m)
        assert {asked[0] for asked in m.asked} == {"kraken_hwmon_set.sh", "mb_hwmon_set.sh", "gpu_fan_set.sh"}


# ---------------------------------------------------------------------------
# N6: the units switch shows the readings again, and does nothing else
# ---------------------------------------------------------------------------
def test_the_unit_switch_shows_the_readings_again_and_never_moves_the_fail_safe():
    """The switch ran the Fans page's refresh, which reads every sensor and is the fail-safe's
    clock as well: with a fan held low and the card too hot, each switch brought the fail-safe's
    action nearer, and one more wrote to the fan."""
    from hardware_hub import fans_tab, hardware
    from test_fixlist_1216 import whole_window
    with whole_window() as w, patch.object(fans_tab, "held", return_value={"gpu": 45}, create=True), \
            patch.object(fans_tab, "gpu_temp", return_value=90.0), patch.object(fans_tab, "cpu_temp", return_value=50.0, create=True), \
            patch.object(fans_tab, "release_everything", return_value=False, create=True):
        fans, switch = w.window.fans_tab, w.window.display_tab.unit_check
        for _ in range(hardware.FAILSAFE_CHECKS - 1):
            fans._refresh()  # its own clock, every 2 s
        w.calls.clear()
        for _ in range(9):
            switch.toggle()  # Celsius, Fahrenheit, ... and Fahrenheit
        assert (fans.gpu_temp_label.text(), fans.gpu_temp_label.unit.text()) == ("194", "°F")  # shown again at once
        assert fans.coolant_label.text() == "95.0" and fans._failsafe_checks == hardware.FAILSAFE_CHECKS - 1
        assert w.calls == []  # nothing written; and the count unchanged: the refresh, which reads, did not run
        fans._refresh()  # the next tick of its own clock
        assert [call.name for call in w.calls] == ["gpu_set_fan"] and w.calls[0].args == (100,)


# ---------------------------------------------------------------------------
# N7 / F27: one conversion for preset numbers, at a start and on a click
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("preset", ["quiet", "balanced", "game", "silent", "full"])
def test_a_start_sets_each_fan_to_what_a_click_on_its_preset_shows(tmp_path, caplog, preset):
    """The start passed the pump's and the radiator fan's duties of 255 as percents: Silent gave
    them 50 and 30 percent at a start where a click gives 20 and 12 (N7). Every fan of the
    stand-in machine, written by the real writers: the start's numbers are the click's."""
    with _machine(tmp_path) as m, _page(m, {"cpu": 50.0, "gpu": 50.0}) as t:
        assert _start(t.page, caplog, last_preset=preset) == [f"Applied fan preset: {preset}"]
        t.page._on_preset(preset.title())  # the click: each row's slider shows what Apply would write
        assert m.hardware.held() == {key: row["slider"].value() for key, row in t.page._rows().items()}
        if preset == "silent":
            assert (m.hardware.held()["pump"], m.hardware.held()["fan"]) == (20, 12)
        if preset == "full":  # the developer's: as before, every fan's duty 255 of 255, the card at 100; the second
            # board chip's headers excepted, which are left on the BIOS curve since 2026-12-25 (N3)
            assert {int(node.read_text()) for name, chip in m.chips.items() for node in chip.glob("pwm[1-5]")
                    if name != "it87952_900a090a"} == {255}
            assert m.card() == ["100"] and _modes(m)["it87952_900a090a:1"] == "2"


def test_a_start_with_the_custom_preset_sets_the_pump_and_the_radiator_fan_too(tmp_path, caplog):
    """Apply saves Custom's fans by their names; the start looked for the pump and the radiator fan
    as kraken_pump and kraken_fan, did not find them, and asked a board writer for "pump" (F27)."""
    custom = {"pump": 60, "fan": 35, "gpu": 40, CPU_HEADER: 80}  # as an Apply of Custom saved them
    with _machine(tmp_path) as m, _page(m, {"cpu": 50.0, "gpu": 50.0}) as t:
        assert _start(t.page, caplog, last_preset="custom", fan_manual=custom) == ["Applied fan preset: custom"]
        assert m.hardware.held() == custom and m.duty("kraken2023elite", 1) == 153 and m.duty("kraken2023elite", 2) == 89


# ---------------------------------------------------------------------------
# N5: a timed-out pump call keeps its connection; the lights page looks off the window thread
# ---------------------------------------------------------------------------
def test_a_pump_call_that_timed_out_keeps_its_connection_until_it_has_ended():
    """The timeout stopped waiting, and the caller then closed the pump's connection under the call
    that still used it, and could open a new one beside it."""
    from unittest.mock import MagicMock
    from hardware_hub import kraken_ring
    done = threading.Event()

    class Driver:  # a liquidctl driver instance (its methods are bound, as liquidctl's are): initialize() hangs
        def __init__(self):
            self.disconnect, self.bulk_device, self.asked = MagicMock(), MagicMock(), []

        def initialize(self, *args, **kwargs):
            done.wait(5)
            return []

        def status(self):
            self.asked.append("status")
            return []

    dev, ring = Driver(), kraken_ring.KrakenRing()
    ring._dev, ring._connected = dev, True
    with patch.object(kraken_ring, "_RING_OP_TIMEOUT", 0.2), patch("liquidctl.find_liquidctl_devices", return_value=[]) as find:
        assert not ring.initialize()  # timed out: the ring counts itself disconnected
        dev.disconnect.assert_not_called()
        dev.bulk_device.release.assert_not_called()  # the handles stay with the call that still runs
        assert not ring.connect() and find.call_count == 0  # and no new connection beside it
        with pytest.raises(TimeoutError):
            kraken_ring._run_with_timeout(dev.status)
        assert dev.asked == []  # nor a new call on it
        done.set()  # the call ends
        deadline = time.monotonic() + 3
        while not dev.bulk_device.release.called and time.monotonic() < deadline:
            time.sleep(0.01)
        dev.disconnect.assert_called_once()
        dev.bulk_device.release.assert_called_once()  # then, and only then, they go
        assert not ring.connect() and find.call_count == 1  # and a new connection may be looked for


def test_the_lights_page_looks_for_its_devices_off_the_window_thread(tmp_path):
    """Building the page ran the listings of both lighting programs (up to 15 s each) on the
    window's thread, and the window could not answer until they were done."""
    from PySide6.QtWidgets import QApplication
    from hardware_hub import config, rgb_tab
    app = QApplication.instance() or QApplication([])
    looked, slow = [], threading.Event()

    def detect():
        looked.append(threading.current_thread().name)
        slow.wait(5)  # a listing that takes its time
        return {"service": "off", "gpu": [], "cooler": [], "motherboard": [], "ram": [], "other": []}

    with patch.object(config, "FILE", tmp_path / "config.json"), patch.object(rgb_tab, "detect_rgb_devices", side_effect=detect), \
            patch.object(rgb_tab, "openrgb_server_running", return_value=False):
        started = time.monotonic()
        tab = rgb_tab.RgbTab()
        try:
            tab._redetect_timer.stop()
            assert time.monotonic() - started < 2 and tab._detecting  # built without waiting for the look
            assert tab.daemon_label.text() == "Looking for the lighting service…"
            slow.set()
            deadline = time.monotonic() + 5
            while tab._detecting and time.monotonic() < deadline:
                app.processEvents()
            assert len(looked) == 1 and looked[0].startswith("device")  # on the device worker
            assert tab.daemon_label.text() != "Looking for the lighting service…"  # and shown once it came
        finally:
            tab.deleteLater()
            app.processEvents()


def test_a_lights_page_that_goes_before_its_first_look_comes_back_is_left_alone(tmp_path):
    """The look's result came back to a page whose cards had gone with the window: an error each
    time (the crash reports of a full run of the suite)."""
    import sys
    from PySide6.QtWidgets import QApplication, QWidget
    from hardware_hub import config, rgb_tab
    app = QApplication.instance() or QApplication([])
    slow, errors = threading.Event(), []

    def detect():
        slow.wait(5)
        return {"service": "off", "gpu": [], "cooler": [], "motherboard": [], "ram": [], "other": []}

    with patch.object(config, "FILE", tmp_path / "config.json"), patch.object(rgb_tab, "detect_rgb_devices", side_effect=detect), \
            patch.object(rgb_tab, "openrgb_server_running", return_value=False), \
            patch.object(sys, "excepthook", lambda *error: errors.append(error[1])):
        import shiboken6
        window = QWidget()
        tab = rgb_tab.RgbTab()
        tab.setParent(window)
        tab._redetect_timer.stop()
        shiboken6.delete(tab.devices_layout)  # its cards go first, as when the window is taken down
        slow.set()  # the look comes back
        deadline = time.monotonic() + 3
        while tab._detecting and time.monotonic() < deadline:
            app.processEvents()
        window.deleteLater()
        app.processEvents()
    assert errors == []


# ---------------------------------------------------------------------------
# N8: a write that goes through the helper is not a warning
# ---------------------------------------------------------------------------
def test_a_write_that_goes_through_the_helper_is_not_a_warning(tmp_path, caplog):
    """On a machine set up as intended the fan files are root's, so every fan write was refused
    directly, warned about, and then done by the helper: 18 warnings at each start, 10 at a stop,
    and not one of them a failure (N8). A write the helper is refused stays a warning."""
    import builtins
    from test_safety import _take_the_fans

    def root_owned(path, mode="r", *args, **kwargs):  # the app's own open() of a fan file, as on the developer's machine
        if "w" in mode and str(path).startswith(str(tmp_path)):
            raise PermissionError(13, "Permission denied", str(path))
        return builtins.open(path, mode, *args, **kwargs)

    with _machine(tmp_path, direct=True) as m, patch.object(m.hardware, "open", root_owned, create=True), \
            caplog.at_level(logging.DEBUG, logger="hardware_hub.hardware"):
        _take_the_fans(m.hardware)  # the real _write is refused each time; the helper (bash) then writes
        assert m.hardware.hand_back() == [] and len(m.asked) == 8 + 4  # all through the helper: 8 to take, 4 to give back
        assert [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING] == []
        caplog.clear()
        m.pkexec = "refuse"
        assert not m.hardware.kraken_set_pump(40)
        assert [record for record in caplog.records if record.levelno >= logging.WARNING]  # a real failure
