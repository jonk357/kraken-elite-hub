# SPDX-License-Identifier: GPL-3.0-or-later
"""Safety round 2026-12-23: the fixes ordered after the publication review (findings F4 to F9 and F11).

Hermetic like tests/test_fixlist_1216.py: every device call is a stand-in, so nothing here reaches a
fan, the pump, the lights or the real config.
"""
import glob
import json
import os
import re
import subprocess
import tempfile
import time
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# F9: no real serial number in a file that is shared
# ---------------------------------------------------------------------------
def _shared_files():
    """The files a copy of this project carries: git's list where there is one, else the tree itself.
    The evidence and research folders are never part of a copy."""
    try:
        names = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z", "--", ":!evidence", ":!research"],
                               capture_output=True, text=True, timeout=30, check=True).stdout.split("\0")
        return [ROOT / name for name in names if name]
    except (OSError, subprocess.SubprocessError):
        files = []
        for folder, folders, names in os.walk(ROOT):
            folders[:] = [name for name in folders if name not in
                          {".git", ".venv", "evidence", "research", "__pycache__", ".pytest_cache"}]
            files += [Path(folder) / name for name in names]
        return files


def _files_holding_a_usb_serial_of_this_machine():
    """Names only. The serial numbers stay inside this function: a failing test must not print one."""
    serials = set()
    for path in glob.glob("/sys/bus/usb/devices/*/serial"):
        try:
            serials.add(Path(path).read_text().strip().lower().encode())
        except OSError:
            pass
    serials = {s for s in serials if len(s) >= 8 and not set(s) & set(b":.")}  # a root hub's is its bus address
    if not serials:
        return None
    holding = []
    for path in _shared_files():
        try:
            data = path.read_bytes().lower()
        except OSError:
            continue
        if any(serial in data for serial in serials):
            holding.append(str(path.relative_to(ROOT)))
    return holding


def test_no_shared_file_holds_a_usb_serial_number_of_the_machine_it_is_run_on():
    """A device listing pasted from the real machine brought four serial numbers into a test file.
    None is written here: the test reads the USB serial numbers of whatever machine runs it."""
    holding = _files_holding_a_usb_serial_of_this_machine()
    if holding is None:
        pytest.skip("no USB serial number can be read on this machine")
    assert holding == []


# ---------------------------------------------------------------------------
# F7: no way left to install a driver as root without a password
# ---------------------------------------------------------------------------
FAN_HELPERS = ["gpu_fan_set.sh", "kraken_hwmon_set.sh", "mb_hwmon_set.sh"]
RELEASE_HELPER = "release_fans.sh"  # takes no argument and can only hand the fans back (F25)


def test_the_only_things_granted_without_a_password_are_the_three_fan_helpers():
    """The NVIDIA page left the window long ago, but its install action stayed granted: any program
    of the user could install driver packages as root with no prompt. Since 2026-12-24 a fourth,
    the release-only helper, is granted in any session by a rule of its own; the first is unchanged."""
    app = ROOT / "app"
    policy_file, rule_file = app / "com.hardwarehub.policy", ROOT / "polkit" / "90-hardware-hub.rules"
    assert policy_file.is_file() and not (app / "com.hardwarehub.install-nvidia.policy").exists()
    policy, rule = policy_file.read_text(), rule_file.read_text()
    release_rule = (ROOT / "polkit" / "91-hardware-hub-release.rules").read_text()
    actions = sorted(re.findall(r'<action id="([^"]+)"', policy))
    assert actions == ["com.hardwarehub.gpu-fan", "com.hardwarehub.kraken-fan", "com.hardwarehub.mb-fan",
                       "com.hardwarehub.release-fans"]
    assert sorted(re.findall(r'"(com\.hardwarehub\.[^"]+)"', rule)) == actions[:3]  # the user's active local seat: these and no other
    assert re.findall(r'"(com\.hardwarehub\.[^"]+)"', release_rule) == ["com.hardwarehub.release-fans"]  # any session: only this
    assert sorted(Path(path).name for path in re.findall(r'exec\.path">([^<]+)<', policy)) == FAN_HELPERS + [RELEASE_HELPER]
    assert all(path.startswith("/usr/local/libexec/hardware-hub/") for path in re.findall(r'exec\.path">([^<]+)<', policy))
    # what the set-up script puts into the root-owned folder: the same four, and the old helper is taken away
    setup = (ROOT / "setup_permissions.sh").read_text()
    assert f"for helper in {' '.join(FAN_HELPERS)} {RELEASE_HELPER}; do" in setup
    assert "rm -f /usr/local/libexec/hardware-hub/install_nvidia.sh" in setup
    # and nothing of the driver installer is left in the app
    package = app / "hardware_hub"
    assert [name for name in ("install_nvidia.sh", "nvidia_driver.py", "nvidia_tab.py") if (package / name).exists()] == []
    left = [path.name for path in package.iterdir() if path.suffix in (".py", ".sh")
            and re.search(r"pacman|install[-_]nvidia|nvidia_driver|nvidia_tab", path.read_text())]
    assert left == []


# ---------------------------------------------------------------------------
# F8: one requirements file, exact versions, hashes, and no script that installs by another name
# ---------------------------------------------------------------------------
def _requirements():
    """{package name in lower case: (version, number of hashes)} from requirements.txt."""
    text = (ROOT / "requirements.txt").read_text() if (ROOT / "requirements.txt").is_file() else ""
    text = re.sub(r"\\\n", " ", "\n".join(line for line in text.split("\n") if not line.lstrip().startswith("#")))
    found = {}
    for entry in filter(None, (line.strip() for line in text.split("\n"))):
        spec = re.fullmatch(r"([A-Za-z0-9_.-]+)==([A-Za-z0-9_.]+)( ; [^-]+?)?((?: +--hash=sha256:[0-9a-f]{64})+)", entry)
        assert spec, f"not an exact version with sha256 hashes: {entry[:60]}"
        found[spec.group(1).lower()] = (spec.group(2), entry.count("--hash=sha256:"))
    return found


def test_every_package_is_pinned_with_hashes_and_no_script_installs_one_any_other_way():
    """An install script asked PyPI for `openrgb`, a name nobody owns: whoever registers it gets
    their code run. And nothing held liquidctl at the version the code is written against."""
    pinned = _requirements()
    assert pinned.get("liquidctl", ("",))[0] == "1.16.0"  # kraken_ring.py and kraken_cam_stream.py need this one
    assert {"pyside6", "pillow", "nvidia-ml-py", "pyusb", "hidapi", "pytest"} <= set(pinned)
    assert not [name for name in pinned if "openrgb" in name]  # the app runs the program `openrgb`, no Python package
    # every place a tracked script installs a Python package goes through that file, hashes required
    loose = []
    for path in _shared_files():
        if path.suffix in (".sh", ".py") and path.is_file() and path != Path(__file__).resolve():
            for number, line in enumerate(path.read_text(errors="replace").split("\n"), 1):
                if re.search(r"\bpip3?\b.* install\b", line) and "--dry-run" not in line and \
                        not line.lstrip().startswith(("#", "echo ")) and \
                        "--require-hashes -r requirements.txt" not in line:  # a line that runs pip, not one that talks about it
                    loose.append(f"{path.relative_to(ROOT)}:{number}")
    assert loose == []


