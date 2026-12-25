# SPDX-License-Identifier: GPL-3.0-or-later
"""LCD picture stream for the Kraken Elite 2023 (USB 1e71:300c).

The pump uses no LCD buckets on this path. It takes a fixed 26-write HID init once, then one full
640x640 frame every 1.0 s, changed or not. This module sends exactly that on the LCD path, from one
thread that owns both USB interfaces for the connection: HID interface 1 through the KrakenRing's
hidraw handle, bulk interface 0 through its pyusb handle. Cooling stays with the kernel hwmon driver;
this module never writes 72 01 / 72 02.

`python -m hardware_hub.kraken_cam_stream --emit IMAGE.png` runs the real init and frame code against
a stand-in pump and prints every write, one per line, for a byte-for-byte comparison with a recording
of the pump's USB traffic.
"""
from __future__ import annotations

import errno
import logging
import math
import struct
import sys
import threading
import time
from typing import Any, Callable, Optional

try:  # liquidctl (pinned 1.16.0) raises this from HidapiDevice.read when no report arrives in time
    from liquidctl.error import Timeout as _ReadTimeout
except Exception:  # pragma: no cover - liquidctl missing; keeps --emit importable
    class _ReadTimeout(Exception):
        pass

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Wire format
# ---------------------------------------------------------------------------
LCD_W = LCD_H = 640
FRAME_BYTES = LCD_W * LCD_H * 3            # 1,228,800: B,G,R per pixel, no padding, no alpha
REPORT_LEN = 64
BULK_EP = 0x02
BULK_MAGIC = bytes.fromhex("12fa01e8abcdef9876543210")
FMT_CAM = 0x09                             # frame-format byte in 36 01 and in the bulk header
CAM_BRIGHTNESS = 80                        # CAM's own setting; the init sends it byte-exact
CAM_ORIENTATION = 3                        # CAM pairs this with the 90-degree CCW pre-rotation
STATUS_OK = 0x01
GENERIC_ACK = b"\xff\x01"                  # echoes the acknowledged command at bytes 14-15


def report(*b: int) -> bytes:
    """64-byte zero-padded HID OUT report; byte 0 is the command (report id)."""
    if len(b) > REPORT_LEN:
        raise ValueError("report longer than %d bytes" % REPORT_LEN)
    return bytes(b) + bytes(REPORT_LEN - len(b))


def brightness_report(value: int) -> bytes:
    """CAM's set-brightness write: 30 02 01 <value> 00 00 00 00 1e."""
    return report(0x30, 0x02, 0x01, value, 0, 0, 0, 0, 0x1E)


def init_sequence(brightness: int = CAM_BRIGHTNESS, orientation: int = CAM_ORIENTATION):
    """CAM's 26 HID writes from start to the first frame, each with the reply prefix it waits for."""
    seq = [
        (report(0x10, 0x02), b"\x11\x02"),                    # device/firmware info
        (report(0x70, 0x02, 0x01, 0xB8, 0x0B), GENERIC_ACK),  # status-report setup
        (report(0x74, 0x01), b"\x75\x01"),                    # status
        (report(0x36, 0x04), b"\x37\x04"),                    # unknown query
        (report(0x30, 0x01), b"\x31\x01"),                    # LCD info
        (report(0x36, 0x03), b"\x37\x03"),                    # unknown; status 01
        (report(0x30, 0x02, 0, 0, 0, 0, 0, 0, 0x1E), GENERIC_ACK),
        (report(0x38, 0x01, 0x02), b"\x39\x01"),              # display mode 2
    ]
    seq += [(report(0x32, 0x02, i), b"\x33\x02") for i in range(16)]  # delete buckets 0..15
    seq += [
        (brightness_report(brightness), GENERIC_ACK),
        (report(0x30, 0x02, 0, 0, 0, 0, 0x01, orientation, 0x1E), GENERIC_ACK),
    ]
    return seq


FRAME_START = (report(0x36, 0x01, 0x00, 0x01, FMT_CAM), b"\x37\x01")
FRAME_END = (report(0x36, 0x02), b"\x37\x02")
# Replies whose status byte [14] must be 01.
_STATUS_CHECKED = (b"\x37\x03", b"\x39\x01", b"\x33\x02", b"\x37\x01", b"\x37\x02")


def bulk_header(nbytes: int = FRAME_BYTES, fmt: int = FMT_CAM) -> bytes:
    """20-byte bulk header: magic, format byte, 3 zero bytes, little-endian payload length."""
    return BULK_MAGIC + bytes([fmt, 0, 0, 0]) + struct.pack("<I", nbytes)


