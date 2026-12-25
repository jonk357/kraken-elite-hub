# SPDX-License-Identifier: GPL-3.0-or-later
"""Hardware Hub — RGB via liquidctl + OpenRGB CLI."""
import logging, shutil, subprocess, os, re
from .openrgb_daemon import openrgb_server_running, restart_openrgb_daemon
from .hardware import pump_io

log = logging.getLogger(__name__)


def _parse_modes(s):
    """Parse OpenRGB's modes line like "Off [Direct] 'Spectrum Cycle'" into lowercase names.

    The active mode is in brackets; a name with a space is quoted, also inside the brackets.
    """
    return [t.strip("[]'\"").lower() for t in re.findall(r"\[?'[^']*'\]?|\S+", s) if t.strip("[]'\"")]


def liquidctl_path():
    """Find liquidctl binary — venv or system."""
    venv_lc = os.path.join(os.path.dirname(__file__), '..', '..', '.venv', 'bin', 'liquidctl')
    if os.path.exists(venv_lc):
        return venv_lc
    return shutil.which('liquidctl')


def openrgb_path():
    """Find openrgb binary."""
    return shutil.which('openrgb')


def openrgb_available() -> bool:
    return openrgb_path() is not None


@pump_io
def get_liquidctl_rgb_devices():
    """The lighting controllers liquidctl knows: those with 'rgb controller' in its description.

    liquidctl itself filters on that (--match) before it builds a driver: an unfiltered listing built
    the pump's driver too, which opens the pump beside the app's own connection, outside its
    quarantine and its instance lock (N5, X2). The pump's description does not match."""
    lc = liquidctl_path()
    if not lc:
        return []
    devices = []
    try:
        out = subprocess.check_output([lc, '--match', 'rgb controller', 'list'], stderr=subprocess.DEVNULL,
                                      timeout=15).decode()
        current = {}
        for line in out.splitlines():
            ls = line.strip()
            if ls.startswith('Device #'):
                if current:
                    devices.append(current)
                current = {'type': 'liquidctl', 'id': ls, 'name': ls.partition(': ')[2] or ls}
            elif ls and not ls.startswith(('├──', '└──', '│')):
                if ':' in ls:
                    k, _, v = ls.partition(':')
                    current[k.strip()] = v.strip()
                else:
                    current['name'] = ls
        if current:
            devices.append(current)
    except Exception as e:
        log.warning('liquidctl list failed: %s', e)
    return devices


def _list_openrgb_devices():
    """One listing through the server: index, name, OpenRGB's own type ('kind') and mode names.

    --list-detailed: since OpenRGB 1.1 the plain --list-devices prints names only, so the mode list
    was always empty and a card without Static (the EVGA RTX 3090) was sent a mode it does not have.
    --nodetect, here and on every write: the CLI then only talks to the server. Without it a CLI
    that gets no answer scans the hardware itself (seconds) and writes behind the server's back.
    """
    or_path = openrgb_path()
    if not or_path or not openrgb_server_running():
        return []
    devices = []
    try:
        result = subprocess.run([or_path, '--nodetect', '--list-detailed'], capture_output=True, text=True, timeout=15)
        if result.returncode:
            log.warning('openrgb list failed (rc=%s): %s', result.returncode, result.stderr.strip()[:200])
            return []
        for line in result.stdout.splitlines():
            head = re.match(r'(\d+): (.+)', line)  # "2: EVGA GeForce ..." opens a device; its details are indented
            ls = line.strip()
            if head:
                devices.append({'type': 'openrgb', 'id': head[1], 'name': head[2].strip(), 'kind': '', 'modes': []})
            elif devices and ls.startswith('Type:'):
                devices[-1]['kind'] = ls.split(':', 1)[1].strip().lower()
            elif devices and ls.startswith('Modes:'):
                devices[-1]['modes'] = _parse_modes(ls.split(':', 1)[1])
    except Exception as e:
        log.warning('openrgb list failed: %s', e)
    return devices


def get_openrgb_devices():
    """The devices the OpenRGB server holds. A server that listens but lists nothing is hung (see
    openrgb_daemon.openrgb_server_running): it is restarted and asked once more."""
    devices = _list_openrgb_devices()
    # ponytail: a healthy server with no RGB hardware at all also lists nothing and is restarted, at
    # most once per RESTART_HOLD_S. Tell the two apart with a protocol ping if that ever matters.
    if not devices and openrgb_path() and openrgb_server_running() and restart_openrgb_daemon():
        devices = _list_openrgb_devices()
    return devices