# ---------------------------------------------------------------------------
# F6: the pump's screen is the only place a picture is sent to
# ---------------------------------------------------------------------------
class _Controller:
    """Stands for hidapi's handle on the 1e71:2021 fan and light controller. It has no screen."""
    reports = []

    def open_path(self, path):
        self.reports.append(("opened", path))

    def open(self, *ids):
        self.reports.append(("opened", ids))

    def write(self, data):
        self.reports.append(("write", len(data)))
        return len(data)

    send_feature_report = write

    def read(self, *args, **kwargs):
        return [0] * 64

    get_feature_report = read

    def __getattr__(self, name):  # set_nonblocking, close and the like
        return lambda *args, **kwargs: None


def test_without_the_pump_no_picture_is_sent_anywhere_and_the_page_says_so():
    """With the pump off the bus and a 1e71:2021 controller on it, every sensor picture went to that
    controller as some 6,800 reports in a format nobody had verified."""
    import hid
    import hidraw
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication
    from hardware_hub import config
    from hardware_hub import nzxt_display_tab as display

    app = QApplication.instance() or QApplication([])
    _Controller.reports = []
    found = [{"vendor_id": 0x1E71, "product_id": 0x2021, "path": b"/dev/hidraw-controller", "serial_number": "",
              "interface_number": 0, "product_string": "RGB & Fan Controller", "manufacturer_string": "NZXT"}]
    with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as temp, ExitStack() as mocks:
        mocks.enter_context(patch.object(config, "FILE", Path(temp) / "config.json"))
        mocks.enter_context(patch.object(display.lcd_render, "DEV_SHM", Path(temp) / "lcd"))
        cfg = deepcopy(config.DEFAULT)
        cfg["nzxt_display"]["mode"] = "cam_triple"
        cfg["nzxt_display"]["metrics"]["cam_triple"] = ["gpu_temp", "cpu_temp", "gpu_load"]  # a face that needs no pump sensor
        config.save(cfg)
        for module in (hid, hidraw):  # the controller is there for anything that asks hidapi
            mocks.enter_context(patch.object(module, "enumerate", lambda *ids: [dict(entry) for entry in found]))
            mocks.enter_context(patch.object(module, "device", _Controller))
        # the pump is not: neither its sensors nor its USB entry
        writers = {name: mocks.enter_context(patch.object(display, name, MagicMock(return_value=True)))
                   for name in ("set_lcd_sensor_frame", "kraken_set_screen", "kraken_set_brightness",
                                "kraken_set_orientation", "initialize_kraken_ring", "request_lcd_reinit")}
        writers["kraken_apply_display_base"] = mocks.enter_context(
            patch.object(display, "kraken_apply_display_base", MagicMock(return_value=(True, 80))))
        for name, value in (("kraken_available", False), ("kraken_lcd_connection", None), ("kraken_status", {}),
                            ("gpu_available", True), ("cpu_temp", 45.0), ("gpu_temp", 51.0), ("gpu_load", 20.0),
                            ("shutdown_kraken_ring", True), ("set_lighting_repaint_hook", None)):
            mocks.enter_context(patch.object(display, name, MagicMock(return_value=value)))
        tab = display.NzxtDisplayTab()
        try:
            for timer in tab.findChildren(QTimer):
                timer.stop()
            for _ in range(3):
                app.processEvents()
            # the page's own clocks, each run once by hand: it says that the pump display is not there
            tab._refresh()
            tab._check_usb_reconnect()
            tab._sensor_tick()
            assert len(_Controller.reports) == 0  # (by its length: a failure then shows how much went out)
            assert tab.preview_label.text() == "Pump display not connected"
            assert tab.device_status.text() == "Not connected"
            assert tab.push_status.text() in ("Pump display not connected", "Device disconnected · auto-recovery in progress")
            # and everything that sends a picture or a display setting, asked for directly
            tab._restore_display()
            tab._queue_display_base()
            tab._push_rendered("cam_triple", wait=False)
            tab._active_mode = "cam_triple"  # as if a face had been live when the pump went away
            tab._sensor_tick()
            tab._push_live()
            assert tab.reset_applied_lcd() is False  # Apply with nothing staged: "send the face again"
            for _ in range(3):
                app.processEvents()
            assert _Controller.reports == []  # nothing was opened on, or written to, the controller
            assert {name: mock.call_count for name, mock in writers.items() if mock.call_count} == {}
        finally:
            tab.shutdown()
            tab.close()
            tab.deleteLater()
            app.processEvents()


def test_no_module_of_the_app_knows_a_screen_on_the_1e71_2021_controller():
    package = ROOT / "app" / "hardware_hub"
    assert [name for name in ("kraken_2021.py", "kraken2021.py", "kraken2021_driver.py") if (package / name).exists()] == []
    naming = [path.name for path in package.glob("*.py") if re.search(r"2021", path.read_text().replace("1e71:2021", ""))]
    assert naming == []  # one comment names the controller, to say that it gets no picture


# ---------------------------------------------------------------------------
# F11: the lower limits hold in the root helpers, the writers, the presets and the start-up apply
# ---------------------------------------------------------------------------
HEADERS = {"it8689_900a090a": 5, "it87952_900a090a": 5}  # chip -> pwm nodes on the board


def _fake_hwmon(folder, duty=128):
    """A stand-in for /sys/class/hwmon: the pump as hwmon0, the two board chips as hwmon1 and hwmon2."""
    made = {}
    for slot, (name, nodes) in enumerate({"kraken2023elite": 2, **HEADERS}.items()):
        base = folder / f"hwmon{slot}"
        base.mkdir(parents=True)
        (base / "name").write_text(name + "\n")
        for n in range(1, nodes + 1):
            (base / f"pwm{n}").write_text(f"{duty}\n")
            (base / f"pwm{n}_enable").write_text("2\n")
            (base / f"fan{n}_input").write_text("900\n")
        (base / "temp1_input").write_text("35000\n")
        made[name] = base
    return made


def _run_helper(folder, name, *args):
    """A root helper exactly as shipped, with one name swapped so that it can run here: the folder
    it takes for /sys/class/hwmon or, for the card's helper, the system Python it hands the value to
    (the stand-in notes the value in gpu.log). Returns its exit code."""
    text = (ROOT / "app" / "hardware_hub" / name).read_text()
    if name == "gpu_fan_set.sh":
        stand_in = folder / "python"
        stand_in.write_text(f'#!/bin/bash\necho "$4" >> "{folder}/gpu.log"\n')
        stand_in.chmod(0o755)
        swapped = text.replace("exec /usr/bin/python ", f"exec {stand_in} ")
    else:
        swapped = text.replace("^/sys/class/hwmon/", f"^{folder}/")
    assert swapped != text and len(swapped) - len(text) in (len(str(folder)) - len("/sys/class/hwmon"),
                                                             len(str(folder / "python")) - len("/usr/bin/python"))
    (folder / name).write_text(swapped)
    return subprocess.run(["bash", str(folder / name), *map(str, args)], capture_output=True, timeout=20).returncode