def encode_frame(img, rotate_deg: int = 0) -> bytes:
    """Image as the user should see it -> CAM wire bytes (rotate 90 CCW, then B,G,R per pixel).

    rotate_deg is the app's display rotation setting. 0 (CAM's default, and the developer's setting) is
    CAM-exact. ponytail: other values rotate the picture clockwise in software and keep CAM's panel
    orientation 3; that direction is unverified on glass (CAM's mapping for them is Unknown).
    """
    from PIL import Image

    im = img.convert("RGB")
    if im.size != (LCD_W, LCD_H):
        im = im.resize((LCD_W, LCD_H))
    if rotate_deg:
        im = im.rotate(-rotate_deg)
    out = im.transpose(Image.Transpose.ROTATE_90).tobytes("raw", "BGR")
    assert len(out) == FRAME_BYTES
    return out


class StreamError(Exception):
    """A refused or missing acknowledgement; the stream stops and re-inits on the next submit."""


class _Cancelled(Exception):
    """stop() arrived during the init; the run ends quietly (no hold-off, no warning)."""


def _device_gone(exc: BaseException) -> bool:
    """True for I/O errors that mean the USB device itself is gone or unusable."""
    if getattr(exc, "errno", None) in (errno.ENODEV, errno.EIO, errno.ESHUTDOWN, errno.ENOENT):
        return True
    # liquidctl's HidapiDevice.write raises a bare OSError when the hidraw write fails.
    return isinstance(exc, OSError) and "Could not write to device" in str(exc)


def _hex(rep: bytes) -> str:
    return rep.rstrip(b"\0").hex(" ")


