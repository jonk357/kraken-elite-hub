# SPDX-License-Identifier: GPL-3.0-or-later
"""Hardware Hub — Kraken RGB & LCD screen via liquidctl CLI."""
import json, logging, shutil, subprocess, os, time, math, tempfile
from pathlib import Path
from .rgb_control import _map_mode_to_liquidctl
from .hardware import pump_io

log = logging.getLogger(__name__)


def liquidctl_path():
    """Find liquidctl binary — venv or system."""
    venv_lc = os.path.join(os.path.dirname(__file__), '..', '..', '.venv', 'bin', 'liquidctl')
    if os.path.exists(venv_lc):
        return venv_lc
    return shutil.which('liquidctl')


def liquidctl_available() -> bool:
    return liquidctl_path() is not None


def kraken_set_ring_color(color: str, mode: str = 'fixed'):
    """Set NZXT 2023 RGB Controller (ARGB channels) via liquidctl.
    Uses 'led1' channel (first ARGB channel) — matches Nzxt2023RgbController driver.
    The 'kraken' match hits the broken Kraken Elite device which doesn't support color commands.
    """
    lc = liquidctl_path()
    if not lc:
        return False
    try:
        result = subprocess.run(
            [lc, '--match', 'rgb controller', 'set', 'led1', 'color', _map_mode_to_liquidctl(mode), color],
            capture_output=True, text=True, timeout=15
        )
        if result.returncode != 0:
            log.warning('kraken_set_ring_color failed: %s', result.stderr.strip()[:200])
        return result.returncode == 0
    except Exception as e:
        log.warning('kraken_set_ring_color: %s', e)
        return False


def kraken_set_logo_color(color: str, mode: str = 'fixed'):
    """Set logo color on NZXT 2023 RGB Controller — uses sync channel to hit all LEDs."""
    lc = liquidctl_path()
    if not lc:
        return False
    try:
        result = subprocess.run(
            [lc, '--match', 'rgb controller', 'set', 'sync', 'color', _map_mode_to_liquidctl(mode), color],
            capture_output=True, text=True, timeout=15
        )
        if result.returncode != 0:
            log.warning('kraken_set_logo_color failed: %s', result.stderr.strip()[:200])
        return result.returncode == 0
    except Exception as e:
        log.warning('kraken_set_logo_color: %s', e)
        return False


def kraken_lcd_connection():
    """Identify a USB enumeration, not a process start or cached hwmon presence."""
    found = []
    try:
        boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        for path in Path('/sys/bus/usb/devices').iterdir():
            try:
                if (path / 'idVendor').read_text().strip() == '1e71' and \
                        (path / 'idProduct').read_text().strip() == '300c':
                    found.append([boot, str(path.resolve()), str(path.stat().st_ino)] +
                                 [(path / name).read_text().strip() for name in ('busnum', 'devnum', 'serial')])
            except OSError:
                continue  # Removal can race any sysfs read.
    except OSError:
        return None
    return found[0] if len(found) == 1 else None


# The one pump firmware the display has been proven on (F10), as the pump's own USB descriptor
# gives it: bcdDevice "0201", which the kernel logs as 2.01. On any other, or one that cannot be read,
# the display stays off; fans and lights do not ask this.
PROVEN_LCD_FIRMWARE = '0201'
USB_DEVICES = '/sys/bus/usb/devices'  # tests point this at a stand-in folder
# What every display writer gives liquidctl, so that it opens only the pump with that firmware (F10,
# F10): liquidctl compares it with the USB descriptor of the very device it then opens, and opens
# nothing if no pump has it, or if it cannot be read. The native scripts below ask the same (_SYSFS_LOCATOR).
PROVEN_PUMP = ['--vendor', '0x1e71', '--product', '0x300c', '--release', PROVEN_LCD_FIRMWARE]
_lcd_refusal_said = None