def test_the_root_helpers_refuse_anything_below_the_lower_limits(tmp_path):
    """They took any value from 0, so any program of the user could stop the pump or a fan without
    a password. The limits are the sliders' own: hardware.floor() says them, the helpers hold them."""
    from hardware_hub import hardware
    chips = _fake_hwmon(tmp_path)
    duty = lambda percent: round(percent * 255 / 100)  # as hardware.py turns a percent into a duty
    # the pump: 20 percent, never the driver's unseen curve; the radiator fan has no limit
    pump = chips["kraken2023elite"]
    low = duty(hardware.floor("pump"))
    assert (hardware.floor("pump"), low, hardware.floor("fan")) == (20, 51, 0)
    assert _run_helper(tmp_path, "kraken_hwmon_set.sh", pump / "pwm1", low - 1) == 2
    assert _run_helper(tmp_path, "kraken_hwmon_set.sh", pump / "pwm1", 0) == 2
    assert (pump / "pwm1").read_text() == "128\n"  # a refused value never reaches the node
    assert _run_helper(tmp_path, "kraken_hwmon_set.sh", pump / "pwm1", low) == 0 and (pump / "pwm1").read_text() == "51"
    assert _run_helper(tmp_path, "kraken_hwmon_set.sh", pump / "pwm1", 255) == 0 and (pump / "pwm1").read_text() == "255"
    assert _run_helper(tmp_path, "kraken_hwmon_set.sh", pump / "pwm1", 256) == 2
    assert _run_helper(tmp_path, "kraken_hwmon_set.sh", pump / "pwm1", "050") == 2  # no way round by a leading zero
    assert _run_helper(tmp_path, "kraken_hwmon_set.sh", pump / "pwm2", 0) == 0 and (pump / "pwm2").read_text() == "0"
    # mode 1 only with its duty in the same call, checked as any duty (N3/F32)
    assert [_run_helper(tmp_path, "kraken_hwmon_set.sh", pump / "pwm1_enable", mode) for mode in (0, 1, 2, 3)] == [0, 2, 2, 2]
    assert [_run_helper(tmp_path, "kraken_hwmon_set.sh", pump / "pwm2_enable", mode) for mode in (0, 1, 2, 3)] == [0, 2, 2, 2]  # F26, 2026-12-24
    assert [_run_helper(tmp_path, "kraken_hwmon_set.sh", pump / "pwm1_enable", 1, duty) for duty in (low - 1, "050", 256)] == [2] * 3
    assert _run_helper(tmp_path, "kraken_hwmon_set.sh", pump / "pwm1_enable", 1, low) == 0
    assert ((pump / "pwm1").read_text(), (pump / "pwm1_enable").read_text()) == ("51", "1")
    assert _run_helper(tmp_path, "kraken_hwmon_set.sh", pump / "pwm2_enable", 1, 0) == 0 and (pump / "pwm2").read_text() == "0"
    assert _run_helper(tmp_path, "kraken_hwmon_set.sh", pump / "pwm1_enable", 0, 255) == 2  # a duty only with mode 1
    assert _run_helper(tmp_path, "kraken_hwmon_set.sh", pump / "pwm1", 255, 255) == 2
    # the board: 70 percent for the processor fan and the pump headers, 30 for the others
    limits = {}
    for chip, nodes in HEADERS.items():
        for n in range(1, nodes + 1):
            key, node = f"{chip}:{n}", chips[chip] / f"pwm{n}"
            low = duty(hardware.floor(key))
            if chip == "it87952_900a090a":  # no fixed speed on the second chip (N3, 2026-12-25): back to the
                # BIOS curve only, and its fourth and fifth headers not at all
                assert [_run_helper(tmp_path, "mb_hwmon_set.sh", node, value) for value in (low, 255)] == [2, 2], key
                assert [_run_helper(tmp_path, "mb_hwmon_set.sh", chips[chip] / f"pwm{n}_enable", mode)
                        for mode in (0, 1, 2)] == [2, 2, 0 if n <= 3 else 2], key
                assert node.read_text() == "128\n", key
                continue
            limits[hardware.ITE_HEADERS[chip][n - 1]] = hardware.floor(key)
            assert _run_helper(tmp_path, "mb_hwmon_set.sh", node, low - 1) == 2, key
            assert _run_helper(tmp_path, "mb_hwmon_set.sh", node, 0) == 2, key
            assert node.read_text() == "128\n", key
            assert _run_helper(tmp_path, "mb_hwmon_set.sh", node, low) == 0 and node.read_text() == str(low), key
            assert _run_helper(tmp_path, "mb_hwmon_set.sh", node, 255) == 0 and node.read_text() == "255", key
    assert limits == {"CPU_FAN": 70, "SYS_FAN1": 30, "SYS_FAN2": 30, "SYS_FAN3": 30, "CPU_OPT": 30}
    # manual mode on its own takes up whatever duty the chip last had: the helper lifts it to the limit
    cpu = chips["it8689_900a090a"]
    (cpu / "pwm1").write_text("40\n")
    assert _run_helper(tmp_path, "mb_hwmon_set.sh", cpu / "pwm1_enable", 1) == 0
    assert ((cpu / "pwm1_enable").read_text(), (cpu / "pwm1").read_text()) == ("1", "178")
    (cpu / "pwm2").write_text("200\n")
    assert _run_helper(tmp_path, "mb_hwmon_set.sh", cpu / "pwm2_enable", 1) == 0 and (cpu / "pwm2").read_text() == "200\n"
    assert [_run_helper(tmp_path, "mb_hwmon_set.sh", cpu / "pwm3_enable", mode) for mode in (0, 2, 3)] == [2, 0, 2]
    # the graphics card: 30 percent, or back to its own control
    assert hardware.floor("gpu") == 30
    assert [_run_helper(tmp_path, "gpu_fan_set.sh", value) for value in (0, 29, 30, 100, 101, "auto", "030")] == [2, 2, 0, 0, 2, 0, 2]
    assert (tmp_path / "gpu.log").read_text().split() == ["30", "100", "auto"]


def test_a_request_below_a_lower_limit_is_raised_to_it_and_full_speed_stays_full_speed(tmp_path):
    """Every path to a fan goes through these writers: the sliders, a preset, the start-up apply,
    the undo after a failed Apply."""
    from hardware_hub import hardware
    chips = _fake_hwmon(tmp_path)
    nvml = MagicMock()
    with patch.object(hardware, "_hwmon", lambda name: str(chips[name]) if name in chips else None), \
            patch.object(hardware, "pynvml", nvml, create=True), patch.object(hardware, "_nvml_ok", True):
        pump, board = chips["kraken2023elite"], chips["it8689_900a090a"]
        assert hardware.kraken_set_pump(0) and (pump / "pwm1").read_text() == "51\n"       # 20 percent
        assert hardware.kraken_set_pump(100) and (pump / "pwm1").read_text() == "255\n"    # the developer's setting, as it was
        assert hardware.kraken_set_fan(0) and (pump / "pwm2").read_text() == "0\n"         # the radiator fan may stand
        assert hardware.motherboard_set("it8689_900a090a:1", 60) and (board / "pwm1").read_text() == "178"   # CPU_FAN: 70
        assert hardware.motherboard_set("it8689_900a090a:2", 0) and (board / "pwm2").read_text() == "76"     # SYS_FAN1: 30
        assert hardware.motherboard_set("it8689_900a090a:1", 100) and (board / "pwm1").read_text() == "255"
        assert not hardware.motherboard_set("it87952_900a090a:1", 100) and \
            (chips["it87952_900a090a"] / "pwm1").read_text() == "128\n"                                       # the second chip: none (N3)
        for asked, sent in ((0, 30), (29, 30), (55, 55), (100, 100)):
            assert hardware.gpu_set_fan(asked)
            assert nvml.nvmlDeviceSetFanSpeed_v2.call_args.args[1:] == (0, sent)
        # A pump found on the driver's own curve: the helper will not put it back there (it cannot
        # see that curve), so the hand-back gives it full speed, on every path (N3).
        through_helper = []

        def helper(path, data, *more):  # as the root helper: it writes what it allows
            through_helper.append((Path(path).name, data.strip()))
            allowed = not (path.endswith("pwm1_enable") and data.strip() == b"2")
            if allowed:
                Path(path).write_bytes(data.strip())
            return allowed

        with patch.object(hardware, "_write", side_effect=PermissionError), \
                patch.object(hardware, "_write_pkexec", helper):
            assert hardware.kraken_set_auto(force=True)
        assert through_helper == [("pwm1_enable", b"0"), ("pwm2_enable", b"0")]


