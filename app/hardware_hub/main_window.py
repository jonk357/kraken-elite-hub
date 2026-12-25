# SPDX-License-Identifier: GPL-3.0-or-later
"""Hardware Hub frameless shell, one Apply transaction, and three device pages."""
import fcntl
import logging
import os
import signal
import subprocess
import sys
import time
import traceback
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QIcon
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QFrame, QHBoxLayout, QLabel, QMainWindow, QPushButton,
    QStackedWidget, QVBoxLayout, QWidget, QMenu, QSystemTrayIcon,
)

from . import kraken_lighting, theme
from .style import BusyLine, Chip, InputMarks, SpinButton, restyle, set_icon
from .config import PARTS, PendingChanges, save as save_config, save_setting
from .hardware import (
    system_status, kraken_available, kraken_set_pump, kraken_set_fan,
    kraken_set_auto, gpu_set_fan, motherboard_set, motherboard_channels,
)
from .kraken_lighting import kraken_set_brightness, kraken_set_orientation
from .fans_tab import FansTab, preset_targets
from .rgb_tab import RgbTab
from .nzxt_display_tab import NzxtDisplayTab
from .openrgb_daemon import ensure_openrgb_daemon, stop_openrgb_daemon
from .device_worker import busy as device_busy, cooling, off_ui, waiting
from .kraken_ring import pump_held_back

# What the tabs are called, in the side bar and as page title (design SPEC 8.3: the design
# proposal, not agreed yet). The old names were "RGB" and, for Display, "Lighting".
TAB_TITLES = {"Fans": "Fans", "RGB": "RGB lighting", "Display": "Pump display"}
TAB_ICONS = {"Fans": "fan", "RGB": "light", "Display": "display"}
# The start-up switch at the bottom of the side bar, and what the title row says in a session in
# which nothing has been applied yet. New words of the safety round 2026-12-23, not yet seen by the
# design review.
START_SWITCH = "Apply my settings when the app starts"
START_TIP = ("Off: Hardware Hub changes nothing on your fans, lights or pump display until you press Apply. "
             "On: it applies your saved settings each time it starts.")
NOT_APPLIED = "Nothing applied yet"
NOT_APPLIED_TIP = ("Hardware Hub has changed nothing on your fans, lights or pump display since it started. "
                   "It will when you press Apply.")