def lcd_refusal():
    """Why the pump display stays off on the pump that is there, or None (F10). Read from
    sysfs, without a word to the pump. No pump on USB is no refusal: there is nothing to talk to, and
    the page says "not connected" as before. More than one pump of this model is: liquidctl opens the
    display's two handles (HID, and the bulk interface for pictures) one after the other, the second
    by model and serial number only, so with two such pumps nothing proves both are the same one."""
    global _lcd_refusal_said
    refusal, pumps = None, 0
    try:
        for path in Path(USB_DEVICES).iterdir():
            try:
                if (path / 'idVendor').read_text().strip() != '1e71' or \
                        (path / 'idProduct').read_text().strip() != '300c':
                    continue
            except OSError:
                continue  # not a device node, or gone
            pumps += 1
            try:
                firmware = (path / 'bcdDevice').read_text().strip()
            except OSError:
                firmware = ''
            if not firmware:
                refusal = ("This pump's firmware version could not be read, so its display is left off. "
                           "Fans and lights work as usual.")
            elif firmware != PROVEN_LCD_FIRMWARE:
                shown = f"{firmware[:-2].lstrip('0') or '0'}.{firmware[-2:]}"
                refusal = (f"This pump has firmware {shown}. The display has been proven on firmware 2.01 only, "
                           f"so it is left off. Fans and lights work as usual.")
        if pumps > 1:
            refusal = ("More than one pump of this model is connected, and Hardware Hub cannot tell which one a "
                       "display write would reach, so the displays are left off. Fans and lights work as usual.")
    except OSError:
        refusal = "The pump's firmware version could not be read, so its display is left off."
    if refusal != _lcd_refusal_said and refusal:
        log.warning('Pump display off: %s', refusal)
    _lcd_refusal_said = refusal
    return refusal


# The sysfs bus/device pair identifies one enumeration without any string-descriptor
# read; pyusb's serial read can raise 'no langid' on a flapping device, so the probe
# path matches on these integer properties only. KRAKEN_SYSFS_DEVICES overrides the
# sysfs root for tests; production always uses the real /sys/bus/usb/devices.
_SYSFS_LOCATOR = '''import os
from pathlib import Path
def _usb_identity(hidraw):
    """Resolve a /dev/hidrawN handle to its USB (busnum, devnum) by walking the
    hidraw class link up to the composite USB node; None when unresolvable. The
    hidapi bus exposes bus='hid'/address='/dev/hidrawN' (strings), which never
    equal the sysfs integers, so the enumeration match must resolve via sysfs.
    KRAKEN_HIDRAW_ROOT overrides the hidraw class dir for tests (mirrors
    KRAKEN_SYSFS_DEVICES); production always uses the real /sys/class/hidraw."""
    try:
        raw = os.fsdecode(hidraw) if isinstance(hidraw, (bytes, bytearray)) else str(hidraw)
        root = Path(os.environ.get('KRAKEN_HIDRAW_ROOT', '/sys/class/hidraw'))
        node = (root / os.path.basename(raw)).resolve(strict=False)
    except (OSError, TypeError, ValueError):
        return None
    for _ in range(8):
        if node == node.parent:
            return None
        try:
            if (node / 'busnum').is_file() and (node / 'devnum').is_file():
                return (int((node / 'busnum').read_text().strip()),
                        int((node / 'devnum').read_text().strip()))
        except OSError:
            pass
        node = node.parent
    return None
busnum = devnum = None
for _d in Path(os.environ.get('KRAKEN_SYSFS_DEVICES', '/sys/bus/usb/devices')).iterdir():
    try:
        if (_d / 'idVendor').read_text().strip() == '1e71' and \\
                (_d / 'idProduct').read_text().strip() == '300c':
            busnum = int((_d / 'busnum').read_text().strip())
            devnum = int((_d / 'devnum').read_text().strip())
            break
    except OSError:
        continue
if busnum is None:
    raise RuntimeError('No Kraken 1e71:300c enumeration in sysfs')
devices = [d for d in find_liquidctl_devices(vendor=0x1e71, product=0x300c, release=0x0201)  # F10: the proven firmware only
           if ((d.device.bus, d.device.address) == (busnum, devnum)
               or _usb_identity(getattr(d.device, 'address', None)) == (busnum, devnum))]
'''