# Which card a device belongs to: OpenRGB's own type decides, the name is the fallback.
_KIND_GROUP = {'gpu': 'gpu', 'dram': 'ram', 'motherboard': 'motherboard'}
_NAME_GROUP = (
    ('gpu', ('geforce', 'rtx', 'gtx', 'nvidia', 'radeon', 'gpu')),
    ('cooler', ('kraken', 'nzxt', 'liquid', 'cooler', 'elo')),
    ('motherboard', ('gigabyte', 'aorus', 'motherboard', 'mainboard', 'asus', 'msi', 'asrock')),
    ('ram', ('g.skill', 'trident', 'vengeance', 'memory', 'dimm', 'corsair', 'ram', 'ene', 'dram')),
)


def device_group(dev) -> str:
    """'gpu', 'cooler', 'motherboard', 'ram' or 'other' for one listed device."""
    group = _KIND_GROUP.get(dev.get('kind', ''))
    if group:
        return group
    name = (dev.get('name', '') + ' ' + dev.get('id', '')).lower()
    return next((group for group, words in _NAME_GROUP if any(word in name for word in words)), 'other')


def detect_rgb_devices():
    """Every lighting device found, by card, plus the state of the OpenRGB server:
    {'service': 'on' | 'off' | 'stuck' | 'missing', 'gpu': [...], 'cooler': [...], 'motherboard': [...],
     'ram': [...], 'other': [...]}.

    A card holds ALL its devices (two RAM sticks, two board controllers), and only devices its own
    write path reaches: the cooler's lights go through liquidctl's 'rgb controller', everything else
    through the OpenRGB server. So a card is never "found" on one path and written on another.
    """
    found = {'gpu': [], 'cooler': [], 'motherboard': [], 'ram': [], 'other': []}
    found['cooler'] = [d for d in get_liquidctl_rgb_devices() if 'rgb controller' in d.get('name', '').lower()]
    devices = get_openrgb_devices()
    # 'stuck': it listens but lists nothing, and a restart did not help or was not ours to do
    found['service'] = ('missing' if not openrgb_available() else 'off' if not openrgb_server_running()
                        else 'on' if devices else 'stuck')
    for dev in devices:
        group = device_group(dev)
        if group != 'cooler':  # OpenRGB's view of the cooler's controller is written by "set all" only
            found[group].append(dev)
    return found


def card_state(devices) -> str:
    """'connected', 'not_detected', or 'cant_set': found, but no device of the card has a mode a plain
    colour can be sent in (neither Static nor Direct)."""
    if not devices:
        return 'not_detected'
    if all(d.get('type') == 'openrgb' and d.get('modes') and
           _map_effect_to_openrgb('static', d['modes'], d.get('name', '')) is None for d in devices):
        return 'cant_set'
    return 'connected'


def shown_name(name) -> str:
    """A device's own name as the window shows it: a leading "NZXT " is cut (design SPEC 8.2).

    Other makers' names stay as reported. Only for what is shown; devices are still matched by
    their full names.
    """
    name = name or ""
    return re.sub(r"^\s*nzxt\s+", "", name, flags=re.IGNORECASE) or name


def _shown_errors(errors) -> str:
    """Error texts joined for the window. A tool's own output may name a device, so the same cut applies."""
    return re.sub(r"\bnzxt\s+", "", "; ".join(errors), flags=re.IGNORECASE)


def _map_mode_to_liquidctl(mode):
    """Map internal UI mode to liquidctl-valid mode name for NZXT 2023 RGB Controller.

    Controller accepts only: off, fixed, breathing.
    """
    return {
        'off': 'off',
        'static': 'fixed',
        'fixed': 'fixed',
        'breathing': 'breathing',
        'rainbow': 'breathing',
        'pulse': 'breathing',
        'spectrum_cycle': 'breathing',
        'spectrum-wave': 'breathing',
    }.get(mode, 'fixed')


# What each effect is called on OpenRGB devices, best name first ('static' on the RAM is 'direct' on
# the EVGA RTX 3090, which has no Static; 'rainbow' is 'rainbow wave' there).
_EFFECT_MODES = {
    'off': ('off',),
    'static': ('static',),
    'fixed': ('static',),
    'breathing': ('breathing',),
    'rainbow': ('rainbow', 'rainbow wave'),
    'spectrum-wave': ('rainbow', 'rainbow wave'),
    'pulse': ('pulse', 'pulsing', 'breathing'),
    'spectrum_cycle': ('spectrum cycle', 'color cycle'),
}


