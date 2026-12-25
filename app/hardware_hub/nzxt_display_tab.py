# SPDX-License-Identifier: GPL-3.0-or-later
"""NZXT display controls: live 640px LCD frames and device-level settings."""
import logging
import math
import time
import tempfile
from copy import deepcopy
from pathlib import Path
from queue import Queue, Empty
from threading import Thread
from PIL import Image
from PySide6.QtCore import Qt, QTimer, QSize, Signal
from PySide6.QtGui import QColor, QImage, QPixmap, QPainter, QLinearGradient, QIcon
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QBoxLayout, QGridLayout, QLabel,
    QPushButton, QComboBox, QGroupBox, QFrame, QFileDialog, QSlider,
    QMessageBox, QScrollArea, QCheckBox, QColorDialog,
    QToolButton, QDialog, QDialogButtonBox, QListView, QApplication, QSizePolicy,
    QStyle, QStyleOptionToolButton, QStylePainter,
)
from . import theme
from .style import Chip, ElidedCheckBox, SensorTile, add_card_shadow, device_header, set_icon

from .kraken_lighting import (
    kraken_set_screen, kraken_set_brightness, kraken_set_orientation, kraken_reset_lcd_buckets,
    kraken_apply_display_base, liquidctl_available,
    kraken_lcd_connection, kraken_lcd_disconnected, kraken_lcd_sync_due, lcd_refusal,
)
from .kraken_ring_integration import (
    initialize_kraken_ring, shutdown_kraken_ring, set_lcd_sensor_frame,
    request_lcd_reinit, is_lcd_bulk_unavailable, set_lighting_repaint_hook,
    set_cam_frame_hook, cam_stream_active,
)
from .kraken_ring import pump_held_back
from .hardware import (
    cpu_temp, gpu_temp, gpu_load, gpu_mem_percent, sys_ram_percent,
    kraken_status, kraken_available, gpu_available,
)
from . import lcd_render
from .config import PendingChanges, save_setting
from .device_worker import off_ui, waiting

log = logging.getLogger(__name__)


def gauge_name(unit="c"):
    """The CPU gauge face's name. Its range, 30 to 95 °C on the glass, is written in the unit shown."""
    low, high = (round(lcd_render.shown_temp(celsius, unit)) for celsius in (30, 95))
    return f"Temp Gauge — CPU ({low}–{high}{lcd_render.unit_mark(unit)})"


# Short face names; the detail remains as a subtitle/tooltip below the selector.
MODES = {
    "base":        ("Base Infographic", False, True),
    "cam_dual":    ("Dual Infographic", False, True),
    "cam_triple":  ("Triple Infographic", False, True),
    "square":      ("Square", False, True),
    "dual_bar":    ("Dual Square", False, True),
    "clock_analog": ("Clockface — Analog + temperatures", False, True),
    "clock_digital": ("Clockface — Digital + temperatures", False, True),
    "clock_gradient": ("Clockface — Digital Gradient + temperatures", False, True),
    "base_gif":    ("Base + GIF", True, True),
    "dual_gif":    ("Dual + GIF", True, True),
    "triple_gif":  ("Triple + GIF", True, True),
    "carousel":    ("Carousel", True, False),
    "liquid":      ("Liquid (device firmware passthrough)", False, False),
    "gauge":       (gauge_name(), False, True),
    "info_single": ("Legacy Infographic", False, True),  # saved-mode compatibility
    "info_dual":   ("Legacy Infographic", False, True),
    "info_triple": ("Legacy Infographic", False, True),
    "info_quad":   ("Legacy Infographic", False, True),
    "static":      ("Static Image", True, False),
    "gif":         ("Animated GIF", True, False),
}
MODE_DETAIL = {"base": "Single ring gauge · Liquid by default",
               "cam_dual": "Two side-arc radials · CPU + GPU by default",
               "cam_triple": "Multi-arc rings · GPU + CPU + Liquid by default",
               "info_triple": "Big-number layout · choose 1–4 readings",
               "square": "Liquid radial fill", "dual_bar": "CPU / GPU bars"}
RENDER_MODES = {k for k, v in MODES.items() if v[2]}
GIF_MODES = {"base_gif", "dual_gif", "triple_gif"}
ANIMATED_MODES = GIF_MODES | {"gif"}
METRIC_MODE = {"base_gif": "base", "dual_gif": "cam_dual", "triple_gif": "cam_triple"}
METRIC_LIMITS = {"base": (1, 1), "cam_dual": (2, 2), "cam_triple": (3, 3),
                 "info_triple": (1, 4)}
# Words on a sensor tile (design SPEC 5.4 and 8.4: the design proposals, not chosen yet).
# "Too hot" stood as "DANGER". "Warm" is new: set WARM = "" and the warm level shows nothing, as before.
WARM, TOO_HOT, NO_READING = "Warm", "Too hot", "No reading"
# What the page says when the pump (USB 1e71:300c) is not there. Its screen is the only place a
# picture is ever sent to: with the pump absent nothing is sent anywhere. The preview shows these
# words, and _refresh() reads them back to know that it has said so.
NOT_CONNECTED = "Pump display not connected"
# What the page says while the pump is in quarantine (kraken_ring.pump_held_back): a call on the
# app's connection to it timed out and still runs, or that connection is not let go yet, and every
# display writer refuses meanwhile (N5). New words of 2026-12-24 and 2026-12-25 (the second clause of
# the tooltip); the design review has not seen them yet.
HELD_BACK = "Pump display held back"
HELD_BACK_TIP = ("A call to the pump has not ended, or its last connection could not be let go. Nothing is sent to "
                 "its display until then, or until Hardware Hub is restarted. The fans are not affected.")
# What the page says on a pump whose firmware the display was not proven on (F10); the
# tooltip says which firmware (kraken_lighting.lcd_refusal). New words of 2026-12-24, as HELD_BACK.
LCD_OFF = "Pump display off · firmware not proven"
# How long shutdown() waits for each of its two USB jobs (the keep-alive, a picture upload) to end.
# Generous for a picture over the CLI path; the fans are handed back before this wait (main()).
SHUTDOWN_JOIN_S = 10
SENSOR_TILES = (("cpu", "CPU", "cpu_temp"), ("liquid", "Liquid", "liquid"), ("gpu", "GPU", "gpu_temp"), ("load", "GPU load", "gpu_load"))

CAROUSEL_MODES = tuple(key for key in MODES if key in RENDER_MODES and
                       key not in ("info_single", "info_dual", "info_quad")) + ("static", "gif")
DURATIONS = (5000, 10000, 15000, 20000, 25000, 30000)


def _gradient_icon(stops):
    """Draw actual interpolated stops in the dropdown and custom preview."""
    pixmap = QPixmap(90, 12)
    gradient = QLinearGradient(0, 0, 90, 0)
    for index, color in enumerate(stops):
        gradient.setColorAt(index / (len(stops) - 1), QColor(*color))
    painter = QPainter(pixmap)
    painter.fillRect(pixmap.rect(), gradient)
    painter.end()
    return QIcon(pixmap)


class FacePopup(QFrame):
    """Non-scrolling, click-toggle list; Qt.Popup dismisses on outside clicks."""
    def __init__(self, parent=None):
        super().__init__(parent, Qt.Popup | Qt.FramelessWindowHint)
        self.setObjectName("facePopup")
        self.setFocusPolicy(Qt.StrongFocus)
        self.setLayout(QVBoxLayout())
        self.layout().setContentsMargins(5, 5, 5, 5)
        self.layout().setSpacing(1)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            self.hide()
        else:
            super().keyPressEvent(event)


class FaceButton(QToolButton):
    """A button that looks like a dropdown: its text at the left, the chevron at the right edge.

    It is as wide as its column, never as its text: a text too long for it ends in "…".
    """
    def paintEvent(self, event):
        option = QStyleOptionToolButton()
        self.initStyleOption(option)
        text, option.text = option.text, ""  # the box from the style sheet; the text is drawn here, at the left
        painter = QStylePainter(self)
        painter.drawComplexControl(QStyle.ComplexControl.CC_ToolButton, option)
        pad = theme.current()["space"]["controlPadX"]
        state = "default" if self.isEnabled() else "disabled"
        painter.setPen(theme.qcolor(theme.widget("input", state, "text")))
        room = self.rect().adjusted(pad, 0, -(pad + 20), 0)
        painter.drawText(room, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                         painter.fontMetrics().elidedText(text, Qt.TextElideMode.ElideRight, room.width()))
        painter.drawPixmap(self.width() - pad - 16, (self.height() - 16) // 2,
                           theme.icon("chevron-down", theme.widget("input", state, "icon"), 16))