def _lcd_receipt_path():
    from .config import FILE
    return FILE.with_name('lcd-sync.json')


def _lcd_sync_state():
    """Resume the same enumeration's two-pass handshake across warm restarts."""
    generation = kraken_lcd_connection()
    if generation is None:
        kraken_lcd_disconnected()  # Invalidate even when the process starts with the device absent.
        return None
    try:
        with _lcd_receipt_path().open() as source:
            text = source.read(4097)
        if len(text) > 4096:
            raise ValueError('Oversized LCD sync receipt')
        state = json.loads(text)
        if (isinstance(state, dict) and state.get('generation') == generation and
                type(state.get('pass')) is int and state['pass'] in (0, 1, 2) and
                type(state.get('after')) in (int, float) and
                0 <= state['after'] <= time.monotonic() + 5 and math.isfinite(state['after'])):
            return state
    except (OSError, ValueError, RecursionError):
        pass
    return {'generation': generation, 'pass': 0, 'after': 0}


def _save_lcd_sync(state):
    """A private atomic receipt is published only after a checked reset/upload."""
    path = _lcd_receipt_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as output:
            temporary = Path(output.name)
            json.dump(state, output)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def kraken_lcd_disconnected():
    """An observed missing device invalidates even an otherwise matching receipt."""
    try:
        _lcd_receipt_path().unlink(missing_ok=True)
    except OSError as exc:
        log.warning('LCD cold-sync receipt invalidation failed: %s', exc)


def kraken_lcd_sync_due():
    """Non-streaming firmware/GIF/static faces still get the five-second tail pass."""
    state = _lcd_sync_state()
    return state is not None and state['pass'] < 2 and time.monotonic() >= state['after']


def _cam_stream():
    """The running 0x300C CAM stream, or None. While it runs it owns the LCD (kraken_cam_stream)."""
    from .kraken_ring_integration import cam_stream_active
    return cam_stream_active()


def _held_back(what) -> bool:
    """True, with a warning, while the pump is in quarantine (kraken_ring.pump_held_back): a call on
    the app's own connection timed out and still runs, and every writer here would open a second
    connection beside it (N5). The display page says so (NzxtDisplayTab._set_push_status).
    True as well on a pump whose firmware the display was not proven on (lcd_refusal, F10)."""
    from .kraken_ring import pump_held_back
    if pump_held_back():
        log.warning('%s not sent: the pump display is held back until the app\'s last connection to the pump is let go', what)
        return True
    return lcd_refusal() is not None


# The instance lock's file (main_window._claim_instance). Every native call on the pump inherits it, so
# the lock stays held for as long as such a call may still run, also after this process has ended,
# however it ended: no second Hardware Hub takes the pump beside it (X2). None without the window.
INSTANCE_FD = None


def _pump_child(what, cmd, timeout):
    """One native call that opens the pump (liquidctl, or a Python of the venv), or None while the pump
    is held back: asked here, at the open itself and on every try (N5). A call that runs out of
    time is killed and reaped by subprocess.run; one that outlives this process keeps the instance lock."""
    if _held_back(what):
        return None
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                          pass_fds=() if INSTANCE_FD is None else (INSTANCE_FD,))