# ---------------------------------------------------------------------------
# The streamer
# ---------------------------------------------------------------------------
class CamStream:
    """Owns the 0x300C LCD while sensor frames stream: CAM's init once, then one frame per second.

    submit() is called from the Qt side with each freshly rendered PNG; it only swaps the frame
    bytes and (re)starts the thread. The thread re-sends the latest frame every RESEND_S whether or
    not it changed, as CAM does. Any failure stops the thread; the next submit after the hold-off
    runs the full init again. The hold-off starts at RESTART_HOLDOFF_S and doubles with every failed
    run in a row up to RESTART_HOLDOFF_MAX_S, so retries never stop but a pump that needs quiet time
    gets it; a run that streams 10 frames resets it.
    """

    RESEND_S = 1.0           # a full frame every 1.0 s, changed or not; the
    #                          trial setting nzxt_display.lcd_stream_interval_ms overrides it per stream
    SETTLE_S = 1.0           # quiet time before the init (see _settle)
    ACK_TIMEOUT_S = 1.0      # per reply; they come in 1-35 ms
    # 37 02 of the first frame after an init: a start soon after the previous stream stopped got it
    # after 1.18-1.22 s, status 01 (measured). 3.0 s is 2.5x that, and a stop during this wait
    # still ends inside STOP_TIMEOUT_S (frame start + 74 ms bulk + 3.0 s).
    FIRST_ACK_TIMEOUT_S = 3.0
    BULK_TIMEOUT_MS = 2000   # the 1,228,800-byte write takes about 74 ms; at least 1 s
    MAX_FRAME_FAILS = 3      # consecutive refused frames before stopping for a full re-init
    RESTART_HOLDOFF_S = 5.0  # after an abnormal stop, wait this long before the next start...
    RESTART_HOLDOFF_MAX_S = 300.0  # ...doubling per failed run in a row up to this (a start after
    #                                3.6 min of LCD quiet was fast; retries never end)
    STOP_TIMEOUT_S = 5.0     # stop() waits this long for the thread to end, then reports failure
    SUMMARY_EVERY = 60       # frames between INFO summaries (about one a minute)

    def __init__(self, ring: Any, *, brightness: Optional[int] = None, rotate_deg: int = 0,
                 interval_s: Optional[float] = None, on_frame: Optional[Callable[[], None]] = None,
                 trace: Optional[Callable[[str], None]] = None) -> None:
        self.ring = ring
        self._trace = trace or (lambda line: log.debug("%s", line))
        self._lock = threading.Lock()
        self._frame: Optional[bytes] = None
        self._want_brightness = brightness       # app setting; None = leave CAM's 80
        self._pump_brightness: Optional[int] = None
        self._rotate = rotate_deg
        if interval_s:                           # trial setting; unset keeps CAM's proven 1.0 s
            self.RESEND_S = float(interval_s)
            self.SUMMARY_EVERY = max(1, round(60 / self.RESEND_S))  # still about one summary a minute
        # Called from the stream thread after every frame attempt, so the app can hand over a fresh
        # picture for the next one: one clock (this thread's) for sending and for drawing.
        self.on_frame = on_frame
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._hold_until = 0.0
        self._holdoff: Optional[float] = None    # next restart hold-off; None = RESTART_HOLDOFF_S
        self.last_ok = False
        self.frames_ok = 0
        self.frames_failed = 0
        self.frames_new = 0                      # sent frames that carried a newly submitted picture
        self._end_ack_s = 0.0                    # how long the last frame's 37 02 took (for the summary)

    # ----------------------------------------------------------------- public API
    @property
    def active(self) -> bool:
        """True while the stream thread runs (settling, initialising or streaming)."""
        t = self._thread
        return t is not None and t.is_alive()

    def submit(self, image_path: str) -> bool:
        """Make this image the picture on the glass; start the stream if it is not running.

        Returns True only if the stream's latest frame was acknowledged 01/01 with its full length.
        """
        from PIL import Image

        with Image.open(image_path) as img:  # read now: the renderer rewrites this file in place
            data = encode_frame(img, self._rotate)
        with self._lock:
            self._frame = data
            if not self.active and time.monotonic() >= self._hold_until:
                self._stop.clear()
                self._thread = threading.Thread(target=self._run, name="kraken-cam-stream", daemon=True)
                self._thread.start()
        return self.last_ok

    def set_brightness(self, value: int) -> None:
        """Queue the app's brightness; sent in CAM's 30 02 format between frames."""
        self._want_brightness = max(0, min(100, int(value)))

    def set_rotation(self, deg: int) -> None:
        """App display rotation (0/90/180/270); applies from the next submitted frame."""
        self._rotate = int(deg) if int(deg) in (0, 90, 180, 270) else 0

    def stop(self, *, release_bulk: bool = False, timeout: Optional[float] = None) -> bool:
        """Stop streaming and wait for the thread to end. True once it has ended.

        release_bulk frees interface 0 for another LCD writer (liquidctl CLI), also after an error
        stop, but only once the thread has ended: never while its USB I/O may still be in flight.
        If the thread does not end within `timeout` (a stuck USB call), log an error and return
        False without releasing anything; the caller must not hand the LCD to another owner.
        """
        self._stop.set()
        wait = self.STOP_TIMEOUT_S if timeout is None else timeout
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(wait)
            if t.is_alive():
                log.error("CAM stream: thread still busy %.1f s after stop; LCD not handed over", wait)
                return False
        self.last_ok = False
        if release_bulk:
            bulk = getattr(getattr(self.ring, "_dev", None), "bulk_device", None)
            try:
                if bulk is not None:
                    bulk.release()  # pyusb release_interface: a no-op if never claimed
            except Exception:
                log.debug("CAM stream: bulk release failed (ignored)", exc_info=True)
        return True

    # ----------------------------------------------------------------- thread body
    def _run(self) -> None:
        ring = self.ring
        try:
            self._settle()
            if self._stop.is_set():
                return
            with ring._lock:
                dev = ring._dev
                if dev is None or not ring.is_connected or getattr(dev, "bulk_device", None) is None:
                    raise StreamError("Kraken not connected or bulk interface missing")
                t0 = time.monotonic()
                self._init(dev)
            log.info("CAM stream: init ok, %d writes acked in %.0f ms (brightness %d, orientation %d), "
                     "frame interval %.3f s",
                     len(init_sequence()), (time.monotonic() - t0) * 1000, CAM_BRIGHTNESS, CAM_ORIENTATION,
                     self.RESEND_S)
            self._stream(dev)
        except _Cancelled:
            log.info("CAM stream: init cancelled by stop")
        except Exception as exc:  # every failure ends this run; the next submit re-inits
            hold = self._holdoff or self.RESTART_HOLDOFF_S
            self._holdoff = min(hold * 2, self.RESTART_HOLDOFF_MAX_S)
            self._hold_until = time.monotonic() + hold
            log.warning("CAM stream stopped: %s: %s (retry after %.0f s)", type(exc).__name__, exc, hold)
            if _device_gone(exc):
                log.warning("CAM stream: USB device unusable; dropping the connection for reconnect")
                ring.disconnect()
        finally:
            self.last_ok = False

    def _settle(self) -> None:
        """Quiet gap, then start on a wall-clock second boundary.

        The gap lets replies to earlier traffic (liquidctl's initialize, display-base CLI runs)
        drain before the init reads its acks. Starting right after a whole second keeps the init in
        a second of its own in a recording of the traffic (1 s resolution), with nothing earlier in
        it. Costs at most SETTLE_S + 1 s once per stream start.
        """
        if self.SETTLE_S <= 0:
            return
        target = math.ceil(time.time() + self.SETTLE_S)
        self._stop.wait(max(0.0, target - time.time()))

    def _stream(self, dev: Any) -> None:
        """Re-send the latest frame every RESEND_S until stopped; stop after repeated refusals.

        stop() takes effect between frames: a started frame is finished (every step has its own USB
        timeout), so the pump never sees half a transfer.
        """
        ring = self.ring
        fails = 0
        accepted = 0  # frames accepted in this run; until the first, its 37 02 gets FIRST_ACK_TIMEOUT_S
        next_t = time.monotonic()
        last_start = None
        max_gap = max_ack = 0.0
        sent = None   # the picture last accepted, to count how many sent frames were new ones
        while not self._stop.is_set():
            with ring._lock:
                if ring._dev is not dev:
                    log.info("CAM stream: device handle changed; stopping")
                    return
                start = time.monotonic()
                data = self._frame
                ok = self._send_frame(dev, data, first=accepted == 0)
                if ok and self._want_brightness is not None and self._want_brightness != self._pump_brightness:
                    self._send_brightness(dev, self._want_brightness)
            if last_start is not None:
                max_gap = max(max_gap, start - last_start)
            last_start = start
            max_ack = max(max_ack, self._end_ack_s)
            self.last_ok = ok
            if ok:
                fails = 0
                accepted += 1
                if accepted == 10:  # streaming for real (not one late frame and out): back to the base hold-off
                    self._holdoff = None
                self.frames_ok += 1
                self.frames_new += data is not sent
                sent = data
                if self.frames_ok == 1 or self.frames_ok % self.SUMMARY_EVERY == 0:
                    log.info("CAM stream: %d frames ok, %d failed, max start-to-start %.3f s, "
                             "%d new pictures, max frame-end ack %.3f s",
                             self.frames_ok, self.frames_failed, max_gap, self.frames_new, max_ack)
                    max_gap = max_ack = 0.0
            else:
                fails += 1
                self.frames_failed += 1
                if fails >= self.MAX_FRAME_FAILS:
                    raise StreamError("%d frames refused in a row" % fails)
            if self.on_frame is not None:
                try:
                    self.on_frame()
                except Exception:  # the app's hook must never end the stream
                    log.debug("CAM stream: on_frame hook failed (ignored)", exc_info=True)
            next_t += self.RESEND_S
            delay = next_t - time.monotonic()
            if delay < -self.RESEND_S:  # fell behind (slow USB): resume the cadence, no catch-up burst
                next_t, delay = time.monotonic(), 0.0
            self._stop.wait(max(0.0, delay))

    # ----------------------------------------------------------------- protocol steps
    def _xfer(self, dev: Any, rep: bytes, want: bytes, *, init: bool = False,
              timeout: Optional[float] = None) -> list:
        """Write one report; return the first reply starting with `want`, skipping all others.

        Waits `timeout` s (default ACK_TIMEOUT_S); a reply inside it counts whatever its delay.
        Skipped: the pump's unrequested 75 02 status (about 1/s) and replies to other host writers
        (a generic ff 01 ack counts only if it echoes this command at bytes 14-15).
        """
        self._trace("HID OUT %s   then read until %s%s" % (_hex(rep), "reply starts " if init else "",
                                                          want.hex(" ")))
        dev.device.write(list(rep))
        limit = self.ACK_TIMEOUT_S if timeout is None else timeout
        deadline = time.monotonic() + limit
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise StreamError("no %s reply to %s within %.1f s" % (want.hex(" "), rep[:2].hex(" "), limit))
            try:
                msg = dev.device.read(REPORT_LEN, timeout=max(1, int(left * 1000)))
            except _ReadTimeout:
                continue  # the deadline check above ends the wait
            if len(msg) < 16 or bytes(msg[:2]) != want:
                continue
            if want == GENERIC_ACK and bytes(msg[14:16]) != rep[:2]:
                continue
            return msg

    def _init(self, dev: Any) -> None:
        """CAM's 26-write init, byte-exact (brightness 80, orientation 3), every ack checked.

        stop() cancels it between writes (each write+reply is bounded by its own timeouts), so a
        stop during the init never waits for the remaining writes.
        """
        dev.device.clear_enqueued_reports()
        self._pump_brightness = None
        for rep, want in init_sequence():
            if self._stop.is_set():
                raise _Cancelled()
            msg = self._xfer(dev, rep, want, init=True)
            if want in _STATUS_CHECKED and msg[14] != STATUS_OK:
                raise StreamError("init write %s refused: status %02x" % (_hex(rep[:3]), msg[14]))
        self._pump_brightness = CAM_BRIGHTNESS

    def _send_frame(self, dev: Any, data: bytes, first: bool = False) -> bool:
        """36 01 00 01 09 -> 37 01, 20-byte header, ONE 1,228,800-byte write, 36 02 -> 37 02.

        first: no frame accepted since the init yet, so the 37 02 may take FIRST_ACK_TIMEOUT_S.
        """
        start = self._xfer(dev, *FRAME_START)[14]
        if start != STATUS_OK:
            log.warning("CAM frame refused: 37 01 status %02x", start)
            return False
        header = bulk_header(len(data))
        self._trace("BULK EP 0x02: %s  (20 bytes)" % header.hex(" "))
        hn = dev.bulk_device.write(BULK_EP, header, timeout=self.BULK_TIMEOUT_MS)
        self._trace("BULK EP 0x02: %d bytes, first 24: %s" % (len(data), data[:24].hex(" ")))
        n = dev.bulk_device.write(BULK_EP, data, timeout=self.BULK_TIMEOUT_MS)
        t = time.monotonic()
        # always close the transfer, even after a short write
        end = self._xfer(dev, *FRAME_END, timeout=self.FIRST_ACK_TIMEOUT_S if first else None)[14]
        self._end_ack_s = time.monotonic() - t
        if first:
            log.info("CAM stream: first frame-end ack after %.3f s, status %02x", self._end_ack_s, end)
        ok = start == STATUS_OK and hn == len(header) and n == FRAME_BYTES and end == STATUS_OK
        (log.debug if ok else log.warning)("CAM frame %s: 37 01=%02x header=%d written=%d 37 02=%02x",
                                           "ok" if ok else "FAILED", start, hn, n, end)
        return ok

    def _send_brightness(self, dev: Any, value: int) -> None:
        """App brightness in CAM's format, between frames (CAM did the same 1.1 s after its first)."""
        self._xfer(dev, brightness_report(value), GENERIC_ACK, init=True)
        self._pump_brightness = value
        log.info("CAM stream: brightness %d acked", value)