class CustomGradientDialog(QDialog):
    """Two native color wheels update a full-width gradient preview."""
    def __init__(self, stops, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Custom ring gradient")
        self.colors = [QColor(*stop) for stop in (stops[0], stops[-1])]
        root = QVBoxLayout(self)
        self.preview = QLabel()
        self.preview.setFixedHeight(36)
        root.addWidget(self.preview)
        row = QHBoxLayout()
        self.wells = []
        for i, title in enumerate(("Start color…", "End color…")):
            button = QPushButton(title)
            button.clicked.connect(lambda _checked=False, n=i: self._pick(n))
            row.addWidget(button)
            self.wells.append(button)
        root.addLayout(row)
        actions = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        actions.accepted.connect(self.accept)
        actions.rejected.connect(self.reject)
        root.addWidget(actions)
        self._update_preview()

    def _pick(self, index):
        dialog = QColorDialog(self.colors[index], self)
        dialog.setOption(QColorDialog.DontUseNativeDialog)
        dialog.currentColorChanged.connect(lambda color: self._preview_color(index, color))
        if dialog.exec() == QDialog.Accepted:
            self.colors[index] = dialog.selectedColor()
        self._update_preview()

    def _preview_color(self, index, color):
        if color.isValid():
            colors = self.colors.copy()
            colors[index] = color
            self._update_preview(colors)

    def _update_preview(self, colors=None):
        colors = colors or self.colors
        stops = [tuple((c.red(), c.green(), c.blue())) for c in colors]
        icon = _gradient_icon(stops)
        self.preview.setPixmap(icon.pixmap(360, 36).scaled(360, 36))
        for button, color in zip(self.wells, colors):
            button.setStyleSheet(f"background: {color.name()}; color: {'#000000' if color.lightness() > 160 else '#FFFFFF'};")


class NzxtDisplayTab(QWidget):
    """LCD previews and owned USB workers share honest transport-only status."""
    push_status_changed = Signal(str, str, str)
    frame_wanted = Signal()  # queued from the CAM stream thread: draw the next picture
    unit_changed = Signal()  # Celsius or Fahrenheit was chosen: every temperature in the window follows

    # Time constant (s) of the temperature easing: after this long a shown value has covered 63 %
    # of a jump, after three times this 95 %. Smaller is snappier, larger is smoother. Tuning knob.
    EASE_TAU_S = 1.5

    def __init__(self, changes=None, dormant=False):
        super().__init__()
        self.changes = changes or PendingChanges()
        # True while the pump display is not the app's to write to: in a session in which nothing
        # has been applied yet, and as long as the user has never applied anything of the display
        # (main_window). Until then this page sends nothing to the pump, not the saved face, not
        # the backlight, not even the opening of its USB connection. It shows the preview and the
        # readings. wake() ends it.
        self.dormant = dormant
        self.settings = deepcopy(self.changes.applied["nzxt_display"])
        self._render_settings = None
        self.setObjectName("tabPage")
        self._selected_file = ""
        self._active_mode = None
        self._lcd_connection = kraken_lcd_connection()
        self._lcd_verified = True          # Last observed display-base verification state.
        self._lcd_unverified_since = None  # Monotonic time the current verified=False streak began.
        self._lcd_alert_emitted = False     # One WARNING per off-bus event, not per retry.
        self._restore_after_edit = False
        self._preview_path = None
        self._source_image = QImage()
        self._carousel_started = 0.0
        self._carousel_items = []
        self._carousel_duration = 5000
        self._carousel_index = 0
        self._carousel_face = None
        self._carousel_step = 0
        self._lcd_push_failures = 0
        self._lcd_base_failures = 0
        self._base_running = False
        self._base_results = Queue()
        self._stopping = False
        self._base_thread = None
        self._frame_thread = None
        self._frame_running = False
        # True while an Apply of this tab has its LCD writes on the device worker. The Qt thread
        # handles events meanwhile; the tab's clocks must not send to the LCD then.
        self._applying = False
        self._frame_results = Queue()
        self._frame_poll = QTimer(self)
        self._frame_poll.timeout.connect(self._finish_frame)
        self._base_poll = QTimer(self)
        self._reconnecting = False
        self._last_reconnect_log = 0.0
        self._base_poll.timeout.connect(self._finish_display_base)
        self._restoring = True
        # Host timer drives full-color static pushes, not firmware GIF playback.
        self._animation_timer = QTimer(self)
        self._animation_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._animation_timer.timeout.connect(self._animation_tick)
        self._build_ui()
        self._restore_config()
        self._show_unit()
        self._on_mode_changed()  # While restoring: synchronize file controls, no write.
        for key, value in self.settings.items():
            # "logo": the HH mark switch is gone and nothing reads the key an older config file
            # or profile still carries, so it is never an edit.
            if key not in ("palettes", "logo"):
                self.changes.register(f"display.{key}", value)
        self._restoring = False
        # Latest readings (every 200 ms, _sensor_read_tick) and the eased temperatures drawn from them.
        self._target_cpu_temp = self._target_liquid_temp = self._target_gpu_temp = 0.0
        self._shown_temps = {}
        self._eased_at = 0.0
        self._sensor_read_tick()
        # The CAM stream asks for a fresh picture after every frame it sends (its thread -> Qt).
        self._frame_wanted_queued = False
        self.frame_wanted.connect(self._stream_frame_wanted)
        set_cam_frame_hook(self._on_stream_frame)
        # Fallback push interval (floor 2000 ms). Set before _refresh(): its first push names it in the status.
        self._sensor_interval_ms = max(2000, int(self.settings.get("lcd_sensor_interval_ms", 2000)))
        self._refresh()
        self._preview_selected()  # Initial preview, without a launch-time device write.
        self._set_push_status("Preview only · not sent to LCD" if kraken_available() else
                              NOT_CONNECTED, "statusWarn" if kraken_available() else "statusErr")

        # Keep the existing 2s render/preview/push cadence for applied modes.
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._refresh)
        self.timer.start(2000)
        # Restore the backlight before replaying any last-applied face headlessly.
        if kraken_available():
            QTimer.singleShot(0, self._restore_display)
        self._base_timer = QTimer(self)
        self._base_timer.timeout.connect(self._queue_display_base)
        self._base_timer.start(60000)

        # Fallback push timer (floor 2000 ms): starts and restarts the CAM stream, and is the only
        # push clock for devices without it. While the CAM stream runs it draws on the stream's
        # own clock instead (frame_wanted), one fresh picture per frame sent.
        self._sensor_timer = QTimer(self)
        self._sensor_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._sensor_timer.timeout.connect(self._sensor_tick)
        self._sensor_timer.start(self._sensor_interval_ms)

        # Short-interval sensor read timer (B-01): reads sensors every 200 ms so every
        # frame eases toward a current reading.
        self._sensor_read_timer = QTimer(self)
        self._sensor_read_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._sensor_read_timer.timeout.connect(self._sensor_read_tick)
        self._sensor_read_timer.start(200)

        # Self-heal timer: periodically re-assert image mode to recover a silently-blacked panel.
        # Two-cadence model (boot-phase fast, steady-state slow), matching OpenKraken engine.py.
        self._lcd_selfheal_timer = QTimer(self)
        self._lcd_selfheal_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._lcd_selfheal_timer.timeout.connect(self._tick_lcd_selfheal)
        self._lcd_selfheal_timer.start(5000)  # check every 5s; actual re-assert is gated by cadence
        self._lcd_stream_started_at: float | None = None
        self._last_lcd_reassert: float = 0.0

        # Initialize the driver for sensor frame streaming
        if kraken_available() and not self.dormant:
            initialize_kraken_ring()
            # Lighting repaint hook: after a sensor frame lands, repaint lighting
            # to ensure the ring/fan LEDs stay in sync with the LCD content.
            set_lighting_repaint_hook(self._repaint_lighting)

        # USB disconnection/reconnection handling
        self._reconnecting = False
        self._last_reconnect_log = 0.0
        # Reconnect backoff/ceiling state (H-01, mirrors KrakenRing):
        # max 4 attempts, exponential backoff 1/2/4/8s, ceiling hit stops auto-reconnect.
        self._reconnect_attempts = 0
        self._last_reconnect_attempt = 0.0
        self._reconnect_backoff_until = 0.0
        self._reconnect_ceiling_hit = False
        self._reconnect_timer = QTimer(self)
        self._reconnect_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._reconnect_timer.timeout.connect(self._check_usb_reconnect)
        self._reconnect_timer.start(3000)  # Poll every 3s for device re-enumeration

    def wake(self):
        """The user asked for the pump display: with an Apply of display edits, with an Apply with
        nothing staged, or with the first Apply of a session where the display was applied before.
        From here on the page talks to the pump as it always did. The Apply itself sends the face."""
        if not self.dormant:
            return
        self.dormant = False
        if kraken_available():
            initialize_kraken_ring()
            set_lighting_repaint_hook(self._repaint_lighting)

    def _check_usb_reconnect(self):
        """Poll for USB re-enumeration and recover display if device returns.

        Implements reconnect backoff/ceiling (H-01, mirrors KrakenRing):
        - Max 4 attempts, exponential backoff 1/2/4/8s
        - Ceiling hit → log warning, stop auto-reconnect, require manual reset
        - Physical re-enumeration resets backoff state
        """
        if self._stopping:
            self._reconnect_timer.stop()
            return
        if self.dormant or waiting():  # dormant: nothing is sent, so there is nothing to recover
            return  # waiting(): a device call is being waited for: look again at the next poll

        # Is the pump there? It is the only device this page talks to.
        connection_300c = kraken_lcd_connection()
        connected = kraken_available() and connection_300c is not None

        now = time.monotonic()

        if connected and self._reconnecting:
            # Device has reconnected - recover
            log.info("USB reconnection detected: device_type=%s", "300c")
            self._reconnecting = False
            self._lcd_connection = connection_300c
            self._lcd_verified = False
            self._lcd_unverified_since = now
            self._lcd_alert_emitted = False
            self._lcd_base_failures = 0
            self._lcd_push_failures = 0
            # Physical re-enumeration resets backoff state
            self._reconnect_attempts = 0
            self._last_reconnect_attempt = 0.0
            self._reconnect_backoff_until = 0.0
            self._reconnect_ceiling_hit = False

            # Re-initialize the driver
            try:
                initialize_kraken_ring()
                set_lighting_repaint_hook(self._repaint_lighting)
                log.info("KrakenRing re-initialized after USB reconnect")
            except Exception as e:
                log.warning("KrakenRing re-init failed after reconnect: %s", e)

            # Restore display base settings (brightness, orientation)
            try:
                cfg = self.changes.applied
                nzxt = cfg.get('nzxt_display', {})
                brightness = nzxt.get('brightness', 80)
                orientation = nzxt.get('orientation', 0)
                kraken_set_brightness(brightness)
                kraken_set_orientation(orientation)
                log.info("Display base restored after reconnect: brightness=%s orientation=%s", brightness, orientation)
            except Exception as e:
                log.warning("Display base restore failed after reconnect: %s", e)

            # Re-push the active mode
            QTimer.singleShot(500, self._restore_display)

        elif not connected and not self._reconnecting:
            # Device just disconnected - enter reconnecting state
            self._reconnecting = True
            self._lcd_connection = None
            self._active_mode = None
            self._animation_timer.stop()
            self._show_device_state(False, "none")  # _refresh() stands still while this poll looks for the pump
            self._placeholder(NOT_CONNECTED)
            self._set_push_status("Device disconnected · auto-recovery in progress", "statusWarn")
            log.warning("Kraken USB device disconnected; waiting for re-enumeration")

        # If reconnecting, check backoff/ceiling and attempt reconnect if allowed
        if self._reconnecting:
            # Periodic log while reconnecting
            if now - self._last_reconnect_log > 30:
                log.info("Still waiting for Kraken USB re-enumeration...")
                self._last_reconnect_log = now

            # Check reconnect backoff/ceiling
            if not self._reconnect_allowed(now):
                return  # Backoff active or ceiling hit; wait for next poll

            # Attempt reconnect
            log.debug("Attempting USB reconnect (attempt %d)...", self._reconnect_attempts + 1)
            reconnect_ok = False
            if kraken_available():
                try:
                    if initialize_kraken_ring():
                        set_lighting_repaint_hook(self._repaint_lighting)
                        reconnect_ok = True
                        log.info("KrakenRing reconnected and initialized")
                except Exception as e:
                    log.warning("KrakenRing reconnect failed: %s", e)

            self._record_reconnect_attempt(reconnect_ok, now)

            if reconnect_ok:
                # Success - will be handled by the connected branch on next poll
                self._reconnecting = False
                self._lcd_connection = connection_300c
                self._lcd_verified = False
                self._lcd_unverified_since = now
                self._lcd_alert_emitted = False
                self._lcd_base_failures = 0
                self._lcd_push_failures = 0
                # Restore display base settings
                try:
                    cfg = self.changes.applied
                    nzxt = cfg.get('nzxt_display', {})
                    brightness = nzxt.get('brightness', 80)
                    orientation = nzxt.get('orientation', 0)
                    kraken_set_brightness(brightness)
                    kraken_set_orientation(orientation)
                    log.info("Display base restored after reconnect: brightness=%s orientation=%s", brightness, orientation)
                except Exception as e:
                    log.warning("Display base restore failed after reconnect: %s", e)
                QTimer.singleShot(500, self._restore_display)

    def _reconnect_allowed(self, now: float) -> bool:
        """Check if a reconnect attempt is allowed (5s gate + backoff + ceiling)."""
        # 5s gate: no reconnect more often than 5s
        if now - self._last_reconnect_attempt < 5.0:
            return False
        # Backoff: wait until backoff_until
        if now < self._reconnect_backoff_until:
            return False
        # Ceiling: after 4 attempts, stop and wait for user interaction
        if self._reconnect_ceiling_hit:
            return False
        return True

    def _record_reconnect_attempt(self, success: bool, now: float) -> None:
        """Record a reconnect attempt and update backoff state."""
        self._last_reconnect_attempt = now
        if success:
            # Reset on successful reconnect
            self._reconnect_attempts = 0
            self._reconnect_backoff_until = 0.0
            self._reconnect_ceiling_hit = False
        else:
            self._reconnect_attempts += 1
            if self._reconnect_attempts >= 4:
                # Ceiling hit: stop re-driving, wait for user interaction
                self._reconnect_ceiling_hit = True
                self._reconnect_backoff_until = float('inf')
                log.warning(
                    "Reconnect ceiling hit (4 attempts with 1/2/4/8s backoff); "
                    "stopping auto-reconnect. Manual reconnect required."
                )
            else:
                # Exponential backoff: 1, 2, 4, 8 seconds
                backoff = 1.0 * (2 ** (self._reconnect_attempts - 1))
                self._reconnect_backoff_until = now + backoff
                log.info(
                    "Reconnect attempt %d failed; next attempt in %.1fs (backoff)",
                    self._reconnect_attempts,
                    backoff,
                )

    # One CAM device panel contains every control and a live right-hand LCD disc.
    def _build_ui(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        outer.addWidget(scroll)
        content = QWidget()
        scroll.setWidget(content)
        root = QVBoxLayout(content)
        root.setObjectName("pageRoot")  # margins and gaps come from the theme (style.restyle)
        card = QFrame()
        card.setObjectName("card")
        self.device_card = card
        root.addWidget(card, 1)
        panel = QVBoxLayout(card)
        # One header for the card: what it is, then at the right what was sent and whether the pump is there.
        panel_header = device_header("LCD Display", "Kraken Elite · 640 × 640", "display")
        info = QLabel()
        set_icon(info, "info", "textMuted", 16)
        info.setAccessibleName("About this device")
        info.setToolTip("Kraken Elite pump display and lighting")
        panel_header.addWidget(info)
        if not liquidctl_available():  # said only when it is missing; the old words are the tooltip
            missing = Chip("Display tool missing", "statusErr", "error")
            missing.setToolTip("liquidctl not in PATH")
            panel_header.addWidget(missing)
        self.push_status = Chip("Preview only · not sent to LCD", "statusWarn")
        panel_header.addWidget(self.push_status)
        self._shown_device = None
        self.device_status = Chip("", "statusWarn")
        self._show_device_state(kraken_available(), "")
        panel_header.addWidget(self.device_status)
        panel.addLayout(panel_header)
        self.rails = QBoxLayout(QBoxLayout.LeftToRight)
        self.rails.setSpacing(18)
        panel.addLayout(self.rails, 1)

        # Controls take 58% of the panel. Keep the original widget references so
        # preview, persistence, and physical LCD paths remain the same.
        controls = QWidget()
        controls.setObjectName("displayControls")
        c_root = QVBoxLayout(controls)
        c_root.setContentsMargins(0, 0, 0, 0)
        c_root.setSpacing(8)
        self.rails.addWidget(controls, 58)

        # Circular bezel stays vertically centered opposite the complete control stack.
        self.preview_rail = QWidget()
        self.preview_rail.setObjectName("previewRail")
        p_layout = QVBoxLayout(self.preview_rail)
        p_layout.setContentsMargins(0, 0, 0, 0)
        p_layout.setSpacing(12)
        p_layout.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter)
        self.bezel = QFrame()
        b_layout = QVBoxLayout(self.bezel)
        b_layout.setContentsMargins(9, 9, 9, 9)
        self.preview_label = QLabel()
        self.preview_label.setAlignment(Qt.AlignCenter)
        b_layout.addWidget(self.preview_label)
        p_layout.addWidget(self.bezel, 0, Qt.AlignHCenter)
        chips = QHBoxLayout()  # under the preview: the brightness, and how far the glass is turned
        chips.setObjectName("chipRow")
        chips.addStretch()
        self.brightness_chip = Chip("Brightness 80%", "brightnessChip")
        chips.addWidget(self.brightness_chip)
        self.turn_chip = Chip("", "chipNeutral")
        chips.addWidget(self.turn_chip)
        chips.addStretch()
        p_layout.addLayout(chips)
        self.rails.addWidget(self.preview_rail, 42, Qt.AlignmentFlag.AlignTop)

        # Section headings are written plainly; style.restyle() sets them in capitals where the theme asks.
        mode_group = QGroupBox("Screen mode")
        mode_group.setObjectName("flatSection")
        m_layout = QVBoxLayout(mode_group)
        m_layout.setSpacing(6)
        self.mode_combo = QComboBox()
        self.mode_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.mode_combo.setMinimumContentsLength(12)
        self.mode_combo.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        for key, (label, _, _) in MODES.items():
            if key in ("info_single", "info_dual", "info_quad"):
                continue  # one Legacy template; older persisted IDs migrate on load
            self.mode_combo.addItem(label, key)
            self.mode_combo.setItemData(self.mode_combo.count() - 1,
                                        MODE_DETAIL.get(key, label), Qt.ItemDataRole.ToolTipRole)
        self.mode_combo.currentIndexChanged.connect(self._on_mode_changed)
        m_layout.addWidget(self.mode_combo)
        self.mode_subtitle = QLabel()
        self.mode_subtitle.setObjectName("helper")
        self.mode_subtitle.setWordWrap(True)  # a helper line takes a second line before it widens the page
        m_layout.addWidget(self.mode_subtitle)
        self.mode_helper = QLabel("Choose a face to preview.")
        self.mode_helper.setObjectName("helper")
        self.mode_helper.setWordWrap(True)
        m_layout.addWidget(self.mode_helper)
        c_root.addWidget(mode_group)

        # Ordered checkbox selection assigns each sensor to the template's cells.
        self.metrics_group = QGroupBox("Metrics to show")
        self.metrics_group.setObjectName("flatSection")
        metrics_layout = QVBoxLayout(self.metrics_group)
        self.metric_button = FaceButton()
        self.metric_button.setObjectName("dropdown")
        self.metric_button.setSizePolicy(self.mode_combo.sizePolicy())
        self.metric_button.clicked.connect(self._show_metrics)
        metrics_layout.addWidget(self.metric_button)
        self.metric_hint = QLabel("Uncheck a reading to replace it; order assigns arcs.")
        self.metric_hint.setObjectName("helper")
        self.metric_hint.setWordWrap(True)
        metrics_layout.addWidget(self.metric_hint)
        self.metric_popup = FacePopup(self)
        self.metric_checks = {}
        self._metric_order = []
        for key, (label, unit, _, _) in lcd_render.METRICS.items():
            check = QPushButton(f"{label}  ({unit})", self.metric_popup)
            check.setObjectName("popupRow")
            check.setCheckable(True)
            check.setAccessibleName(f"Metric {label}")
            check.toggled.connect(lambda checked, metric=key: self._metric_changed(metric, checked))
            self.metric_popup.layout().addWidget(check)
            self.metric_checks[key] = check
        c_root.addWidget(self.metrics_group)

        # Only media modes reveal file acquisition; the path stays staged across modes.
        self.file_group = QGroupBox("Image / GIF")
        file_group = self.file_group
        file_group.setObjectName("flatSection")
        file_layout = QVBoxLayout(file_group)
        self.file_row = QHBoxLayout()
        self.file_label = QLabel("No file selected")
        self.file_label.setObjectName("label")
        self.file_label.setWordWrap(True)
        self.file_row.addWidget(self.file_label, 1)
        self.browse_btn = QPushButton("Browse files…")
        self.browse_btn.clicked.connect(self._browse_file)
        self.file_row.addWidget(self.browse_btn)
        file_layout.addLayout(self.file_row)
        self.file_hint = QLabel("Browse to preview an image or GIF.")
        self.file_hint.setObjectName("helper")
        self.file_hint.setWordWrap(True)
        file_layout.addWidget(self.file_hint)
        c_root.addWidget(file_group)

        # Full-length popup preserves host playback order without an inner scroll.
        self.carousel_group = QGroupBox("Carousel · select 2+ faces")
        self.carousel_group.setObjectName("flatSection")
        carousel_layout = QVBoxLayout(self.carousel_group)
        self.face_button = FaceButton()
        self.face_button.setObjectName("dropdown")
        self.face_button.setText("Carousel faces (0 selected)")
        self.face_button.setSizePolicy(self.mode_combo.sizePolicy())
        self.face_button.clicked.connect(self._show_faces)
        carousel_layout.addWidget(self.face_button)
        self.face_popup = FacePopup(self)
        self.face_checks = {}
        for key in CAROUSEL_MODES:
            check = QPushButton(MODES[key][0], self.face_popup)
            check.setObjectName("popupRow")
            check.setCheckable(True)
            check.setAccessibleName(f"Carousel face {MODES[key][0]}")
            check.toggled.connect(self._carousel_changed)
            self.face_popup.layout().addWidget(check)
            self.face_checks[key] = check
        duration_row = QHBoxLayout()
        duration_row.addWidget(QLabel("Dwell per face"))
        self.duration_combo = QComboBox()
        for ms in DURATIONS:
            self.duration_combo.addItem(f"{ms // 1000} s", ms)
        self.duration_combo.currentIndexChanged.connect(self._carousel_changed)
        duration_row.addWidget(self.duration_combo)
        carousel_layout.addLayout(duration_row)
        self.carousel_hint = Chip("Select 2 or more faces to enable the carousel", "statusWarn")
        carousel_layout.addWidget(self.carousel_hint)
        c_root.addWidget(self.carousel_group)

        # One gradient drives every applicable LCD face (including GIF overlays).
        self.gradient_group = QGroupBox("Ring gradient")
        self.gradient_group.setObjectName("flatSection")
        gradient_layout = QVBoxLayout(self.gradient_group)
        self.gradient_combo = QComboBox()
        self.gradient_combo.setIconSize(QSize(90, 12))
        self.gradient_combo.setView(QListView())
        self.gradient_combo.view().setIconSize(QSize(90, 12))
        for name, (label, _) in lcd_render.GRADIENTS.items():
            self.gradient_combo.addItem(_gradient_icon(lcd_render.gradient_stops(name)), label, name)
        self.gradient_combo.insertSeparator(self.gradient_combo.count())
        self.gradient_combo.addItem(_gradient_icon(lcd_render.gradient_stops("custom", ["#6B00DE", "#D600BF"])), "Custom…", "custom")
        self.gradient_combo.setMaxVisibleItems(self.gradient_combo.count())
        # Like the mode box: it may get narrower than its longest entry, down to the swatch and a letter,
        # and in the narrowest window it gives up its name before the page grows wider than the window.
        self.gradient_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.gradient_combo.setMinimumContentsLength(1)
        self.gradient_combo.setSizePolicy(self.mode_combo.sizePolicy())
        self.gradient_combo.activated.connect(self._gradient_changed)
        gradient_row = QHBoxLayout()
        gradient_row.addWidget(self.gradient_combo, 1)
        self.reset_colors_btn = QPushButton("Reset defaults")
        self.reset_colors_btn.clicked.connect(self._reset_gradient)
        gradient_row.addWidget(self.reset_colors_btn)
        gradient_layout.addLayout(gradient_row)
        self.clock_12h = QCheckBox("12-hour clock (digital)")
        self.clock_12h.toggled.connect(self._clock_changed)
        gradient_layout.addWidget(self.clock_12h)
        c_root.addWidget(self.gradient_group)

        ctrl_group = QGroupBox("Screen controls")
        ctrl_group.setObjectName("flatSection")
        ctrl_layout = QVBoxLayout(ctrl_group)
        ctrl_layout.setSpacing(6)
        bright_row = QHBoxLayout()
        bright_row.addWidget(QLabel("Brightness"))
        self.bright_slider = QSlider(Qt.Horizontal)
        self.bright_slider.setToolTip("Preview only until Apply")
        self.bright_slider.setRange(0, 100)
        self.bright_slider.setValue(80)
        bright_row.addWidget(self.bright_slider, 1)
        self.bright_val = QLabel("80%")
        bright_row.addWidget(self.bright_val)
        self.bright_slider.valueChanged.connect(self._brightness_changed)
        ctrl_layout.addLayout(bright_row)
        orient_row = QHBoxLayout()
        orient_row.addWidget(QLabel("Orientation"))
        self.orient_combo = QComboBox()
        self.orient_combo.addItems(["0°", "90°", "180°", "270°"])
        self.orient_combo.setToolTip("Turns the picture on the glass to suit how the pump is mounted. "
                                     "The preview always stays upright.")
        self.orient_combo.currentIndexChanged.connect(self._orientation_changed)
        orient_row.addWidget(self.orient_combo)
        ctrl_layout.addLayout(orient_row)
        orient_help = QLabel("Turns the picture on the pump glass. The preview here always stays upright.")
        orient_help.setObjectName("helper")
        orient_help.setWordWrap(True)
        ctrl_layout.addWidget(orient_help)
        thick_row = QHBoxLayout()
        thick_row.addWidget(QLabel("Ring thickness"))
        self.thickness_slider = QSlider(Qt.Horizontal)
        self.thickness_slider.setRange(20, 120)
        self.thickness_slider.setValue(76)
        self.thickness_slider.setToolTip("Preview only until Apply")
        self.thickness_slider.valueChanged.connect(self._thickness_changed)
        thick_row.addWidget(self.thickness_slider, 1)
        self.thickness_val = QLabel("76 px")
        thick_row.addWidget(self.thickness_val)
        ctrl_layout.addLayout(thick_row)
        # Celsius or Fahrenheit. Like the Theme box this is not an edit: it changes the window and
        # the picture drawn for the glass at once and is saved at once, with no Apply and no call
        # to a device. Off is Celsius.
        self.unit_check = ElidedCheckBox("Show temperatures in Fahrenheit")
        self.unit_check.setToolTip("Off shows Celsius. Changes the window and the pump glass at once; no Apply needed.")
        self.unit_check.setChecked(self.changes.applied.get("temp_unit") == "f")
        self.unit_check.toggled.connect(self._unit_changed)
        ctrl_layout.addWidget(self.unit_check)
        c_root.addWidget(ctrl_group)

        c_root.addStretch()  # the sections keep their own height; spare room goes below them

        # Live sensors: four tiles, two by two, under the preview (design SPEC 5.4).
        sensor_group = QGroupBox("Live sensors")
        sensor_group.setObjectName("flatSection")
        grid = QGridLayout(sensor_group)
        grid.setObjectName("sensorGrid")
        self._sensor_tiles = {}
        for index, (key, name, _metric) in enumerate(SENSOR_TILES):
            self._sensor_tiles[key] = SensorTile(name)
            grid.addWidget(self._sensor_tiles[key], index // 2, index % 2)
        self._sensor_values = {key: tile.value for key, tile in self._sensor_tiles.items()}
        self._sensor_alarms = {key: tile.word for key, tile in self._sensor_tiles.items()}  # "Warm", "Too hot", "No reading"
        self.cpu_temp_lbl = self._sensor_values["cpu"]
        self.liquid_temp_lbl = self._sensor_values["liquid"]
        self.gpu_temp_lbl = self._sensor_values["gpu"]
        self.gpu_load_lbl = self._sensor_values["load"]
        self.sensor_group = sensor_group
        p_layout.addWidget(sensor_group)
        self._set_preview_size(260)
        self._placeholder(NOT_CONNECTED)

    def _show_device_state(self, connected, device_type):
        """The chip that says whether the pump is there; which model it is, is the chip's tooltip."""
        if self._shown_device != (connected, device_type):
            self._shown_device = (connected, device_type)
            self.device_status.set("● Connected" if connected else "Not connected",
                                   "statusOk" if connected else "statusWarn",
                                   tooltip=(f"Kraken connected ({device_type})" if device_type else "Kraken connected")
                                   if connected else "Kraken offline")

    def _set_preview_size(self, size):
        if self.bezel.width() == size and self.bezel.height() == size:
            return
        self.bezel.setFixedSize(size, size)
        inner = size - 20
        self.preview_label.setFixedSize(inner, inner)
        self.retheme()

    def retheme(self):
        """Colour the parts styled by hand from the current theme: the bezel, its rim and shadow, the disc.

        Called when the preview changes size and when the theme changes. The picture is not touched.
        """
        preview = theme.current()["widgets"]["preview"]
        self.bezel.setStyleSheet(
            f"QFrame {{ background: {theme.color(preview['bezel'])}; border: 2px solid {theme.color(preview['rim'])}; "
            f"border-radius: {self.bezel.width() // 2}px; }}")
        add_card_shadow(self.bezel)
        if self._source_image.isNull():
            self._placeholder(self.preview_label.text())
        else:
            self._paint_preview()

    def resizeEvent(self, event):
        # The disc is as large as the rail's width allows and as the room above the chips and the
        # sensor tiles leaves, so all three stay in the visible panel.
        right_width = (self.width() - 96) * .42
        below = self.sensor_group.sizeHint().height() + theme.current()["size"]["chip"] + 2 * self.preview_rail.layout().spacing()
        room = max(310, self.height() - 130)
        size = max(210, min(390, int(right_width) - 24, room - below))
        self.preview_rail.setFixedHeight(max(room, size + below))
        self._set_preview_size(size)
        super().resizeEvent(event)

    # Convert the exact file sent to the LCD into a circular QImage for the preview.
    def _show_frame(self, path, frame_index=0):
        with Image.open(path) as source:
            if frame_index:
                source.seek(frame_index)
            frame = lcd_render._mask_circular(source)
            if frame.size != (lcd_render.CANVAS, lcd_render.CANVAS):
                raise ValueError("LCD frame must be 640×640")
            data = frame.tobytes()
        self._source_image = QImage(data, 640, 640, 640 * 4, QImage.Format_RGBA8888).copy()
        self._preview_path = path
        self._paint_preview()

    def _paint_preview(self):
        """Draw the picture upright, as it reads on a correctly turned glass.

        Orientation is only about how the picture is sent to the glass (it makes up for the way
        the pump is mounted), so it never turns the preview.
        """
        if self._source_image.isNull():
            return
        pixmap = QPixmap.fromImage(self._source_image)
        # Simulate LCD brightness on the preview without changing rendered device pixels.
        dim = 100 - self.bright_slider.value()
        if dim:
            painter = QPainter(pixmap)
            painter.fillRect(pixmap.rect(), QColor(0, 0, 0, round(dim * 255 / 100)))
            painter.end()
        self.preview_label.setText("")
        self.preview_label.setStyleSheet(
            f"QLabel {{ background: {theme.color(theme.current()['widgets']['preview']['disc'])}; border: none; "
            f"border-radius: {self.preview_label.width() // 2}px; }}")
        self.preview_label.setPixmap(pixmap.scaled(self.preview_label.contentsRect().size(),
                                     Qt.KeepAspectRatio, Qt.SmoothTransformation))

    def _placeholder(self, text):
        self._preview_path = None
        self._source_image = QImage()
        self.preview_label.clear()
        preview = theme.current()["widgets"]["preview"]
        self.preview_label.setStyleSheet(
            f"QLabel {{ background: {theme.color(preview['disc'])}; color: {theme.color(preview['placeholder'])}; "
            f"border-radius: {self.preview_label.width() // 2}px; }}")
        self.preview_label.setText(text)

    def _preview_selected(self):
        key = self.mode_combo.currentData()
        if not kraken_available():
            self._placeholder(NOT_CONNECTED)
        elif key == "carousel":
            try:
                if len(self._selected_carousel()) < 2:
                    raise ValueError("Select at least two faces")
                self._show_frame(self._render_carousel_face(self._selected_carousel()[0], 0))
            except Exception as e:
                log.warning("Carousel preview: %s", e)
                self._placeholder("Select 2+ valid faces")
        elif key == "liquid":
            self._placeholder("LIQUID (firmware)")
        elif key in ("static", "gif"):
            if not self._selected_file:
                self._placeholder("Select a file to preview")
            else:
                try:
                    path = lcd_render.prepare_static_image(self._selected_file,
                                                           "gif_preview" if key == "gif" else "static")
                    self._show_frame(path)
                except Exception as e:
                    log.warning("LCD file preview: %s", e)
                    self._placeholder("Unable to preview file")
        elif key in RENDER_MODES:
            try:
                if key in GIF_MODES:
                    self._show_frame(self._render_carousel_face(key, 0))
                else:
                    self._show_frame(self._render_frame(key))
            except Exception as e:
                log.warning("LCD preview %s: %s", key, e)
                self._placeholder("Sensor unavailable")

    # Restore settings without implicit orientation, brightness, or LCD writes.
    def _restore_config(self):
        nzxt = self.settings
        mode = nzxt.get("mode", "base")
        idx = self.mode_combo.findData(mode if mode in MODES else "base")
        self.mode_combo.blockSignals(True)
        self.mode_combo.setCurrentIndex(idx)
        self.mode_combo.blockSignals(False)
        brightness = nzxt.get("brightness", 80)
        self.bright_slider.setValue(brightness)
        self.orient_combo.blockSignals(True)
        self.orient_combo.setCurrentIndex({0: 0, 90: 1, 180: 2, 270: 3}.get(
            nzxt.get("orientation", 0), 0))
        self.orient_combo.blockSignals(False)
        self._show_turn()
        self._selected_file = nzxt.get("last_image", "")
        self.file_label.setText(self._selected_file or "No file selected")
        carousel = nzxt.get("carousel", {})
        if not isinstance(carousel, dict):
            carousel = {}
        items = carousel.get("items", ("base", "cam_dual", "cam_triple"))
        if not isinstance(items, list):
            items = []
        for key, check in self.face_checks.items():
            check.blockSignals(True)
            check.setChecked(key in items)
            check.blockSignals(False)
        self._update_face_label()
        duration = carousel.get("duration_ms", 5000)
        self.duration_combo.blockSignals(True)
        self.duration_combo.setCurrentIndex(self.duration_combo.findData(duration if duration in DURATIONS else 5000))
        self.duration_combo.blockSignals(False)
        self.duration_combo.setEnabled(len(self._selected_carousel()) >= 2)
        self.carousel_hint.setVisible(len(self._selected_carousel()) < 2)
        self.clock_12h.blockSignals(True)
        self.clock_12h.setChecked(nzxt.get("clock_12h") is True)
        self.clock_12h.blockSignals(False)
        name = nzxt.get("gradient", "thermal")
        self._gradient_id = name if name in lcd_render.GRADIENTS or name == "custom" else "thermal"
        self.gradient_combo.blockSignals(True)
        self.gradient_combo.setCurrentIndex(self.gradient_combo.findData(self._gradient_id))
        self.gradient_combo.blockSignals(False)
        self.gradient_combo.setItemIcon(self.gradient_combo.findData("custom"),
            _gradient_icon(lcd_render.gradient_stops("custom", nzxt.get("custom_gradient"))))
        self._restore_metrics(nzxt.get("metrics"))
        self.thickness_slider.setValue(nzxt.get("thickness", 76))
        self._media_options()

    def _restore_metrics(self, saved):
        """Restore assignment order, not catalog order, across Apply/Undo/relaunch."""
        mode = METRIC_MODE.get(self.mode_combo.currentData(), self.mode_combo.currentData())
        selected = saved.get(mode) if isinstance(saved, dict) else None
        selected = selected if isinstance(selected, list) else list(lcd_render.DEFAULT_METRICS.get(mode, ()))
        self._metric_order = selected.copy()
        for key, check in self.metric_checks.items():
            check.blockSignals(True)
            check.setChecked(key in selected)
            check.blockSignals(False)
        self._update_metric_label()

    def _media_options(self):
        """Leave optional media faces present but inactive without a usable file."""
        media = Path(self._selected_file)
        valid = media.is_file() if self._selected_file else False
        for key in ("static", "gif"):
            check = self.face_checks[key]
            check.setEnabled(valid and (key == "static" or media.suffix.lower() == ".gif"))
            check.setToolTip("Select an image/GIF first" if not check.isEnabled() else "Rotates during the selected dwell")
        self._update_face_label()

    def _stage(self, key, value):
        """Keep the current preview and central pending dictionary in sync."""
        self.settings[key] = deepcopy(value)
        self.changes.stage(f"display.{key}", value)
        if self.changes.pending:
            self._set_push_status("● Preview — not sent to LCD", "statusWarn")

    # Popup stays open for toggles; both pickers share the same placement logic.
    def _open_popup(self, popup, button):
        popup.adjustSize()
        popup.setFixedWidth(max(button.width(), popup.sizeHint().width()))
        at = button.mapToGlobal(button.rect().bottomLeft())
        screen = QApplication.screenAt(at) or QApplication.primaryScreen()
        bounds = screen.availableGeometry()
        popup.move(max(bounds.left(), min(at.x(), bounds.right() - popup.width())),
                   max(bounds.top(), min(at.y(), bounds.bottom() - popup.sizeHint().height())))
        popup.show()
        popup.setFocus()

    def _show_faces(self):
        self._open_popup(self.face_popup, self.face_button)

    def _show_metrics(self):
        self._open_popup(self.metric_popup, self.metric_button)

    def _update_metric_label(self):
        names = [lcd_render.METRICS[key][0] for key in self._metric_order]
        self.metric_button.setText("  ·  ".join(names) or "Choose metrics…")

    def _metric_changed(self, key, checked):
        """Keep ordered choices bounded and stage only complete assignments."""
        mode = METRIC_MODE.get(self.mode_combo.currentData(), self.mode_combo.currentData())
        if mode not in METRIC_LIMITS or self._restoring:
            return
        minimum, maximum = METRIC_LIMITS[mode]
        if checked:
            if key in self._metric_order:
                return
            if len(self._metric_order) == maximum:
                if maximum == 1:
                    previous = self._metric_order.pop()
                    self.metric_checks[previous].blockSignals(True)
                    self.metric_checks[previous].setChecked(False)
                    self.metric_checks[previous].blockSignals(False)
                else:
                    self.metric_checks[key].blockSignals(True)
                    self.metric_checks[key].setChecked(False)
                    self.metric_checks[key].blockSignals(False)
                    self.metric_hint.setText(f"Uncheck a metric first ({maximum} slots).")
                    return
            self._metric_order.append(key)
        elif key in self._metric_order:
            if len(self._metric_order) == minimum and minimum == 1:
                self.metric_checks[key].blockSignals(True)
                self.metric_checks[key].setChecked(True)
                self.metric_checks[key].blockSignals(False)
                return
            self._metric_order.remove(key)
        self._update_metric_label()
        self.metric_hint.setText("Uncheck a reading to replace it; order assigns arcs.")
        if minimum <= len(self._metric_order) <= maximum:
            selection = deepcopy(self.settings.get("metrics", {}))
            selection[mode] = self._metric_order.copy()
            self._stage("metrics", selection)
            self._preview_selected()

    def _update_face_label(self):
        self.face_button.setText(f"Carousel faces ({len(self._selected_carousel())} selected)")

    def _gradient_changed(self, *_):
        if self._restoring:
            return
        name = self.gradient_combo.currentData()
        if name == "custom":
            colors = self.settings.get("custom_gradient")
            dialog = CustomGradientDialog(lcd_render.gradient_stops("custom", colors), self)
            if dialog.exec() != QDialog.Accepted:
                self.gradient_combo.blockSignals(True)
                self.gradient_combo.setCurrentIndex(self.gradient_combo.findData(self._gradient_id))
                self.gradient_combo.blockSignals(False)
                return
            colors = [c.name().upper() for c in dialog.colors]
            self._stage("custom_gradient", colors)
            self.gradient_combo.setItemIcon(self.gradient_combo.findData("custom"),
                _gradient_icon(lcd_render.gradient_stops("custom", colors)))
        if name not in lcd_render.GRADIENTS and name != "custom":
            return
        self._gradient_id = name
        self._stage("gradient", name)
        self._refresh_gradient_output()

    def _reset_gradient(self):
        previous = self._gradient_id
        self.gradient_combo.setCurrentIndex(self.gradient_combo.findData("thermal"))
        if previous == "thermal":
            self._refresh_gradient_output()
        else:
            self._gradient_changed()

    def _refresh_gradient_output(self):
        """Preview the pending colors; the device remains on applied colors."""
        self._preview_selected()

    def _clock_changed(self, value):
        if self._restoring:
            return
        self._stage("clock_12h", value)
        self._preview_selected()

    def _selected_carousel(self):
        return [key for key, check in self.face_checks.items() if check.isChecked() and check.isEnabled()]

    def _carousel_changed(self, *_):
        self._update_face_label()
        if self._restoring:
            return
        items = self._selected_carousel()
        self.duration_combo.setEnabled(len(items) >= 2)
        self.carousel_hint.setVisible(len(items) < 2)
        if self.mode_combo.currentData() == "carousel":
            self.clock_12h.setVisible(any(k in ("clock_digital", "clock_gradient") for k in items))
        self._stage("carousel", {"items": [key for key, check in self.face_checks.items() if check.isChecked()],
                                 "duration_ms": self.duration_combo.currentData()})
        if self.mode_combo.currentData() == "carousel":
            self._preview_selected()

    def _restore_carousel(self):
        if self.changes.pending:
            return  # A staged edit may precede the startup singleShot.
        if len(self._selected_carousel()) < 2:
            self._set_push_status("Carousel needs 2+ faces to replay", "statusErr")
            return
        # The shared writer syncs only a new USB enumeration, not every startup.
        if self._push_animation("carousel", wait=False):
            self._active_mode = "carousel"

    def _set_push_status(self, text, kind):
        """Keep the preview's last device-write result visible between ticks."""
        tooltip = ""
        if self._lcd_base_failures >= 3 and kind != "statusErr":
            tooltip = text
            text, kind = "LCD backlight lost", "statusErr"
        if kind == "statusErr" and pump_held_back():  # the failure is the quarantine's: say that (N5)
            text, tooltip = HELD_BACK, HELD_BACK_TIP
        # Host ACKs and queue admission are not evidence of what is on the glass.
        if kind == "statusOk":
            if self._frame_running:
                text, kind = "USB transfer queued · glass unverified", "statusWarn"
            else:
                text = text.replace("Live on LCD", "USB accepted").replace("Applied to LCD", "USB accepted").replace("GIF active", "GIF transfer accepted") + " · glass unverified"
        if kind == "statusOk":
            tooltip = "USB transfer accepted; framebuffer/glass not verified."
        elif text == "USB transfer queued · glass unverified":
            tooltip = "USB transfer queued; acceptance pending; framebuffer/glass not verified."
        refusal = lcd_refusal()
        if refusal:  # the display stays off on this pump: that, and why, whatever else was to be said (F10)
            text, kind, tooltip = LCD_OFF, "statusWarn", refusal
        self.push_status.set(text, kind, tooltip=tooltip)
        self.push_status_changed.emit(text, kind, tooltip)

    def _restore_display(self):
        """Boot/hotplug replay the last Apply, never a pending preview or new default."""
        if self._stopping or self.dormant or not kraken_available():
            return
        if waiting():  # after the device call that is being waited for, not inside its wait
            QTimer.singleShot(200, self._restore_display)
            return
        # Left on the Qt thread, as proven on the pump: base and face go out in one piece. It is
        # immediate while the CAM stream runs; for other faces it takes the liquidctl calls' time.
        self._display_base_result(kraken_apply_display_base(self.changes.applied))
        if self.changes.pending:
            self._restore_after_edit = True
            return
        self._restore_after_edit = False
        key = self.changes.applied["nzxt_display"].get("mode", "base")
        if key in RENDER_MODES:
            self._active_mode = key  # A transient boot sensor/upload failure must remain retryable.
        if key == "carousel":
            self._restore_carousel()
        else:
            self._apply_mode(wait=False)

    def _repaint_lighting(self) -> None:
        """Re-apply the stored lighting configuration after a sensor frame lands.

        The bucket-ring LCD upload uses the separate bulk interface, which can
        leave the HID-side lighting state out of sync. Re-applying the display
        base restores the ring/logo colors and effects.
        """
        if self._stopping or self.dormant or not kraken_available():
            return
        self._display_base_result(kraken_apply_display_base(self.changes.applied, quiet=True))

    def _queue_display_base(self):
        """Keep USB keep-alive work off Qt; never send staged preview values."""
        if self._stopping or self.dormant or self._base_running or waiting() or not kraken_available():
            return  # waiting(): an Apply under way would find this write in its way and refuse the LCD part
        self._base_running = True
        snapshot = deepcopy(self.changes.applied)
        def apply():
            try:
                result = kraken_apply_display_base(snapshot, quiet=True)
            except Exception:
                log.exception("LCD display base worker failed")
                result = False, None
            self._base_results.put(result)
        # daemon: shutdown() waits for it (bounded); one stuck for good must not hold the process after that
        self._base_thread = Thread(target=apply, name="lcd-keepalive", daemon=True)
        try:
            self._base_thread.start()
        except Exception:
            self._base_thread = None
            self._base_running = False
            log.exception("LCD display base worker failed to start")
            self._display_base_result((False, None))
            return
        self._base_poll.start(100)

    def shutdown(self):
        """Stop accepting work and drain owned USB jobs before the owner handoff. True once they
        have ended and the pump's connection is closed; False while one still runs (X2:
        main() then keeps the instance locked until this process has ended).

        Bounded: a job that has not ended after SHUTDOWN_JOIN_S is left to the process exit, and
        then the pump's connection is not closed under it (the OS frees it when the process ends).
        The cooling does not wait for this: main() hands the fans back first."""
        self._stopping = True
        set_cam_frame_hook(None)  # the stream thread must not call into a closing tab
        for timer in (self.timer, self._animation_timer, self._base_timer,
                      self._base_poll, self._frame_poll,
                      self._sensor_timer, self._lcd_selfheal_timer,
                      self._reconnect_timer):
            try:
                timer.stop()
            except RuntimeError:  # its Qt object went with the window: it runs no more anyway
                pass
        stuck = []
        for worker in (self._base_thread, self._frame_thread):
            if worker is not None and worker.ident is not None:
                worker.join(SHUTDOWN_JOIN_S)
                if worker.is_alive():
                    stuck.append(worker.name)
        if stuck:
            log.error("LCD shutdown: %s still running after %s s; not closing the pump's connection under it",
                      ", ".join(stuck), SHUTDOWN_JOIN_S)
            return False
        self._base_running = self._frame_running = False
        while not self._frame_results.empty():
            path = self._frame_results.get_nowait()[0]
            if path is not None:
                path.unlink(missing_ok=True)
        # Clean up KrakenRing (False: the picture stream would not stop)
        return shutdown_kraken_ring()

    def _finish_display_base(self):
        """Only the GUI thread updates the shared Phase 30 status pill."""
        try:
            result = self._base_results.get_nowait()
        except Empty:
            return
        self._base_poll.stop()
        self._base_running = False
        self._display_base_result(result)

    def _display_base_result(self, result):
        """Three consecutive unverified readbacks expose a sticky backlight warning."""
        ok, readback = result
        self._lcd_base_failures = 0 if ok else self._lcd_base_failures + 1
        # R3 monitoring: flag an off-bus event immediately instead of via a glass glitch.
        self._lcd_verified = bool(ok)
        if ok:
            if self._lcd_alert_emitted:
                log.info("LCD display base re-verified after off-bus event: generation=%s",
                         self._lcd_connection)
            self._lcd_alert_emitted = False
            self._lcd_unverified_since = None
        else:
            if self._lcd_unverified_since is None:
                self._lcd_unverified_since = time.monotonic()
            # A single WARNING per streak; the re-enumeration path below clears the flag.
            if not self._lcd_alert_emitted and \
                    time.monotonic() - self._lcd_unverified_since > 30:
                self._lcd_alert_emitted = True
                log.warning("LCD display base unverified for >30s: generation=%s readback=%s",
                            self._lcd_connection, readback)
        if self._lcd_base_failures >= 3:
            if self._lcd_base_failures == 3:
                log.warning("LCD backlight lost: readback=%s", readback)
            self._set_push_status("LCD backlight lost", "statusErr")
        elif ok and self.push_status.text() == "LCD backlight lost":
            self._set_push_status("LCD settings accepted · frame/glass unverified", "statusWarn")

    # User interaction: mode change previews only; applied streaming stays isolated.
    def _on_mode_changed(self):
        key = self.mode_combo.currentData()
        self.mode_subtitle.setText(MODE_DETAIL.get(key, self.mode_combo.currentText() or "Choose a face"))
        self.file_group.setVisible(key in ("static", "gif", "base_gif", "dual_gif", "triple_gif", "carousel"))
        metric_mode = METRIC_MODE.get(key, key)
        self.metrics_group.setVisible(metric_mode in METRIC_LIMITS)
        if metric_mode in METRIC_LIMITS:
            self._restore_metrics(self.settings.get("metrics"))
        self.carousel_group.setVisible(key == "carousel")
        self.gradient_group.setVisible(key in RENDER_MODES or key == "carousel")
        self.clock_12h.setVisible(key in ("clock_digital", "clock_gradient") or
                                  key == "carousel" and any(k in ("clock_digital", "clock_gradient")
                                                              for k in self._selected_carousel()))
        if self._restoring:
            return
        self._stage("mode", key)
        self._preview_selected()

    def _browse_file(self):
        path, _ = QFileDialog.getOpenFileName(self, "Select image or GIF", "",
                                              "Images and GIFs (*.png *.jpg *.jpeg *.bmp *.gif)")
        if path:
            self._selected_file = path
            self.file_label.setText(path)
            self._stage("last_image", path)
            self._media_options()
            if self.mode_combo.currentData() not in ("carousel", *GIF_MODES):
                key = "gif" if Path(path).suffix.lower() == ".gif" else "static"
                self.mode_combo.setCurrentIndex(self.mode_combo.findData(key))
            self._preview_selected()
            self._set_push_status("● Preview — not sent to LCD", "statusWarn")

    def _apply_mode(self, *, wait=True, reset=False):
        """Share face dispatch between Apply and clean applied-config boot/hotplug replay."""
        if self.dormant:  # whatever asks: a dormant page sends no face
            return False
        key = self.mode_combo.currentData()
        if key == "carousel" and len(self._selected_carousel()) < 2:
            self._set_push_status("Select at least 2 carousel faces", "statusWarn")
            return False
        if key in ("static", "gif") and not self._selected_file:
            self._set_push_status("Select a file before applying", "statusWarn")
            return False
        if key == "carousel":
            ok = self._push_animation("carousel", wait=wait, reset=reset)
        elif key == "static":
            try:
                path = lcd_render.prepare_static_image(self._selected_file)
                self._show_frame(path)
            except Exception as e:
                self._set_push_status("Unable to preview file", "statusErr")
                log.warning("LCD image prepare failed: %s", e)
                return False
            ok = self._transport_frame(path, reset=reset) if wait else self._queue_frame(path, key, reset=reset)
        elif key == "gif":
            self._preview_selected()  # first frame, not a second GIF renderer
            try:  # the pump's own GIF mode gets a checked copy of its own; a file the check refuses is not sent (F23)
                path = lcd_render.prepare_gif(self._selected_file)
            except Exception as e:
                self._set_push_status("Unable to preview file", "statusErr")
                log.warning("LCD GIF check failed: %s", e)
                return False
            if wait:
                try:
                    ok = off_ui(kraken_set_screen, "gif", path, reset=True) if reset else \
                         off_ui(kraken_set_screen, "gif", path)
                finally:
                    Path(path).unlink(missing_ok=True)  # this transfer's copy: used once (F36)
            else:
                ok = self._queue_frame(path, key, reset=reset, mode="gif")
                if not ok:
                    Path(path).unlink(missing_ok=True)  # not queued, so never sent: its copy goes now
        elif key in RENDER_MODES:
            # Switching to a sensor mode from a non-sensor mode requires LCD reinit
            if self._active_mode is not None and self._active_mode not in RENDER_MODES:
                request_lcd_reinit()
            ok = self._push_rendered(key, wait=wait, reset=reset)
        else:
            if wait:
                ok = off_ui(kraken_set_screen, "liquid", reset=True) if reset else off_ui(kraken_set_screen, "liquid")
            else:
                ok = self._queue_frame(None, key, reset=reset, mode="liquid")
            self._preview_selected()
        if not ok:
            if key not in RENDER_MODES:
                self._set_push_status("LCD push failed · preview only", "statusErr")
            return False
        self._active_mode = key
        if wait and key not in RENDER_MODES and key != "carousel":
            self._set_push_status("GIF active · first frame preview" if key == "gif" else
                                  "Applied to LCD", "statusOk")
        return True

    def _brightness_changed(self, value):
        self.bright_val.setText(f"{value}%")
        self.brightness_chip.setText(f"Brightness {value}%")
        self._paint_preview()
        if not self._restoring:
            self._stage("brightness", value)

    def _show_turn(self):
        """The preview never turns; a chip under it says how far the picture is turned on the glass."""
        index = self.orient_combo.currentIndex()
        self.turn_chip.set(f"Turned {index * 90}° on the glass" if index else "", icon="rotate")

    def _orientation_changed(self, index):
        self._show_turn()
        if not self._restoring:
            self._stage("orientation", index * 90)

    def _unit_changed(self, fahrenheit):
        """The unit switch: every temperature is shown in the chosen unit from now on, and it is remembered.

        Not an edit (no Apply, no Undo) and no device call: the window follows here, the glass with
        the next picture drawn for it. Readings, easing and thresholds stay in Celsius.
        """
        unit = "f" if fahrenheit else "c"
        self.changes.applied["temp_unit"] = unit  # the next Apply writes the whole config; keep the choice in it
        try:
            save_setting("temp_unit", unit)
        except (OSError, ValueError):
            log.exception("Temperature unit could not be saved")
        self._carousel_face = None  # a face under a GIF is drawn again at its next step
        self._show_unit()
        self._show_sensors()
        self._preview_selected()
        self.unit_changed.emit()

    def _show_unit(self):
        """Write the CPU gauge's range in the unit shown, wherever that face is named."""
        name = gauge_name(self.changes.applied.get("temp_unit"))
        index = self.mode_combo.findData("gauge")
        self.mode_combo.setItemText(index, name)
        self.mode_combo.setItemData(index, name, Qt.ItemDataRole.ToolTipRole)  # this face's tooltip is its name
        self.face_checks["gauge"].setText(name)
        self.face_checks["gauge"].setAccessibleName(f"Carousel face {name}")
        if self.mode_combo.currentData() == "gauge":
            self.mode_subtitle.setText(name)

    def _thickness_changed(self, value):
        self.thickness_val.setText(f"{value} px")
        if not self._restoring:
            self._stage("thickness", value)
            self._preview_selected()

    # Read only selected live sensors; zero utilization is valid, zero temperature is not.
    def _render_frame(self, key: str):
        cfg = self._render_settings or self.settings
        gradient = lcd_render.gradient_stops(cfg.get("gradient"), cfg.get("custom_gradient"))
        thickness = cfg.get("thickness", 76)
        unit = self.changes.applied.get("temp_unit")  # the readings below stay Celsius; the renderer writes them in this unit
        mode = METRIC_MODE.get(key, key)
        defaults = lcd_render.DEFAULT_METRICS
        old = {"info_single": ("cpu_temp",), "info_dual": ("cpu_temp", "gpu_temp"),
               "info_quad": ("cpu_temp", "gpu_temp", "liquid", "gpu_load")}
        selected = old.get(key) or cfg.get("metrics", {}).get(mode, defaults.get(mode, ()))
        required = set(selected) if mode in METRIC_LIMITS or key in old else set()
        if key in ("square",):
            required.add("liquid")
        if key in ("dual_bar",):
            required.update(("cpu_temp", "gpu_temp"))
        if key.startswith("clock_"):
            required.update(("cpu_temp", "gpu_temp", "liquid"))
        if key == "gauge":
            required.add("cpu_temp")
        # Temperatures come eased from the 200 ms readings, so a jump is spread over a few frames
        # instead of snapping; utilisation is read as it is.
        temps = self._eased_temps()
        readers = {
            "cpu_temp": lambda: temps["cpu_temp"],
            "gpu_temp": lambda: temps["gpu_temp"],
            "liquid": lambda: temps["liquid"],
            "gpu_load": gpu_load,
            "gpu_mem": gpu_mem_percent,
            "ram": sys_ram_percent,
        }
        values = {name: readers[name]() for name in required}
        if any(values[name] <= 0 for name in required & {"cpu_temp", "gpu_temp", "liquid"}) or \
           any(name in required for name in ("gpu_load", "gpu_mem") if not gpu_available()):
            raise ValueError("Required display sensor unavailable")
        reading = lambda name: values[name]
        chosen = [(name, reading(name)) for name in selected]
        if mode == "base":
            name, value = chosen[0]
            return lcd_render.render_liquid_ring(value, label=lcd_render.METRICS[name][0],
                                                  metric_key=name, ring_gradient=gradient,
                                                  thickness=thickness, unit=unit)
        if mode == "cam_dual":
            return lcd_render.render_cam_dual(0, 0, gradient=gradient, metrics=chosen,
                                               thickness=thickness, unit=unit)
        if mode == "cam_triple":
            return lcd_render.render_cam_triple(0, 0, 0, gradient=gradient, metrics=chosen,
                                                 thickness=thickness, unit=unit)
        if key == "square":
            return lcd_render.render_square(reading("liquid"), gradient=gradient, thickness=thickness, unit=unit)
        if key == "dual_bar":
            return lcd_render.render_dual_bar(reading("cpu_temp"), reading("gpu_temp"),
                                               gradient=gradient, thickness=thickness, unit=unit)
        if key.startswith("clock_"):
            return lcd_render.render_clock(key, reading("cpu_temp"), reading("gpu_temp"), reading("liquid"),
                                           is12=cfg.get("clock_12h") is True, gradient=gradient, unit=unit)
        if key == "gauge":
            return lcd_render.render_liquid_ring(reading("cpu_temp"), label="CPU", warn=75, crit=88,
                                                 temp_min=30, temp_max=95, ring_gradient=gradient,
                                                 thickness=thickness, unit=unit)
        if key in ("info_single", "info_dual", "info_triple", "info_quad"):
            return lcd_render.render_legacy_metrics(chosen, gradient=gradient, unit=unit)
        raise ValueError(f"Unknown rendered mode: {key}")

    # Render only the current face; each PNG is the exact unquantized device input.
    def _render_carousel_face(self, key, elapsed_ms):
        if key not in CAROUSEL_MODES:
            raise ValueError("Invalid carousel mode")
        if key in ("static", "gif"):
            if not self._selected_file or not Path(self._selected_file).is_file():
                raise ValueError("Carousel media file unavailable")
            return lcd_render.prepare_static_image(self._selected_file, f"carousel_{key}",
                                                   elapsed_ms=elapsed_ms if key == "gif" else None)
        if key in GIF_MODES:
            if elapsed_ms == 0 or self._carousel_face is None:
                self._carousel_face = self._render_frame(key)
            return lcd_render.render_gif_overlay(self._carousel_face, elapsed_ms, self._selected_file)
        self._carousel_face = None
        return self._render_frame(key)

    def _push_carousel_frame(self, elapsed_ms=0, *, wait=False, reset=False):
        """Share cold-sync/manual reset with every face; hold preview on failure."""
        if self._stopping or self._frame_running:
            return False
        key = self._carousel_items[self._carousel_index]
        path = None
        try:
            path = self._render_carousel_face(key, elapsed_ms)
            if not wait:
                return self._queue_frame(path, key, self._carousel_index, elapsed_ms, reset=reset)
            ok = self._transport_frame(path, reset=reset)
            if ok:
                self._show_frame(path)  # Never preview a frame different from the successful push.
        except Exception as e:
            log.warning("LCD static %s: %s", key, e, exc_info=True)
            ok = False
        if ok:
            if elapsed_ms == 0:  # One journal line per face, not five per second for GIF overlays.
                log.info("LCD static push ok: face=%s index=%s path=%s",
                         key, self._carousel_index, path)
            self._set_push_status("Full-color carousel · app running" if len(self._carousel_items) > 1 else
                                  "Full-color GIF overlay · app running", "statusOk")
        else:
            self._set_push_status("LCD static push failed · last frame held", "statusErr")
        return ok

    def _transport_frame(self, path, *, reset=False):
        """All static faces share Phase 30's exhausted-call fallback; setup resets inside the writer.

        Called on the Qt thread (Apply: the upload runs on the device worker) and on the lcd-frame
        thread (off_ui runs it right there).
        """
        ok = off_ui(kraken_set_screen, "static", path, reset=True) if reset else \
             off_ui(kraken_set_screen, "static", path)
        self._lcd_push_failures = 0 if ok else self._lcd_push_failures + 1
        if self._lcd_push_failures >= 3:
            self._lcd_push_failures = 0
            log.warning("LCD static push failed 3 times; resetting LCD buckets")
            log.info("LCD bucket-recovery: consecutive push failures; reset verified=%s",
                     off_ui(kraken_reset_lcd_buckets))
        return ok

    def _queue_frame(self, source, key, index=None, elapsed_ms=0, *, reset=False, mode="static"):
        """Own one USB worker for all faces; snapshot the renderer's reusable output only."""
        if self._stopping or self._frame_running:
            return False  # ponytail: one in-flight frame; slow USB skips stale GIF samples.
        path = None
        if mode == "static":
            with tempfile.NamedTemporaryFile(dir=Path(source).parent, suffix=".png", delete=False) as frame:
                path = Path(frame.name)
                try:
                    frame.write(Path(source).read_bytes())
                except Exception:
                    path.unlink(missing_ok=True)
                    raise
        elif mode == "gif":
            path = Path(source)  # the transfer's own copy (lcd_render.prepare_gif): removed once sent (F36)
        self._frame_running = True
        self._set_push_status("USB transfer queued · glass unverified", "statusWarn")
        def send():
            try:
                if mode == "static":
                    ok = self._transport_frame(str(path), reset=True) if reset else self._transport_frame(str(path))
                else:
                    args = (mode,) if source is None else (mode, source)
                    ok = kraken_set_screen(*args, reset=True) if reset else kraken_set_screen(*args)
            except Exception:
                log.exception("LCD transport failed")
                ok = False
            self._frame_results.put((path, key, index, elapsed_ms, ok))
        self._frame_thread = Thread(target=send, name="lcd-frame", daemon=True)  # as the keep-alive's
        try:
            self._frame_thread.start()
        except Exception:
            self._frame_thread = None
            self._frame_running = False
            if path is not None:
                path.unlink(missing_ok=True)
            raise
        self._frame_poll.start(10)
        return True  # Dispatch accepted, not a claim of USB success.

    def _finish_frame(self):
        """Only Qt publishes actual transport completion and previews its exact PNG."""
        try:
            path, key, index, elapsed_ms, ok = self._frame_results.get_nowait()
        except Empty:
            return
        self._frame_poll.stop()
        self._frame_running = False
        try:
            if index is None:
                if ok:
                    log.info("LCD %s push ok: face=%s index=%s path=%s",
                             "native" if path is None or key == "gif" else "static", key, index, path)
                text = ("GIF transfer accepted · first frame preview" if key == "gif" else
                        "USB accepted" if path is None or key == "static" else "Live on LCD · refreshes every 2 s")
                self._set_push_status(text if ok else "LCD push failed · preview only",
                                      "statusOk" if ok else "statusErr")
            elif ok:
                if not self.changes.pending:
                    self._show_frame(str(path))
                if elapsed_ms == 0:
                    log.info("LCD static push ok: face=%s index=%s path=%s", key, index, path)
                self._set_push_status("Full-color carousel · app running" if len(self._carousel_items) > 1 else
                                      "Full-color GIF overlay · app running", "statusOk")
            else:
                self._set_push_status("LCD static push failed · last frame held", "statusErr")
        finally:
            if path is not None:
                path.unlink(missing_ok=True)

    def _push_animation(self, mode, *, wait=True, reset=False):
        """Start on face zero immediately, then schedule static uploads per face."""
        items = self._selected_carousel() if mode == "carousel" else [mode]
        if not items or (mode == "carousel" and len(items) < 2):
            return False
        self._animation_timer.stop()
        self._carousel_items = items
        self._carousel_duration = self.duration_combo.currentData() if mode == "carousel" else 5000
        self._carousel_index = 0
        self._carousel_face = None
        self._carousel_step = 0
        self._carousel_started = time.monotonic()  # Include the USB write in the face's dwell.
        ok = self._push_carousel_frame(wait=wait, reset=reset)
        self._schedule_animation()
        return ok

    def _schedule_animation(self):
        """Schedule against the face deadline, not after a blocking USB upload."""
        remaining = max(1, round(self._carousel_duration - (time.monotonic() - self._carousel_started) * 1000))
        self._animation_timer.start(min(200, remaining) if self._carousel_items[self._carousel_index] in ANIMATED_MODES
                                    else remaining)

    def _animation_tick(self):
        """Advance at dwell boundaries; sample GIF faces at 5fps, never quantize."""
        if not self._carousel_items or self.changes.pending or self._applying:
            return
        elapsed = (time.monotonic() - self._carousel_started) * 1000
        if elapsed >= self._carousel_duration:
            self._carousel_index = (self._carousel_index + 1) % len(self._carousel_items)
            self._carousel_face = None
            self._carousel_step = 0
            self._carousel_started = time.monotonic()
            self._push_carousel_frame()
            self._schedule_animation()
        elif self._carousel_items[self._carousel_index] in ANIMATED_MODES:
            step = int(elapsed // 200)
            if step > self._carousel_step:  # Frame zero was already sent on entry.
                self._carousel_step = step
                self._push_carousel_frame(step * 200)
            self._schedule_animation()

    def _push_rendered(self, key: str, *, wait=True, reset=False, live=True):
        """The very same 640px file feeds both the preview and the device.

        For sensor modes (RENDER_MODES), use the appropriate uploader for
        flicker-free streaming. Other modes (GIF) use the legacy path.
        live=False (a background refresh while display edits are pending) sends the frame but
        leaves the preview and the status pill showing the staged edit.
        """
        if self._stopping or self.dormant or self._frame_running:
            return False
        if key in GIF_MODES:
            return self._push_animation(key, wait=wait, reset=reset)
        try:
            path = self._render_frame(key)
            if live:
                self._show_frame(path)
        except Exception as e:
            log.warning("render %s failed: %s", key, e)
            if live:
                self._placeholder("Sensor unavailable")
                self._set_push_status("Preview unavailable · sensor error", "statusErr")
            return False

        # A picture goes to the pump (1e71:300c) or nowhere. The 1e71:2021 box is a fan and light
        # controller without a screen: nothing here may ever send it a picture.
        try:
            ok = kraken_available() and set_lcd_sensor_frame(path)
        except Exception as e:
            log.warning("LCD sensor push %s failed: %s", key, e)
            ok = False
        if ok:
            # The CAM stream logs its own per-minute summary; one INFO line per frame would flood the journal.
            (log.debug if cam_stream_active() else log.info)("LCD sensor push ok: face=%s path=%s", key, path)
        if live:
            stream = cam_stream_active()
            every = stream.RESEND_S if stream else self._sensor_interval_ms / 1000
            self._set_push_status(f"Live on LCD · refreshes every {every:g} s" if ok else
                                  "LCD push failed · preview only", "statusOk" if ok else "statusErr")
        return ok

    def reset_applied_lcd(self):
        """Manual no-edit recovery uses the same writer; never saves settings or touches cooling/RGB."""
        if self._base_running or self._frame_running or self._applying:
            self._set_push_status("LCD write in progress · retry Apply", "statusWarn")
            return False
        if not kraken_available():
            self._set_push_status(NOT_CONNECTED, "statusErr")
            return False
        try:
            return self._apply_mode(wait=False, reset=True)
        except Exception:
            log.exception("Manual LCD recovery failed")
            self._set_push_status("LCD reset failed · retry Apply", "statusErr")
            return False

    def commit(self, pending, cfg):
        """Apply staged settings; an in-flight base write must not overwrite them."""
        keys = {key for key in pending if key.startswith("display.")}
        if not keys:
            return set()
        self.wake()  # an Apply of display edits is the user's word: from here on this page talks to the pump
        if self._base_running or self._frame_running or self._applying:
            self._set_push_status("LCD base write in progress · retry Apply", "statusWarn")
            return set()
        self._applying = True  # the slow writes run on the device worker; the tab's clocks hold off
        shown = (self.push_status.text(), self.push_status.objectName(), None, self.push_status.toolTip())
        self.push_status.set("Applying…", "chipBusy", tooltip="")  # the chip only; the result follows
        try:
            return self._commit(keys, pending, cfg)
        finally:
            self._applying = False
            if self.push_status.objectName() == "chipBusy":  # nothing was sent, so what stood there still holds
                self.push_status.set(*shown)

    def _commit(self, keys, pending, cfg):
        """The writes of one Apply, in order: brightness and orientation, the base, then the face."""
        result = set()
        screen = keys - {"display.brightness", "display.orientation"}
        for key, writer, value in (("display.brightness", kraken_set_brightness, self.bright_slider.value()),
                                   ("display.orientation", kraken_set_orientation, self.orient_combo.currentIndex() * 90)):
            if key in keys:
                try:
                    ok = kraken_available() and off_ui(writer, value)
                except Exception as exc:
                    log.warning("LCD %s failed: %s", key, exc)
                    ok = False
                if ok:
                    result.add(key)
                else:
                    self._set_push_status(f"{key.split('.')[1].title()} write failed · LCD unchanged", "statusErr")
        for key in result:
            cfg["nzxt_display"][key.removeprefix("display.")] = deepcopy(pending[key])
        # Base writes precede the full reset/re-push, never relatch a just-restored frame.
        if (screen or result) and kraken_available():
            self._display_base_result(off_ui(kraken_apply_display_base, cfg))
        reset_ok = False
        if (screen or result) and kraken_available():
            reset_ok = self._apply_mode(reset=True)
            if reset_ok:
                result.update(screen)
                log.info("LCD Apply pushed: mode=%s", self.mode_combo.currentData())
        for key in screen & result:
            cfg["nzxt_display"][key.removeprefix("display.")] = deepcopy(pending[key])
        if result == keys and reset_ok:
            self._set_push_status("Applied to LCD", "statusOk")
        return result

    def restore_applied(self):
        """Repopulate every LCD widget from the last successfully applied snapshot."""
        self._restoring = True
        try:
            self.settings = deepcopy(self.changes.applied["nzxt_display"])
            self._restore_config()
            self._on_mode_changed()
        finally:
            self._restoring = False
        self._preview_selected()
        connected = kraken_available()
        self._set_push_status("Restored preview · transport/glass unverified" if connected else
                              NOT_CONNECTED, "statusWarn" if connected else "statusErr")

    def stage_settings(self, settings):
        """Preview a saved profile via the same pending fields as direct edits.

        Orientation and the LCD frame interval stay as applied: they belong to the pump and how it
        is mounted, not to a profile, and the saved profiles still carry the orientation from before
        the glass was turned.
        """
        self._restoring = True
        try:
            applied = self.changes.applied["nzxt_display"]
            self.settings = {**deepcopy(settings), **{key: applied[key] for key in
                                                      ("orientation", "lcd_stream_interval_ms") if key in applied}}
            self._restore_config()
            self._on_mode_changed()
        finally:
            self._restoring = False
        for key, value in self.settings.items():
            if f"display.{key}" in self.changes.baseline:
                self._stage(key, value)
        self._preview_selected()

    def pending_changed(self):
        """Freeze applied streams while dirty, resume without a catch-up burst."""
        dirty_display = any(key.startswith("display.") for key in self.changes.pending)
        self.mode_helper.setText("Choose a face to preview. Apply when ready." if dirty_display
                                 else "Choose a face to preview.")
        self.file_hint.setText("Browse to preview an image or GIF. Apply to upload." if dirty_display
                               else "Browse to preview an image or GIF.")
        if self.changes.pending:
            self._animation_timer.stop()
            if dirty_display:
                self._set_push_status("● Preview — not sent to LCD", "statusWarn")
        elif self._restore_after_edit:
            self._restore_after_edit = False
            # Discard updates widgets after its callback; replay only after that completes.
            QTimer.singleShot(0, self._restore_display)
        elif self._active_mode in ("carousel", *GIF_MODES) and self._carousel_items:
            self._carousel_started = time.monotonic()
            self._carousel_step = 0
            self._schedule_animation()

    # Update readouts and stream the active mode on the existing timer.
    def _refresh(self):
        # Skip connection handling if we're in reconnection flow (handled by _check_usb_reconnect),
        # and while a device call is being waited for: this clock's own LCD work would run inside it.
        if self._reconnecting or waiting():
            return

        # Enumerations can change between ticks while cached hwmon still says connected.
        connection_300c = kraken_lcd_connection()
        changed_300c = connection_300c != self._lcd_connection
        if connection_300c is None:
            kraken_lcd_disconnected()
        if changed_300c:
            # R3 monitoring: a device that re-enumerated after an off-bus (verified=False)
            # event is flagged once, immediately, instead of via a glass glitch.
            if connection_300c is not None and not self._lcd_verified and not self._lcd_alert_emitted:
                self._lcd_alert_emitted = True
                log.warning("LCD device re-enumerated after unverified display base: generation=%s",
                            connection_300c)
            self._lcd_connection = connection_300c
            self._active_mode = None
            self._animation_timer.stop()
        connected = kraken_available() and connection_300c is not None
        self._show_device_state(connected, "300c" if connected else "none")
        if not connected and self.preview_label.text() != NOT_CONNECTED:
            self._active_mode = None
            self._animation_timer.stop()  # Stop failed USB retries; the LCD holds its last frame.
            self._placeholder(NOT_CONNECTED)
            self._set_push_status(NOT_CONNECTED, "statusErr")
        elif connected and (changed_300c or self.preview_label.text() == NOT_CONNECTED):
            self._preview_selected()
            self._set_push_status("Preview only · not sent to LCD", "statusWarn")
            if hasattr(self, "timer"):
                self._restore_display()  # Startup singleShot handles construction; this is hotplug.
        self._show_sensors()
        if self.changes.pending:
            if any(key.startswith("display.") for key in self.changes.pending):
                self._preview_selected()
        elif self._active_mode in RENDER_MODES and self._active_mode not in GIF_MODES:
            # Sensor frames are now pushed by _sensor_tick (self-heal first, then push)
            pass
        elif connected and not self.dormant and not self._base_running and not self._frame_running and kraken_lcd_sync_due():
            self._apply_mode(wait=False)  # Native GIF/static/liquid also need the init-tail pass.

    # -------------------------------------------------------------------------
    # Sensor tick: self-heal FIRST, then push sensor frame if due
    # -------------------------------------------------------------------------
    def _tick_lcd_selfheal(self) -> None:
        """Periodically re-assert the sensor screen so a blacked panel recovers.

        Matches OpenKraken engine.py:_tick_lcd_selfheal. The panel can't be read back,
        so a silent switch de-sync (firmware false-positives on stale HID reply) leaves
        the bucket pointer ahead of the firmware with no error logged. We re-establish
        image display mode unconditionally on a schedule: fast cadence during boot phase,
        slow steady-state cadence after.
        """
        if self._applying:  # an LCD job of this tab is under way
            return
        # Only meaningful while actively streaming the sensor screen.
        if (
            self._active_mode not in RENDER_MODES
            or self._active_mode in GIF_MODES
            or not kraken_available()
        ):
            self._lcd_stream_started_at = None
            return

        now = time.monotonic()
        if self._lcd_stream_started_at is None:
            # Streaming (re)started: the boot apply / mode switch already
            # established image mode, so don't re-assert immediately -- just arm
            # the timer from here.
            self._lcd_stream_started_at = now
            self._last_lcd_reassert = now
            return

        # Two-cadence model from config (boot phase defaults from OpenKraken)
        # Unified to 60s: boot-phase 10s/30s was too aggressive, causing frequent
        # reinit (liquid->static) which triggers delete_bucket failures and resets
        # the ring pointer. 60s steady-state is sufficient for silent-black recovery.
        boot_phase_s = 300.0  # 5 minutes (kept for config compatibility)
        boot_interval_s = 60.0  # 60s during boot (was 30s - unified with steady)
        steady_interval_s = 60.0  # 60s steady-state

        in_boot_phase = (now - self._lcd_stream_started_at) < boot_phase_s
        interval = boot_interval_s if in_boot_phase else steady_interval_s

        if now - self._last_lcd_reassert < interval:
            return

        self._last_lcd_reassert = now
        log.info(
            "LCD self-heal: re-asserting sensor screen (%s cadence)",
            "boot" if in_boot_phase else "steady",
        )
        request_lcd_reinit()

    def _sensor_read_tick(self) -> None:
        """Read sensors on short interval; store target values for interpolation.
        Runs every 200 ms via _sensor_read_timer.  Does NOT update UI or trigger
        LCD pushes — only captures the latest raw sensor readings that _refresh
        will interpolate toward.
        """
        try:
            self._target_cpu_temp = cpu_temp()
        except Exception:
            self._target_cpu_temp = 0.0
        try:
            if kraken_available():
                self._target_liquid_temp = kraken_status()["coolant_temp_c"]
            else:
                self._target_liquid_temp = 0.0
        except Exception:
            self._target_liquid_temp = 0.0
        try:
            self._target_gpu_temp = gpu_temp() if gpu_available() else 0.0
        except Exception:
            self._target_gpu_temp = 0.0

    def _eased_temps(self) -> dict:
        """Temperatures as shown: each call moves them toward the latest readings by the time passed.

        Exponential easing with time constant EASE_TAU_S, so the result does not depend on how often
        it is called (once per LCD frame, plus the 2 s window refresh). A sensor without a reading
        (0) is passed through as it is: the faces treat <= 0 as unavailable.
        """
        now = time.monotonic()
        # max(): a clock that reads earlier than last time must hold the values, not overflow exp()
        step = 1.0 - math.exp(-max(0.0, now - self._eased_at) / self.EASE_TAU_S)
        self._eased_at = now
        for name, target in (("cpu_temp", self._target_cpu_temp), ("gpu_temp", self._target_gpu_temp),
                             ("liquid", self._target_liquid_temp)):
            shown = self._shown_temps.get(name, 0.0)
            self._shown_temps[name] = target if shown <= 0 or target <= 0 else shown + (target - shown) * step
        return self._shown_temps

    def _show_sensors(self) -> None:
        """Live sensors: the temperatures as the glass shows them, GPU load as read (design SPEC 5.4).

        A tile is never blank: a value with its unit, or a dash and "No reading". Its bar is filled
        on the scale the glass uses. "Warm" and "Too hot" follow the latest reading, not the eased
        value, so they never lag. The unit switch changes the number and the unit written; the
        levels and the bar are worked in Celsius either way.
        """
        temps = self._eased_temps()
        load = gpu_load() if gpu_available() else None
        unit = self.changes.applied.get("temp_unit")
        readings = {"cpu": (temps["cpu_temp"], self._target_cpu_temp),
                    "liquid": (temps["liquid"], self._target_liquid_temp),
                    "gpu": (temps["gpu_temp"], self._target_gpu_temp), "load": (load, load)}
        for key, _name, metric in SENSOR_TILES:
            shown, latest = readings[key]
            known = shown is not None and (shown > 0 or key == "load")  # 0 degrees means no reading
            warn, crit = lcd_render.THRESHOLDS.get(key, (None, None))
            state = ("noReading" if not known else "hot" if crit is not None and latest >= crit else
                     "warm" if WARM and warn is not None and latest >= warn else "normal")
            low, high = lcd_render.METRICS[metric][2:4]
            text = "—" if not known else f"{shown:.0f} %" if key == "load" else \
                f"{lcd_render.shown_temp(shown, unit):.0f} {lcd_render.unit_mark(unit)}"
            self._sensor_tiles[key].show_reading(
                text, state, (shown - low) / (high - low) if known else 0.0,
                {"noReading": NO_READING, "hot": TOO_HOT, "warm": WARM}.get(state, ""))

    def _sensor_tick(self) -> None:
        """Fallback timer: self-heal first, then push a frame unless the CAM stream asks for its own."""
        if self._applying:  # never a second LCD writer beside the job under way
            return
        # Self-heal check runs first (matching OpenKraken ordering: _tick_lcd_selfheal
        # called before _tick_lcd_sensors in engine.py run loop).
        self._tick_lcd_selfheal()
        if cam_stream_active() is None:  # not started yet, stopped after an error, or another device
            self._push_live()

    def _on_stream_frame(self) -> None:
        """CAM stream thread, after each frame: ask Qt for the next picture (one request at a time)."""
        if not self._frame_wanted_queued:
            self._frame_wanted_queued = True
            self.frame_wanted.emit()

    def _stream_frame_wanted(self) -> None:
        """Qt thread: draw and hand over the picture for the stream's next frame."""
        self._frame_wanted_queued = False
        if self._stopping:
            return
        self._push_live()
        if self.isVisible():
            self._show_sensors()

    def _push_live(self) -> None:
        """Refresh the applied sensor face on the glass; staged edits stay in the preview.

        While display edits are pending the frame is drawn from the applied settings and the
        preview and status pill are left to the edit, so nothing staged reaches the LCD before Apply.
        """
        if self._applying or self._active_mode not in RENDER_MODES or self._active_mode in GIF_MODES:
            return  # _applying: an Apply of this tab is talking to the LCD; it sends the face itself
        dirty = any(key.startswith("display.") for key in self.changes.pending)
        self._render_settings = self.changes.applied["nzxt_display"] if dirty else None
        try:
            self._push_rendered(self._active_mode, wait=False, live=not dirty)
        finally:
            self._render_settings = None
