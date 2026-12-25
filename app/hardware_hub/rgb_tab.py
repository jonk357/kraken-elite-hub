# SPDX-License-Identifier: GPL-3.0-or-later
"""Hardware Hub — RGB / Lighting tab."""
import logging
from collections import Counter

import shiboken6
from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QComboBox,
    QGroupBox, QFrame, QColorDialog, QGridLayout, QScrollArea
)
from PySide6.QtGui import QColor

from .rgb_control import (
    openrgb_server_running, detect_rgb_devices, card_state,
    set_all_rgb, set_group_color, shown_name, RGB_EFFECTS,
)
from .openrgb_daemon import ensure_openrgb_daemon, restart_openrgb_daemon
from .device_worker import later, off_ui, waiting
from .style import Chip, SpinButton, device_header, restyle, set_card_state, set_swatch
from .config import DEFAULT, PendingChanges
from .lcd_render import valid_hex

log = logging.getLogger(__name__)

# The lights' colour when none is saved. A device colour: it has nothing to do with the window's theme.
ACCENT = DEFAULT["rgb_last_color"]
# The four fixed device cards: config key, "title — subtitle", the card rgb_control files the devices
# under, and the icon in the card's badge.
CARDS = (
    ("gpu_rgb", "GPU — EVGA RTX 3090", "gpu", "gpu"),
    ("cooler_rgb", "CPU cooler — RGB controller", "cooler", "cooler"),
    ("mobo_rgb", "Motherboard — Gigabyte Z790 AORUS MASTER X", "motherboard", "board"),
    ("ram_rgb", "RAM — ENE DRAM", "ram", "ram"),
)
# State of the lighting service (the OpenRGB server) -> chip text, chip kind, the button that mends
# it, and why a card that needs the service cannot be looked for. Wording: design SPEC 8.4.
SERVICE = {
    "on": ("● Lighting service on", "statusOk", "", ""),
    "off": ("Lighting service off", "statusErr", "Start it",
            "The lighting service is off, so Hardware Hub can't look for this device."),
    "stuck": ("⚠ Lighting service not answering", "statusErr", "Restart it",
              "The lighting service is running but not answering, so Hardware Hub can't look for this device."),
    "missing": ("Lighting service not installed", "statusWarn", "",
                "The lighting service is not installed, so Hardware Hub can't look for this device."),
}
# State of a card -> its chip (text, kind, icon), its look, and the sentence on it (design SPEC 5.2).
# "unknown" is a fifth state that fix 3 needs and the design does not draw: the service cannot be
# asked, so nothing may be said about the device. It takes the default card and a neutral chip.
CARD_STATUS = {
    "connected": ("", "statusOk", None, "default", ""),
    "not_detected": ("Not detected", "chipNeutral", "absent", "notDetected",
                     "Hardware Hub can't see this device, so its lights can't be set from here."),
    "cant_set": ("Can't be set here", "statusWarn", "blocked", "default",
                 "Found, but its lights can't be changed on this computer: "
                 "it offers no plain-colour mode, neither Static nor Direct."),
    "unknown": ("Unknown", "chipNeutral", "info", "default", ""),
}
# The chip of a card after a write, and the sentence on a card whose write failed (SPEC 5.2, 8.4).
APPLIED, FAILED = "✓ Applied", "✗ Couldn't apply"
WAITING, APPLYING = "Waiting", "Applying…"  # a card's chip during a run, before its result (SPEC 5.1)
FAILED_NOTE = "The change didn't go through. Its lights are as they were. Press Apply to try again."


def _say(chip, *args, **kwargs):
    """Set a card's chip. An empty one is hidden, so the row keeps no gap for it at its right end."""
    chip.set(*args, **kwargs)
    chip.setVisible(bool(chip.text()))


def _names(devices):
    """'ENE DRAM (2)' for two sticks that report the same name."""
    return ", ".join(f"{name} ({count})" if count > 1 else name
                     for name, count in Counter(shown_name(d.get("name", "?")) for d in devices).items())