@pump_io
def kraken_set_screen(mode: str, value=None, *, reset=False):
    """Set LCD screen via liquidctl CLI. mode: liquid, cpu_temp, gpu_temp, static, gif, blank."""
    if _held_back('LCD screen'):
        return False
    # Another LCD mode takes over from a CAM sensor stream: stop it and free the bulk interface.
    from .kraken_ring_integration import stop_cam_stream
    if not stop_cam_stream():
        return False  # the stream thread is still busy: never run a second LCD writer beside it
    lc = liquidctl_path()
    if not lc:
        return False
    # Kraken Elite (device #1) handles screen; use --match kraken for screen only
    cmd = [lc, *PROVEN_PUMP, '--match', 'kraken', 'set', 'lcd', 'screen']
    if mode == 'liquid':
        cmd.append('liquid')
    elif mode == 'cpu_temp':
        cmd.extend(['cpu_temp'])
    elif mode == 'gpu_temp':
        cmd.extend(['gpu_temp'])
    elif mode == 'static' and value:
        cmd.extend(['static', value])
    elif mode == 'gif' and value:
        cmd.extend(['gif', value])
    elif mode == 'blank':
        cmd.append('blank')
    else:
        log.warning('Unknown Kraken screen mode: %s', mode)
        return False
    # 300c has metadata/ACK reads, not framebuffer GET. Sync is mitigation, not glass proof.
    if mode in ('static', 'gif', 'liquid'):
        state = _lcd_sync_state()
        if state is None:
            log.warning('LCD cold-sync: no unique 300c enumeration; refusing upload')
            return False
        pending = state['pass'] < 2 and time.monotonic() >= state['after']
        if reset or pending:
            reason = 'LCD cold-sync' if pending else 'manual Apply reset LCD'
            if not kraken_reset_lcd_buckets(mode, value, reason=reason):
                state['pass'] = 0  # A partial failed wipe can invalidate a formerly healthy frame.
                state['after'] = time.monotonic() + 5
                try:
                    _save_lcd_sync(state)  # Back off, but never acknowledge a failed pass.
                except OSError:
                    log.exception('LCD cold-sync receipt write failed')
                return False
            if kraken_lcd_connection() != state['generation']:
                log.warning('LCD cold-sync: enumeration changed during upload; retry on new connection')
                return False
            if pending:
                state['pass'] += 1
                state['after'] = time.monotonic() + 5 if state['pass'] == 1 else 0
                try:
                    _save_lcd_sync(state)
                except OSError:
                    log.exception('LCD cold-sync receipt write failed; pass not acknowledged')
                    return False
            if reset and pending:
                log.info('manual Apply reset LCD: full reset and frame restore accepted; glass unverified')
            return True
        if state['pass'] == 0:
            return False  # Do not send unsynchronized frames during a failed-pass backoff.
    # Setup errors leave stale bucket state even when a later retry exits quietly.
    # Keep recovery under the existing RLock and allow at most one reset per call.
    reset_done = False
    for attempt in range(3):
        setup_failed = False
        try:
            result = _pump_child('LCD screen', cmd, 30)
            if result is None:
                return False  # held back since the last try: no second connection beside the pump's own
            stderr = result.stderr or ''
            setup_failed = 'Failed to setup bucket for data transfer' in stderr
            if result.returncode == 0 and not setup_failed and 'Failed to switch active bucket' not in stderr and not any(
                    line.lstrip().startswith('ERROR') for line in stderr.splitlines()):
                if reset_done:
                    log.info('LCD bucket-recovery complete: mode=%s active bucket reselected by successful upload', mode)
                return True
            error = f'rc={result.returncode}: {stderr.strip()[-200:]}'
        except Exception as e:
            error = str(e)[-200:]
        log.warning('kraken_set_screen attempt %s/3 failed: %s', attempt + 1, error)
        if setup_failed and mode in ('static', 'gif') and not reset_done:
            reset_done = True
            log.warning('LCD bucket-recovery: setup bucket error; resetting LCD buckets')
            if not kraken_reset_lcd_buckets():
                log.warning('LCD bucket-recovery failed: bucket reset unverified; frame not restored')
                return False
            log.info('LCD bucket-recovery: buckets cleared and verified; next upload reselects active bucket')
        if attempt < 2:
            time.sleep(2 ** attempt)  # Vendor graphics ladder: 1s, 2s between the three attempts.
    if reset_done:
        log.warning('LCD bucket-recovery failed: screen upload exhausted 3 attempts')
    return False


