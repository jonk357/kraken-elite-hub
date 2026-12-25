# SPDX-License-Identifier: GPL-3.0-or-later
"""Hardware Hub — Fans tab: Kraken pump/fan + GPU + motherboard fans."""
import logging
from PySide6.QtCore import Qt, QTimer, Signal

log = logging.getLogger(__name__)
from PySide6.QtWidgets import (
    QWidget, QBoxLayout, QGridLayout, QVBoxLayout, QHBoxLayout, QLabel, QSlider, QPushButton,
    QComboBox, QFrame, QGroupBox, QProgressBar, QSizePolicy, QScrollArea, QSpacerItem
)
from PySide6.QtGui import QFont

from .hardware import (
    kraken_available, kraken_status, kraken_set_pump, kraken_set_fan,
    kraken_set_auto, gpu_available, gpu_fan_percent, gpu_set_fan, gpu_set_auto,
    gpu_name, gpu_temp, motherboard_channels, motherboard_set, floor,
    cpu_temp, held, unresolved, failsafe_cause, release_everything, FAILSAFE_CHECKS,
)
from .config import load as load_config, PendingChanges
from .device_worker import cooling, cooling_waiting  # fan writes have a thread of their own (F34)
from .lcd_render import shown_temp, unit_mark
from .style import Chip, device_header

# Words on a fan row's chip after a write (design SPEC 8.4, the design proposal; they were
# "✓ applied" and "✗ failed"). The leading symbol only picks the chip's icon; it is not shown.
APPLIED, FAILED = "✓ Applied", "✗ Couldn't apply"
WAITING, APPLYING = "Waiting", "Applying…"  # a row's chip during a run, before its result (SPEC 5.1)
# What the window says once the temperature fail-safe has acted (its numbers: hardware.FAILSAFE_C):
# FAILSAFE in the title row on every page with FAILSAFE_TIP as its tooltip, FULL_SPEED or HANDED_BACK
# on the row of each fan it changed. The second half of the notice says what those fans do now, as
# the list of held fans has it: at full speed, handed back, or both (FAILSAFE_FANS, FAILSAFE_NOW). A
# fan whose state is not known is the cooling alert's (MainWindow._show_alerts), whatever the notice says.
# New words of the safety rounds 2026-12-23 and 2026-12-24 ("fans handed back", "fans at full speed
# or handed back" and the two sentences for them); the design review has not seen them yet. No temperature
# figure stands in them, so the Celsius/Fahrenheit switch does not apply.
SENSORS = {"cpu": "CPU", "liquid": "Coolant", "gpu": "GPU"}
FAILSAFE = {"hot": "⚠ {sensor} too hot · {fans}", "unread": "⚠ {sensor}: no reading · {fans}"}
FAILSAFE_FANS = {"full": "fans at full speed", "back": "fans handed back", "both": "fans at full speed or handed back",
                 "none": "cooling unverified"}
FAILSAFE_TIP = "Hardware Hub held a fan below full speed and the {sensor} temperature {what}. {now}"
FAILSAFE_NOW = {"full": "Every fan it held below full speed now runs at full speed. Apply sets them back.",
                "back": "Every fan it held below full speed is handed back to its own control. Apply sets them back.",
                "both": "Every fan it held below full speed now runs at full speed or is handed back to its own "
                        "control. Apply sets them back.",
                "none": "It could not set them to full speed or hand them back. Check fan speeds and temperatures now."}
FAILSAFE_WHAT = {"hot": "stayed too high", "unread": "could not be read"}
FULL_SPEED, HANDED_BACK = "⚠ Full speed", "⚠ Handed back"