def test_the_start_up_apply_of_a_low_preset_stops_at_the_lower_limits(tmp_path):
    """Silent asked for 60 percent on every board header at start-up, the processor fan among them."""
    from types import SimpleNamespace
    from hardware_hub import config, hardware, main_window
    chips = _fake_hwmon(tmp_path)
    cfg = {**deepcopy(config.DEFAULT), "last_preset": "silent", "applied_parts": ["fans"]}  # the user once applied Silent
    window = SimpleNamespace(changes=SimpleNamespace(applied=cfg), fans_tab=object(), _set_busy=lambda busy: None,
                             _start_daemon_bg=lambda: None, _start_header_clock=lambda: None)  # the start-up apply needs no more of the window
    nvml = MagicMock()
    with patch.object(hardware, "_hwmon", lambda name: str(chips[name]) if name in chips else None), \
            patch.object(hardware, "pynvml", nvml, create=True), patch.object(hardware, "_nvml_ok", True), \
            patch.object(main_window, "off_ui", lambda call, *args, **kwargs: call(*args, **kwargs)), \
            patch.object(main_window, "cooling", lambda call, *args, **kwargs: call(*args, **kwargs), create=True), \
            patch.object(main_window, "waiting", lambda: False), \
            patch.object(main_window, "kraken_available", lambda: False):  # no display: this is about the fans
        main_window.MainWindow._apply_startup_settings(window)
    duty = lambda chip, n: int((chips[chip] / f"pwm{n}").read_text())
    assert cfg["fan_presets"]["silent"]["motherboard"] == 60
    assert duty("it8689_900a090a", 1) == 178  # CPU_FAN: 70 percent, not the preset's 60
    assert [duty("it8689_900a090a", n) for n in (2, 3, 4, 5)] == [153] * 4  # the others: the preset's 60 percent
    assert [duty("it87952_900a090a", n) for n in (1, 2, 3)] == [128] * 3  # the second chip's: left to the BIOS (N3)
    assert duty("kraken2023elite", 1) >= 51 and nvml.nvmlDeviceSetFanSpeed_v2.call_args.args[2] >= 30


# ---------------------------------------------------------------------------
# F5: every fan the app took goes back, on exit and after a crash
# ---------------------------------------------------------------------------
@contextmanager
def _fake_machine(folder):
    """Stand-ins for everything a fan write reaches: the hwmon folders of the pump and the two
    board chips (_fake_hwmon), the card's NVML, and the app's list of held fans with its file."""
    from hardware_hub import hardware
    chips, nvml, held_file = _fake_hwmon(folder), MagicMock(), folder / "hardware-hub.held"
    with ExitStack() as mocks:
        for name, value in (("_hwmon", lambda name: str(chips[name]) if name in chips else None), ("pynvml", nvml),
                            ("_nvml_ok", True), ("HELD_FILE", held_file), ("_held", {}), ("_left", set())):
            mocks.enter_context(patch.object(hardware, name, value, create=True))
        yield SimpleNamespace(hardware=hardware, chips=chips, nvml=nvml, held_file=held_file)


def _modes(chips):
    """Who drives each fan of the stand-in machine, as its chip says it: "1" is a fixed speed set by a
    program; "2" the BIOS curve (board) or the driver's own curve (cooler); "0" on the cooler is the
    driver's full speed with nobody managing it."""
    cooler = chips["kraken2023elite"]
    found = {"pump": (cooler / "pwm1_enable").read_text().strip(), "fan": (cooler / "pwm2_enable").read_text().strip()}
    for chip, nodes in HEADERS.items():
        found.update({f"{chip}:{n}": (chips[chip] / f"pwm{n}_enable").read_text().strip() for n in range(1, nodes + 1)})
    return found


def _take_the_fans(hardware):
    """What an Apply on the Fans page does: the cooler, the card and two board headers at fixed
    speeds. Returns what the app then holds."""
    assert hardware.kraken_set_pump(40) and hardware.kraken_set_fan(30) and hardware.gpu_set_fan(45)
    assert hardware.motherboard_set("it8689_900a090a:1", 80) and hardware.motherboard_set("it8689_900a090a:2", 50)
    return {"pump": 40, "fan": 30, "gpu": 45, "it8689_900a090a:1": 80, "it8689_900a090a:2": 50}


@contextmanager
def _the_app_without_its_window(main_window, session=lambda: None, window_built=lambda: None,
                                close_display=lambda: None, close_lights=lambda: None):
    """main() as it runs, with stand-ins for Qt and the window: `session` is what happens while the
    app is up, then main() goes through its real exit, where the display page's close is
    `close_display` and the lighting server's `close_lights`. Yields the instance lock and server,
    and the stand-in for Qt's application (qt)."""
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    qt = MagicMock()
    qt.exec.side_effect = lambda: session() or 0
    window = SimpleNamespace(display_tab=SimpleNamespace(shutdown=close_display), show=lambda: None)
    lock, server, end_now = MagicMock(), MagicMock(), MagicMock()
    # InputMarks too: a real QObject made by main() is kept by the traceback when its exit raises, and
    # the garbage collector can then free it on another thread (one a test lets go on afterwards), which
    # Qt does not survive (a segfault in a later test, 2026-12-25).
    with patch.object(main_window, "QApplication", return_value=qt), \
            patch.object(main_window, "InputMarks", MagicMock()), \
            patch.object(main_window, "_claim_instance", return_value=(lock, server)), \
            patch.object(main_window, "MainWindow", side_effect=lambda: window_built() or window), \
            patch.object(main_window, "_install_tray"), \
            patch.object(main_window, "_end_now", end_now, create=True), \
            patch.object(main_window, "stop_openrgb_daemon", side_effect=close_lights):
        yield SimpleNamespace(lock=lock, server=server, qt=qt, end_now=end_now)  # end_now: main()'s os._exit (X2)