@pump_io
def kraken_reset_lcd_buckets(mode=None, value=None, *, reason='LCD cold-sync'):
    """Clear only the 300c LCD's buckets in a separate, bounded venv process."""
    if _held_back('LCD bucket reset'):
        return False
    from .kraken_ring_integration import stop_cam_stream
    if not stop_cam_stream():  # never wipe buckets under a running CAM stream
        return False
    # Cold-sync owns incomplete receipts; every delete-only recovery caller defers.
    if mode is None:
        state = _lcd_sync_state()
        if state is None or state['pass'] < 2:
            log.info('LCD bucket-recovery deferred: cold-sync handshake owns reset')
            return False
    python = os.path.join(os.path.dirname(__file__), '..', '..', '.venv', 'bin', 'python')
    script = '''import json, sys
from liquidctl.driver import find_liquidctl_devices
''' + _SYSFS_LOCATOR + '''if len(devices) != 1:
    raise RuntimeError("Expected exactly one Kraken 1e71:300c")
device = devices[0]
restore = len(sys.argv) == 4 and sys.argv[1] == '--restore-lcd'
with device.connect():
    # _send_data leaves a 0x37/02 reply queued; match ACKs before choosing/switching buckets.
    def write_then_read(data):
        device._write(data)
        return device._read_until_first_match({bytes([data[0] + 1, data[1]]): lambda msg: msg})
    device._write_then_read = write_then_read
    device._delete_all_buckets()
    buckets = device._query_buckets()
    if set(buckets) != set(range(16)) or any(len(bucket) < 16 or any(bucket[15:]) for bucket in buckets.values()):
        raise RuntimeError("LCD buckets remain occupied after reset")
    # Keep wipe, upload, and explicit reselect on one handle; never initialize cooling.
    if restore:
        mode, value = sys.argv[2:4]
        if mode not in ('static', 'gif', 'liquid'):
            raise RuntimeError('Unsupported LCD restore mode')
        device.set_screen('lcd', mode, value or None)
        if mode == 'liquid':
            active, display_mode = 0, 2
        else:
            occupied = [k for k, bucket in device._query_buckets().items() if any(bucket[15:])]
            if len(occupied) != 1:
                raise RuntimeError('Expected one restored LCD bucket')
            active, display_mode = occupied[0], 4
        if not device._switch_bucket(active, display_mode):
            raise RuntimeError('Failed to switch active bucket after reset')
        print(json.dumps({'wiped': len(buckets), 'active': active}))
'''
    try:
        cmd = [python, '-c', script]
        if mode is not None:
            cmd += ['--restore-lcd', mode, str(value) if value is not None else '']
        result = _pump_child('LCD bucket reset', cmd, 30)
        if result is None:
            return False
        stderr = result.stderr or ''
        if result.returncode == 0 and not ('Failed to setup bucket' in stderr or
                'Failed to switch active bucket' in stderr or
                any(line.lstrip().startswith('ERROR') for line in stderr.splitlines())):
            if mode is not None:
                info = json.loads(result.stdout)
                if (type(info) is not dict or type(info.get('wiped')) is not int or info['wiped'] != 16 or
                        type(info.get('active')) is not int or not 0 <= info['active'] < 16):
                    raise ValueError('Malformed LCD reset acknowledgement')
                log.info('%s: wiped buckets %s, active=%s, push ok (transport only; glass unverified)',
                         reason, info['wiped'], info['active'])
            return True
        log.warning('kraken_reset_lcd_buckets failed: %s', result.stderr.strip()[-200:])
    except Exception as e:
        log.warning('kraken_reset_lcd_buckets: %s', e)
    return False


@pump_io
def kraken_set_brightness(value: int):
    stream = _cam_stream()
    if stream is not None:  # CAM stream sends it in CAM's own format between frames
        stream.set_brightness(value)
        return True
    if _held_back('LCD brightness'):
        return False
    lc = liquidctl_path()
    if not lc:
        return False
    try:
        result = _pump_child('LCD brightness',
                             [lc, *PROVEN_PUMP, '--match', 'kraken', 'set', 'lcd', 'screen', 'brightness',
                              str(max(0, min(100, value)))], 15)
        if result is None:
            return False
        if result.returncode != 0:
            log.warning('kraken_set_brightness failed: %s', result.stderr.strip()[:200])
        return result.returncode == 0
    except Exception as e:
        log.warning('kraken_set_brightness: %s', e)
        return False


