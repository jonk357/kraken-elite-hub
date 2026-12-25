# SPDX-License-Identifier: GPL-3.0-or-later AND MIT
# Portions of this file are ported from OpenKraken (https://github.com/davidboulay/OpenKraken,
# openkraken/backend/device.py) under the MIT License below; the changes, and the rest of
# Hardware Hub, are under the GNU General Public License, version 3 or later (LICENSE).
#
# MIT License
#
# Copyright (c) 2026 David Boulay
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.

"""Kraken Z3 LCD subsystem: the bucket-ring protocol, and the connection the 0x300C picture stream uses.

Ported from OpenKraken (openkraken/backend/device.py) for hardware-hub K1.
Provides a persistent liquidctl driver session with:

Bucket-ring protocol (Kraken Z 0x3008, Kraken 2023 Standard 0x300E,
Kraken 2024 Elite RGB 0x3012, Kraken 2024 Plus 0x3014):
- set_lcd_sensor_frame: flicker-free ring uploader (6 buckets, oldest-first reuse)
- _set_screen / _set_screen_once with handshake retry + bucket failure watcher
- _retry_lcd_upload: plain retry before wipe, then clear+retry
- EBUSY/EACCES bulk latch (disables LCD uploads, keeps HID side connected)
- HID desync flush-and-hold (non-fatal, reconnect only after 15 consecutive)
- Wedge reconnect after 4 consecutive bucket failures
- Self-heal reinit after connect/mode-switch
- Lighting repaint hook after sensor push

Kraken 2023 Elite (0x300C, firmware 2.x): no buckets; kraken_cam_stream sends its pictures over this
module's connection.

Frame format: RGB565 (819 KB) — structural win (no wipe, switch guard,
discriminated recovery), NOT bandwidth. Do NOT adopt OpenKraken's RGBA.

Discovery: isinstance(KrakenZ3) + vendor_id 0x1e71. DROP serial/langid read
from probe path (our _SYSFS_LOCATOR / kraken_lcd_connection crash-on-no-langid
is the false failure signal).
"""

from __future__ import annotations

import errno
import logging
import math
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

try:  # pyusb is a liquidctl dependency; guarded so import can't fail
    from usb.core import USBError as _USBError

    _USB_ERRORS: tuple[type[BaseException], ...] = (_USBError,)
