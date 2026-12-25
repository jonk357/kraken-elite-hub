# SPDX-License-Identifier: GPL-3.0-or-later
"""The 0x300C pump's LCD picture stream: bytes, order and failure handling, against a stand-in pump.
Four tests also compare the bytes with a separate reference model of the pump's traffic, which is not
part of this repository: they run when HARDWARE_HUB_LCD_REFERENCE names its file, and are skipped
otherwise."""
import errno
import importlib.util
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from PIL import Image, ImageDraw
import pytest

from hardware_hub import kraken_cam_stream as cs
from hardware_hub import kraken_lighting as lighting
from hardware_hub import kraken_ring_integration as integ

ROOT = Path(__file__).resolve().parents[1]
REF_PATH = os.environ.get("HARDWARE_HUB_LCD_REFERENCE", "")
ref = None
if REF_PATH and Path(REF_PATH).is_file():
    _spec = importlib.util.spec_from_file_location("lcd_reference", REF_PATH)
    ref = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(ref)
needs_ref = pytest.mark.skipif(ref is None, reason="no reference model (HARDWARE_HUB_LCD_REFERENCE)")


def _image(path):
    """Bright, asymmetric 640x640 test picture (any rotation/channel mistake changes its bytes)."""
    im = Image.new("RGB", (640, 640), (255, 255, 255))
    d = ImageDraw.Draw(im)
    d.rectangle([0, 0, 319, 319], fill=(255, 0, 0))
    d.rectangle([320, 0, 639, 319], fill=(0, 255, 0))
    d.rectangle([0, 320, 319, 639], fill=(0, 0, 255))
    im.save(path)
    return str(path)


def _stream(pump, **kw):
    ring = SimpleNamespace(_lock=threading.RLock(), _dev=pump, is_connected=True, disconnect=MagicMock())
    s = cs.CamStream(ring, **kw)
    s.SETTLE_S, s.RESEND_S, s.RESTART_HOLDOFF_S = 0, 0.01, 60
    return s


def _until(cond, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.005)
    return False


@needs_ref
def test_emit_matches_reference_byte_for_byte(tmp_path):
    png = _image(tmp_path / "frame.png")
    mine = subprocess.run([sys.executable, "-m", "hardware_hub.kraken_cam_stream", "--emit", png],
                          capture_output=True, check=True, cwd=ROOT, env={"PYTHONPATH": str(ROOT / "app")}).stdout
    theirs = subprocess.run([sys.executable, str(REF_PATH), "--emit", png],
                            capture_output=True, check=True).stdout
    assert mine == theirs and mine.count(b"\n") == 31


@needs_ref
def test_stream_sends_reference_bytes_and_resends(tmp_path):
    png = _image(tmp_path / "frame.png")
    pump = cs.EchoPump()
    s = _stream(pump)
    with s.ring._lock:  # hold the thread before its init: nothing has been acknowledged yet
        assert s.submit(png) is False  # never claims success before an ack
    assert _until(lambda: len(pump.bulk_out) >= 6)  # three frames from ONE submit: 1 s re-send model
    assert s.submit(png) is True  # while frames are acked 01/01, a submit reports success
    s.stop()
    frames = len(pump.bulk_out) // 2
    init = [c for c, _ in ref.init_sequence()]
    assert pump.hid_out[:26] == init
    assert pump.hid_out[26:] == [ref.FRAME_START[0], ref.FRAME_END[0]] * frames
    data = ref.encode_frame(Image.open(png))
    assert pump.bulk_out == [(0x02, ref.bulk_header()), (0x02, data)] * frames
    assert all(len(r) == 64 for r in pump.hid_out) and s.frames_ok == frames and s.frames_failed == 0