def preset_targets(cfg: dict, name: str, fans) -> dict:
    """{fan: percent} that preset `name` (as the config names it) sets on each of `fans` it has a number for.

    The one conversion for a click on a preset, the start-up apply and the undo of a failed run
    (N7, F27). A named preset gives the pump and the radiator fan as duties of 255
    (kraken_pump, kraken_fan) and the card and every board header in percent (gpu, motherboard).
    Custom gives the percent Apply saved for each fan, under the fan's own name (fan_manual). Each
    within the fan's lower limit and 100, as its slider holds it."""
    if name == "custom":
        saved = cfg.get("fan_manual", {})
        found = {key: saved.get(key) for key in fans}
    else:
        preset = cfg.get("fan_presets", {}).get(name, {})
        fields = {"pump": "kraken_pump", "fan": "kraken_fan", "gpu": "gpu"}
        found = {key: preset.get(fields.get(key, "motherboard")) for key in fans}
        found = {key: value if value is None or key not in ("pump", "fan") else round(value * 100 / 255)
                 for key, value in found.items()}
    return {key: min(100, max(floor(key), value)) for key, value in found.items() if value is not None}


def _reading(header, caption, unit):
    """A live reading at the right of a card's header: caption, value, unit. Returns the value label.

    Its `unit` is the label beside it; FansTab._show_temp writes both.
    """
    header.addWidget(QLabel(caption, objectName="label"))
    value = QLabel("—", objectName="reading")
    value.unit = QLabel(unit_mark(unit), objectName="reading")
    figure = QHBoxLayout()  # the number and its unit stand close together
    figure.setSpacing(4)
    figure.addWidget(value)
    figure.addWidget(value.unit)
    header.addLayout(figure)
    return value