@pytest.mark.parametrize("found, pump, fan", [("0", "0", "0"), ("1", "0", "0"), ("2", "0", "0")])
def test_on_exit_every_fan_the_app_took_is_handed_back(tmp_path, found, pump, fan):
    """Closing the app left the card's fan and the board fans at the fixed speed it had set, with
    nobody watching them. The cooler goes back to the driver's full speed, never to a fixed speed
    (found="1": what an earlier version left behind), and never to its curve, which the root helper
    refuses for both channels (N3 and F26)."""
    from hardware_hub import main_window
    with _fake_machine(tmp_path) as m:
        cooler = m.chips["kraken2023elite"]
        for node in ("pwm1_enable", "pwm2_enable"):  # how the app finds the cooler at its start
            (cooler / node).write_text(found + "\n")
        before, taken, during = _modes(m.chips), {}, {}

        def session():
            taken.update(_take_the_fans(m.hardware))
            m.hardware.kraken_status()  # the Fans page reads the cooler every 2 s; the old hand-back took what it
            # read then for "how the cooler was found", and so gave the pump back to the app's own fixed speed
            during.update(modes=_modes(m.chips),
                          listed=json.loads(m.held_file.read_text())["fans"] if m.held_file.exists() else None)

        with _the_app_without_its_window(main_window, session):
            assert main_window.main() == 0
        assert during["modes"] == {**before, **{fan: "1" for fan in taken if fan != "gpu"}}  # while it ran it held them
        # after its exit: the board headers on the BIOS curve again, the cooler handed back, the rest untouched
        assert _modes(m.chips) == {**before, "pump": pump, "fan": fan}
        m.nvml.nvmlDeviceSetDefaultFanSpeed_v2.assert_called_once()  # and the card's fan is the card's again
        assert during["listed"] == taken and m.hardware.held() == {} and not m.held_file.exists()


def test_after_a_crash_the_fans_the_dead_process_held_are_handed_back(tmp_path):
    """A process that is killed hands nothing back. It leaves a list of what it held: the service
    reads it once the process has ended (ExecStopPost), and so does the next start."""
    from hardware_hub import handback, main_window
    unit, launcher = (ROOT / "app" / "hardware-hub.service").read_text(), (ROOT / "run.sh").read_text()
    assert re.search(r"^ExecStopPost=\S+/run\.sh --hand-back$", unit, re.M)  # the service asks for it
    assert re.search(r'"--hand-back" \]; then\n\s+exec \.venv/bin/python -m hardware_hub\.handback\n', launcher)

    def dead(m):
        """The process is gone: its memory with it, the fans as it left them, and the file."""
        m.hardware._held.clear()

    with _fake_machine(tmp_path) as m:
        cooler = m.chips["kraken2023elite"]
        for node in ("pwm1_enable", "pwm2_enable"):
            (cooler / node).write_text("0\n")
        before = _modes(m.chips)
        # 1. under the service
        taken = _take_the_fans(m.hardware)
        left = json.loads(m.held_file.read_text())
        assert left["fans"] == taken
        dead(m)
        assert _modes(m.chips) == {**before, **{fan: "1" for fan in taken if fan != "gpu"}}
        assert handback.main() == 0
        assert _modes(m.chips) == before and m.nvml.nvmlDeviceSetDefaultFanSpeed_v2.call_count == 1
        assert not m.held_file.exists()
        # after a clean exit, or a second time: nothing is listed and nothing is written
        dead(m)
        marks = {path: path.stat().st_mtime_ns for chip in m.chips.values() for path in chip.iterdir()}
        assert handback.main() == 0
        assert marks == {path: path.stat().st_mtime_ns for chip in m.chips.values() for path in chip.iterdir()}
        assert m.nvml.nvmlDeviceSetDefaultFanSpeed_v2.call_count == 1
        # 2. without the service (started by hand): the next start gives them back before it builds its window
        _take_the_fans(m.hardware)
        dead(m)
        at_start = {}
        with _the_app_without_its_window(main_window, window_built=lambda: at_start.update(_modes(m.chips))):
            assert main_window.main() == 0
        assert at_start == before and m.nvml.nvmlDeviceSetDefaultFanSpeed_v2.call_count == 2
        # a list from before the machine was last started is void
        dead(m)
        m.held_file.write_text(json.dumps({**left, "boot": "an-earlier-start-of-the-machine"}))
        assert m.hardware.left_behind() is False and m.hardware.held() == {} and not m.held_file.exists()
        # one that cannot be read counts as held, and stays (F12, 2026-12-25: it was void until then)
        for unreadable in ("not a list", "[]", json.dumps({**left, "fans": {"no such fan": 40, "it8689_900a090a:9": 40}})):
            dead(m)
            m.hardware._unresolved.clear()  # a new process
            m.held_file.write_text(unreadable)
            assert m.hardware.left_behind() is True and m.hardware.held() == {} and m.held_file.read_text() == unreadable


# ---------------------------------------------------------------------------
# F5: the temperature fail-safe
# ---------------------------------------------------------------------------
CPU_HEADER, CASE_HEADER = "it8689_900a090a:1", "it8689_900a090a:2"


@contextmanager
def _fans_page(holds, temps, refuse=()):
    """The real Fans page on stand-ins. `holds` is the app's list of held fans, `temps` what the
    sensors read (0.0: no reading, as hardware.py reports one); a test changes both as it goes.
    Every fan write lands in `calls` and changes `holds` as the real writers do, unless `refuse`
    names it: (fan, "set") or (fan, "back"). A refused set leaves the fan's state unknown (None in
    `holds`), as with the real writers; a refused hand-back leaves the list as it was."""
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication
    from hardware_hub import config, fans_tab
    app = QApplication.instance() or QApplication([])
    calls, busy = [], [False]

    def set_to(fan):
        def write(percent):
            calls.append((fan, percent))
            if (fan, "set") in refuse:
                holds[fan] = None
                return False
            holds[fan] = percent
            return True
        return write

    def give_back(*fans):
        def write(*args, **kwargs):
            calls.append((fans[0], "back"))
            if (fans[0], "back") in refuse:
                return False
            for fan in fans:
                holds.pop(fan, None)
            return True
        return write

    def release_everything():  # the release-only helper: every fan back, or ("all", "back") refused
        calls.append(("all", "back"))
        if ("all", "back") in refuse:
            return False
        holds.clear()
        return True

    channels = [{"key": key, "name": key.split(":")[0], "number": int(key[-1]), "label": label, "rpm": 900,
                 "pwm": 204, "mode": 1} for key, label in ((CPU_HEADER, "CPU_FAN"), (CASE_HEADER, "SYS_FAN1"))]
    stand_ins = {
        "kraken_available": lambda: True, "gpu_available": lambda: True, "gpu_name": lambda: "GPU",
        "gpu_fan_percent": lambda: 45, "motherboard_channels": lambda: channels,
        "kraken_status": lambda: {"pump_rpm": 2000, "fan_rpm": 800, "coolant_temp_c": temps["liquid"], "pump_pwm": 102,
                                  "fan_pwm": 76, "pump_enable": 1, "fan_enable": 1},
        "gpu_temp": lambda: temps["gpu"], "cpu_temp": lambda: temps["cpu"],
        "held": lambda: dict(holds), "cooling_waiting": lambda: busy[0],
        "cooling": lambda call, *args, **kwargs: call(*args, **kwargs),
        "kraken_set_pump": set_to("pump"), "kraken_set_fan": set_to("fan"), "gpu_set_fan": set_to("gpu"),
        "kraken_set_auto": give_back("pump", "fan"), "gpu_set_auto": give_back("gpu"),
        "motherboard_set": lambda key, percent: give_back(key)() if percent is None else set_to(key)(percent),
        "release_everything": release_everything,
    }
    with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as temp, ExitStack() as mocks:
        mocks.enter_context(patch.object(config, "FILE", Path(temp) / "config.json"))
        for name, stand_in in stand_ins.items():
            mocks.enter_context(patch.object(fans_tab, name, stand_in, create=True))
        page = fans_tab.FansTab()
        for timer in page.findChildren(QTimer):
            timer.stop()
        said = []
        if hasattr(page, "alert"):
            page.alert.connect(lambda: said.append(page.failsafe))
        try:
            yield SimpleNamespace(page=page, calls=calls, busy=busy, said=said,
                                  chips=lambda: {fan: row["status"].text() for fan, row in page._rows().items()})
        finally:
            page.deleteLater()
            app.processEvents()