except Exception:  # pragma: no cover - pyusb absent (hidapi-only environment)
    _USB_ERRORS = ()

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Liquidctl driver primitives we require (all present in liquidctl==1.16.0 on
# KrakenZ3 driver). Only _set_screen is absent from the driver (OpenKraken's
# own method — ported as-is here).
# ---------------------------------------------------------------------------
_DB_PRIMITIVES = (
    "_setup_bucket",
    "_switch_bucket",
    "_bulk_write",
    "_write_then_read",
    "_delete_bucket",
    "_write",
    "_query_buckets",
    "_delete_all_buckets",
    "_find_next_unoccupied_bucket",
    "_get_bucket_memory_offset",
    "_send_data",
    "_prepare_static_file",
    "_read_until_first_match",
)

# ---------------------------------------------------------------------------
# Ring / recovery constants (mirrored from OpenKraken device.py)
# ---------------------------------------------------------------------------
# Total LCD bucket memory (in 1024-byte units), mirroring the driver's
# _LCD_TOTAL_MEMORY; divided into _LCD_RING_BUCKETS slots.
_LCD_TOTAL_MEMORY = 24320

# Number of LCD buckets the sensor-frame streamer rotates through. Two would be
# the minimum for flicker-free double-buffering, but a silent HID switch de-sync
# (the driver's _switch_bucket can falsely report success on a stale reply)
# then leaves our "live bucket" pointer one ahead of the firmware's -- and with
# only two slots the very next frame reuses the bucket actually on screen ->
# black, nothing logged. Rotating through more buckets and always reusing the
# OLDEST one means such a de-sync only shows a one-frame-stale image instead of
# blanking; it self-corrects on the next good switch. The device has 16 buckets
# and ample memory (each slot here is _LCD_TOTAL_MEMORY/N >> a frame), so 6 is
# cheap and tolerates a burst of up to N-2 = 4 consecutive de-syncs before the
# reuse pointer could reach the displayed bucket (the self-heal covers rarer
# bursts). Slots are packed contiguously, one frame (data_size) wide each,
# so N * data_size must stay under _LCD_TOTAL_MEMORY (6 * ~1601 = ~9.6k
# << 24320 for the 640x640 raw-RGBA frame).
_LCD_RING_BUCKETS = 6

# Consecutive streamed-frame failures (the firmware rejecting bucket delete/setup
# with status 0x09/0x04 -- a wedged LCD bucket memory) after which we force a
# full device RECONNECT to recover. Verified in the field: the in-process
# liquid->image re-assert does NOT clear this wedge (it persisted through 6
# self-heals over an hour), but a fresh connect() + initialize() does.
# ~4 * the sensor interval (~8 s) before recovery kicks in; small enough to
# recover fast, large enough not to reconnect on a lone transient hiccup.
_LCD_FAIL_RECONNECT_THRESHOLD = 4

# Consecutive HID read desyncs tolerated before giving up on flushes and
# reconnecting to resync the stream. Deliberately far above
# _LCD_FAIL_RECONNECT_THRESHOLD: a desync burst is normal while the firmware
# drains an error storm and clears itself, whereas each reconnect emits an
# init burst that provokes the next desync. Sharing one counter with the
# bucket-wedge escalation turned that into a self-sustaining loop.
_LCD_DESYNC_RECONNECT_THRESHOLD = 15

# Reconnect backoff / ceiling (R2 vendor parity / CAM behavior):
# - No reconnect attempt more often than _RECONNECT_INTERVAL (5s gate, matching OpenKraken engine.py)
# - Retry 0..3 with 1/2/4s exponential backoff, then TooManyErrors -> STOP re-driving
#   and wait for user interaction (manual reconnect request).
_RECONNECT_INTERVAL = 5.0
_RECONNECT_MAX_ATTEMPTS = 4  # attempts 0,1,2,3 (4 total) before ceiling
_RECONNECT_BACKOFF_BASE = 1.0  # seconds; backoff = base * 2**attempt -> 1, 2, 4, 8
_RECONNECT_CEILING = 8.0  # backoff at max attempts (1*2**3 = 8)

# Substring identifying liquidctl's HID request/reply desync assertion
# ("missing messages (attempts=12, missing=1)"). It reports a crowded read
# stream on a healthy device, so it is handled by flushing rather than by
# dropping the connection.
_DESYNC_MARKER = "missing messages"

# Plain (no-clear) re-upload attempts for transient HID-contention failures
# before resorting to a bucket clear, and total clear+retry attempts after that.
# Kept small: each plain retry consumes a fresh bucket, so over-retrying just
# hastens memory exhaustion (and its clear). The switch guard already keeps a
# failed frame off-screen, so a skipped frame merely holds the last good image.
_LCD_PLAIN_RETRIES = 2
_LCD_CLEAR_RETRIES = 2

# How many times to re-issue a set_screen whose *opening handshake* hit a read
# desync (_DESYNC_MARKER), flushing the stale reports between attempts. Every
# set_screen -- brightness/orientation/liquid included, not just uploads --
# begins by asking the device for its current orientation and brightness and
# reading until the reply arrives, so a crowded stream loses a one-shot setting
# outright rather than merely skipping a frame. Measured on a Kraken 2024 Elite:
# 12/12 calls succeed with exclusive access, and the assertion appears only
# while another reader holds the node. The flush is what makes retrying
# worthwhile -- re-issuing without it just re-reads the same desynced queue
# and fails identically.
_LCD_HANDSHAKE_RETRIES = 3

# Vendor id for NZXT (all Kraken devices).
_NZXT_VENDOR_ID = 0x1E71

# Exceptions the liquidctl driver can raise from set_screen that are
# *recoverable* content/validation problems on a healthy, connected device (an
# oversized GIF, a missing/non-image path, an out-of-range value). These must
# NOT mark the device disconnected (which would cause a spurious reconnect
# storm), so they are caught and turned into a plain False return. Pillow's
# UnidentifiedImageError (raised by Image.open on a non-image) is added when
# Pillow is importable; it subclasses OSError but is a validation error, not a
# device-I/O error, so it is matched here *before* the broad Exception handler
# that does disconnect.
_RECOVERABLE_SCREEN_ERRORS: tuple[type[BaseException], ...] = (
    AssertionError,
    FileNotFoundError,
    ValueError,
)
try:  # pragma: no cover - Pillow is a backend dependency but guard anyway
    from PIL import UnidentifiedImageError as _UnidentifiedImageError

    _RECOVERABLE_SCREEN_ERRORS = _RECOVERABLE_SCREEN_ERRORS + (_UnidentifiedImageError,)
except Exception:  # pragma: no cover - Pillow missing/old
    pass


# ---------------------------------------------------------------------------
# Bucket failure watcher: detects the driver's swallowed LCD bucket-transfer
# failures.
# The kraken3 driver only *logs* "Failed to setup bucket for data transfer"
# (and "Failed to switch active bucket") and then returns as if the upload
# succeeded -- leaving an empty/garbage bucket on screen. This handler flips a
# flag the device wrapper checks after each upload so it can clear the buckets
# and retry (see _set_screen). The device's bucket memory fills after ~30
# same-size frames and the driver's own exhaustion-reset is unreliable on the
# 2024 Elite, so sensor mode goes permanently dark without this recovery.
# ---------------------------------------------------------------------------
class _BucketFailureWatcher(logging.Handler):
    """Detects the driver's swallowed LCD bucket-transfer failures."""

    def __init__(self) -> None:
        super().__init__(level=logging.ERROR)
        self.failed = False

    def reset(self) -> None:
        self.failed = False

    def emit(self, record: logging.LogRecord) -> None:
        msg = record.getMessage()
        if "Failed to setup bucket" in msg or "Failed to switch active bucket" in msg:
            self.failed = True


# ---------------------------------------------------------------------------
# Data classes for state
# ---------------------------------------------------------------------------
@dataclass
class KrakenRingState:
    """Holds the mutable LCD ring state."""
    _lcd_ring_pos: Optional[int] = None
    _lcd_stream_needs_reinit: bool = True
    _lcd_consec_fail: int = 0
    _lcd_desync_consec: int = 0
    _lcd_bulk_unavailable: bool = False
    _lcd_guard_active: bool = False
    _lcd_setup_ok: threading.Event = None  # type: ignore[assignment]
    # fw2 protocol state (Kraken 2023 Elite 0x300C, firmware 2.x)
    _is_fw2_device: bool = False
    # Reconnect backoff state (monotonic timestamps)
    _reconnect_attempts: int = 0
    _last_reconnect_attempt: float = 0.0
    _reconnect_backoff_until: float = 0.0
    _reconnect_ceiling_hit: bool = False

    def __post_init__(self):
        if self._lcd_setup_ok is None:
            self._lcd_setup_ok = threading.Event()


class KrakenRing:
    """Thread-safe wrapper around a persistent liquidctl KrakenZ3 driver session.

    This replaces the child-process-per-push liquidctl CLI architecture with a
    long-lived driver instance, enabling the bucket-ring uploader and all its
    recovery mechanisms.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._dev = None  # liquidctl.driver.kraken3.KrakenZ3 instance
        self._connected = False
        self._description = ""
        self._state = KrakenRingState()
        self._watcher: Optional[_BucketFailureWatcher] = None
        self._on_lighting_repaint: Optional[Callable[[], None]] = None

    # -------------------------------------------------------------------------
    # Public API
    # -------------------------------------------------------------------------
    @property
    def is_connected(self) -> bool:
        return self._connected

    @property
    def description(self) -> str:
        return self._description

    @property
    def lcd_bulk_unavailable(self) -> bool:
        return self._state._lcd_bulk_unavailable

    @property
    def is_fw2_device(self) -> bool:
        """Return True if device uses fw2 protocol (Kraken 2023 Elite 0x300C, fw 2.x)."""
        return self._state._is_fw2_device

    def set_lighting_repaint_hook(self, callback: Callable[[], None]) -> None:
        """Register a callback to repaint lighting after a sensor push."""
        self._on_lighting_repaint = callback

    # -------------------------------------------------------------------------
    # Connection / Discovery
    # -------------------------------------------------------------------------
    def connect(self) -> bool:
        """Discover and connect to a KrakenZ3 device.

        Discovery via isinstance(KrakenZ3) + vendor_id 0x1e71.
        DROP the serial/langid read from the probe path (our _SYSFS_LOCATOR /
        kraken_lcd_connection crash-on-no-langid is the false failure signal).

        liquidctl 1.16.0 returns fully-constructed driver INSTANCES from
        find_liquidctl_devices(), not (description, driver_class, device_path) tuples.
        """
        with self._lock:
            if self._connected and self._dev is not None:
                return True
            if pump_held_back():
                logger.warning("Not connecting to the pump: its last connection is not let go yet (a call on it timed out, "
                               "or its release has not ended or failed)")
                return False

            try:
                from liquidctl.driver.kraken3 import KrakenZ3
                from liquidctl import find_liquidctl_devices
            except Exception as exc:
                logger.exception("Failed to import liquidctl: %s", exc)
                return False

            try:
                # Use vendor/product filter to find only the Kraken Z3 cooler (0x1e71:0x300c), and only with
                # the firmware the display was proven on: liquidctl compares it with this very device's USB
                # descriptor (F10; kraken_lighting.PROVEN_LCD_FIRMWARE, "0201").
                devices = find_liquidctl_devices(vendor=0x1E71, product=0x300C, release=0x0201)
            except Exception as exc:
                logger.exception("Device enumeration failed: %s", exc)
                return False

            for dev in devices:
                # dev is a fully-constructed driver instance (liquidctl 1.16.0+)
                if not isinstance(dev, KrakenZ3):
                    continue

                # Verify vendor id on the hidapi device handle (defense in depth)
                try:
                    if hasattr(dev, 'device') and hasattr(dev.device, 'vendor_id'):
                        if dev.device.vendor_id != _NZXT_VENDOR_ID:
                            logger.debug(
                                "Skipping device with vendor_id 0x%04x (expected 0x%04x)",
                                dev.device.vendor_id, _NZXT_VENDOR_ID
                            )
                            continue
                except Exception as exc:
                    logger.debug("Vendor id check failed: %s", exc)
                    continue

                # Connect the device
                try:
                    dev.connect()
                except Exception as exc:
                    logger.debug("Failed to connect to KrakenZ3 device: %s", exc)
                    continue

                # Success - keep this device
                self._dev = dev
                self._connected = True
                self._description = getattr(dev, 'description', None) or "NZXT Kraken Z3"
                self._state._lcd_stream_needs_reinit = True
                self._state._lcd_consec_fail = 0
                self._state._lcd_desync_consec = 0
                self._state._lcd_bulk_unavailable = False
                # Detect fw2 device (Kraken 2023 Elite 0x300C)
                self._state._is_fw2_device = (
                    getattr(dev, 'product_id', None) == 0x300C
                )
                if self._state._is_fw2_device:
                    logger.info("Detected Kraken 2023 Elite (0x300C) - will check firmware for fw2 protocol")
                logger.info("Connected to %s", self._description)
                return True

            logger.warning("No KrakenZ3 device found with vendor_id 0x1e71 product_id 0x300c")
            return False

    def disconnect(self) -> None:
        """Disconnect and release all handles."""
        with self._lock:
            self._mark_disconnected()

    def initialize(self) -> bool:
        """Run driver initialize() and cache status (brightness, orientation, firmware)."""
        with self._lock:
            if not self._connected or self._dev is None:
                logger.warning("initialize: device not connected")
                return False
            try:
                init_status = _run_with_timeout(self._dev.initialize, timeout=_RING_OP_TIMEOUT)
                self._apply_init_status(init_status)
                
                # Check firmware version for fw2 protocol (0x300C with fw 2.x)
                if self._state._is_fw2_device:
                    if hasattr(self._dev, '_fw') and self._dev._fw is not None:
                        fw_major = self._dev._fw[0]
                        if fw_major >= 2:
                            logger.info("Device confirmed as fw2 protocol (firmware %d.x)", fw_major)
                        else:
                            logger.info("Device is 0x300C but firmware %d.x - using bucket-ring protocol", fw_major)
                            self._state._is_fw2_device = False
                    elif hasattr(self._dev, '_get_fw_version'):
                        # Try to get firmware version if not cached
                        try:
                            _run_with_timeout(self._dev._get_fw_version, timeout=_RING_OP_TIMEOUT)
                            if self._dev._fw is not None:
                                fw_major = self._dev._fw[0]
                                if fw_major >= 2:
                                    logger.info("Device confirmed as fw2 protocol (firmware %d.x)", fw_major)
                                else:
                                    logger.info("Device is 0x300C but firmware %d.x - using bucket-ring protocol", fw_major)
                                    self._state._is_fw2_device = False
                        except Exception:
                            logger.warning("Could not determine firmware version for fw2 detection")
                
                logger.info("Device initialized: %s", self._description)
                return True
            except Exception:
                logger.exception("initialize failed; marking disconnected")
                self._mark_disconnected()
                return False

    def _apply_init_status(self, init_status: Any) -> None:
        """Parse initialize() output (by label) into cached attributes."""
        parsed = self._parse_tuples(init_status)

        fw = self._get_str(parsed, "firmware")
        if fw is not None:
            self.firmware_version = fw

        brightness = self._get_int(parsed, "brightness")
        if brightness is not None:
            self.lcd_brightness = max(0, min(100, brightness))

        orientation = self._get_int(parsed, "orientation")
        if orientation is not None:
            # initialize() reports orientation already in degrees (0/90/180/270).
            self.lcd_orientation = orientation if orientation in (0, 90, 180, 270) else 0

    def get_status(self) -> dict:
        """Read back current device status (brightness, orientation, fan speed).

        Returns a dict with keys: 'brightness', 'orientation', 'fan_rpm' (if available).
        Empty dict on failure.
        """
        with self._lock:
            if not self._connected or self._dev is None:
                return {}
            try:
                # liquidctl driver's status() returns a list of (label, value) tuples
                if not hasattr(self._dev, 'status'):
                    return {}
                status = _run_with_timeout(self._dev.status, timeout=_RING_OP_TIMEOUT)
                parsed = self._parse_tuples(status)
                # Convert list of tuples to dict for easier access
                result = {}
                for label, value in parsed:
                    result[label] = value
                return result
            except Exception:
                logger.exception("get_status failed")
                return {}

    # -------------------------------------------------------------------------
    # LCD: Ring uploader (set_lcd_sensor_frame)
    # -------------------------------------------------------------------------
    def set_lcd_sensor_frame(self, image_path: str) -> bool:
        """Upload one streamed sensor frame, flicker-free, via a bucket ring.

        Continuous frame streaming through the driver's set_screen glitches
        the panel: it rotates through 16 buckets (exhausting memory ~every 30
        frames, which forces a clear that flips to the firmware liquid screen),
        and it switches the display to each freshly-allocated bucket even on a
        failed/partial write. Instead we keep our own ring of
        _LCD_RING_BUCKETS fixed-offset buckets and write the OLDEST one fully,
        then switch to it only when every step succeeded. We never reuse a
        bucket that could still be on screen, so there is no rotation/exhaustion
        (no clears, no liquid flash) and a failed upload simply leaves the
        previous frame up.

        Crucially this also survives a *silent* switch de-sync: the driver's
        _switch_bucket reads a reply and returns response[14] == 0x1, which on
        an out-of-order/stale reply can be a false positive -- the firmware
        never actually switched, but we think it did. With only two buckets the
        next frame would then reuse (delete) the bucket actually on screen and
        the panel goes black with nothing logged. With a ring of N>=3 the bucket
        we reuse is the oldest, never the displayed one (even after several
        consecutive de-syncs), so the worst case is a one-frame-stale image that
        self-corrects on the next good switch -- not a black screen.

        Falls back to _set_screen("static", ...) if the driver lacks the private
        primitives this relies on (it pins liquidctl, so they are present).
        Returns True only when a new frame reached the panel.
        """
        # Bucket-ring protocol is NOT supported on fw2 devices (Kraken 2023 Elite 0x300C fw2.x)
        # Using it causes black glitches. Fail fast with a clear error.
        if self._state._is_fw2_device:
            logger.error(
                "set_lcd_sensor_frame: bucket-ring protocol not supported on fw2 device (0x300C fw2.x); "
                "its pictures go through the picture stream (kraken_cam_stream)"
            )
            return False

        # First frame after a fresh connect, a liquid/static/gif switch, or a
        # self-heal: re-establish the panel's image display mode. A plain static
        # re-push only does a mode-0x4 bucket switch -- the very op that silently
        # false-positives on an HID reply de-sync, so it CANNOT un-wedge a panel
        # that has silently gone black (proven in the field: repeated static
        # re-pushes left the screen black). Replicate the manual recovery that
        # DOES work -- "switch to another LCD mode and back": force the firmware
        # into its built-in liquid display mode first (mode 0x2, a deeper reset of
        # the display pipeline + bucket memory), THEN re-establish image mode with
        # the static upload. _set_screen("liquid", None) is called directly so it
        # doesn't re-arm the reinit flag. Done outside the lock because _set_screen
        # acquires it itself.
        # Bulk latched off (EBUSY/EACCES): every path below needs the bulk
        # interface, so skip cheaply instead of hammering a claim that cannot
        # succeed every 2 s (the engine also stops rendering; see lcd_bulk_unavailable).
        if self._state._lcd_bulk_unavailable:
            logger.debug("set_lcd_sensor_frame: LCD bulk unavailable; skipping")
            return False

        if self._state._lcd_stream_needs_reinit:
            self._set_screen("liquid", None)  # deep display-pipeline reset (un-wedge)
            ok = self._set_screen("static", str(image_path))
            if ok:
                with self._lock:
                    self._state._lcd_ring_pos = None
                    self._state._lcd_stream_needs_reinit = False
                    self._state._lcd_consec_fail = 0
            return ok

        with self._lock:
            if self._dev is None or not self._connected:
                logger.warning("set_lcd_sensor_frame: device not connected")
                return False
            dev = self._dev
            if not all(hasattr(dev, n) for n in _DB_PRIMITIVES) or (
                getattr(dev, "bulk_device", None) is None
            ):
                logger.debug("double-buffer primitives unavailable; using _set_screen static")
                return self._set_screen("static", str(image_path))

            try:
                data = dev._prepare_static_file(str(image_path), getattr(dev, "orientation", 0))
            except _RECOVERABLE_SCREEN_ERRORS as exc:
                logger.warning("sensor frame: image prepare failed (%s)", exc)
                return False
            except Exception:
                logger.exception("sensor frame: image prepare crashed")
                return False

            # Replicate the driver's static bulk-transfer framing (set_screen
            # "static" -> _send_data with bulkInfo [0x02, 0,0,0] + len32).
            bulk_info = [0x02, 0x0, 0x0, 0x0] + list(len(data).to_bytes(4, "little"))
            header = [0x12, 0xFA, 0x01, 0xE8, 0xAB, 0xCD, 0xEF, 0x98, 0x76, 0x54, 0x32, 0x10] + bulk_info
            data_size = math.ceil((len(header) + len(data)) / 1024)

            # Ring of N CONTIGUOUS, non-overlapping slots, each exactly one frame
            # wide (data_size -- raw RGBA, constant for a given resolution).
            # Advance to the next slot (the OLDEST, written N-1 frames ago) so we
            # never reuse the bucket currently on screen even if our pointer has
            # drifted from the firmware's after a silent switch de-sync. Slots are
            # packed back-to-back from offset 0 (slot i at i*data_size), mirroring
            # the original adjacent two-buffer layout: the firmware accepts
            # contiguous bucket memory but rejects a setup that leaves a GAP (an
            # earlier attempt that spaced slots across all memory failed setup on
            # every non-zero slot -> every frame fell back to set_screen("static"),
            # i.e. a full per-frame reload).
            if _LCD_RING_BUCKETS * data_size >= _LCD_TOTAL_MEMORY:
                logger.debug("frame too big to fit the bucket ring; using _set_screen static")
                return self._set_screen("static", str(image_path))

            prev = self._state._lcd_ring_pos
            target = 0 if prev is None else (prev + 1) % _LCD_RING_BUCKETS
            mem_offset = target * data_size

            try:
                dev._write_then_read([0x36, 0x03])  # transfer preamble (per _send_data)
                # Reuse the OLDEST ring slot (target); with N>=3 it is never the
                # displayed one, so the panel keeps its current frame throughout.
                # A refused delete (firmware status 0x09) means this slot is not
                # ours to reuse -- it is what the panel is showing, e.g. after a
                # full _set_screen("static") fallback landed there. The setup that
                # follows would be refused too (0x04), so stop here and record the
                # slot as our position: the next frame then advances off it.
                # Without this the ring pins to one bucket and every frame fails,
                # which trips the reconnect threshold in a loop.
                if not dev._delete_bucket(target):
                    self._state._lcd_ring_pos = target
                    return self._note_lcd_frame_stuck("delete bucket %d" % target)
                if not dev._setup_bucket(
                    target,
                    target + 1,
                    list(mem_offset.to_bytes(2, "little")),
                    list(data_size.to_bytes(2, "little")),
                ):
                    return self._note_lcd_frame_stuck("setup bucket %d" % target)
                dev._write_then_read([0x36, 0x01, target])  # begin data transfer
                _run_with_timeout(dev._bulk_write, header, timeout=_RING_OP_TIMEOUT)
                for i in range(0, len(data), dev.bulk_buffer_size):
                    _run_with_timeout(
                        dev._bulk_write,
                        list(data[i : i + dev.bulk_buffer_size]),
                        timeout=_RING_OP_TIMEOUT,
                    )
                dev._write([0x36, 0x02])  # end data transfer
                if not _run_with_timeout(dev._switch_bucket, target, timeout=_RING_OP_TIMEOUT):
                    return self._note_lcd_frame_stuck("switch to bucket %d" % target)
                self._state._lcd_ring_pos = target
                self._state._lcd_consec_fail = 0  # frame reached the panel; clear streaks
                self._state._lcd_desync_consec = 0
                # Lighting repaint hook after successful sensor push
                if self._on_lighting_repaint:
                    try:
                        self._on_lighting_repaint()
                    except Exception:
                        logger.debug("lighting repaint hook failed", exc_info=True)
                return True
            except AssertionError as exc:
                # liquidctl asserts "missing messages" when the reply it is
                # waiting for gets crowded out of its 12-report read budget by
                # other traffic on the shared HID stream (firmware error bursts,
                # streamed status, a reply we never consumed). The cooler is
                # healthy; the read stream is just out of step. Disconnecting
                # costs a full reconnect whose own init burst provokes the next
                # desync -- the storm this used to produce. Flush the stale
                # reports so the next exchange starts clean, and hold the frame.
                if _DESYNC_MARKER not in str(exc):
                    logger.exception("sensor frame: unexpected assertion; marking disconnected")
                    self._mark_disconnected()
                    return False
                # Release lock briefly for flush + backoff so firmware report buffer can drain.
                # Holding the lock during sleep would block other threads (lighting, etc.).
                self._lock.release()
                try:
                    self._flush_hid_reports("sensor frame")
                    time.sleep(0.3)  # let firmware's periodic reports drain from OS buffer
                finally:
                    self._lock.acquire()
                self._state._lcd_desync_consec += 1
                if self._state._lcd_desync_consec >= _LCD_DESYNC_RECONNECT_THRESHOLD:
                    logger.warning(
                        "LCD HID stream desynced %d× in a row despite flushing; "
                        "reconnecting to resync",
                        self._state._lcd_desync_consec,
                    )
                    self._state._lcd_desync_consec = 0
                    self._mark_disconnected()
                else:
                    logger.warning(
                        "sensor frame: HID read desync (%s); flushed + backoff, holding frame (%d/%d)",
                        exc,
                        self._state._lcd_desync_consec,
                        _LCD_DESYNC_RECONNECT_THRESHOLD,
                    )
                return False
            except _USB_ERRORS as exc:
                # Same discrimination as _set_screen: a bulk claim/permission
                # failure is not a dead device -- latch uploads off and keep the
                # HID side (cooling/lighting) connected instead of storming.
                if getattr(exc, "errno", None) in (errno.EBUSY, errno.EACCES):
                    self._state._lcd_bulk_unavailable = True
                    logger.warning(
                        "sensor frame: LCD bulk interface unavailable (%s); "
                        "disabling LCD image uploads, device stays connected",
                        exc,
                    )
                    return False
                logger.exception("sensor frame: bulk transfer failed; marking disconnected")
                self._mark_disconnected()
                return False
            except OSError as exc:
                # Catch plain OSError with EBUSY/EACCES (some environments may
                # raise OSError directly instead of pyusb's USBError).
                if getattr(exc, "errno", None) in (errno.EBUSY, errno.EACCES):
                    self._state._lcd_bulk_unavailable = True
                    logger.warning(
                        "sensor frame: LCD bulk interface unavailable (%s); "
                        "disabling LCD image uploads, device stays connected",
                        exc,
                    )
                    return False
                logger.exception("sensor frame: bulk transfer failed; marking disconnected")
                self._mark_disconnected()
                return False
            except Exception:
                logger.exception("sensor frame: bulk transfer failed; marking disconnected")
                self._mark_disconnected()
                return False

    def _note_lcd_frame_stuck(self, what: str) -> bool:
        """Record a held LCD frame; reconnect once the bucket memory is wedged.

        A few consecutive bucket setup/switch failures (firmware rejecting them
        with status 0x09/0x04) mean the LCD's bucket memory is wedged. The
        in-process liquid->image re-assert does NOT clear this (verified: it
        survived 6 self-heals over an hour) -- only a full device reconnect
        (re-open + initialize()) does. So after _LCD_FAIL_RECONNECT_THRESHOLD
        held frames in a row, drop the device and let the engine's reconnect
        loop re-open it and re-apply the LCD. Caller holds the lock;
        _mark_disconnected is re-entrant-safe under the RLock.
        Always returns False (this frame did not reach the panel).
        """
        self._state._lcd_consec_fail += 1
        if self._state._lcd_consec_fail >= _LCD_FAIL_RECONNECT_THRESHOLD:
            logger.warning(
                "LCD %s failed %d× in a row (bucket memory wedged); reconnecting to recover",
                what,
                self._state._lcd_consec_fail,
            )
            self._state._lcd_consec_fail = 0
            self._mark_disconnected()
        else:
            logger.debug(
                "sensor frame: %s failed; holding frame (%d/%d before reconnect)",
                what,
                self._state._lcd_consec_fail,
                _LCD_FAIL_RECONNECT_THRESHOLD,
            )
        return False

    def request_lcd_reinit(self) -> None:
        """Request a re-initialization of the LCD stream (for self-heal)."""
        with self._lock:
            self._state._lcd_stream_needs_reinit = True
            self._state._lcd_ring_pos = None

    # -------------------------------------------------------------------------
    # LCD: Static/GIF/Liquid via _set_screen (with switch guard & recovery)
    # -------------------------------------------------------------------------
    def set_lcd_static(self, image_path: str) -> bool:
        """Upload a static image via the guarded _set_screen path."""
        return self._set_screen("static", str(image_path))

    def set_lcd_gif(self, image_path: str) -> bool:
        """Upload a GIF via the guarded _set_screen path."""
        return self._set_screen("gif", str(image_path))

    def set_lcd_liquid_mode(self) -> bool:
        """Switch to firmware liquid display mode."""
        return self._set_screen("liquid", None)

    def set_lcd_brightness(self, brightness: int) -> bool:
        """Set LCD brightness (0-100)."""
        return self._set_screen("brightness", int(brightness))

    def set_lcd_orientation(self, orientation: int) -> bool:
        """Set LCD orientation (0, 90, 180, 270)."""
        return self._set_screen("orientation", int(orientation))

    # -------------------------------------------------------------------------
    # Internal: _set_screen with switch guard, handshake retry, bucket recovery
    # -------------------------------------------------------------------------
    def _ensure_bucket_watcher(self) -> Optional[_BucketFailureWatcher]:
        """Attach a log handler to catch the driver's swallowed bucket failures."""
        if self._watcher is None:
            self._watcher = _BucketFailureWatcher()
            driver_logger = logging.getLogger("liquidctl.driver.kraken3")
            driver_logger.addHandler(self._watcher)
        return self._watcher

    def _set_screen(self, mode: str, value: Any) -> bool:
        """Serialized dev.set_screen("lcd", mode, value) with error handling.

        value is passed as-is: int for brightness/orientation (the driver calls
        int(value)), str path for static/gif, None for liquid.

        The driver raises two very different kinds of error from set_screen:

        * Recoverable application/validation errors on a perfectly healthy,
          connected device -- an oversized GIF (AssertionError "Max file size
          after resize is 24MB"), a missing/non-image path (FileNotFoundError /
          PIL.UnidentifiedImageError), an out-of-range brightness/orientation
          (AssertionError), etc. These must NOT mark the device disconnected:
          doing so would trigger a spurious disconnect + reconnect storm (and a
          full re-apply) just because the user picked a 30 MB GIF or a deleted
          file.
        * Genuine I/O errors (USB/OS level) which mean the device really went
          away and the engine should attempt a reconnect.

        We therefore only call _mark_disconnected for the I/O kind.
        """
        # Image/GIF uploads can hit the swallowed bucket-transfer failure; watch
        # for it so we can clear buckets and retry. Brightness/orientation/liquid
        # don't use buckets, so they skip the watcher entirely.
        is_data_upload = mode in ("static", "gif")
        watcher = self._ensure_bucket_watcher() if is_data_upload else None

        with self._lock:
            if self._dev is None or not self._connected:
                logger.warning("set_screen(%s): device not connected", mode)
                return False
            try:
                if is_data_upload:
                    # Gate the driver's bucket switch so a contention-failed frame
                    # holds the last good image instead of flashing the firmware
                    # screen (see _install_lcd_switch_guard).
                    self._state._lcd_guard_active = True
                    self._state._lcd_setup_ok.clear()
                if watcher is not None:
                    watcher.reset()
                self._set_screen_once(mode, value)
                # The driver swallows bucket-transfer failures (the switch guard
                # kept the bad frame off-screen, so the panel held its last good
                # image) and returns as if successful. Recover the content:
                #   * transient HID contention -- a plain re-upload usually lands;
                #   * bucket-memory exhaustion (~every 30 frames) -- clear buckets
                #     and retry (the guard suppresses the liquid switch, so even
                #     this is flash-free).
                if watcher is not None and watcher.failed:
                    if not self._retry_lcd_upload(mode, value, watcher):
                        return False
                logger.info("LCD set_screen mode=%s value=%r ok", mode, value)
                if is_data_upload:
                    # A bulk upload just worked: clear any "bulk unavailable"
                    # latch (e.g. after the user freed the interface).
                    self._state._lcd_bulk_unavailable = False
                return True
            except _RECOVERABLE_SCREEN_ERRORS as exc:
                # Content/validation problem on a healthy device: surface it as a
                # plain failure WITHOUT disconnecting.
                logger.warning(
                    "set_screen(lcd, %s, %r) rejected (recoverable): %s%s",
                    mode,
                    value,
                    exc,
                    (
                        " -- another process is reading this device's HID node "
                        "(a second instance, or another monitoring tool); the setting was not applied"
                        if _DESYNC_MARKER in str(exc)
                        else ""
                    ),
                )
                if _DESYNC_MARKER in str(exc):
                    # Not a content problem at all: the reply was crowded out of
                    # liquidctl's read budget. Leaving those reports queued makes
                    # the next call fail identically, so drain them here -- this is
                    # what turned a momentary desync into minutes of rejections.
                    # Reached only once _set_screen_once has spent its retries.
                    self._flush_hid_reports("set_screen")
                return False
            except _USB_ERRORS as exc:
                # Image/GIF uploads go over the separate USB *bulk* interface
                # (pyusb). A claim/permission failure there (EBUSY: another driver
                # owns the interface, e.g. the "(broken)" 2023 Elite 0x300C
                # variant; EACCES: no usbfs permission) does NOT mean the device
                # is gone -- the HID side (cooling, lighting, brightness, liquid
                # screen) still works. Disconnecting here caused an infinite
                # reconnect->reapply->fail storm (issue #1), so latch "LCD bulk
                # unavailable" and stay connected. Anything else (ENODEV/EIO/...)
                # is a real I/O failure -> disconnect.
                if getattr(exc, "errno", None) in (errno.EBUSY, errno.EACCES):
                    if is_data_upload:
                        # Only image/GIF uploads use the bulk interface; a
                        # busy/denied HID write (rare) shouldn't latch them off.
                        self._state._lcd_bulk_unavailable = True
                    logger.warning(
                        "set_screen(lcd, %s, %r): USB interface unavailable "
                        "(%s); %sdevice stays connected",
                        mode,
                        value,
                        exc,
                        "disabling LCD image uploads, " if is_data_upload else "",
                    )
                    return False
                logger.exception("set_screen(lcd, %s, %r) failed", mode, value)
                self._mark_disconnected()
                return False
            except OSError as exc:
                # Catch plain OSError with EBUSY/EACCES (some environments may
                # raise OSError directly instead of pyusb's USBError).
                if getattr(exc, "errno", None) in (errno.EBUSY, errno.EACCES):
                    if is_data_upload:
                        self._state._lcd_bulk_unavailable = True
                    logger.warning(
                        "set_screen(lcd, %s, %r): USB interface unavailable "
                        "(%s); %sdevice stays connected",
                        mode,
                        value,
                        exc,
                        "disabling LCD image uploads, " if is_data_upload else "",
                    )
                    return False
                logger.exception("set_screen(lcd, %s, %r) failed", mode, value)
                self._mark_disconnected()
                return False
            except Exception:
                logger.exception("set_screen(lcd, %s, %r) failed", mode, value)
                self._mark_disconnected()
                return False
            finally:
                self._state._lcd_guard_active = False

    def _flush_hid_reports(self, where: str) -> None:
        """Drain reports still queued on the HID handle. Best-effort, never raises.

        Called after a read desync: liquidctl was waiting for a reply that got
        crowded out of its 12-report budget, so whatever *is* queued is stale and
        would make the next exchange fail the same way. Caller holds the lock.
        """
        assert self._dev is not None
        try:
            self._dev.device.clear_enqueued_reports()
        except Exception:  # pragma: no cover - flush is best-effort
            logger.debug("%s: report flush failed", where, exc_info=True)

    def _set_screen_once(self, mode: str, value: Any) -> None:
        """dev.set_screen("lcd", mode, value), retried if its handshake starves.

        Caller holds the lock. Raises whatever the driver raises once the
        retries are used up, so the callers' existing recoverable/IO error
        handling is unchanged.

        Only a read desync (_DESYNC_MARKER) is retried, and only after
        flushing the stale reports — without that flush the retry re-reads the
        same desynced queue and fails identically. Every other AssertionError
        from the driver is a real validation failure — an out-of-range
        brightness, an oversized GIF, a bad channel — and must fail immediately
        rather than be attempted three times.

        This is the control path's equivalent of what set_lcd_sensor_frame does
        for streamed frames, with one difference: a dropped frame is retried by
        the next tick anyway, whereas a dropped brightness/orientation is a
        one-shot setting that would otherwise be silently lost until the next
        apply.
        """
        assert self._dev is not None
        for attempt in range(1, _LCD_HANDSHAKE_RETRIES + 1):
            try:
                _run_with_timeout(
                    self._dev.set_screen, "lcd", mode, value, timeout=_RING_OP_TIMEOUT
                )
                return
            except AssertionError as exc:
                if (
                    _DESYNC_MARKER not in str(exc)
                    or attempt == _LCD_HANDSHAKE_RETRIES
                ):
                    raise
                self._flush_hid_reports("LCD %s" % mode)
                logger.debug(
                    "LCD %s: HID read desync (%s); flushed, retrying %d/%d",
                    mode,
                    exc,
                    attempt,
                    _LCD_HANDSHAKE_RETRIES,
                )

    def _retry_lcd_upload(self, mode: str, value: Any, watcher: _BucketFailureWatcher) -> bool:
        """Recover a failed LCD upload. Caller holds the lock and watcher.failed.

        First retries the upload as-is (cheap, no visible glitch) to ride out
        transient HID contention; if those keep failing it's bucket exhaustion,
        so clear all buckets (brief liquid screen) and retry from a clean slate.
        Returns True once an upload succeeds, False if all attempts fail.
        """
        for attempt in range(1, _LCD_PLAIN_RETRIES + 1):
            logger.debug("LCD %s: upload failed; plain retry %d/%d", mode, attempt, _LCD_PLAIN_RETRIES)
            watcher.reset()
            self._set_screen_once(mode, value)
            if not watcher.failed:
                return True
        for attempt in range(1, _LCD_CLEAR_RETRIES + 1):
            logger.info(
                "LCD %s: still failing after %d plain retries; clearing buckets (%d/%d)",
                mode,
                _LCD_PLAIN_RETRIES,
                attempt,
                _LCD_CLEAR_RETRIES,
            )
            assert self._dev is not None
            self._dev._delete_all_buckets()  # noqa: SLF001
            watcher.reset()
            self._set_screen_once(mode, value)
            if not watcher.failed:
                return True
        logger.warning("LCD %s: upload still failing after plain + clear retries", mode)
        return False

    # -------------------------------------------------------------------------
    # Disconnection / cleanup
    # -------------------------------------------------------------------------
    def _mark_disconnected(self) -> None:
        """Tear down the current driver instance and reset connection state.

        Caller must hold the lock (or be __init__). Crucially this releases the
        *real* OS handles the KrakenZ3 instance is holding before dropping the
        reference: the HID device (dev.disconnect()) AND the separate pyusb
        bulk-out interface (dev.bulk_device). Without releasing the bulk
        interface, a subsequent find_liquidctl_devices would build a fresh
        KrakenZ3 whose __init__ tries to open() the still-claimed bulk interface
        and fails (LIBUSB_ERROR_BUSY on Linux), so reconnection would fail
        permanently and leak a handle on every attempt.
        """
        dev = self._dev
        self._dev = None
        self._connected = False
        self._description = ""
        # Reset reconnect backoff state on disconnect (fresh attempt cycle)
        with self._lock:
            self._state._reconnect_attempts = 0
            self._state._last_reconnect_attempt = 0.0
            self._state._reconnect_backoff_until = 0.0
            self._state._reconnect_ceiling_hit = False
        if dev is not None:
            self._safe_release(dev)

    # -------------------------------------------------------------------------
    # Reconnect backoff / ceiling (R2 vendor parity)
    # -------------------------------------------------------------------------
    def _reconnect_allowed(self) -> bool:
        """Check if a reconnect attempt is allowed (5s gate + backoff).

        Returns True if:
        - Enough time has passed since last attempt (_RECONNECT_INTERVAL = 5s)
        - Backoff period has elapsed (exponential backoff: 1, 2, 4, 8s)
        - Ceiling not yet hit (max 4 attempts before requiring user interaction)
        """
        now = time.monotonic()
        # 5s gate: no reconnect more often than _RECONNECT_INTERVAL
        if now - self._state._last_reconnect_attempt < _RECONNECT_INTERVAL:
            return False
        # Backoff: wait until _reconnect_backoff_until
        if now < self._state._reconnect_backoff_until:
            return False
        # Ceiling: after _RECONNECT_MAX_ATTEMPTS attempts, stop and wait for user
        if self._state._reconnect_ceiling_hit:
            return False
        return True

    def _record_reconnect_attempt(self, success: bool) -> None:
        """Record a reconnect attempt and update backoff state.

        On success: reset all backoff state.
        On failure: increment attempts, schedule next backoff, hit ceiling if maxed.
        """
        with self._lock:
            now = time.monotonic()
            self._state._last_reconnect_attempt = now
            if success:
                # Reset on successful reconnect
                self._state._reconnect_attempts = 0
                self._state._reconnect_backoff_until = 0.0
                self._state._reconnect_ceiling_hit = False
            else:
                self._state._reconnect_attempts += 1
                if self._state._reconnect_attempts >= _RECONNECT_MAX_ATTEMPTS:
                    # Ceiling hit: stop re-driving, wait for user interaction
                    self._state._reconnect_ceiling_hit = True
                    self._state._reconnect_backoff_until = float('inf')
                    logger.warning(
                        "Reconnect ceiling hit (%d attempts with 1/2/4/8s backoff); "
                        "stopping auto-reconnect. Manual reconnect required.",
                        _RECONNECT_MAX_ATTEMPTS,
                    )
                else:
                    # Exponential backoff: base * 2**(attempt-1) (attempt is 1-indexed after increment)
                    backoff = _RECONNECT_BACKOFF_BASE * (2 ** (self._state._reconnect_attempts - 1))
                    self._state._reconnect_backoff_until = now + backoff
                    logger.info(
                        "Reconnect attempt %d failed; next attempt in %.1fs (backoff)",
                        self._state._reconnect_attempts,
                        backoff,
                    )

    def reconnect_ceiling_hit(self) -> bool:
        """Return True if the reconnect ceiling has been hit (requires manual reconnect)."""
        with self._lock:
            return self._state._reconnect_ceiling_hit

    def reconnect_backoff_remaining(self) -> float:
        """Return seconds until next reconnect attempt is allowed (0 if allowed now)."""
        with self._lock:
            now = time.monotonic()
            # 5s gate
            gate_remaining = max(0.0, _RECONNECT_INTERVAL - (now - self._state._last_reconnect_attempt))
            # Backoff remaining
            backoff_remaining = max(0.0, self._state._reconnect_backoff_until - now)
            return max(gate_remaining, backoff_remaining)

    def reset_reconnect_state(self) -> None:
        """Reset reconnect backoff state (called on manual reconnect request)."""
        with self._lock:
            self._state._reconnect_attempts = 0
            self._state._last_reconnect_attempt = 0.0
            self._state._reconnect_backoff_until = 0.0
            self._state._reconnect_ceiling_hit = False

    def get_reconnect_state(self) -> dict:
        """Return current reconnect state for testing/monitoring."""
        with self._lock:
            return {
                'attempts': self._state._reconnect_attempts,
                'last_attempt': self._state._last_reconnect_attempt,
                'backoff_until': self._state._reconnect_backoff_until,
                'ceiling_hit': self._state._reconnect_ceiling_hit,
                'backoff_remaining': max(0.0, self._state._reconnect_backoff_until - time.monotonic()),
            }

    @staticmethod
    def _safe_release(dev: Any) -> None:
        """Best-effort teardown of a driver instance's HID + bulk handles.

        Never raises. Releases the bulk-out interface (pyusb release() on Linux
        / WinUSB close_winusb_device() on Windows) in addition to the HID device.
        A device whose call timed out and still runs keeps its handles until that
        call has ended (N5): a thread waits for it, then releases them. The pump
        stays in quarantine (pump_held_back) from the start of the teardown until
        both handles are released; a teardown that fails keeps it there for the
        rest of the process (N5: no new connection beside one not let go).
        """
        _unreleased.add(dev)
        work = _still_running.get(dev)
        if work is not None and work.is_alive():
            logger.warning("Pump connection kept until a call on it that timed out has ended; released then")

            def release_after() -> None:
                work.join()
                KrakenRing._safe_release(dev)

            threading.Thread(target=release_after, name="pump-quarantine", daemon=True).start()
            return
        _still_running.pop(dev, None)
        released = True
        try:
            dev.disconnect()
        except Exception:
            logger.exception("Error while disconnecting device")
            released = False
        bulk = getattr(dev, "bulk_device", None)
        releaser = bulk is not None and (getattr(bulk, "release", None) or getattr(bulk, "close_winusb_device", None))
        if releaser:
            try:
                releaser()
            except Exception:
                logger.exception("Error while releasing bulk interface")
                released = False
        if released:
            _unreleased.discard(dev)
        else:
            logger.error("The pump's last connection could not be released: no new pump call until Hardware Hub "
                         "starts again")

    # Backwards-compatible alias
    _safe_disconnect = _safe_release

    # -------------------------------------------------------------------------
    # Module-level parsing helpers (mirrored from OpenKraken)
    # -------------------------------------------------------------------------
    @staticmethod
    def _parse_tuples(raw: Any) -> list[tuple[str, Any]]:
        """Coerce a liquidctl status/init list into [(lower_label, value), ...]."""
        result: list[tuple[str, Any]] = []
        if not raw:
            return result
        try:
            items = list(raw)
        except TypeError:
            logger.warning("Cannot iterate status payload %r", type(raw))
            return result
        for item in items:
            if not isinstance(item, (list, tuple)) or len(item) < 2:
                continue
            label = item[0]
            value = item[1]
            if not isinstance(label, str):
                continue
            result.append((label.lower(), value))
        return result

    @staticmethod
    def _get_str(parsed: list[tuple[str, Any]], key: str) -> Optional[str]:
        for label, value in parsed:
            if key in label:
                return str(value)
        return None

    @staticmethod
    def _get_int(parsed: list[tuple[str, Any]], key: str) -> Optional[int]:
        for label, value in parsed:
            if key in label:
                try:
                    return int(value)
                except (TypeError, ValueError):
                    return None
        return None


# ---------------------------------------------------------------------------
def check_liquidctl_primitives() -> tuple[bool, list[str]]:
    """Verify all required liquidctl primitives exist on KrakenZ3 driver.

    Returns (all_present, missing_list).
    """
    try:
        from liquidctl.driver.kraken3 import KrakenZ3
    except Exception as exc:
        logger.exception("Failed to import KrakenZ3 driver: %s", exc)
        return False, list(_DB_PRIMITIVES)

    missing = [name for name in _DB_PRIMITIVES if not hasattr(KrakenZ3, name)]
    return len(missing) == 0, missing
# ---------------------------------------------------------------------------
# Bounded-timeout runner: wraps any device op in a daemon thread so the
# Qt main thread never blocks forever when the hidraw node has been deleted
# or the driver unbound.
# ---------------------------------------------------------------------------
_RING_OP_TIMEOUT = 2.0  # seconds; generous enough for a full set_screen cycle
# Calls that timed out and still run, by the driver instance whose handles they use (N5).
# Such a device is in quarantine: no new call on it, no release of its handles and no new
# connection beside it, until its call has really ended; then _safe_release lets it go.
_still_running: dict = {}
# Driver instances whose teardown has begun and has not been confirmed (_safe_release): the pump
# stays in quarantine until both their handles are released, for good if that fails (N5).
_unreleased: set = set()


def pump_held_back() -> bool:
    """Is the pump in quarantine: has a call on the app's connection to it timed out and not ended
    yet (_still_running), or is a connection's teardown not confirmed (_unreleased)? Then nothing
    may open a connection beside it, the native liquidctl paths of kraken_lighting included (N5)."""
    return bool(_unreleased) or any(work.is_alive() for work in list(_still_running.values()))


def _run_with_timeout(
    func: Callable[..., Any],
    *args: Any,
    timeout: float = _RING_OP_TIMEOUT,
) -> Any:
    """Run *func* in a daemon thread with a bounded timeout.

    Returns ``func``'s result if it completes within *timeout* seconds.
    If the thread is still alive after *timeout*, logs a warning, raises
    ``TimeoutError`` so the caller can mark disconnected and reconnect; the
    device stays in quarantine (``_still_running``) until the thread has ended.
    """
    owner = getattr(func, "__self__", None)  # the driver instance, for its bound methods
    earlier = _still_running.get(owner)
    if earlier is not None and earlier.is_alive():
        raise TimeoutError("An earlier call on this device timed out and has not ended") from None
    result: list[Any] = []

    def _worker() -> None:
        try:
            result.append(func(*args))
        except Exception as exc:  # pragma: no cover - defensive
            result.append(exc)  # type: ignore[attr-in]

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()
    thread.join(timeout=timeout)

    if thread.is_alive():
        if owner is not None:
            _still_running[owner] = thread
        logger.warning(
            "Ring operation timed out after %.1fs; device may be disconnected",
            timeout,
        )
        raise TimeoutError(
            f"Ring operation did not complete within {timeout}s"
        ) from None

    if isinstance(result[0], Exception):
        raise result[0]  # type: ignore[arg-type]

    return result[0]