class TopBar(QFrame):
    """Use the compositor's native system move rather than hand-rolled dragging."""
    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.window().windowHandle():
            self.window().windowHandle().startSystemMove()
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            window = self.window()
            window.showNormal() if window.isMaximized() else window.showMaximized()
        super().mouseDoubleClickEvent(event)


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.changes = PendingChanges()
        self.setWindowTitle("Hardware Hub")
        self.setWindowFlag(Qt.WindowType.FramelessWindowHint)
        self.setMinimumSize(900, 650)
        # Testing hook: HUB_WINDOW_SIZE=WxH overrides initial size.
        hub_size = os.environ.get("HUB_WINDOW_SIZE", "")
        if hub_size and "x" in hub_size:
            try:
                w, h = hub_size.split("x", 1)
                self.resize(int(w), int(h))
            except (ValueError, TypeError):
                pass
        self._busy = False  # True while changes are being written (the start-up apply, an Apply run)
        # What the app writes without being asked is only what the user has applied before
        # (config "applied_parts"), and only with "Apply my settings when the app starts" on. If
        # there is nothing of that kind the session starts dormant: until the user's first Apply
        # nothing is sent to a fan, the pump or a light and no lighting server is started; the
        # window shows readings and previews (_wake ends it). With the switch on, the applied
        # parts are written half a second after the start, as the whole config always was.
        applied = self.changes.applied
        self._dormant = not (applied.get("apply_on_start", False) and applied.get("applied_parts"))
        theme.use(self.changes.applied.get("theme"))  # the saved choice; Graphite if it is unusable
        self._build_ui()
        self._wear_theme()
        self.changes.register("profile", self.profile_combo.currentText())
        self.changes.changed = self._pending_changed
        self._pending_changed()
        # Half a second after the start: the saved settings are applied (headless or GUI), or, in a
        # dormant session, only the clock that reads the driver version for the top bar starts.
        QTimer.singleShot(500, self._start_header_clock if self._dormant else self._apply_startup_settings)

    def _wake(self):
        """The user's first Apply in a session that started dormant.

        What the user applied in an earlier session is applied now, as a start with the switch on
        would have done: this click says "apply my settings". A part the user never applied stays
        untouched until an Apply names it. Then the click goes on as any Apply does.
        """
        self._dormant = False
        self._show_alerts()
        parts = self.changes.applied.get("applied_parts", ())
        if "display" in parts:
            self.display_tab.wake()
        if parts:
            self._apply_startup_settings()

    def _apply_startup_settings(self):
        """Apply the saved settings at start-up: cooling, then OpenRGB and the lights, then the LCD base.

        Only the parts the user has applied before (config "applied_parts"): a default nobody
        chose is not written, and without the lights part no lighting server is started.
        Every device call runs on the device worker (off_ui), so the Qt thread goes on handling
        events (among them the LCD stream asking for its next picture). The window is busy until
        the last call is through. Cooling comes first: it does not wait for OpenRGB to come up.
        """
        if waiting():  # e.g. the LCD restore is talking to the pump: after it, not inside its wait
            QTimer.singleShot(100, self._apply_startup_settings)
            return
        cfg = self.changes.applied
        parts = cfg.get("applied_parts", ())
        log = logging.getLogger(__name__)
        log.info("Applying startup settings from config")
        self._set_busy(True)
        try:
            # Apply fan preset
            if hasattr(self, 'fans_tab') and "fans" in parts:
                try:
                    last_preset = cfg.get('last_preset', 'balanced')
                    if last_preset and last_preset != 'auto (bios)':
                        refused = []  # the fans whose write did not go through
                        # The numbers as a click on the preset gives them (fans_tab.preset_targets): the
                        # pump's and the radiator fan's duties in percent, Custom's fans by their names.
                        writers = {"pump": kraken_set_pump, "fan": kraken_set_fan, "gpu": gpu_set_fan}
                        fans = [*writers, *(channel["key"] for channel in motherboard_channels())]
                        for key, percent in preset_targets(cfg, last_preset, fans).items():
                            done = (cooling(writers[key], percent) if key in writers else
                                    cooling(motherboard_set, key, percent))  # a board header
                            if not done:
                                refused.append(key)
                        # "Applied" only if every write went through. A refused fan is either on its own
                        # control or held with its state not known: then the Fans page's check tries it
                        # again. (A fan this machine does not have is not refused: it has no row on the page.)
                        refused = self.fans_tab.show_refused(refused) if refused else []
                        if refused:
                            log.warning("Startup fan preset %s: not applied to %s", last_preset, ", ".join(refused))
                        else:
                            log.info("Applied fan preset: %s", last_preset)
                except Exception as e:
                    log.warning("Startup fan apply failed: %s", e)

            # The OpenRGB server, which the lights below need (and the header clock)
            if "lights" in parts:
                self._start_daemon_bg()
            else:
                self._start_header_clock()

            # Apply RGB settings
            if hasattr(self, 'rgb_tab') and "lights" in parts:
                try:
                    color = cfg.get('rgb_last_color', '#9B30E0')
                    effect = cfg.get('rgb_last_effect', 'static')
                    if color and effect:
                        from .rgb_control import set_all_rgb
                        ok, err = off_ui(set_all_rgb, color, mode=effect)
                        if ok:
                            log.info("Applied RGB: color=%s effect=%s", color, effect)
                        else:
                            log.warning("Startup RGB apply failed: %s", err)
                except Exception as e:
                    log.warning("Startup RGB apply failed: %s", e)

            # Apply display base settings (brightness, orientation)
            if hasattr(self, 'display_tab') and "display" in parts and kraken_available():
                try:
                    nzxt = cfg.get('nzxt_display', {})
                    brightness = nzxt.get('brightness', 80)
                    orientation = nzxt.get('orientation', 0)
                    off_ui(kraken_set_brightness, brightness)
                    off_ui(kraken_set_orientation, orientation)
                    log.info("Applied display base: brightness=%s orientation=%s", brightness, orientation)
                except Exception as e:
                    log.warning("Startup display base apply failed: %s", e)
        finally:
            self._set_busy(False)

    def _start_daemon_bg(self):
        """Start OpenRGB (the wait for it is on the device worker) and the header clock.

        An unavailable OpenRGB is not an error here. Called by the start-up apply after the fans.
        """
        try:
            off_ui(ensure_openrgb_daemon)
        except Exception:
            pass
        self._start_header_clock()

    def _start_header_clock(self):
        """The 2 s clock behind the top bar's tooltip (the NVIDIA driver version). It reads only."""
        if getattr(self, "header_timer", None) is not None:
            return
        self.header_timer = QTimer(self)
        self.header_timer.timeout.connect(self._refresh_header)
        self.header_timer.start(2000)
        self._refresh_header()

    def _set_busy(self, busy):
        """While changes are being written, nothing that would start another edit can be pressed.

        The window itself stays alive: the tabs switch, it moves, hides and repaints. One run at a
        time is also what keeps changes in the order they were made.
        """
        self._busy = busy
        self.stack.setEnabled(not busy)  # the pages: sliders, dropdowns, colour buttons, "Look again"
        self.profile_combo.setEnabled(not busy)
        self.busy_line.set_busy(busy)
        self._show_apply_state()

    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        shell = QVBoxLayout(central)
        shell.setContentsMargins(0, 0, 0, 0)
        shell.setSpacing(0)

        # Build the pages before moving Fans' existing preset selector into the chrome.
        self.tab_names = ["Fans", "RGB", "Display"]
        self.fans_tab = FansTab(self.changes)
        self.rgb_tab = RgbTab(self.changes)
        # The pump display page sends nothing while the session is dormant, nor before the user has
        # applied something of the display (its saved face is then a default nobody chose).
        self.display_tab = NzxtDisplayTab(self.changes, dormant=self._dormant or "display" not in
                                          self.changes.applied.get("applied_parts", ()))
        self.display_tab.unit_changed.connect(self.fans_tab.show_units)  # Celsius or Fahrenheit, on the Fans page too, at once
        self.fans_tab.alert.connect(self._show_alerts)  # the temperature fail-safe has acted, or its notice has ended
        self.stack = QStackedWidget()
        for page in (self.fans_tab, self.rgb_tab, self.display_tab):
            self.stack.addWidget(page)

        # Top bar: the mark and the name, the profile in the middle, the window buttons. Left and
        # right are equally wide, so the profile sits in the middle. Its height is the theme's.
        bar = TopBar()
        bar.setObjectName("topBar")
        chrome = QHBoxLayout(bar)
        chrome.setContentsMargins(16, 0, 0, 0)
        chrome.setSpacing(0)
        brand = TopBar()
        brand.setFixedWidth(176)
        brand_row = QHBoxLayout(brand)
        brand_row.setContentsMargins(0, 0, 0, 0)
        brand_row.setSpacing(10)
        self.brand = brand  # its tooltip carries the NVIDIA driver version (SPEC 3)
        self.brand_mark = QLabel()
        self.brand_mark.setAccessibleName("Hardware Hub mark")
        app_name = QLabel("Hardware Hub")
        app_name.setObjectName("appName")
        for label in (self.brand_mark, app_name):
            label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            brand_row.addWidget(label)
        brand_row.addStretch()
        chrome.addWidget(brand)
        chrome.addStretch()
        profile = TopBar()
        profile_row = QHBoxLayout(profile)
        profile_row.setContentsMargins(0, 0, 0, 0)
        profile_row.setSpacing(8)
        profile_label = QLabel("Profile")
        profile_label.setObjectName("profileLabel")
        profile_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        profile_row.addWidget(profile_label)
        self.profile_combo = self.fans_tab.preset_combo
        self.profile_combo.setAccessibleName("Profile")
        self.profile_combo.setFixedWidth(168)
        profile_row.addWidget(self.profile_combo)
        self._last_profile = self.profile_combo.currentText()
        self.profile_combo.currentTextChanged.connect(self._on_profile_changed)
        chrome.addWidget(profile)
        chrome.addStretch()
        actions = QWidget()
        actions.setFixedWidth(176)
        buttons = QHBoxLayout(actions)
        buttons.setContentsMargins(0, 0, 0, 0)
        buttons.setSpacing(0)
        buttons.addStretch()
        for icon, hint, callback in (("window-min", "Minimize", self.showMinimized),
                                      ("window-max", "Maximize or restore", self._toggle_maximized),
                                      ("window-close", "Close", self.close)):
            btn = QPushButton()
            btn.setObjectName("closeBtn" if hint == "Close" else "windowBtn")
            set_icon(btn, icon, "windowButton.default.icon", 16,
                     hover_tint="windowButton.closeHover.icon" if hint == "Close" else "windowButton.hover.icon")
            btn.setAccessibleName(hint)
            btn.setToolTip(hint)
            btn.setFixedWidth(46)
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)  # as in a title bar: reached by pointer, not by Tab
            btn.clicked.connect(callback)
            buttons.addWidget(btn)
        chrome.addWidget(actions)
        shell.addWidget(bar)
        self.top_bar = bar

        # Navigation rail is a full-label list with the active band's only emphasis.
        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)
        shell.addLayout(body, 1)
        sidebar = QFrame()
        sidebar.setObjectName("sidebar")
        side = QVBoxLayout(sidebar)
        side.setObjectName("sideColumn")
        self.tab_buttons = {}
        for name in self.tab_names:
            btn = QPushButton("  " + TAB_TITLES[name])
            btn.setObjectName("sidebarBtn")
            btn.setAccessibleName(TAB_TITLES[name])
            btn.setCheckable(True)
            set_icon(btn, TAB_ICONS[name], "nav.default.icon", on_tint="nav.selected.icon", hover_tint="nav.hover.icon")
            btn.clicked.connect(lambda checked, n=name: self._switch_tab(n))
            side.addWidget(btn)
            self.tab_buttons[name] = btn
        side.addStretch()
        # The start-up switch. Like the Theme box under it, not an edit: it is saved at once and
        # touches no device. It says what the next start does; this session goes on as it is.
        # Its words stand over it as a caption that wraps: the side bar is narrow, and how many
        # words fit a line differs from theme to theme.
        start_caption = QLabel(START_SWITCH)
        start_caption.setObjectName("sideCaption")
        start_caption.setWordWrap(True)
        start_caption.setToolTip(START_TIP)
        side.addWidget(start_caption)
        self.start_check = QCheckBox()
        self.start_check.setAccessibleName(START_SWITCH)
        self.start_check.setToolTip(START_TIP)
        self.start_check.setChecked(self.changes.applied.get("apply_on_start", False))
        self.start_check.toggled.connect(self._start_chosen)
        side.addWidget(self.start_check)
        # The Theme box (SPEC 3). Not an edit: it switches at once, is saved at once, touches no
        # device, and stays usable while changes are being applied.
        theme_caption = QLabel("Theme")
        theme_caption.setObjectName("themeCaption")
        side.addWidget(theme_caption)
        self.theme_combo = QComboBox()
        self.theme_combo.setAccessibleName("Theme")
        for theme_id, name in theme.names():
            self.theme_combo.addItem(name, theme_id)
        self.theme_combo.setCurrentIndex(max(0, self.theme_combo.findData(theme.current()["id"])))
        self.theme_combo.currentIndexChanged.connect(self._theme_chosen)
        side.addWidget(self.theme_combo)
        body.addWidget(sidebar)

        # The title row contains one global commit and undo, never duplicate controls.
        main_area = QWidget()
        main_area.setObjectName("mainArea")
        main = QVBoxLayout(main_area)
        main.setContentsMargins(0, 0, 0, 0)
        main.setSpacing(0)
        self.busy_line = BusyLine()  # under the top bar, across the page area; it moves during a run
        main.addWidget(self.busy_line)
        title_row = QHBoxLayout()
        title_row.setObjectName("titleRow")
        self.page_title = QLabel()
        self.page_title.setObjectName("sectionTitle")
        title_row.addWidget(self.page_title, 1)
        self.apply_status = Chip("", "statusWarn")  # its object name says the kind, as it always did
        self.apply_status.setAccessibleName("Apply result")
        self.apply_status.hide()
        title_row.addWidget(self.apply_status)
        self._lcd_recovery_pending = False
        self.display_tab.push_status_changed.connect(self._lcd_recovery_status)
        self.reset_btn = QPushButton(" Undo edits")
        self.reset_btn.setObjectName("resetPending")
        set_icon(self.reset_btn, "undo", "buttonText.default.text", 16, hover_tint="buttonText.hover.text")
        self.reset_btn.setAccessibleName("Discard pending changes")
        self.reset_btn.setToolTip("Discard edits and restore last applied values")
        self.reset_btn.clicked.connect(self.discard_changes)
        title_row.addWidget(self.reset_btn)
        self.apply_btn = SpinButton("Apply")
        self.apply_btn.setObjectName("applyPending")
        self.apply_btn.setAccessibleName("Apply pending changes")
        self.apply_btn.setToolTip("Apply edits; with no LCD edits, reset and resend the applied LCD face")
        self.apply_btn.clicked.connect(self.apply_changes)
        title_row.addWidget(self.apply_btn)
        main.addLayout(title_row)
        title_rule = QFrame()  # a line under the title row, in the themes that rule it
        title_rule.setObjectName("titleRule")
        main.addWidget(title_rule)
        main.addWidget(self.stack, 1)
        body.addWidget(main_area, 1)
        self._switch_tab("Fans")

    def _wear_theme(self):
        """Put the current theme on: style sheet and palette for the application, then everything
        a style sheet cannot reach. Nothing here talks to a device."""
        app = QApplication.instance()
        app.setPalette(theme.palette())
        app.setStyleSheet(theme.qss())
        self.brand_mark.setPixmap(theme.mark())
        for index in range(self.theme_combo.count()):
            self.theme_combo.setItemIcon(index, QIcon(theme.icon(
                "theme", theme.widget("input", "default", "icon"), theme.current()["size"]["icon"])))
        restyle(self)
        self.display_tab.retheme()

    def _theme_chosen(self, index):
        """The Theme box: wear it now and remember it. Not an edit, so no Apply and no Undo (SPEC 3)."""
        chosen = theme.use(self.theme_combo.itemData(index))["id"]
        self._wear_theme()
        self.changes.applied["theme"] = chosen  # the next Apply writes the whole config; keep the choice in it
        try:
            save_setting("theme", chosen)
        except (OSError, ValueError):
            logging.getLogger(__name__).exception("Theme choice could not be saved")

    def _start_chosen(self, on):
        """The start-up switch: remembered at once. Not an edit, so no Apply and no Undo, and no
        device is touched: with it on, the next start applies the saved settings by itself."""
        self.changes.applied["apply_on_start"] = on  # the next Apply writes the whole config; keep the choice in it
        try:
            save_setting("apply_on_start", on)
        except (OSError, ValueError):
            logging.getLogger(__name__).exception("The start-up choice could not be saved")

    def _toggle_maximized(self):
        if self.isMaximized():
            self.showNormal()
        else:
            self.showMaximized()

    def _on_profile_changed(self, name):
        """Stage a named lighting snapshot; manual Custom never replays stale light."""
        self.changes.stage("profile", name)
        if getattr(self.fans_tab, "_manual_profile_select", False):
            return
        cfg = self.changes.applied
        current = {"nzxt_display": cfg["nzxt_display"],
                   "rgb_last_color": cfg["rgb_last_color"],
                   "rgb_last_effect": cfg["rgb_last_effect"]}
        profiles = cfg.get("lighting_profiles", {})
        target = profiles.get(name, current) if isinstance(profiles, dict) else current
        from .nzxt_display_tab import MODES
        from .lcd_render import valid_hex
        from .rgb_control import RGB_EFFECTS
        settings = target.get("nzxt_display") if isinstance(target, dict) else None
        if (not isinstance(settings, dict) or settings.get("mode") not in MODES or
            type(settings.get("brightness")) is not int or not 0 <= settings["brightness"] <= 100 or
            settings.get("orientation") not in (0, 90, 180, 270) or
            not isinstance(settings.get("last_image", ""), str) or
            not valid_hex(target.get("rgb_last_color")) or
            target.get("rgb_last_effect") not in RGB_EFFECTS):
            target = current
        self.display_tab.stage_settings({**current["nzxt_display"], **target["nzxt_display"]})
        self.rgb_tab.stage_all(target["rgb_last_color"], target["rgb_last_effect"])

    def _pending_changed(self):
        """Expose one visible transaction count and pause LCD streams while dirty."""
        self._show_alerts()
        self._show_apply_state()
        self.display_tab.pending_changed()

    def _show_apply_state(self):
        """Apply and Undo: the count of staged edits, or "Applying…" and locked during a run."""
        count = len(self.changes.pending)
        if self._busy:
            self.apply_btn.setText("Applying…")
            self.apply_btn.setAccessibleName("Applying changes")
        else:
            self.apply_btn.setText(f"Apply {count} change{'' if count == 1 else 's'}" if count else "Apply")
            self.apply_btn.setAccessibleName("Apply pending changes" if count else "Apply — reset applied LCD")
        self.apply_btn.setEnabled(not self._busy)  # Outside a run: recovery must remain clickable without staged edits.
        self.apply_btn.set_spinning(self._busy)
        self.reset_btn.setVisible(bool(count) and not self._busy)
        # The look: an ordinary button with nothing waiting, the accent with edits waiting (SPEC 5.1).
        mode = "busy" if self._busy else "pending" if count else "idle"
        if self.apply_btn.property("mode") != mode:
            self.apply_btn.setProperty("mode", mode)
            self.apply_btn.style().unpolish(self.apply_btn)
            self.apply_btn.style().polish(self.apply_btn)

    def _show_alerts(self):
        """The chip in the title row, on every page: an unverified fan state before all else (a
        failed undo after an Apply, or a fan whose state the app does not know: fans_tab.unverified),
        then what the temperature fail-safe did (fans_tab._failsafe_check), else nothing."""
        if self.fans_tab.cooling_uncertain or self.fans_tab.unverified:
            self._show_cooling_alert()
        elif self.fans_tab.failsafe:
            self.apply_status.set(self.fans_tab.failsafe, "statusErr", tooltip=self.fans_tab.failsafe_tip)
            self.apply_status.show()
        elif self._dormant:
            self.apply_status.set(NOT_APPLIED, "chipNeutral", tooltip=NOT_APPLIED_TIP)
            self.apply_status.show()
        else:
            self.apply_status.hide()

    def _show_cooling_alert(self):
        """Never bury an unverified physical fan state behind a retry message."""
        self.apply_status.set("⚠ COOLING UNVERIFIED — check RPM/temps now", "statusErr",
                              tooltip="A fan write or rollback failed. Check physical RPM and temperatures before continuing.")
        self.apply_status.show()

    def _lcd_recovery_status(self, text, kind, tooltip):
        """Expose manual LCD feedback off Lighting without burying cooling alerts."""
        if not self._lcd_recovery_pending:
            return
        if self.fans_tab.cooling_uncertain or self.fans_tab.unverified or self.fans_tab.failsafe:
            self._show_alerts()
        elif self.stack.currentWidget() is not self.display_tab:
            self.apply_status.set(text, kind, tooltip=tooltip)
            self.apply_status.show()
        if not self.display_tab._frame_running:
            self._lcd_recovery_pending = False

    def discard_changes(self):
        """Discard uncommitted widget edits on Reset or window close."""
        if not self.changes.pending:
            return
        self.changes.discard()
        self.fans_tab.restore_applied()
        self.rgb_tab.restore_applied()
        self.display_tab.restore_applied()
        self._last_profile = self.changes.baseline["profile"]

    def closeEvent(self, event):
        if not self._busy:  # a run is writing the staged edits: they are its to finish
            self.discard_changes()
        event.ignore()
        self.hide()  # The applied LCD stream belongs to the process, not the window.

    def apply_changes(self):
        """Only hardware/config commit path; failed devices retain their staged keys.

        The device writes run on the device worker, in the order written here, while the window
        goes on handling events; it is busy for the whole run, so a second run cannot start.
        """
        if self._busy:
            return
        if self._dormant:
            if waiting():  # e.g. the lights are being looked for: after that call, not inside its wait
                QTimer.singleShot(100, self.apply_changes)
                return
            self._wake()
        pending = dict(self.changes.pending)
        if self.fans_tab.failsafe:
            # The fail-safe put fans at full speed and said so. Apply is the user's word again: first
            # the speeds those fans were held at, then whatever is staged. With nothing staged that
            # is all this click does.
            self._set_busy(True)
            try:
                self.fans_tab.end_failsafe()
            finally:
                self._set_busy(False)
            if not pending:
                return
        if not pending:
            self.display_tab.wake()  # a click with nothing staged asks for the pump display's face
            self._lcd_recovery_pending = True
            if not self.display_tab.reset_applied_lcd():  # No fan/RGB/config write for a clean recovery click.
                self._lcd_recovery_pending = False
            return
        self._set_busy(True)
        try:
            self._write_changes(pending)
        finally:
            self._set_busy(False)

    def _write_changes(self, pending):
        """One Apply run: every tab writes its staged edits, then the config is saved."""
        cfg = deepcopy(self.changes.applied)
        completed = set()
        for tab in (self.fans_tab, self.rgb_tab, self.display_tab):
            try:
                completed.update(tab.commit(pending, cfg))
            except Exception:
                logging.getLogger(__name__).exception("Apply device write failed")
        if not any(key.startswith("display.") for key in pending):
            self._lcd_recovery_pending = True
            if not self.display_tab.reset_applied_lcd():
                self._lcd_recovery_pending = False
        if "profile" in pending:
            # A profile is applied only after every requested device setting succeeds.
            if completed == set(pending) - {"profile"}:
                previous = self.changes.applied
                profiles = cfg.setdefault("lighting_profiles", {})
                if not isinstance(profiles, dict):
                    profiles = cfg["lighting_profiles"] = {}
                profiles[self._last_profile] = {"nzxt_display": deepcopy(previous["nzxt_display"]),
                                                "rgb_last_color": previous["rgb_last_color"],
                                                "rgb_last_effect": previous["rgb_last_effect"]}
                profiles[pending["profile"]] = {"nzxt_display": deepcopy(cfg["nzxt_display"]),
                                                 "rgb_last_color": cfg["rgb_last_color"],
                                                 "rgb_last_effect": cfg["rgb_last_effect"]}
                completed.add("profile")
                self._last_profile = pending["profile"]
        if completed:
            cfg["theme"] = self.changes.applied.get("theme", theme.DEFAULT)  # a theme chosen during this run
            cfg["apply_on_start"] = self.changes.applied.get("apply_on_start", False)  # and the start-up switch, if it was turned
            # What this run wrote is the user's own from now on: it is applied at the next start.
            cfg["applied_parts"] = [part for part, prefix in PARTS.items() if part in cfg.get("applied_parts", ())
                                    or any(key.startswith(prefix) for key in completed)]
            try:
                save_config(cfg)
            except OSError:
                logging.getLogger(__name__).exception("Applied hardware but config persistence failed")
                if any(key.startswith("fans.") for key in completed):
                    self.fans_tab.cooling_uncertain = True
                    self._show_cooling_alert()
                    self.apply_status.setToolTip("Save unconfirmed after fan writes. Verify physical cooling, then retry Apply.")
                else:
                    self.apply_status.setText("⚠ Save unconfirmed; check devices, retry Apply")
                    self.apply_status.show()
                return
            self.changes.commit(completed, cfg)
            logging.getLogger(__name__).info("Apply committed: %s", ", ".join(sorted(completed)))
        if self.changes.pending:
            logging.getLogger(__name__).warning("Apply incomplete: %s", sorted(self.changes.pending))
            if self.fans_tab.cooling_uncertain:
                self._show_cooling_alert()
            else:
                self.apply_status.setText("⚠ Incomplete; retry pending changes")
                self.apply_status.show()

    def _switch_tab(self, name: str):
        self.stack.setCurrentIndex(self.tab_names.index(name))
        self.page_title.setText(TAB_TITLES[name])
        for label, btn in self.tab_buttons.items():
            btn.setChecked(label == name)

    def _refresh_header(self):
        """The NVIDIA driver version, as the tooltip of the name in the top bar."""
        try:
            version = system_status().get("nvidia_version", "")
            self.brand.setToolTip(f"NVIDIA driver {version}" if version else "")
        except Exception:
            pass


