# SPDX-License-Identifier: GPL-3.0-or-later
"""Integration layer for Kraken Ring LCD subsystem.

This module provides a bridge between the new persistent-driver kraken_ring
module and the existing hardware-hub codebase. It maintains compatibility with
the existing liquidctl CLI paths for cooling/lighting/static-GIF/liquid while
using the bucket-ring uploader for sensor frames.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Optional

from .kraken_ring import KrakenRing, check_liquidctl_primitives
from .kraken_cam_stream import CamStream

log = logging.getLogger(__name__)

# Global singleton instance
_ring_instance: Optional[KrakenRing] = None
_ring_lock = threading.Lock()


def get_kraken_ring() -> KrakenRing:
    """Get or create the global KrakenRing instance."""
    global _ring_instance
    with _ring_lock:
        if _ring_instance is None:
            _ring_instance = KrakenRing()
        return _ring_instance


def initialize_kraken_ring() -> bool:
    """Connect and initialize the KrakenRing with reconnect backoff.

    Returns True on success, False if reconnect is not allowed (backoff/ceiling), or the pump's
    firmware is not the one the display was proven on (F10: then nothing is opened).
    """
    from .kraken_lighting import lcd_refusal
    if lcd_refusal():
        return False
    ring = get_kraken_ring()
    if ring.is_connected:
        return True

    # Physical reconnection (USB re-enumeration) gets a fresh reconnect state.
    # This prevents a previous ceiling hit from blocking a legitimate new connection.
    if not ring.is_connected:
        ring.reset_reconnect_state()

    # Check reconnect backoff/ceiling before attempting
    if not ring._reconnect_allowed():
        remaining = ring.reconnect_backoff_remaining()
        if ring.reconnect_ceiling_hit():
            log.warning(
                "KrakenRing: reconnect ceiling hit (max attempts reached); "
                "auto-reconnect disabled. Manual reconnect required. "
                "Call reset_reconnect_state() to retry."
            )
        else:
            log.debug(
                "KrakenRing: reconnect backoff active; next attempt in %.1fs",
                remaining,
            )
        return False

    log.debug("KrakenRing: attempting reconnect...")
    if not ring.connect():
        log.warning("KrakenRing: failed to connect to device")
        ring._record_reconnect_attempt(False)
        return False
    if not ring.initialize():
        log.warning("KrakenRing: failed to initialize device")
        ring.disconnect()
        ring._record_reconnect_attempt(False)
        return False

    # Readback verification: verify brightness, orientation, and fan RPM after initialize
    status = ring.get_status()
    if status:
        brightness = status.get('brightness') or status.get('lcd brightness') or status.get('screen brightness')
        orientation = status.get('orientation') or status.get('lcd orientation') or status.get('screen orientation')
        fan_rpm = status.get('fan speed') or status.get('pump speed') or status.get('fan rpm')
        log.info(
            "KrakenRing readback: brightness=%s orientation=%s fan_rpm=%s",
            brightness, orientation, fan_rpm
        )

    # Success - reset backoff state
    ring._record_reconnect_attempt(True)
    log.info("KrakenRing: connected and initialized")
    return True


def shutdown_kraken_ring() -> bool:
    """Stop the CAM stream, then disconnect the KrakenRing. False if the stream would not stop.

    Bounded by the stream's stop timeout: a stream thread stuck in a USB call may hold the ring lock
    for good, so then the disconnect is skipped (with an error) rather than hanging the app's exit;
    the OS frees the handles when the process exits.
    """
    global _ring_instance
    stream = _cam_stream
    if stream is not None and not stream.stop():
        log.error("KrakenRing: CAM stream did not stop; skipping disconnect so shutdown stays bounded")
        return False
    with _ring_lock:
        if _ring_instance is not None:
            _ring_instance.disconnect()
            _ring_instance = None
    return True


def set_lcd_sensor_frame_ring(image_path: str) -> bool:
    """Upload a sensor frame via the bucket-ring uploader.

    This replaces the 2s static-push full-frame path for sensor mode.
    Returns True only when a new frame reached the panel.
    """
    ring = get_kraken_ring()
    if not ring.is_connected:
        if not initialize_kraken_ring():
            return False
    return ring.set_lcd_sensor_frame(image_path)


def set_lcd_sensor_frame(image_path: str) -> bool:
    """Unified sensor frame upload - automatically selects the 0x300C CAM stream or bucket-ring.

    Detects device type and firmware version to choose the correct upload path.
    """
    ring = get_kraken_ring()
    if not ring.is_connected:
        if not initialize_kraken_ring():
            return False
    # Kraken 2023 Elite (0x300C): the picture stream (its init once, then the full frame every 1.0 s).
    # It replaces the liquidctl CLI bucket upload, which delivered no bulk writes to this pump.
    if ring.is_fw2_device:
        return get_cam_stream().submit(image_path)
    else:
        return ring.set_lcd_sensor_frame(image_path)


# ---------------------------------------------------------------------------
# 0x300C CAM-exact stream: one per KrakenRing. While it runs it owns the LCD, so the liquidctl CLI
# LCD writers in kraken_lighting route brightness/rotation to it or stop it first.
# ---------------------------------------------------------------------------
_cam_stream: Optional[CamStream] = None
_on_cam_frame: Optional[Any] = None  # the display tab's "frame sent, draw the next one" callback

# Frame interval the trial setting may ask for. 1000 ms is CAM's own and the only proven one; nothing
# slower is allowed (CAM never waits longer), and 100 ms is already faster than the bulk write allows.
STREAM_INTERVAL_MS = (100, 1000)


def set_cam_frame_hook(callback: Any) -> None:
    """Register the callback the CAM stream thread calls after every frame (None to clear)."""
    global _on_cam_frame
    _on_cam_frame = callback


def _cam_frame_sent() -> None:
    hook = _on_cam_frame
    if hook is not None:
        hook()


def _display_base_from_config() -> dict:
    """Applied brightness/rotation/frame interval from config (validated as kraken_apply_display_base does)."""
    try:
        from .config import load
        nzxt = load().get("nzxt_display", {})
    except Exception:
        log.warning("CAM stream: config unreadable; using CAM defaults", exc_info=True)
        return {}
    brightness, orientation = nzxt.get("brightness", 80), nzxt.get("orientation", 0)
    interval = nzxt.get("lcd_stream_interval_ms", 1000)
    out = {}
    if type(brightness) is int and 0 <= brightness <= 100:
        out["brightness"] = brightness
    if type(orientation) is int and orientation in (0, 90, 180, 270):
        out["rotate_deg"] = orientation
    if type(interval) is int and STREAM_INTERVAL_MS[0] <= interval <= STREAM_INTERVAL_MS[1]:
        out["interval_s"] = interval / 1000.0
    elif interval != 1000:
        log.warning("CAM stream: lcd_stream_interval_ms %r is not %d..%d; using 1000",
                    interval, *STREAM_INTERVAL_MS)
    return out


def get_cam_stream() -> CamStream:
    """The CAM stream bound to the current KrakenRing (created on first use)."""
    global _cam_stream
    ring = get_kraken_ring()
    with _ring_lock:
        if _cam_stream is None or _cam_stream.ring is not ring:
            _cam_stream = CamStream(ring, on_frame=_cam_frame_sent, **_display_base_from_config())
        return _cam_stream


def cam_stream_active() -> Optional[CamStream]:
    """The running CAM stream, or None. Never creates one."""
    stream = _cam_stream
    return stream if stream is not None and stream.active else None


def stop_cam_stream() -> bool:
    """Hand the LCD to another mode: stop the CAM stream and free bulk interface 0.

    Also after an error stop (the ring keeps interface 0 claimed after the stream's first bulk
    write), and only once the stream thread has ended. False = it did not end in time; the caller
    must not start another LCD writer beside it.
    """
    stream = _cam_stream
    if stream is None:
        return True
    if stream.active:
        log.info("CAM stream: stopping (another LCD mode takes over)")
    return stream.stop(release_bulk=True)


def request_lcd_reinit() -> None:
    """Request LCD re-initialization (for self-heal)."""
    ring = get_kraken_ring()
    if ring.is_connected:
        ring.request_lcd_reinit()


def is_lcd_bulk_unavailable() -> bool:
    """Check if LCD bulk interface is latched off (EBUSY/EACCES)."""
    ring = get_kraken_ring()
    return ring.lcd_bulk_unavailable


def set_lighting_repaint_hook(callback: Any) -> None:
    """Register a callback to repaint lighting after a sensor push."""
    ring = get_kraken_ring()
    ring.set_lighting_repaint_hook(callback)


def get_reconnect_state() -> dict:
    """Return current reconnect backoff state for testing."""
    ring = get_kraken_ring()
    return ring.get_reconnect_state()


def reset_reconnect_state() -> None:
    """Reset reconnect backoff state (for manual reconnect request)."""
    ring = get_kraken_ring()
    ring.reset_reconnect_state()


def reconnect_ceiling_hit() -> bool:
    """Return True if the reconnect ceiling has been hit."""
    ring = get_kraken_ring()
    return ring.reconnect_ceiling_hit()


def get_kraken_status() -> dict:
    """Read back current Kraken device status (brightness, orientation, fan speed).

    Returns a dict with keys like 'brightness', 'orientation', 'fan_rpm'.
    Empty dict if not connected or on failure.
    """
    ring = get_kraken_ring()
    if not ring.is_connected:
        return {}
    return ring.get_status()


# ---------------------------------------------------------------------------
# Compatibility shims for existing liquidctl CLI paths
# These keep cooling/lighting/static-GIF/liquid working via existing code
# ---------------------------------------------------------------------------

def kraken_set_screen_compat(mode: str, value=None, *, reset=False) -> bool:
    """Compatibility wrapper for kraken_set_screen.

    For sensor frames, this should NOT be used - use set_lcd_sensor_frame_ring instead.
    For static/gif/liquid/brightness/orientation, this falls back to the existing
    liquidctl CLI implementation (kraken_lighting.kraken_set_screen).
    """
    # Sensor frames should use the ring uploader, not this compat path
    if mode == "sensor":
        log.warning("kraken_set_screen_compat: sensor mode should use ring uploader")
        return False

    # Delegate to existing liquidctl CLI implementation
    from .kraken_lighting import kraken_set_screen
    return kraken_set_screen(mode, value, reset=reset)


def kraken_reset_lcd_buckets_compat(mode=None, value=None, *, reason='LCD cold-sync') -> bool:
    """Compatibility wrapper for kraken_reset_lcd_buckets.

    The ring uploader handles bucket management internally. This is kept for
    compatibility with existing code paths that may call it.
    """
    from .kraken_lighting import kraken_reset_lcd_buckets
    return kraken_reset_lcd_buckets(mode, value, reason=reason)


def verify_liquidctl_primitives() -> tuple[bool, list[str]]:
    """C1 gate: verify all required liquidctl primitives exist on KrakenZ3 driver."""
    return check_liquidctl_primitives()