def _refresh(page, times):
    for _ in range(times):
        page._refresh()  # the page's 2 s clock, by hand


def test_the_fail_safe_sends_the_held_fans_to_full_speed_when_a_temperature_stays_high():
    """There was none: a fan held at a low fixed speed stayed there whatever the temperatures did."""
    from hardware_hub import fans_tab, hardware
    holds = {"pump": 100, "fan": 100, "gpu": 100, CPU_HEADER: 100, CASE_HEADER: 100}
    temps = {"cpu": 99.0, "liquid": 70.0, "gpu": 99.0}
    with _fans_page(holds, temps) as t:
        # The developer's settings: every fan the app holds is at full speed. There is nowhere higher to go.
        _refresh(t.page, 20)
        assert t.calls == [] and t.said == []
        # fans held below full speed and the temperatures as they should be: it watches, no more
        holds.update({"pump": 40, "fan": 30, "gpu": 45, CPU_HEADER: 80})
        temps.update(cpu=60.0, liquid=35.0, gpu=60.0)
        _refresh(t.page, 20)
        assert t.calls == []
        # the coolant gets hot and stays hot
        temps["liquid"] = 99.0
        checks = 0
        while not t.calls and checks < 50:
            t.page._refresh()
            checks += 1
        # every fan held below full speed goes to full speed; the header already there is left alone; the card
        # last, as at the hand-back (F34)
        assert t.calls == [("fan", 100), (CPU_HEADER, 100), ("pump", 100), ("gpu", 100)]
        assert checks == hardware.FAILSAFE_CHECKS == 5  # one check every 2 s: after 10 s, not at the first reading
        assert t.said == ["⚠ Coolant too hot · fans at full speed"]
        assert "the coolant temperature stayed too high" in t.page.failsafe_tip and "Apply sets them back" in t.page.failsafe_tip
        assert t.chips() == {"pump": fans_tab.FULL_SPEED, "fan": fans_tab.FULL_SPEED, "gpu": fans_tab.FULL_SPEED,
                             CPU_HEADER: fans_tab.FULL_SPEED, CASE_HEADER: ""}
        assert not t.page.cooling_uncertain
        _refresh(t.page, 20)  # still hot, and everything is at full speed: nothing more to do or to say
        assert len(t.calls) == 4 and len(t.said) == 1
        # Apply is the user's word again: back to the speeds the fans were held at, and the notice goes
        t.calls.clear()
        temps["liquid"] = 35.0
        t.page.end_failsafe()
        assert t.calls == [("fan", 30), ("gpu", 45), (CPU_HEADER, 80), ("pump", 40)]
        assert t.said[-1] == "" and t.page.failsafe_tip == "" and t.chips()["pump"] == fans_tab.APPLIED
        # a short peak is not a fault: four checks at the limit, one below it, four at the limit again
        t.calls.clear()
        limit = float(hardware.FAILSAFE_C["gpu"])
        for reading in [limit] * 4 + [limit - 1] + [limit] * 4:
            temps["gpu"] = reading
            t.page._refresh()
        assert t.calls == []
        t.page._refresh()  # the fifth in a row
        assert len(t.calls) == 4 and t.said[-1] == "⚠ GPU too hot · fans at full speed"


@pytest.mark.parametrize("fan, sensor, notice", [("gpu", "cpu", "⚠ CPU: no reading · fans at full speed"),
                                                 ("gpu", "gpu", "⚠ GPU: no reading · fans at full speed"),
                                                 ("pump", "liquid", "⚠ Coolant: no reading · fans at full speed")])
def test_the_fail_safe_acts_when_a_temperature_cannot_be_read(fan, sensor, notice):
    holds, temps = {fan: 45}, {"cpu": 60.0, "liquid": 35.0, "gpu": 60.0}
    with _fans_page(holds, temps) as t:
        _refresh(t.page, 20)
        assert t.calls == []
        temps[sensor] = 0.0  # what hardware.py reports for a sensor that gives nothing
        _refresh(t.page, 4)
        assert t.calls == []  # not at the first missing reading
        t.busy[0] = True  # an Apply run is writing just when the fail-safe comes due
        _refresh(t.page, 3)
        assert t.calls == []  # not into that run
        t.busy[0] = False
        t.page._refresh()  # right after it
        assert t.calls == [(fan, 100)] and holds == {fan: 100} and t.said == [notice]
        assert "temperature could not be read" in t.page.failsafe_tip


def test_a_fan_that_does_not_take_full_speed_is_handed_back_and_one_that_takes_neither_raises_the_alert():
    from hardware_hub import fans_tab
    holds, temps = {"gpu": 45, "pump": 40}, {"cpu": 99.0, "liquid": 35.0, "gpu": 60.0}
    # the release-only helper refused too: not installed, as on a machine set up before it (F25)
    with _fans_page(holds, temps, refuse={("gpu", "set"), ("pump", "set"), ("pump", "back"), ("all", "back")}) as t:
        _refresh(t.page, 5)
        assert t.calls == [("pump", 100), ("pump", "back"), ("gpu", 100), ("gpu", "back"), ("all", "back")]  # the card last
        assert t.chips()["gpu"] == fans_tab.HANDED_BACK and t.chips()["pump"] == fans_tab.FAILED
        assert t.page.unverified == {"pump"} and holds == {"pump": None}  # the window's cooling alert stands (main_window)
        _refresh(t.page, 5)  # the pump is still held low and it is still hot: it tries again
        assert t.calls[5:] == [("pump", 100), ("pump", "back"), ("all", "back")]