@needs_ref
def test_app_brightness_follows_first_frame_in_cam_format(tmp_path):
    pump = cs.EchoPump()
    s = _stream(pump, brightness=100)
    s.submit(_image(tmp_path / "f.png"))
    assert _until(lambda: len(pump.bulk_out) >= 4)
    s.stop()
    assert pump.hid_out[24] == ref.init_sequence()[24][0]  # init stays byte-exact (brightness 80)
    assert pump.hid_out[26:29] == [ref.FRAME_START[0], ref.FRAME_END[0], cs.brightness_report(100)]
    assert pump.hid_out.count(cs.brightness_report(100)) == 1  # sent once, not every frame


def test_refused_init_stops_without_frames_and_holds_off(tmp_path):
    png = _image(tmp_path / "f.png")
    pump = cs.EchoPump(status=0x09)
    s = _stream(pump)
    s.submit(png)
    assert _until(lambda: not s.active)
    assert pump.bulk_out == [] and s.last_ok is False
    assert pump.hid_out[-1][:2] == b"\x36\x03"  # stopped at the first status-checked reply
    s.submit(png)  # inside the hold-off: no new thread, no new writes
    assert not s.active and pump.hid_out[-1][:2] == b"\x36\x03"


@needs_ref
def test_reader_skips_unrequested_status_and_foreign_acks(tmp_path):
    class NoisyPump(cs.EchoPump):
        def write(self, data):
            self.queue.append(list((b"\x75\x02" + bytes(12) + b"\x01").ljust(64, b"\0")))
            self.queue.append(list((b"\xff\x01" + bytes(12) + b"\x72\x01").ljust(64, b"\0")))
            return super().write(data)

    pump = NoisyPump()
    s = _stream(pump)
    s.submit(_image(tmp_path / "f.png"))
    assert _until(lambda: len(pump.bulk_out) >= 2)
    s.stop()
    assert pump.hid_out[:26] == [c for c, _ in ref.init_sequence()] and s.frames_ok >= 1


def test_vanished_device_drops_connection_for_reconnect(tmp_path):
    pump = cs.EchoPump()
    pump.bulk_device.write = MagicMock(side_effect=OSError(errno.ENODEV, "No such device"))
    s = _stream(pump)
    s.submit(_image(tmp_path / "f.png"))
    assert _until(lambda: not s.active)
    s.ring.disconnect.assert_called_once()


def test_cli_lcd_writers_yield_to_a_running_stream(tmp_path):
    pump = cs.EchoPump()
    pump.bulk_device.release = MagicMock()
    s = _stream(pump)
    s.submit(_image(tmp_path / "f.png"))
    assert _until(lambda: s.frames_ok >= 1)
    with patch.object(integ, "_cam_stream", s), patch.object(lighting.subprocess, "run") as run, \
            patch.object(lighting, "liquidctl_path", return_value=None):
        assert lighting.kraken_set_brightness(55) is True and s._want_brightness == 55
        assert lighting.kraken_set_orientation(90) is True and s._rotate == 90
        assert lighting.kraken_apply_display_base({"nzxt_display": {"brightness": 60, "orientation": 0}}) == (True, None)
        run.assert_not_called()  # no liquidctl CLI process while the stream owns the LCD
        lighting.kraken_set_screen("liquid")  # another LCD mode takes over
        assert not s.active
        pump.bulk_device.release.assert_called_once()  # interface 0 freed for the CLI upload


# --- Round 2 (F1/F2 on 5fb929b8): ownership on hand-over, stop during init, stalled I/O ---