def _map_effect_to_openrgb(mode, modes_list=None, device_name=''):
    """The OpenRGB mode name for an effect on one device.

    A device that lacks the effect gets its plain-colour mode, Direct, so that one device's limits
    do not sink a whole batch ('off' then means black). None if it has neither. Without a mode list
    the first name is returned unchecked.
    """
    wanted = _EFFECT_MODES.get(mode, _EFFECT_MODES['static'])
    if wanted[0] == 'static' and device_name == 'Z790 AORUS MASTER X':
        return 'direct'  # IT5702 reports success for Static while leaving its LEDs black
    if not modes_list:
        return wanted[0]
    return next((name for name in wanted + ('direct',) if name in modes_list), None)


def _openrgb_error(result):
    """OpenRGB sometimes reports command errors on stdout with exit code zero."""
    output = "\n".join((result.stdout or '', result.stderr or ''))
    match = re.search(r'^\s*(?:error|fatal):[^\n]*', output, re.IGNORECASE | re.MULTILINE)
    if match:
        return match.group().strip()
    return ((result.stderr or '').strip() or (result.stdout or '').strip())[:200] if result.returncode else ''


def _set_openrgb(devices, color, mode) -> list:
    """Send one colour and effect to each listed OpenRGB device; returns the error texts (none = all set)."""
    errors = []
    or_path = openrgb_path()
    for dev in devices:
        or_mode = _map_effect_to_openrgb(mode, dev.get('modes', []), dev['name'])
        if or_mode is None:
            errors.append(f"{shown_name(dev['name'])} has no mode for '{mode}' and no plain-colour mode")
            continue
        dev_color = '000000' if mode == 'off' and or_mode == 'direct' else color
        try:
            result = subprocess.run(
                [or_path, '--nodetect', '--device', dev['id'], '--color', dev_color, '--mode', or_mode],
                capture_output=True, text=True, timeout=15
            )
            err = _openrgb_error(result)
            if err:
                errors.append(f"openrgb #{dev['id']} {shown_name(dev['name'])} (rc={result.returncode}, mode={or_mode}): {err[:200]}")
        except Exception as e:
            errors.append(f"openrgb #{dev['id']} {shown_name(dev['name'])} (mode={or_mode}): {str(e)[:200]}")
    return errors


@pump_io
def set_all_rgb(color_hex: str, mode: str = 'fixed') -> tuple:
    """Set all RGB devices to a color. Returns (success: bool, error_msg: str).

    Per-device OpenRGB writes so a device lacking 'static' (e.g. GPU) gets 'Direct'
    instead — one device's limitation doesn't sink the whole batch.
    """
    errors = []
    color = color_hex.lstrip('#')
    lc = liquidctl_path()
    if lc:
        lc_mode = _map_mode_to_liquidctl(mode)
        try:
            result = subprocess.run(
                [lc, '--match', 'rgb controller', 'set', 'sync', 'color', lc_mode, color],
                capture_output=True, text=True, timeout=15
            )
            if result.returncode:
                errors.append(f"liquidctl RGB controller (rc={result.returncode}): {(result.stderr or result.stdout).strip()[:200]}")
        except Exception as e:
            errors.append(f"liquidctl RGB controller: {str(e)[:200]}")
    if openrgb_path() and openrgb_server_running():
        # Includes OpenRGB's view of the NZXT controller: keeps its state in sync with liquidctl's write.
        devices = get_openrgb_devices()
        if not devices:
            errors.append('OpenRGB returned no devices')
        errors += _set_openrgb(devices, color, mode)
    else:
        # Said plainly, and only what is true: the cooler's own controller is set through liquidctl,
        # everything else through the lighting service (OpenRGB).
        errors.append("The lighting service is not running, so only the CPU cooler was changed."
                      if lc and not errors else "The lighting service is not running, so no light was changed.")
    if errors:
        return False, _shown_errors(errors)
    return True, ""


def set_group_color(group: str, color_hex: str, mode: str = 'fixed') -> tuple:
    """Set every OpenRGB device of one card: 'gpu', 'ram', 'motherboard', or a device's exact name.

    The devices are listed afresh for every call, so an index from an earlier server run is never
    used. Returns (success: bool, error_msg: str).
    """
    devices = [d for d in get_openrgb_devices() if group in (device_group(d), d['name'])]
    if not devices:
        return False, ("The lighting service is not answering" if openrgb_server_running()
                       else "The lighting service is not running")
    errors = _set_openrgb(devices, color_hex.lstrip('#'), mode)
    return not errors, _shown_errors(errors)


RGB_EFFECTS = {
    'off': 'off',
    'static': 'fixed',
    'breathing': 'breathing',
    'rainbow': 'spectrum-wave',
    'pulse': 'pulse',
    'spectrum_cycle': 'spectrum-wave',
}