# ---------------------------------------------------------------------------
# --emit: the real init/frame code against a stand-in pump (hand-off check)
# ---------------------------------------------------------------------------
class EchoPump:
    """Stand-in for the KrakenZ3 handles: acks every write the way the pump does (status 01).

    Records every write (`hid_out`, `bulk_out`). Used by --emit and by the tests.
    """

    def __init__(self, status: int = STATUS_OK) -> None:
        self.status = status
        self.hid_out: list = []
        self.bulk_out: list = []
        self.queue: list = []
        self.device = self          # liquidctl HidapiDevice surface: write/read/clear_enqueued_reports
        self.bulk_device = _EchoBulk(self)

    def reply_for(self, rep: bytes) -> bytes:
        if rep[:2] in (b"\x30\x02", b"\x70\x02"):
            return GENERIC_ACK + bytes(12) + rep[:2]
        return bytes([rep[0] + 1, rep[1]]) + bytes(12) + bytes([self.status])

    def clear_enqueued_reports(self) -> None:
        self.queue.clear()

    def write(self, data) -> int:
        rep = bytes(data)
        self.hid_out.append(rep)
        self.queue.append(list(self.reply_for(rep).ljust(REPORT_LEN, b"\0")))
        return len(rep)

    def read(self, length, *, timeout=None) -> list:
        if not self.queue:
            raise _ReadTimeout()
        return self.queue.pop(0)


class _EchoBulk:
    def __init__(self, pump: EchoPump) -> None:
        self.pump = pump

    def write(self, endpoint, data, *, timeout=None) -> int:
        self.pump.bulk_out.append((endpoint, bytes(data)))
        return len(data)

    def release(self) -> None:
        pass


def emit(image_path: str) -> None:
    """Print the writes the stream code makes for init + one frame, one per line."""
    from PIL import Image

    stream = CamStream(ring=None, trace=print)
    pump = EchoPump()
    stream._init(pump)
    with Image.open(image_path) as img:
        data = encode_frame(img)
    print("-- per frame, about once per second:")
    if not stream._send_frame(pump, data):
        raise SystemExit("stand-in pump refused the frame")


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--emit":
        emit(sys.argv[2])
    else:
        print("usage: python -m hardware_hub.kraken_cam_stream --emit IMAGE.png")
        sys.exit(2)