def _capture_exception(exc_type, exc_val, exc_tb):
    """Persist an uncaught Python traceback without masking the original error."""
    try:
        target = Path(__file__).resolve().parents[2] / "evidence" / (
            "crash_" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ") + ".txt")
        with target.open("x") as output:
            traceback.print_exception(exc_type, exc_val, exc_tb, file=output)
    except Exception:
        logging.getLogger(__name__).exception("Could not write crash evidence")
    sys.__excepthook__(exc_type, exc_val, exc_tb)


def _claim_instance(on_open, runtime=None):
    """Own one runtime lock/socket; later launches only reopen this window.

    The lock is a flock on a file in the runtime folder. Every native call on the pump inherits it
    (kraken_lighting.INSTANCE_FD), so it stays held for as long as such a call may still run, also
    after this process has ended, however it ended: a later launch does not take the pump beside it
    (X2). It finds the lock held and nobody at the socket, and fails; the service tries again."""
    runtime = Path(runtime or os.environ.get("XDG_RUNTIME_DIR") or Path.home() / ".local/state/hardware-hub")
    runtime.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(runtime / "hardware-hub.lock", os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    address = str(runtime / "hardware-hub.sock")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        socket = QLocalSocket()
        # The owner may hold the lock before listen(); retry without creating another owner.
        for _ in range(10):
            socket.abort()
            socket.connectToServer(address)
            if socket.waitForConnected(200):
                break
            time.sleep(.1)
        else:
            raise RuntimeError(f"Hardware Hub locked but cannot reach running instance: {socket.errorString()}")
        logging.getLogger(__name__).info("Hardware Hub already running; requested window")
        socket.disconnectFromServer()
        return None

    def unlock():  # this process's hold; the native calls on the pump still running keep theirs
        kraken_lighting.INSTANCE_FD = None
        os.close(fd)
    os.ftruncate(fd, 0)
    os.write(fd, f"{os.getpid()}\n".encode())  # who holds it, for a person who looks (as QLockFile wrote it)
    lock = SimpleNamespace(fd=fd, unlock=unlock)
    kraken_lighting.INSTANCE_FD = fd
    # Only the lock owner may remove a socket left behind by a crashed process.
    QLocalServer.removeServer(address)
    server = QLocalServer()
    if not server.listen(address):
        lock.unlock()
        raise RuntimeError(f"Cannot listen for Hardware Hub launches: {server.errorString()}")
    def open_pending():
        while server.hasPendingConnections():
            server.nextPendingConnection().deleteLater()
            on_open()
    server.newConnection.connect(open_pending)
    return lock, server


def _open_window(window):
    window.showNormal()
    window.raise_()
    window.activateWindow()


def _install_tray(app, window):
    """Give a hidden window an explicit reopen and clean-exit path."""
    tray = QSystemTrayIcon(theme.app_icon(), app)  # the HH mark, the same in every theme
    tray.setToolTip("Hardware Hub")
    menu = QMenu(window)
    menu.addAction("Open Hardware Hub", lambda: _open_window(window))
    menu.addAction("Quit Hardware Hub", lambda: _quit_from_tray(app))
    tray.setContextMenu(menu)
    tray.activated.connect(lambda reason: _open_window(window) if reason == QSystemTrayIcon.ActivationReason.DoubleClick else None)
    tray.show()
    return tray


def _quit_from_tray(app):
    """Start the service only after this owner exits, including its atexit restore."""
    if os.environ.get("INVOCATION_ID"):
        try:
            # A transient unit survives our exit; waiting for our PID avoids a second owner during fan restore.
            result = subprocess.run(
                ["systemd-run", "--user", "--collect", f"--unit=hardware-hub-tray-resume-{os.getpid()}",
                 "/bin/sh", "-c", 'while kill -0 "$1" 2>/dev/null; do sleep .2; done; '
                 'exec systemctl --user start hardware-hub.service', "sh", str(os.getpid())],
                capture_output=True, text=True, timeout=5)
            if result.returncode:
                logging.getLogger(__name__).error("Cannot queue service resume: %s", result.stderr.strip())
        except (OSError, subprocess.TimeoutExpired):
            logging.getLogger(__name__).exception("Cannot queue service resume")
    app.quit()


def _end_now(code):
    """End this process at once (os._exit): the kernel then frees the pump and this process's hold on
    the instance lock together; a native call on the pump that still runs keeps its own hold until it
    has ended (_claim_instance). For an exit that leaves a pump call under way (X2). Tests
    stand in for it."""
    logging.shutdown()
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)


def main():
    # Preserve the existing launch, fan-enable restore, and crash hook.
    sys.excepthook = _capture_exception
    logging.basicConfig()
    logging.getLogger("hardware_hub.nzxt_display_tab").setLevel(logging.INFO)
    logging.getLogger("hardware_hub.kraken_lighting").setLevel(logging.INFO)
    logging.getLogger("hardware_hub.kraken_cam_stream").setLevel(logging.INFO)
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    window = None
    instance = _claim_instance(lambda: _open_window(window))
    if instance is None:
        return 0
    # The window uses installed fonts named by its theme; the files in fonts/ are only for the
    # picture drawn for the pump glass (lcd_render). The window wears its theme when it is built.
    marks = InputMarks()  # kept alive by this frame for as long as the application runs
    app.installEventFilter(marks)
    app.setWindowIcon(theme.app_icon())
    app.setDesktopFileName("com.hardwarehub.app")
    from .hardware import card_readings_off_window, hand_back, held, left_behind
    if left_behind():  # a process that ended with fans in its hold: they go back before anything else
        still_held = hand_back()
        if still_held:  # kept, not forgotten: no fan is taken until they are back (hardware._left)
            logging.getLogger(__name__).critical(
                "The fans an earlier Hardware Hub process left held could not all be handed back (%s); no fan is "
                "set to a fixed speed until they are. Check pump/fan RPM and temperatures.", ", ".join(still_held))
    import atexit
    window = MainWindow()
    card_readings_off_window()  # from here on the window's thread never waits on the card's driver (F34)
    # Keep the instance lock until USB drain and cooling restoration finish.
    stopped = False
    def shutdown():
        nonlocal stopped
        if stopped:
            return
        # Cooling first: every fan the app holds goes back (the pump and the radiator fan, the
        # board headers, the card's fan) before anything else is closed, so an error or a hang
        # while the display or the lights close cannot keep a fan where the app put it. Every wait
        # in it is bounded (hardware.hand_back), and it waits for no device call that was under
        # way as the app quit (device_worker.QUIT_WAIT_S). Then the rest, each step on its own, so
        # one that fails does not keep the next from running; each of them is bounded too.
        not_given_back = hand_back()
        try:
            settled = window.display_tab.shutdown() is not False  # False: one of its USB jobs still runs
        except Exception:
            settled = False  # it could not say that they have ended
            logging.getLogger(__name__).exception("Shutdown: closing the pump display failed")
        try:
            stop_openrgb_daemon()  # the server: ours only
        except Exception:
            logging.getLogger(__name__).exception("Shutdown: stopping the lighting server failed")
        if held():  # a fan write that was under way as the app quit has gone through since: once more
            not_given_back = hand_back()
        if not_given_back:
            logging.getLogger(__name__).critical(
                "Cooling restoration failed for %s; no verified owner handoff. Check pump/fan RPM and temperatures.",
                ", ".join(not_given_back))
            raise RuntimeError("Cooling restoration failed; shutdown is not successful")
        instance[1].close()
        stopped = True
        if settled and not pump_held_back() and not device_busy():
            instance[0].unlock()
            return
        # A pump call may still be under way: a display job that did not end, a call in quarantine,
        # a device call the quit did not wait for. The instance lock is not given up while it may
        # own the pump, or a second launch could take the pump beside it (X2): the process
        # ends now, and the kernel frees the pump and the lock together; a native call still running
        # keeps the lock until it has ended (_claim_instance). The cooling is back already.
        logging.getLogger(__name__).warning(
            "Shutdown: a pump call may still be under way; the instance lock goes with this process, which ends now")
        _end_now(0)
    atexit.register(shutdown)
    previous = {sig: signal.signal(sig, lambda *_: app.quit()) for sig in (signal.SIGTERM, signal.SIGINT)}
    try:
        tray = _install_tray(app, window)
        # Service startup keeps the LCD timers and tray alive without mapping a window.
        if os.environ.get("HARDWARE_HUB_HEADLESS") != "1":
            window.show()
        return app.exec()
    finally:
        shutdown()
        atexit.unregister(shutdown)
        for sig, handler in previous.items():
            signal.signal(sig, handler)


if __name__ == "__main__":
    sys.exit(main())