class FansTab(QWidget):
    alert = Signal()  # the fail-safe has acted, or an Apply has ended its notice: the window shows `failsafe`

    def __init__(self, changes=None):
        super().__init__()
        self.changes = changes or PendingChanges()
        self.cooling_uncertain = False  # Sticky until the operator verifies physical RPM/temps.
        self.failsafe = self.failsafe_tip = ""  # what the fail-safe did; stays until the next Apply
        # Fans the app holds whose state it does not know (hardware.held() says None): a write to
        # them was refused or failed half-way. While there is one the window's cooling alert stands
        # (MainWindow._show_alerts) and the fail-safe tries again; _failsafe_check keeps it current.
        self.unverified = set()
        self._failsafe_checks = 0  # checks in a row with a watched temperature high or unread, or a fan's speed not known
        self._failsafe_cause = None  # (sensor, "hot" or "unread") of the last time a temperature made it act
        self._raised = {}  # {fan: the percent it was held at} for every fan the fail-safe changed for a temperature
        self.setObjectName("tabPage")
        self._current_preset = None
        self._build_ui()
        self._restore_config()
        self.changes.register("fans.preset", self.preset_combo.currentText())
        for key, row in self._rows().items():
            self.changes.register(f"fans.{key}", row["slider"].value())
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._refresh)
        self.timer.start(2000)  # 2s refresh

    def _restore_config(self):
        """Restore the applied snapshot without sending any pending edits to fans."""
        cfg = self.changes.applied
        last = cfg.get('last_preset', 'balanced')
        # Startup restores only the saved preset; the chrome applies on user change.
        self.preset_combo.blockSignals(True)
        self.preset_combo.setCurrentText(last.title() if last != 'auto (bios)' else 'Auto (BIOS)')
        self.preset_combo.blockSignals(False)
        self._current_preset = self.preset_combo.currentText()
        targets = preset_targets(cfg, last, self._rows())
        for key, row in self._rows().items():
            if key in targets:
                row["slider"].setValue(max(row["slider"].minimum(), targets[key]))

    def _rows(self):
        return {**getattr(self, "kraken_rows", {}),
                **({"gpu": self.gpu_row} if hasattr(self, "gpu_row") else {}),
                **self.motherboard_rows}

    def _build_ui(self):
        # Fan headers extend below short windows; keep every slider reachable.
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(scroll)
        content = QWidget()
        scroll.setWidget(content)
        root = QVBoxLayout(content)
        root.setObjectName("pageRoot")  # margins and gaps come from the theme (style.restyle)

        # The existing selector is hosted in MainWindow's Active Profile chrome.
        self.preset_combo = QComboBox()
        self.preset_combo.addItems(["Custom", "Quiet", "Balanced", "Game", "Silent", "Full", "Auto (BIOS)"])
        self.preset_combo.currentTextChanged.connect(self._on_preset)

        # Each cooler/controller gets a CAM device row inside its own card.
        if kraken_available():
            k_group = QGroupBox()
            k_group.setObjectName("card")
            k_layout = QVBoxLayout(k_group)
            header = device_header("Kraken Elite", "Liquid cooler · pump and radiator fan", "cooler")
            self.coolant_label = _reading(header, "Coolant temp", self.changes.applied.get("temp_unit"))  # the live reading, at the right of the header
            k_layout.addLayout(header)

            # Pump
            pump_row = self._fan_row("pump", "Pump", floor("pump"), 100)
            k_layout.addLayout(pump_row["layout"])
            # Fan
            fan_row = self._fan_row("fan", "Cooler Fan", floor("fan"), 100)
            k_layout.addLayout(fan_row["layout"])

            self.kraken_rows = {"pump": pump_row, "fan": fan_row}
            root.addWidget(k_group)
        else:
            offline = QGroupBox()
            offline.setObjectName("card")
            offline_layout = QVBoxLayout(offline)
            offline_layout.addLayout(device_header("Kraken Elite", "Liquid cooler · pump and radiator fan", "cooler"))
            na = Chip("Kraken Elite hwmon not detected", "statusErr")
            offline_layout.addWidget(na, 0, Qt.AlignmentFlag.AlignLeft)
            root.addWidget(offline)

        # GPU group
        if gpu_available():
            g_group = QGroupBox()
            g_group.setObjectName("card")
            g_layout = QVBoxLayout(g_group)
            header = device_header("GPU Cooling", gpu_name(), "gpu")
            self.gpu_temp_label = _reading(header, "GPU temp", self.changes.applied.get("temp_unit"))
            g_layout.addLayout(header)
            gpu_row = self._fan_row("gpu", "GPU Fan", floor("gpu"), 100)
            g_layout.addLayout(gpu_row["layout"])
            self.gpu_row = gpu_row
            root.addWidget(g_group)
        else:
            offline = QGroupBox()
            offline.setObjectName("card")
            offline_layout = QVBoxLayout(offline)
            offline_layout.addLayout(device_header("GPU Cooling", "NVIDIA fan control", "gpu"))
            na = Chip("GPU fan control unavailable (NVML not loaded)", "statusWarn")
            offline_layout.addWidget(na, 0, Qt.AlignmentFlag.AlignLeft)
            root.addWidget(offline)

        # Motherboard group: enumerate both ITE chips by name, never hwmon slot.
        m_group = QGroupBox()
        m_group.setObjectName("card")
        m_layout = QVBoxLayout(m_group)
        m_layout.addLayout(device_header("Motherboard Fans", "Gigabyte Z790 AORUS MASTER X", "board"))
        self.motherboard_rows = {}
        for channel in motherboard_channels():
            key = channel["key"]
            min_pct = floor(key)  # the lower limits live in hardware.py, one table for every path
            row = self._fan_row(key, channel["label"], min_pct, 100)
            row["slider"].setValue(max(min_pct, round(channel["pwm"] * 100 / 255)))
            self._render_motherboard_readback(row, channel)
            row["slider"].setToolTip(channel["name"] + f" / pwm{channel['number']}")
            m_layout.addLayout(row["layout"])
            self.motherboard_rows[key] = row
        if not self.motherboard_rows:
            warn = Chip("ITE hwmon not detected — motherboard fan control is unavailable", "statusWarn")
            m_layout.addWidget(warn, 0, Qt.AlignmentFlag.AlignLeft)
        root.addWidget(m_group)

        root.addStretch()

    def _fan_row(self, key: str, label: str, min_pct: int, max_pct: int) -> dict:
        """Build a tonal fan row without changing its hardware write route."""
        frame = QFrame()
        frame.setObjectName("fanRow")
        row = QHBoxLayout(frame)
        name_lbl = QLabel(label)
        name_lbl.setObjectName("rowName")
        name_lbl.setMinimumWidth(130)
        row.addWidget(name_lbl, 0)

        slider = QSlider(Qt.Horizontal)
        slider.setRange(min_pct, max_pct)
        slider.setValue(max_pct // 2)
        slider.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        slider.setMinimumWidth(120)  # in a narrow window the chip's place gives way, not the slider
        # The slider with its range under it, and further right the speed with the control mode
        # under it. Where a theme's rows are too low for two lines (Terminal), restyle() lays each
        # pair side by side instead: range, slider, and speed, mode.
        slider_col = QBoxLayout(QBoxLayout.Direction.BottomToTop)
        slider_col.setObjectName("sliderStack")
        range_lbl = QLabel(f"{min_pct}–{max_pct}%")
        range_lbl.setObjectName("cardHeader")
        slider_col.addWidget(range_lbl)
        slider_col.addWidget(slider)
        row.addLayout(slider_col, 1)

        val_lbl = QLabel(f"{slider.value()}%")
        val_lbl.setObjectName("bigNumber")  # its width: style.restyle()
        row.addWidget(val_lbl, 0)

        # RPM label: NVML reports GPU percentage rather than a tachometer RPM.
        if key == "gpu":
            rpm_lbl = QLabel("Actual: —%")
            rpm_lbl.setToolTip("GPU fan speed (%) — NVML does not expose RPM")
        else:
            rpm_lbl = QLabel("— RPM")
        rpm_lbl.setObjectName("label")
        readout = QBoxLayout(QBoxLayout.Direction.TopToBottom)  # the speed, and a board header's control mode
        readout.setObjectName("readoutStack")
        readout.setAlignment(Qt.AlignmentFlag.AlignVCenter)
        readout.addWidget(rpm_lbl)
        mode_lbl = None
        if key not in ("pump", "fan", "gpu"):
            mode_lbl = QLabel("Unknown")
            mode_lbl.setObjectName("helper")
            readout.addWidget(mode_lbl)
        row.addLayout(readout, 0)

        # The result of a write, as a chip at the right end of the row
        slot = QWidget()
        slot.setObjectName("chipSlot")
        # One cell holds both the chip and a spacer as wide as the widest chip (set by
        # style.restyle()): the place is kept while there is room, and is given up in a narrow window.
        slot_cell = QGridLayout(slot)
        slot_cell.setContentsMargins(0, 0, 0, 0)
        slot_cell.addItem(QSpacerItem(0, 0, QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum), 0, 0)
        status_lbl = Chip("", "statusWarn")
        slot_cell.addWidget(status_lbl, 0, 0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        row.addWidget(slot, 0)

        # Mouse drags and keyboard/wheel steps stage only; never write on input.
        slider.valueChanged.connect(lambda v: val_lbl.setText(f"{v}%"))
        slider.sliderReleased.connect(lambda: self._on_slider(key))
        slider.actionTriggered.connect(lambda _action: self._slider_action(key, slider, mode_lbl, status_lbl))
        if mode_lbl:
            slider.sliderPressed.connect(lambda: self._manual_hint(mode_lbl, status_lbl))

        layout_wrap = QVBoxLayout()
        layout_wrap.addWidget(frame)
        return {"layout": layout_wrap, "slider": slider, "val": val_lbl, "rpm": rpm_lbl, "mode": mode_lbl, "status": status_lbl, "key": key}

    def _manual_hint(self, mode, status):
        """Warn before a BIOS-managed header is changed by a slider action."""
        if mode.text() == "Auto (BIOS)":
            status.setText("Adjust → Manual")
            status.setObjectName("statusWarn")
            status.style().unpolish(status)
            status.style().polish(status)

    def _slider_action(self, key, slider, mode, status):
        """Stage non-drag actions after Qt propagates the new slider value."""
        if slider.isSliderDown():
            return
        if mode:
            self._manual_hint(mode, status)
        QTimer.singleShot(0, lambda: self._on_slider(key))

    def _render_motherboard_readback(self, row: dict, channel: dict):
        """Show observed tach and PWM mode without guessing whether a fan is attached."""
        rpm = channel["rpm"]
        row["rpm"].setText("0 RPM · no tach" if rpm == 0 else f"{rpm} RPM" if rpm is not None else "— RPM")
        row["rpm"].setToolTip("0 RPM means no tach signal; it does not prove the header is empty." if rpm == 0 else "")
        mode = channel["mode"]
        row["mode"].setText("Auto (BIOS)" if mode == 2 else
                            "Manual" if mode == 1 else
                            "Full speed" if mode == 0 else "Unknown")
        row["mode"].setToolTip("Actual PWM control mode read from the ITE chip")

    def _on_slider(self, key: str):
        """Stage a manual fan target and select Custom without replaying old lighting."""
        self._current_preset = None
        self._manual_profile_select = True
        try:
            self.preset_combo.setCurrentText("Custom")
        finally:
            self._manual_profile_select = False
        self.changes.stage(f"fans.{key}", self._rows()[key]["slider"].value())

    def _show_write_result(self, row: dict, result: bool, label: str):
        """Show pass/fail status for a hardware write."""
        if label in self.motherboard_rows:
            row["manual_target"] = row["slider"].value() if result else None
            if result:
                row["mode"].setText("Full speed" if row["slider"].value() == 100 else "Manual")
        row["status"].set(APPLIED if result else FAILED, "statusOk" if result else "statusErr")

    def show_refused(self, fans) -> list:
        """The start-up apply could not set these fans: their rows say so. Returns those of them the
        page has a row for (a fan the machine does not have was not refused)."""
        rows = self._rows()
        here = [key for key in fans if key in rows]
        for key in here:
            self._show_write_result(rows[key], False, key)
        return here

    def _on_preset(self, name: str):
        """Stage the selected preset and show its fan targets without writing."""
        self._current_preset = name
        if name == "Custom":
            self.changes.stage("fans.preset", name)
        self._apply_current_preset()

    def _apply_current_preset(self):
        name = self._current_preset
        if not name or name == "Custom":
            return
        self.changes.stage("fans.preset", name)
        if name == "Auto (BIOS)":
            for channel in self._rows():
                self.changes.stage(f"fans.{channel}", self.changes.baseline[f"fans.{channel}"])
            return
        key = name.lower()
        if key not in self.changes.applied.get("fan_presets", {}):
            return
        targets = preset_targets(self.changes.applied, key, self._rows())
        for channel, row in self._rows().items():
            row["slider"].setValue(max(row["slider"].minimum(), targets[channel]))
            self.changes.stage(f"fans.{channel}", row["slider"].value())

    def restore_applied(self):
        """Undo the on-screen fan targets when Reset/close discards the batch."""
        self.preset_combo.blockSignals(True)
        self.preset_combo.setCurrentText(self.changes.baseline["fans.preset"])
        self.preset_combo.blockSignals(False)
        self._current_preset = self.preset_combo.currentText()
        for key, row in self._rows().items():
            row["slider"].setValue(self.changes.baseline[f"fans.{key}"])

    def commit(self, pending, cfg):
        """Write staged fan targets once per channel; retain failures for retry."""
        selected = pending.get("fans.preset", self.preset_combo.currentText())
        keys = [k for k in pending if k.startswith("fans.") and k != "fans.preset"]
        if not keys and "fans.preset" not in pending:
            return set()
        result = set()
        attempted = []
        if selected == "Auto (BIOS)":
            writes = []
            if hasattr(self, "kraken_rows"):
                writes.append(("pump", lambda: kraken_set_auto(force=True)))
            if hasattr(self, "gpu_row"):
                writes.append(("gpu", gpu_set_auto))
            writes += [(key, lambda key=key: motherboard_set(key, None)) for key in self.motherboard_rows]
            ok = True
            for key, write in writes:
                attempted.append(key)
                try:
                    ok = bool(cooling(write))
                except (PermissionError, OSError):
                    ok = False
                if not ok:
                    break
            if ok:
                result.update(keys)
                result.add("fans.preset")
                cfg["last_preset"] = selected.lower()
            else:
                self._rollback_fans(attempted)
            return result
        rows = self._rows()
        targets = list(rows) if "fans.preset" in pending and selected != "Custom" else [k[5:] for k in keys]
        for key in targets:  # each row says where it is in the run (design SPEC 5.1)
            rows[key]["status"].set(WAITING, "chipNeutral")
        for key in targets:
            row = rows[key]
            value = row["slider"].value()
            writer = (kraken_set_pump if key == "pump" else kraken_set_fan if key == "fan" else
                      gpu_set_fan if key == "gpu" else lambda v, channel=key: motherboard_set(channel, v))
            attempted.append(key)
            row["status"].set(APPLYING, "chipBusy")
            try:
                ok = bool(cooling(writer, value))  # on the fans' worker; the window stays alive
            except (PermissionError, OSError):
                ok = False
            self._show_write_result(row, ok, key)
            if not ok:
                for later in targets[len(attempted):]:  # never reached: nothing to say about them
                    rows[later]["status"].set("")
                self._rollback_fans(attempted)
                return set()
        result.update(keys)
        if selected == "Custom":
            cfg["fan_manual"].update({key: rows[key]["slider"].value() for key in targets})
        if "fans.preset" in pending:
            result.add("fans.preset")
            cfg["last_preset"] = selected.lower()
            if selected == "Custom":
                # Custom begins with the fans the app holds now: those just written, and those an
                # earlier Apply left where they are. A fan it does not hold (never applied, or
                # handed back) is not part of Custom, so the next start does not write it.
                now = held()
                cfg["fan_manual"] = {key: row["slider"].value() for key, row in rows.items()
                                     if key in now or key in targets}
        return result

    def _rollback_fans(self, attempted):
        """Best-effort compensation after a partial Apply, using last applied targets."""
        cfg = self.changes.applied
        # Before the user has applied anything of the fans there are no last applied targets (the
        # config holds defaults nobody chose): the fans this run touched go back to their own control.
        previous = cfg.get("last_preset", "auto (bios)") if "fans" in cfg.get("applied_parts", ()) else "auto (bios)"
        targets = {} if previous == "auto (bios)" else preset_targets(cfg, previous, attempted)
        restored = True
        for key in reversed(attempted):
            try:
                if previous == "auto (bios)":
                    ok = (cooling(kraken_set_auto, force=True) if key in ("pump", "fan") else
                          cooling(gpu_set_auto) if key == "gpu" else cooling(motherboard_set, key, None))
                else:
                    value = targets[key]
                    ok = (cooling(kraken_set_pump, value) if key == "pump" else
                          cooling(kraken_set_fan, value) if key == "fan" else
                          cooling(gpu_set_fan, value) if key == "gpu" else cooling(motherboard_set, key, value))
            except (KeyError, TypeError, PermissionError, OSError):
                ok = False
            if key in self._rows():
                row = self._rows()[key]
                row["status"].set("⚠ restored" if ok else "✗ restore failed", "statusWarn" if ok else "statusErr")
            if not ok:
                restored = False
                self.cooling_uncertain = True
                log.critical("Fan %s rollback failed; verify physical RPM and temperatures NOW", key)
        return restored

    def _show_temp(self, label, celsius, decimals):
        """A header's reading in the unit chosen on the Pump display page (Celsius or Fahrenheit).
        The label keeps the reading, for show_units."""
        label.reading = celsius, decimals
        unit = self.changes.applied.get("temp_unit")
        label.setText(f"{shown_temp(celsius, unit):.{decimals}f}")
        label.unit.setText(unit_mark(unit))

    def show_units(self):
        """The unit switch on the Pump display page: the readings shown again in the unit chosen,
        as the last refresh read them. Nothing is read or written, and the fail-safe's checks are
        not advanced (N6): they keep their own time, one per refresh every 2 s."""
        for label in filter(None, (getattr(self, "coolant_label", None), getattr(self, "gpu_temp_label", None))):
            if getattr(label, "reading", None):
                self._show_temp(label, *label.reading)
            label.unit.setText(unit_mark(self.changes.applied.get("temp_unit")))

    def _refresh(self):
        temps = {"cpu": cpu_temp()}  # for the fail-safe: the processor's, and what this refresh reads anyway
        if kraken_available():
            try:
                s = kraken_status()
                temps["liquid"] = s.get("coolant_temp_c")
                self.kraken_rows["pump"]["rpm"].setText(f"{s['pump_rpm']} RPM")
                self.kraken_rows["fan"]["rpm"].setText(f"{s['fan_rpm']} RPM")
                self._show_temp(self.coolant_label, s['coolant_temp_c'], 1)
                if s["pump_enable"] == 0 and not any(k.startswith("fans.") for k in self.changes.pending):
                    self.kraken_rows["pump"]["slider"].setValue(int(s["pump_pwm"] / 255 * 100))
                    self.kraken_rows["fan"]["slider"].setValue(int(s["fan_pwm"] / 255 * 100))
            except Exception as e:
                log.warning("Fans tab refresh: %s", e)
        for channel in motherboard_channels():
            row = self.motherboard_rows.get(channel["key"])
            if row:
                self._render_motherboard_readback(row, channel)
                # Firmware may reclaim a header: only a readback can keep the green check.
                target = row.get("manual_target")
                expected = round(target * 255 / 100) if target is not None else None
                allowed_modes = (0, 1) if expected == 255 else (1,)
                if (row["status"].text() == APPLIED and
                    expected is not None and channel["mode"] is not None and
                    ((channel["mode"] not in allowed_modes) or
                     abs(channel["pwm"] - expected) > 2)):
                    row["status"].set("⚠ firmware override", "statusWarn")
        if gpu_available():
            real_pct = gpu_fan_percent()
            self.gpu_row["rpm"].setText(f"Actual: {real_pct}%")
            # Sync slider to actual nvidia-smi value so UI reflects reality
            # after a manual set (prevents stale slider / auto-snap-back).
            if not any(k.startswith("fans.") for k in self.changes.pending):
                self.gpu_row["slider"].setValue(real_pct)
            temps["gpu"] = gpu_temp()
            self._show_temp(self.gpu_temp_label, temps["gpu"], 0)
        self._failsafe_check(temps)

    # ---------- the temperature fail-safe ----------
    def _fan_calls(self, key):
        """(set this fan to a percent, hand it back) for a held fan."""
        return {"pump": (kraken_set_pump, lambda: kraken_set_auto(force=True)),
                "fan": (kraken_set_fan, lambda: kraken_set_auto(force=True)),
                "gpu": (gpu_set_fan, gpu_set_auto)}.get(
            key, (lambda percent: motherboard_set(key, percent), lambda: motherboard_set(key, None)))

    def _failsafe_check(self, temps):
        """Once per refresh (every 2 s, window shown or not), with the readings just taken.

        It concerns the fans the app holds below full speed, and those whose state it does not know
        (a write to them was refused or failed half-way: hardware.held() says None); one held at full
        speed has nowhere higher to go. While the state of a fan is not known the window's cooling
        alert stands (`unverified`, MainWindow._show_alerts). When a temperature such a fan is there
        for has been at its limit, or without a reading, for FAILSAFE_CHECKS checks in a row, each of
        them is set to full speed; one that does not take that is handed back to its own control. A
        fan whose state is not known gets the same after as many checks, whatever the temperatures.
        If one of them takes neither, every fan goes back through the release-only helper, which
        polkit grants in any session (hardware.release_everything, F25). One that is still not
        reached is tried again after the next FAILSAFE_CHECKS checks, for as long as it takes. The
        notice says what the fans it changed do now, as the list of held fans has it, until the
        next Apply, which sets them back (end_failsafe).

        FAILSAFE_CHECKS checks are when it starts, not when it is done: the fans are written one
        after the other, each for as long as its helper takes (bounded: hardware.HELPER_S), and
        never into a run that is writing fans. The writes go through the fans' own worker
        (device_worker.cooling): a light or display call that is slow or hangs does not hold them
        up (F34).
        """
        holds = held()
        if unresolved() and not self.cooling_uncertain:  # not settled until the app starts again: said, and it stays (F12)
            self.cooling_uncertain = True
            self.alert.emit()
        unknown = {key for key, percent in holds.items() if percent is None}
        low = unknown | {key for key, percent in holds.items() if percent is not None and percent < 100}
        if unknown != self.unverified:  # an Apply, a refused write or a retry changed what is known
            self.unverified = unknown
            self._say()
        cause = failsafe_cause(low, temps)
        self._failsafe_checks = self._failsafe_checks + 1 if cause or unknown else 0
        if self._failsafe_checks < FAILSAFE_CHECKS or cooling_waiting():  # a run is writing fans; right after it
            return
        self._failsafe_checks = 0
        fans = sorted(low if cause else unknown, key=lambda key: (key == "gpu", key))  # the card last, as at the hand-back
        if cause:
            self._failsafe_cause = cause
            log.warning("Fail-safe: %s temperature %s (read: %s, in Celsius); to full speed: %s", SENSORS[cause[0]],
                        FAILSAFE_WHAT[cause[1]], temps.get(cause[0]), ", ".join(fans))
        else:
            log.warning("Fail-safe: the state of %s is not known; to full speed", ", ".join(fans))
        for key in fans:
            full, back = self._fan_calls(key)
            for words, attempt in ((FULL_SPEED, lambda: full(100)), (HANDED_BACK, back)):
                try:
                    if cooling(attempt):
                        break
                except Exception as e:
                    log.warning("Fail-safe: fan %s, %s: %s", key, words, e)
        if any(held().get(key, 100) != 100 for key in fans):  # one took neither: the release-only helper (F25)
            try:
                cooling(release_everything)
            except Exception as e:
                log.warning("Fail-safe: the release-only helper: %s", e)
        # What is true now is read from the list: a write that went through is noted there, a
        # refused one is not, whatever was asked for. The release-only helper gives back every
        # fan, so the rows of those it gave back with them say so too.
        now, rows = held(), self._rows()
        for key in sorted(set(fans) | set(holds) - set(now)):
            done = HANDED_BACK if key not in now else FULL_SPEED if now[key] == 100 else ""
            if not done:
                log.critical("Fail-safe could not reach fan %s; verify physical RPM and temperatures NOW", key)
            if key in rows:
                rows[key]["status"].set(done or FAILED, "statusWarn" if done else "statusErr")
            if cause:
                self._raised.setdefault(key, holds[key])  # the speed it was held at before the first time
        self.unverified = {key for key, percent in now.items() if percent is None}
        self._say()

    def _say(self):
        """The notice for the title row, from what the fans the fail-safe changed do now. While one
        of them is neither at full speed nor handed back, the notice says so ("cooling unverified")
        and never "at full speed" or "handed back" for the rest (N2)."""
        now = held()
        fans = {"back" if key not in now else "full" for key in self._raised if now.get(key, 100) == 100}
        if any(now.get(key, 100) != 100 for key in self._raised):
            fans = set()
        if self._failsafe_cause and self._raised:
            sensor, kind = self._failsafe_cause
            name, did = SENSORS[sensor], "both" if len(fans) == 2 else next(iter(fans), "none")
            self.failsafe = FAILSAFE[kind].format(sensor=name, fans=FAILSAFE_FANS[did])
            self.failsafe_tip = FAILSAFE_TIP.format(sensor=name if name.isupper() else name.lower(),
                                                    what=FAILSAFE_WHAT[kind], now=FAILSAFE_NOW[did])
        else:
            self.failsafe = self.failsafe_tip = ""
        self.alert.emit()

    def end_failsafe(self):
        """The user pressed Apply: each fan the fail-safe changed goes back to the speed it was held
        at, and the notice goes. The fail-safe keeps watching: if it is still too hot it acts again."""
        rows = self._rows()
        for key, percent in sorted(self._raised.items()):
            if percent is None:  # its speed was not known before the fail-safe either: nothing to set it back to
                continue
            try:
                ok = bool(cooling(self._fan_calls(key)[0], percent))
            except Exception as e:
                log.warning("After the fail-safe: fan %s back to %s %%: %s", key, percent, e)
                ok = False
            if key in rows:  # one that could not be set back stays where the fail-safe put it
                rows[key]["status"].set(APPLIED if ok else FAILED, "statusOk" if ok else "statusErr")
        self._raised = {}
        self._failsafe_checks = 0
        self._failsafe_cause = None
        self._say()