@pytest.mark.parametrize("failure", ["init refused", "short frame"])
def test_error_stop_still_frees_bulk_for_a_native_mode(tmp_path, failure):
    """F1: after an error stop the stream is inactive, yet a switch to a native LCD mode must still
    free interface 0: after the stream thread has ended and before the liquidctl CLI runs."""
    class FailingPump(cs.EchoPump):
        def reply_for(self, rep):
            r = super().reply_for(rep)
            return r[:14] + b"\x09" if failure == "init refused" and rep[:2] == b"\x36\x03" else r

    pump = FailingPump()
    if failure == "short frame":  # bulk used (interface 0 claimed), every payload cut short
        pump.bulk_device.write = lambda endpoint, data, *, timeout=None: min(len(data), 512)
    s = _stream(pump)
    order = []
    pump.bulk_device.release = lambda: order.append(("release", s.active))
    s.submit(_image(tmp_path / "f.png"))
    assert _until(lambda: not s.active) and s.frames_ok == 0  # error stop; the ring stays connected
    cli = MagicMock(side_effect=lambda *a, **k: order.append("cli") or SimpleNamespace(returncode=0, stderr=""))
    with patch.object(integ, "_cam_stream", s), patch.object(lighting.subprocess, "run", cli), \
            patch.object(lighting, "liquidctl_path", return_value="liquidctl"), \
            patch.object(lighting, "_lcd_sync_state", return_value={"pass": 2, "after": 0}):
        assert lighting.kraken_set_screen("liquid") is True
    assert order == [("release", False), "cli"]  # freed once, after the thread ended, before the CLI


def test_stop_during_init_cancels_it_and_releases_only_after_the_thread_ended(tmp_path):
    """F2: stop() during the init ends the thread between writes (no remaining init writes, no
    frame) and frees interface 0 only once the thread has ended."""
    class SlowPump(cs.EchoPump):  # every reply takes 20 ms, so the 26-write init takes about 0.5 s
        def read(self, length, *, timeout=None):
            time.sleep(0.02)
            return super().read(length, timeout=timeout)

    pump = SlowPump()
    s = _stream(pump)
    released = []
    pump.bulk_device.release = lambda: released.append(s.active)
    s.submit(_image(tmp_path / "f.png"))
    assert _until(lambda: len(pump.hid_out) >= 3)  # init under way
    ok = s.stop(release_bulk=True)
    assert len(pump.hid_out) < 26 and pump.bulk_out == []  # cancelled between init writes
    assert ok is True and not s.active and released == [False]


def test_stalled_io_fails_visibly_and_never_overlaps_owners(tmp_path):
    """F2: a USB call that never returns: stop() reports failure instead of releasing under the live
    thread, and shutdown_kraken_ring() returns instead of waiting on the ring lock that thread holds."""
    stall, in_bulk = threading.Event(), threading.Event()

    def stuck_write(endpoint, data, *, timeout=None):
        in_bulk.set()
        stall.wait()  # returns only when the test lets it
        return len(data)

    pump = cs.EchoPump()
    pump.bulk_device.write = stuck_write
    s = _stream(pump)
    s.STOP_TIMEOUT_S = 0.2
    released = []
    pump.bulk_device.release = lambda: released.append(s.active)
    ring = s.ring

    def disconnect():  # like KrakenRing.disconnect: needs the ring lock
        with ring._lock:
            pass

    ring.disconnect = MagicMock(side_effect=disconnect)
    s.submit(_image(tmp_path / "f.png"))
    assert in_bulk.wait(2)  # the stream thread is inside a bulk write, holding ring._lock
    try:
        ok = s.stop(release_bulk=True)
        assert released == [], "bulk interface released while the stream thread still runs"
        assert ok is False and s.active
        with patch.object(integ, "_cam_stream", s), patch.object(integ, "_ring_instance", ring):
            t = threading.Thread(target=integ.shutdown_kraken_ring, daemon=True)
            t.start()
            t.join(2.0)
            assert not t.is_alive(), "shutdown waited on the stuck stream"
        ring.disconnect.assert_not_called()
    finally:
        stall.set()
    assert _until(lambda: not s.active)
    assert s.stop(release_bulk=True) is True and released == [False]


# --- Round 3: the slow first acknowledgement after a quick restart, and the retry trap ---