def test_the_fail_safe_judges_a_fan_by_the_temperatures_it_is_there_for_and_its_numbers_stand_in_one_place():
    from hardware_hub import fans_tab, hardware
    limits, cool = hardware.FAILSAFE_C, {"cpu": 50.0, "liquid": 30.0, "gpu": 50.0}
    assert set(limits) == {"cpu", "liquid", "gpu"} and all(40 <= limit <= 95 for limit in limits.values())
    assert hardware.failsafe_cause(set(), {"cpu": 105.0, "liquid": 80.0, "gpu": 0.0}) is None  # nothing held below full speed
    for fans, sensor in (({"gpu"}, "gpu"), ({"gpu"}, "cpu"), ({"pump"}, "liquid"), ({"fan"}, "liquid"),
                         ({"pump"}, "cpu"), ({CASE_HEADER}, "cpu")):
        assert hardware.failsafe_cause(fans, cool) is None
        assert hardware.failsafe_cause(fans, {**cool, sensor: limits[sensor] - 0.1}) is None
        assert hardware.failsafe_cause(fans, {**cool, sensor: float(limits[sensor])}) == (sensor, "hot")
        for nothing in (0.0, None):
            assert hardware.failsafe_cause(fans, {**cool, sensor: nothing}) == (sensor, "unread")
        assert hardware.failsafe_cause(fans, {name: value for name, value in cool.items() if name != sensor}) == (sensor, "unread")
    # not by one it is not there for: the card's fan does not answer for the coolant, a board fan for neither
    assert hardware.failsafe_cause({"gpu"}, {**cool, "liquid": 99.0}) is None
    assert hardware.failsafe_cause({CASE_HEADER}, {"cpu": 50.0, "liquid": 99.0, "gpu": 99.0}) is None
    # one place: no other module of the app sets limits of its own
    package = ROOT / "app" / "hardware_hub"
    assert [path.name for path in package.glob("*.py") if re.search(r"^\s*FAILSAFE_C(HECKS)?\s*=", path.read_text(), re.M)] == ["hardware.py"]
    assert fans_tab.failsafe_cause is hardware.failsafe_cause


def test_the_window_says_what_the_fail_safe_did_on_every_page_until_apply():
    from hardware_hub import fans_tab
    from test_fixlist_1216 import whole_window
    holds = {"gpu": 45}  # the app's list of held fans; the card's writer notes what it set, as the real one does

    def noted(percent, record):
        holds["gpu"] = percent
        return record(percent)

    with whole_window() as w, patch.object(fans_tab, "held", side_effect=lambda: dict(holds), create=True), \
            patch.object(fans_tab, "gpu_set_fan", side_effect=lambda percent, record=fans_tab.gpu_set_fan: noted(percent, record)), \
            patch.object(fans_tab, "cpu_temp", return_value=50.0, create=True):
        window, chip = w.window, w.window.apply_status
        fan_writes = lambda: [(call.name, call.args) for call in w.calls if call.name in ("gpu_set_fan", "gpu_set_auto")]
        fans_tab.gpu_temp.return_value = 99.0
        _refresh(window.fans_tab, 5)
        assert fan_writes() == [("gpu_set_fan", (100,))]
        assert all(call.thread.startswith("cooling") for call in w.calls if call.name == "gpu_set_fan")  # off the window's thread, on the fans' own (F34)
        for name in window.tab_names:  # in the title row, whatever page is open
            window._switch_tab(name)
            assert not chip.isHidden() and chip.text() == "⚠ GPU too hot · fans at full speed" and chip.objectName() == "statusErr"
        assert "the GPU temperature stayed too high" in chip.toolTip()
        window.display_tab.bright_slider.setValue(55)  # an edit waiting for Apply does not take the notice away
        assert window.changes.pending and not chip.isHidden() and chip.text().endswith("fans at full speed")
        window.discard_changes()
        assert not chip.isHidden()
        # Apply with nothing staged: the fan goes back to the speed it was held at, and that is all this click does
        w.calls.clear()
        window.apply_changes()
        assert fan_writes() == [("gpu_set_fan", (45,))] and not window._lcd_recovery_pending
        assert chip.isHidden() and window.fans_tab.failsafe == "" and not window._busy


# ---------------------------------------------------------------------------
# F4: nothing is written that the user has not applied; applying at the start is a switch
# ---------------------------------------------------------------------------
# What a start has always written, in this order (tests/test_fixlist_1216.py, fix 4), with the
# values of the helper's config: the Full preset, the default colour, brightness and orientation.
# The pump and the radiator fan in percent since 2026-12-24 (N7): 100, the same 255 of 255 as before.
STARTUP = [("kraken_set_pump", (100,)), ("kraken_set_fan", (100,)), ("gpu_set_fan", (100,)), ("ensure_openrgb_daemon", ()),
           ("set_all_rgb", ("#9B30E0",)), ("kraken_set_brightness", (80,)), ("kraken_set_orientation", (0,))]
FACE = ["kraken_apply_display_base", "set_lcd_sensor_frame"]  # the pump display page puts the saved face on the glass


def _sent(w):
    return [(call.name, call.args) for call in w.calls]