@pump_io
def kraken_set_orientation(deg: int):
    stream = _cam_stream()
    if stream is not None:  # CAM keeps panel orientation 3; the stream rotates the picture instead
        stream.set_rotation(deg)
        return True
    if _held_back('LCD orientation'):
        return False
    lc = liquidctl_path()
    if not lc:
        return False
    try:
        result = _pump_child('LCD orientation',
                             [lc, *PROVEN_PUMP, '--match', 'kraken', 'set', 'lcd', 'screen', 'orientation', str(deg)], 15)
        if result is None:
            return False
        if result.returncode != 0:
            log.warning('kraken_set_orientation failed: %s', result.stderr.strip()[:200])
        return result.returncode == 0
    except Exception as e:
        log.warning('kraken_set_orientation: %s', e)
        return False


def kraken_apply_display_base(cfg=None, *, quiet=False):
    """Restore persisted backlight/rotation, then verify the exact 300c LCD."""
    from .config import load
    settings = (load() if cfg is None else cfg).get('nzxt_display', {})
    brightness, orientation = settings.get('brightness', 80), settings.get('orientation', 0)
    if type(brightness) is not int or not 0 <= brightness <= 100 or \
            type(orientation) is not int or orientation not in (0, 90, 180, 270):
        log.warning('Invalid Kraken display base settings')
        return False, None
    stream = _cam_stream()
    if stream is not None:
        # CAM never sends liquidctl's 30 01 readback or orientation writes mid-stream; the stream owns
        # the display base. Verified = the stream's latest frame was acked 01/01 (no readback).
        stream.set_brightness(brightness)
        stream.set_rotation(orientation)
        (log.debug if quiet else log.info)(
            'display base routed to CAM stream: brightness=%s orientation=%s stream_ok=%s',
            brightness, orientation, stream.last_ok)
        return bool(stream.last_ok), None
    if _held_back('LCD display base'):
        return False, None
    # Keep the existing bounded writers and pump lock; never change fan controls.
    bright_ok = kraken_set_brightness(brightness)
    orient_ok = kraken_set_orientation(orientation)
    readback, matches = None, False
    python = os.path.join(os.path.dirname(__file__), '..', '..', '.venv', 'bin', 'python')
    script = '''import json
from liquidctl.driver import find_liquidctl_devices
''' + _SYSFS_LOCATOR + '''if len(devices) != 1:
    raise RuntimeError("Expected exactly one Kraken 1e71:300c")
device = devices[0]
with device.connect():
    device.initialize()
    device._write([0x30, 0x01])
    device._read_until({b"\\x31\\x01": device.parse_lcd_info})
    print(json.dumps([device.brightness, device.orientation * 90]))
'''
    # Release the lock between probes so a busy device cannot monopolize uploads.
    for attempt in range(5):
        try:
            result = _kraken_display_readback(python, script)
            if result is None:
                break  # held back since the last probe: no second connection beside the pump's own (N5)
            if result.returncode == 0:
                values = json.loads(result.stdout)
                if (isinstance(values, list) and len(values) == 2 and
                        type(values[0]) is int and 0 <= values[0] <= 100 and
                        type(values[1]) is int and values[1] in (0, 90, 180, 270)):
                    readback = values[0]
                    matches = values == [brightness, orientation]
                    if matches:
                        break
        except (OSError, subprocess.TimeoutExpired, ValueError):
            pass  # A later bounded probe may succeed while the device is busy.
        if attempt < 4:
            time.sleep(0.5)
    verified = bright_ok and orient_ok and matches
    (log.debug if quiet else log.info)(
        'display base applied: brightness=%s orientation=%s readback=%s verified=%s',
        brightness, orientation, readback, verified)
    return bool(verified), readback


@pump_io
def _kraken_display_readback(python, script):
    """Keep one short LCD read isolated from the existing frame-upload lock. None while held back."""
    return _pump_child('LCD display base', [python, '-c', script], 5)