class LatePump(cs.EchoPump):
    """The pump soon after the previous stream stopped (measured): every reply at once except
    the frame-end ack 37 02, which comes `first` s after the first 36 02 (status 01) and 2 ms after
    later ones. first=None: no 37 02 at all while `answering` is False. Records, per 36 02, the
    timeout (ms) of the reader's first wait for its reply."""

    def __init__(self, first):
        super().__init__()
        self.first, self.answering, self.ends = first, first is not None, 0
        self.later = []      # (due, reply) for 37 02
        self.end_waits = []

    def write(self, data):
        rep = bytes(data)
        if rep[:2] != b"\x36\x02":
            return super().write(data)
        self.hid_out.append(rep)
        self.end_waits.append(None)
        if self.answering:
            delay = self.first if self.ends == 0 and self.first else 0.002
            self.later.append((time.monotonic() + delay, list(self.reply_for(rep).ljust(64, b"\0"))))
        self.ends += 1
        return len(rep)

    def read(self, length, *, timeout=None):
        if self.end_waits and self.end_waits[-1] is None:
            self.end_waits[-1] = timeout
        end = time.monotonic() + timeout / 1000
        while True:
            if self.queue:
                return self.queue.pop(0)
            if self.later and self.later[0][0] <= time.monotonic():
                return self.later.pop(0)[1]
            if time.monotonic() >= end:
                raise cs._ReadTimeout()
            time.sleep(0.001)


def test_late_first_ack_after_a_quick_restart_is_accepted(tmp_path, caplog):
    """Soon after the previous stream stopped, the pump acks the first frame (37 02) only after about
    1.2 s, status 01. That frame is a success and streaming goes on. The longer wait is for the first
    frame after the init only; later frames keep the 1.0 s limit."""
    caplog.set_level(logging.INFO, logger=cs.__name__)
    pump = LatePump(first=1.2)
    s = _stream(pump)
    s.submit(_image(tmp_path / "f.png"))
    assert _until(lambda: s.frames_ok >= 3, timeout=4), "the late first ack was treated as a failure"
    s.stop()
    assert s.frames_failed == 0 and "CAM stream stopped" not in caplog.text
    assert pump.end_waits[0] >= 2900 and all(900 <= w <= 1000 for w in pump.end_waits[1:])


def test_first_ack_that_never_comes_backs_off_without_overlap_and_recovers(tmp_path, caplog):
    """A pump that never acks the first frame: the stream keeps retrying (never gives up), one run at
    a time, each hold-off double the last up to the cap so the pump gets quiet time. When the pump
    answers again it streams, and after 10 good frames a new failure retries after the base hold-off."""
    caplog.set_level(logging.INFO, logger=cs.__name__)
    png = _image(tmp_path / "f.png")
    pump = LatePump(first=None)
    s = _stream(pump)
    s.FIRST_ACK_TIMEOUT_S = s.ACK_TIMEOUT_S = 0.05
    s.RESTART_HOLDOFF_S, s.RESTART_HOLDOFF_MAX_S = 0.02, 0.08
    live, most, run = [0], [0], s._run

    def counted_run():  # how many stream runs own the pump at once
        live[0] += 1
        most[0] = max(most[0], live[0])
        try:
            run()
        finally:
            live[0] -= 1

    s._run = counted_run
    holds = lambda: [r.args[2] for r in caplog.records if r.msg.startswith("CAM stream stopped")]

    def tick_until(cond):  # the Display tab's sensor tick: submit again and again
        end = time.monotonic() + 10
        while not cond() and time.monotonic() < end:
            s.submit(png)
            time.sleep(0.005)
        return cond()

    assert tick_until(lambda: len(holds()) >= 7)
    assert holds()[:7] == pytest.approx([0.02, 0.04, 0.08, 0.08, 0.08, 0.08, 0.08]) and s.frames_ok == 0
    pump.answering = True
    assert tick_until(lambda: s.frames_ok >= 12), "did not recover once the pump answered"
    pump.answering = False
    n = len(holds())
    assert tick_until(lambda: len(holds()) > n) and holds()[n] == pytest.approx(0.02)
    s.stop()
    assert most[0] == 1 and not s.active