class RgbTab(QWidget):
    _found = Signal(object)  # the first look's finished call, from the device worker to the window's thread

    def __init__(self, changes=None):
        super().__init__()
        self.changes = changes or PendingChanges()
        self.setObjectName("tabPage")
        self._row_statuses = {}  # key -> the card's chip
        self._row_notes = {}     # key -> the sentence under the card's header
        self._card_states = {}   # key -> what detection found: connected, not_detected, cant_set, unknown
        self._device_boxes = {}  # key -> QGroupBox for its effect selector
        self._device_names = {}   # key -> what set_group_color is asked for: a card or a device's own name
        self._device_colors = {}  # Per-device selections never alter Apply-to-All color.
        self._device_color_buttons = {}
        self._device_effects = {}
        self._last_daemon_running = None  # track daemon state for re-detect
        self._detecting = False  # one look at a time
        self._build_ui()
        self.changes.register("rgb.all.color", self._current_color)
        self.changes.register("rgb.all.effect", self.effect_combo.currentText())
        # The first look runs on the device worker while the window is built and goes on: it runs
        # the lighting programs' listings, up to 15 s each (N5). Its result comes back to
        # the window's thread (_found); a device call made meanwhile runs after it, in turn.
        self._found.connect(self._first_look_done)
        self._detecting = True
        later(detect_rgb_devices).add_done_callback(self._found.emit)
        # Low-frequency re-detect: watch for daemon state changes (F3)
        self._redetect_timer = QTimer(self)
        self._redetect_timer.timeout.connect(self._check_daemon_changed)
        self._redetect_timer.start(4000)

    def _first_look_done(self, call):
        """The first look's result, on the window's thread. A page whose cards have gone (the
        window was taken down while the look ran) has nothing to show it on."""
        self._detecting = False
        if not shiboken6.isValid(self.devices_layout):
            return
        try:
            found = call.result()
        except Exception:
            log.exception("Looking for the lighting devices failed")
            return
        self._show_detected(found)

    def _check_daemon_changed(self):
        """Look again when the OpenRGB server starts or stops listening (no connection is made).

        Not while a device call is being waited for (an Apply, the start-up): at the next tick.
        """
        if not waiting() and openrgb_server_running() != self._last_daemon_running:
            self._detect()

    def _build_ui(self):
        # Keep all device cards reachable when labels wrap on narrow windows.
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        outer.addWidget(scroll)
        content = QWidget()
        scroll.setWidget(content)
        root = QVBoxLayout(content)
        root.setObjectName("pageRoot")  # margins and gaps come from the theme (style.restyle)

        # Daemon state is an inline pill in the page's device heading.
        daemon_row = QHBoxLayout()
        heading = QLabel("Lighting devices")
        heading.setObjectName("deviceTitle")
        daemon_row.addWidget(heading)
        self.daemon_label = Chip("Looking for the lighting service…", "chipNeutral")
        self.daemon_label.setToolTip("The lighting service is the OpenRGB server on this computer.")
        daemon_row.addWidget(self.daemon_label, 0)
        self.start_daemon_btn = SpinButton("Start it", "button")
        self.start_daemon_btn.clicked.connect(self._start_daemon)
        daemon_row.addWidget(self.start_daemon_btn, 0)
        daemon_row.addStretch()
        root.addLayout(daemon_row)

        # Set All is a device card with the same header and neutral actions.
        global_group = QGroupBox()
        global_group.setObjectName("card")
        global_layout = QVBoxLayout(global_group)
        g_layout = device_header("Set All Lighting", "All detected RGB devices", "light")
        g_layout.setObjectName("cardRow")

        self.color_btn = QPushButton()
        self.color_btn.setAccessibleName("Choose colour")
        stored_color = self.changes.applied.get("rgb_last_color", ACCENT)
        self._current_color = stored_color if valid_hex(stored_color) else ACCENT
        self._set_color_swatch(self.color_btn, QColor(self._current_color))
        self.color_btn.clicked.connect(self._pick_color)
        g_layout.addWidget(self.color_btn, 0)

        self.effect_combo = QComboBox()
        self.effect_combo.addItems(list(RGB_EFFECTS.keys()))
        stored_effect = self.changes.applied.get("rgb_last_effect", "static")
        self.effect_combo.setCurrentText(stored_effect if stored_effect in RGB_EFFECTS else "static")
        self.effect_combo.currentTextChanged.connect(lambda value: self.changes.stage("rgb.all.effect", value))
        g_layout.addWidget(self.effect_combo, 0)
        # The result of the last write: a chip at the right, and under the row the sentence that says why
        self.global_status = Chip("", "statusOk")
        g_layout.addWidget(self.global_status, 0)
        global_layout.addLayout(g_layout)
        self.global_status.hide()  # nothing to say yet
        self.global_note = QLabel("")
        self.global_note.setObjectName("cardNote")
        self.global_note.setWordWrap(True)
        self.global_note.hide()
        global_layout.addWidget(self.global_note)
        self._global_box = global_group

        root.addWidget(global_group)

        # Per-device rows container
        self.devices_widget = QWidget()
        self.devices_layout = QVBoxLayout(self.devices_widget)
        self.devices_layout.setObjectName("cardList")
        self.devices_layout.setContentsMargins(0, 0, 0, 0)
        root.addWidget(self.devices_widget)

        root.addStretch()

    def _detect(self):
        """Look for the lighting devices on the device worker and show what was found."""
        if self._detecting:
            return
        self._detecting = True
        try:
            found = off_ui(detect_rgb_devices)
        finally:
            self._detecting = False
        self._show_detected(found)

    def _look_again(self, button):
        """ "Look again" on a card: busy while the devices are looked for. The cards are then built
        anew from what was found, and this button goes with its card."""
        button.set_working(True, "Looking…")
        self._detect()

    def _show_detected(self, found):
        """Rebuild the service chip and the device cards from one detect_rgb_devices() result."""
        while self.devices_layout.count():
            item = self.devices_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        self._row_statuses = {}
        self._row_notes = {}
        self._card_states = {}
        self._device_boxes = {}
        self._device_names = {}
        self._device_color_buttons = {}

        service = found.get("service", "off")
        self._last_daemon_running = service in ("on", "stuck")
        text, kind, mend, cannot_look = SERVICE[service]
        self.daemon_label.set(text, kind)
        self.start_daemon_btn.setText(mend or "Start it")
        self.start_daemon_btn.setVisible(bool(mend))

        for key, title, card, icon in CARDS:
            devices = found.get(card) or []
            state = card_state(devices)
            sentence = CARD_STATUS[state][4]
            detail = f"Detected: {_names(devices)}" if devices else ""  # the technical line: a tooltip now
            if card != "cooler" and service != "on":
                # These cards are found through the lighting service. Without it nothing can be said
                # about them: "not detected" would be a guess (it was shown for five days in December 2026).
                state, sentence, detail = "unknown", cannot_look, ""
            elif card == "cooler" and not devices:
                detail = "RGB controller, via liquidctl"
            self.devices_layout.addWidget(self._device_row(key, title, state, sentence, detail, icon))
            self._device_names[key] = card

        # Anything else the service lists (a mouse, a strip): one card per name, set by that name.
        for name in dict.fromkeys(d.get("name", "Unknown Device") for d in found.get("other") or []):
            devices = [d for d in found["other"] if d.get("name", "Unknown Device") == name]
            key = f"other_{name}"
            state = card_state(devices)
            kind = f"Type: {devices[0].get('kind') or devices[0].get('type', 'unknown')}"
            self.devices_layout.addWidget(self._device_row(
                key, f"{shown_name(name)} — {kind}", state, CARD_STATUS[state][4], f"Detected: {shown_name(name)}", "device"))
            self._device_names[key] = name
        restyle(self.devices_widget)  # the new cards take the theme's spacing, shadow and icons

    def _device_row(self, key: str, title: str, state: str, sentence: str, detail: str, icon: str) -> QGroupBox:
        """One device card (design SPEC 5.2): badge and names, then colour and effect, then its chip.

        Only a connected card offers colour and effect: on any other they would promise a write
        that cannot happen. A missing device can be looked for again. `sentence` is shown under the
        header; `detail`, the technical line, is the tooltip of the names and of the chip.
        """
        box = QGroupBox()
        box.setObjectName("card")
        layout = QVBoxLayout(box)
        names = title.split(" — ", 1)
        heading = device_header(names[0], names[1] if len(names) > 1 else "", icon)
        heading.setObjectName("cardRow")
        box.setToolTip(detail)

        # Color picker for this device
        c_btn = QPushButton()
        c_btn.setAccessibleName("Choose colour")
        c_btn.clicked.connect(lambda: self._pick_device_color(key, title))
        heading.addWidget(c_btn, 0)
        self._device_color_buttons[key] = c_btn
        saved = self.changes.applied.get("rgb_devices", {}).get(key, {})
        self._device_colors.setdefault(key, saved.get("color", ACCENT))
        self._set_device_swatch(key, QColor(self._device_colors[key]))
        if f"rgb.device.{key}.color" not in self.changes.baseline:
            self.changes.register(f"rgb.device.{key}.color", self._device_colors[key])

        # Per-row effect combo
        combo = QComboBox()
        combo.addItems(list(RGB_EFFECTS.keys()))
        combo.setCurrentText(self._device_effects.get(key, saved.get("effect", "static")))
        self._device_effects[key] = combo.currentText()
        if f"rgb.device.{key}.effect" not in self.changes.baseline:
            self.changes.register(f"rgb.device.{key}.effect", combo.currentText())
        combo.currentTextChanged.connect(lambda effect, k=key: self._stage_device_effect(k, effect))
        heading.addWidget(combo, 0)
        for control in (c_btn, combo):
            control.setVisible(state == "connected")
        if state == "not_detected":
            again = SpinButton("Look again", "button")
            again.clicked.connect(lambda: self._look_again(again))
            heading.addWidget(again, 0)

        # The card's chip: what detection found, later the result of a write
        text, kind, chip_icon, look, _ = CARD_STATUS[state]
        chip = Chip(text, kind, chip_icon)
        chip.setToolTip(detail)
        heading.addWidget(chip, 0)
        layout.addLayout(heading)

        note = QLabel(sentence)
        note.setObjectName("cardNote")
        note.setWordWrap(True)
        note.setVisible(bool(sentence))
        layout.addWidget(note)

        chip.setVisible(bool(text))  # a device that is simply there shows no chip until something is applied
        self._row_statuses[key] = chip
        self._row_notes[key] = note
        self._card_states[key] = state
        self._device_boxes[key] = box
        set_card_state(box, look)
        return box

    def _set_row_status(self, key: str, ok: bool, msg: str, partial=False):
        """Show the result of a write on a card: its chip, and the failed look with its sentence."""
        chip = self._row_statuses.get(key)
        if not chip:
            return
        if partial:
            _say(chip, f"⚠ {msg}", "statusWarn")
        elif ok:
            _say(chip, APPLIED, "statusOk")
        else:
            _say(chip, FAILED, "statusErr")
        chip.setToolTip("" if ok and not partial else msg)
        failed = not ok and not partial  # after a partial write the lights are not "as they were"
        self._row_notes[key].setText(FAILED_NOTE if failed else "")
        self._row_notes[key].setVisible(failed)
        set_card_state(self._device_boxes[key], "default" if ok else "error")

    def _pick_color(self):
        color = QColorDialog.getColor(QColor(self._current_color), self, "Choose RGB Color")
        if color.isValid():
            self._current_color = color.name()
            self._set_color_swatch(self.color_btn, color)
            self.changes.stage("rgb.all.color", self._current_color)

    def _pick_device_color(self, key: str, title: str):
        color = QColorDialog.getColor(QColor(self._device_colors.get(key, ACCENT)), self, f"Color for {title}")
        if color.isValid():
            self._device_colors[key] = color.name()
            self._set_device_swatch(key, color)
            self.changes.stage(f"rgb.device.{key}.color", self._device_colors[key])

    def _stage_device_effect(self, key, effect):
        self._device_effects[key] = effect
        self.changes.stage(f"rgb.device.{key}.effect", effect)

    def restore_applied(self):
        """Put global and per-device swatches/selectors back on applied values."""
        self._current_color = self.changes.baseline["rgb.all.color"]
        self._set_color_swatch(self.color_btn, QColor(self._current_color))
        self.effect_combo.setCurrentText(self.changes.baseline["rgb.all.effect"])
        for key, box in self._device_boxes.items():
            self._device_colors[key] = self.changes.baseline[f"rgb.device.{key}.color"]
            self._set_device_swatch(key, QColor(self._device_colors[key]))
            box.findChild(QComboBox).setCurrentText(self.changes.baseline[f"rgb.device.{key}.effect"])

    def stage_all(self, color, effect):
        """Preview a named profile's global swatch without touching OpenRGB."""
        self._current_color = color
        self._set_color_swatch(self.color_btn, QColor(color))
        self.changes.stage("rgb.all.color", color)
        self.effect_combo.setCurrentText(effect)

    def _set_device_swatch(self, key: str, color: QColor):
        """A small color edge conveys the selected RGB value without a filled button."""
        self._set_color_swatch(self._device_color_buttons[key], color)

    @staticmethod
    def _set_color_swatch(button, color: QColor):
        set_swatch(button, color)

    def _apply_all(self):
        """Private device write; only the header commit path calls this."""
        color = self._current_color
        effect = self.effect_combo.currentText()
        _say(self.global_status, APPLYING, "chipBusy")
        success, err = off_ui(set_all_rgb, color, mode=effect)
        _say(self.global_status, APPLIED if success else FAILED, "statusOk" if success else "statusErr", tooltip=err)
        self.global_note.setText(err[:240])  # why, in the words rgb_control gives; the whole of it is the tooltip
        self.global_note.setToolTip(err)
        self.global_note.setVisible(not success)
        set_card_state(self._global_box, "default" if success else "error")
        return success

    def commit(self, pending, cfg):
        """Write global lighting first, then overrides; persist only successful writes."""
        result = set()
        global_keys = {key for key in pending if key.startswith("rgb.all.")}
        if global_keys:  # every card with an edit says it is waiting, then applying, then how it went
            _say(self.global_status, WAITING, "chipNeutral")
        for key in self._device_boxes:
            if any(field.startswith(f"rgb.device.{key}.") for field in pending):
                _say(self._row_statuses[key], WAITING, "chipNeutral")
        if global_keys and self._apply_all():
            result.update(global_keys)
            cfg["rgb_last_color"] = self._current_color
            cfg["rgb_last_effect"] = self.effect_combo.currentText()
        for key in self._device_boxes:
            keys = {field for field in pending if field.startswith(f"rgb.device.{key}.")}
            if keys and self._apply_device(key):
                result.update(keys)
                cfg["rgb_devices"][key] = {"color": self._device_colors[key],
                                            "effect": self._device_effects[key]}
        return result

    def _apply_device(self, key: str, title: str = ""):
        """Send one staged device selection and report write success."""
        color = self._device_colors.get(key, ACCENT)
        # The row owns its selector; findChild(QLabel) would select the first status label.
        box = self._device_boxes.get(key)
        if not box:
            self._set_row_status(key, False, "ui error")
            return False
        # Find the combo in this box (effect selector)
        combos = box.findChildren(QComboBox)
        if not combos:
            self._set_row_status(key, False, "ui error")
            return False
        effect = combos[0].currentText()
        _say(self._row_statuses[key], APPLYING, "chipBusy")

        if key == "cooler_rgb":
            from .kraken_lighting import kraken_set_ring_color, kraken_set_logo_color
            r1 = off_ui(kraken_set_ring_color, color, mode=effect)
            r2 = off_ui(kraken_set_logo_color, color, mode=effect)
            if r1 != r2:
                self._set_row_status(key, False, f"partial: {'ring' if r1 else 'logo'} only", partial=True)
            else:
                self._set_row_status(key, r1 and r2, "" if r1 else "liquidctl failed")
            return r1 and r2
        else:
            # The card (or, for other devices, the device's own name); rgb_control lists the devices afresh.
            success, err = off_ui(set_group_color, self._device_names[key], color, mode=effect)
            self._set_row_status(key, success, err)
            return success

    def _start_daemon(self):
        """Start the OpenRGB server from the UI, or restart ours if it listens but does not answer.

        Before the first Apply too (N4; ruled on 2026-12-24: it stands as built):
        a click on "Start it" is the user asking for the lighting server, not something the app
        does by itself. It starts the server only: the app writes no colour until an Apply."""
        self.start_daemon_btn.set_working(True, "Starting…")  # it takes a few seconds; one click is enough
        try:
            off_ui(restart_openrgb_daemon if openrgb_server_running() else ensure_openrgb_daemon)
        finally:
            self.start_daemon_btn.set_working(False)
        self._detect()  # sets the button's words again from what it finds