def _let_the_start_pass(w, seconds=0.7):
    """What the app does by itself after a start: the half second until the start-up apply comes
    due, then one turn of every clock of the three pages (the helper stopped them: by hand)."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        w.app.processEvents()
        time.sleep(0.01)
    window, page = w.window, w.window.display_tab
    window.fans_tab._refresh()
    window.rgb_tab._check_daemon_changed()
    for clock in (page._refresh, page._sensor_read_tick, page._sensor_tick, page._tick_lcd_selfheal, page._push_live,
                  page._restore_display, page._queue_display_base, page._check_usb_reconnect, page._animation_tick,
                  page._stream_frame_wanted):
        clock()
    for _ in range(5):
        w.app.processEvents()


def _move(window, fan, percent):
    window.fans_tab._rows()[fan]["slider"].setValue(percent)
    window.fans_tab._on_slider(fan)


@pytest.mark.parametrize("file, switch, parts", [
    (None, False, []),  # a machine without settings
    ({"theme": "paper"}, False, []),  # only a choice was ever saved: no Apply, nothing of the user's
    ({"last_preset": "full"}, True, ["fans", "lights", "display"]),  # an Apply saved it before the switch existed: as always
    ({"last_preset": "full", "apply_on_start": False}, False, ["fans", "lights", "display"]),  # ... and the switch was turned off
    ({"last_preset": "custom", "applied_parts": ["lights"], "apply_on_start": True}, True, ["lights"]),
    ({"last_preset": "custom", "applied_parts": ["display", "fans"], "apply_on_start": False}, False, ["fans", "display"]),
    ({"last_preset": "custom", "applied_parts": ["fans"]}, False, ["fans"]),  # no word of the switch in a new file: off
    ({"last_preset": "full", "applied_parts": "fans", "apply_on_start": "yes"}, False, []),  # nonsense means no
    ({"last_preset": "full", "applied_parts": ["fans", "bogus", 3, ["lights"]], "apply_on_start": 1}, False, ["fans"]),
    ([1, 2], False, []),
])
def test_the_switch_and_the_applied_parts_as_a_config_file_gives_them(tmp_path, file, switch, parts):
    from hardware_hub import config
    with patch.object(config, "FILE", tmp_path / "config.json"):
        if file is not None:
            config.FILE.write_text(json.dumps(file))
        loaded = config.load()
        assert (loaded["apply_on_start"], loaded["applied_parts"]) == (switch, parts)
        assert (config.FILE.read_text() if file is not None else None) == (json.dumps(file) if file is not None else None)  # reading changes no file


def test_on_a_machine_without_settings_nothing_is_written_until_apply_and_then_only_what_was_applied():
    from hardware_hub import config, nzxt_display_tab as display
    from test_fixlist_1216 import whole_window
    with whole_window(saved=False, settle=False, clock=True) as w:
        window, chip = w.window, w.window.apply_status
        _let_the_start_pass(w)
        # no fan, no light, no lighting server, no picture, not even the pump's USB connection; and no config file
        assert w.calls == [] and display.initialize_kraken_ring.call_count == 0 and not config.FILE.exists()
        assert not window.start_check.isChecked() and window.start_check.accessibleName() == "Apply my settings when the app starts"
        for name in window.tab_names:  # the window says so, whatever page is open
            window._switch_tab(name)
            assert not chip.isHidden() and chip.text() == "Nothing applied yet"
        assert window.display_tab.push_status.text() == "Preview only · not sent to LCD"
        # the first Apply, with one fan moved: that fan is written and nothing else
        _move(window, "gpu", 60)
        window.apply_changes()
        assert _sent(w) == [("gpu_set_fan", (60,))] and display.initialize_kraken_ring.call_count == 0
        assert chip.isHidden() and not window.changes.pending
        saved = json.loads(config.FILE.read_text())
        assert (saved["applied_parts"], saved["apply_on_start"], saved["fan_manual"]) == (["fans"], False, {"gpu": 60})
        # and it stays so: the pages' clocks send nothing, and a later fan Apply does not bring the pump display along
        w.calls.clear()
        _let_the_start_pass(w, 0)
        _move(window, "pump", 40)
        window.apply_changes()
        assert _sent(w) == [("kraken_set_pump", (40,))] and display.initialize_kraken_ring.call_count == 0
        assert json.loads(config.FILE.read_text())["fan_manual"] == {"gpu": 60, "pump": 40}


def test_a_failed_first_apply_hands_the_fans_back_instead_of_writing_a_default_preset():
    from hardware_hub import config, fans_tab
    from test_fixlist_1216 import whole_window
    with whole_window(saved=False) as w:
        window = w.window
        _move(window, "pump", 40)
        _move(window, "gpu", 60)
        with patch.object(fans_tab, "gpu_set_fan", return_value=False):
            window.apply_changes()
        # the pump was written, the card refused: both go back to their own control (Balanced is on show, and is nobody's choice)
        assert _sent(w) == [("kraken_set_pump", (40,)), ("gpu_set_auto", ()), ("kraken_set_auto", ())]
        assert window.changes.pending and not config.FILE.exists()


def test_a_part_the_user_never_applied_is_not_written_at_the_next_start_either():
    """Fans were applied once, lights and pump display never. With the switch on, the start writes the fans."""
    from hardware_hub import config, nzxt_display_tab as display
    from test_fixlist_1216 import whole_window
    with whole_window(switch=True, parts=["fans"], settle=False, clock=True) as w:
        _let_the_start_pass(w)
        assert _sent(w) == STARTUP[:3] and display.initialize_kraken_ring.call_count == 0  # no lighting server, no light, no picture
        assert w.window.apply_status.isHidden()
        # the first light the user applies makes the lights his: from the next start on they are applied too
        w.calls.clear()
        w.window.rgb_tab.stage_all("#00ff00", "static")
        w.window.apply_changes()
        assert [name for name, _ in _sent(w)] == ["set_all_rgb"]
        assert json.loads(config.FILE.read_text())["applied_parts"] == ["fans", "lights"]
    with whole_window(switch=True, parts=["fans", "lights"], settle=False, clock=True) as w:
        _let_the_start_pass(w)
        assert _sent(w) == STARTUP[:5] and display.initialize_kraken_ring.call_count == 0
        # a bare Apply asks for the pump display's face; an Apply of display edits makes the display his
        w.calls.clear()
        w.window.display_tab.bright_slider.setValue(55)
        w.window.apply_changes()
        assert display.initialize_kraken_ring.call_count == 1
        assert [name for name, _ in _sent(w)] == ["kraken_set_brightness", "kraken_apply_display_base", "set_lcd_sensor_frame"]
        assert json.loads(config.FILE.read_text())["applied_parts"] == ["fans", "lights", "display"]


def test_settings_saved_before_the_switch_existed_are_applied_at_the_start_as_they_always_were():
    """The developer's case: an Apply saved the config before the switch existed. The switch comes up on."""
    from hardware_hub import config, nzxt_display_tab as display
    from test_fixlist_1216 import whole_window
    with whole_window(settle=False, clock=True) as w:
        before = config.FILE.read_bytes()
        assert "apply_on_start" not in json.loads(before) and "applied_parts" not in json.loads(before)
        window = w.window
        assert window.start_check.isChecked() and window.apply_status.isHidden()
        end = time.monotonic() + 0.7
        while time.monotonic() < end:
            w.app.processEvents()
            time.sleep(0.01)
        # the pump display page opens its connection and sends the saved face, the start-up apply writes the rest
        assert display.initialize_kraken_ring.call_count == 1
        assert [name for name, _ in _sent(w)][:2] == FACE and _sent(w)[2:] == STARTUP
        assert config.FILE.read_bytes() == before  # and his file is as it was: reading it migrates nothing on disk
        # the switch: saved at once, no edit, no device call; an Apply keeps it
        w.calls.clear()
        window.start_check.setChecked(False)
        assert w.calls == [] and not window.changes.pending and window.apply_status.isHidden()
        saved = json.loads(config.FILE.read_text())
        assert saved["apply_on_start"] is False and "applied_parts" not in saved and saved["last_preset"] == "full"
        _move(window, "gpu", 60)
        window.apply_changes()
        saved = json.loads(config.FILE.read_text())
        assert (saved["apply_on_start"], saved["applied_parts"]) == (False, ["fans", "lights", "display"])


def test_with_the_switch_off_the_saved_settings_wait_for_the_first_apply():
    """The same config with the switch turned off: nothing at the start, all of it at the first Apply."""
    from hardware_hub import nzxt_display_tab as display
    from test_fixlist_1216 import whole_window
    with whole_window(switch=False, settle=False, clock=True) as w:
        window, chip = w.window, w.window.apply_status
        _let_the_start_pass(w)
        assert w.calls == [] and display.initialize_kraken_ring.call_count == 0
        assert not window.start_check.isChecked() and not chip.isHidden() and chip.text() == "Nothing applied yet"
        window.start_check.setChecked(True)  # turning it on says what the next start does; this session stays as it is
        _let_the_start_pass(w, 0)
        assert w.calls == [] and not chip.isHidden()
        window.apply_changes()  # nothing staged: "apply my settings", then the face
        assert display.initialize_kraken_ring.call_count == 1
        assert _sent(w)[:len(STARTUP)] == STARTUP and [name for name, _ in _sent(w)][len(STARTUP):] == ["set_lcd_sensor_frame"]
        # off the window's thread, as at a start: the fan writes on the fans' own, the rest on the device worker (F34)
        assert [call.thread.split("_")[0] for call in w.calls[:len(STARTUP)]] == ["cooling"] * 3 + ["device"] * 4
        assert chip.text() != "Nothing applied yet" and not window._dormant and not window._busy  # the chip now says how the face went
        w.calls.clear()
        window.apply_changes()  # a second click is an ordinary one: the face again, no second start-up apply
        assert [name for name, _ in _sent(w)] == ["set_lcd_sensor_frame"]
