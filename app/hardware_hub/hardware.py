# SPDX-License-Identifier: GPL-3.0-or-later
"""Hardware Hub — named sysfs hwmon (Kraken/ITE) and NVML hardware I/O."""
import os, glob, json, logging, subprocess, time
from concurrent.futures import Future
from contextlib import contextmanager
from functools import partial, wraps
from pathlib import Path
from threading import Event, Lock, RLock, Thread, current_thread, main_thread

log = logging.getLogger(__name__)

# Serialize pump reads, writes, and liquidctl subprocesses through one lock.
_pump_lock = RLock()

def pump_io(func):
    @wraps(func)
    def locked(*args, **kwargs):
        with _pump_lock:
            return func(*args, **kwargs)
    return locked


def cooling_io(func):
    """pump_io for the cooler's fan writes: another pump call is waited for HANDBACK_WAIT_S at most,
    then the write goes ahead without it. A display or lighting call that hangs holding the pump
    must not keep the cooler where the app put it (F34)."""
    @wraps(func)
    def locked(*args, **kwargs):
        got = _pump_lock.acquire(timeout=HANDBACK_WAIT_S)
        if not got:
            log.warning("%s: another pump call has held the pump for %d s; going ahead without it",
                        func.__name__, HANDBACK_WAIT_S)
        try:
            return func(*args, **kwargs)
        finally:
            if got:
                _pump_lock.release()
    return locked


def pump_snapshot(default):
    """Qt uses the last complete read under contention; workers still serialize reads."""
    def decorate(func):
        cached = default
        @wraps(func)
        def read(*args, **kwargs):
            nonlocal cached
            if not _pump_lock.acquire(blocking=current_thread() is not main_thread()):
                return cached.copy() if isinstance(cached, dict) else cached
            try:
                cached = func(*args, **kwargs)
                return cached.copy() if isinstance(cached, dict) else cached
            finally:
                _pump_lock.release()
        return read
    return decorate

# ---------- Named hwmon devices (never cache an unverified hwmonN slot) ----------
_hwmon_paths = {}
ITE_HEADERS = {
    "it8689_900a090a": ("CPU_FAN", "SYS_FAN1", "SYS_FAN2", "SYS_FAN3", "CPU_OPT"),
    "it87952_900a090a": ("SYS_FAN5_PUMP", "SYS_FAN6_PUMP", "SYS_FAN4", "SYS_FAN7_PUMP", "SYS_FAN8_PUMP"),
}
# The chips whose headers take no fixed speed from the app (N3): the it87952 starts manual mode from
# what its duty register holds, which may be below the limit, and there is no safe way round (it87
# takes no duty while the header is on the BIOS curve); it also changes a fixed duty by itself. Its
# headers stay on the BIOS curve: not offered (motherboard_channels), refused (motherboard_set), and
# its root helper only ever puts them back on the curve (mb_hwmon_set.sh). A hold an earlier version
# left on one is still handed back.
NO_FIXED_SPEED = {"it87952_900a090a"}
HELPERS = "/usr/local/libexec/hardware-hub"

def _hwmon(name: str):
    """Cache a hwmon path by name; re-scan if the device moved or vanished."""
    cached = _hwmon_paths.get(name)
    if cached and _read(f"{cached}/name") == name.encode():
        return cached
    _hwmon_paths.pop(name, None)
    for path in glob.glob("/sys/class/hwmon/hwmon*"):
        if _read(f"{path}/name") == name.encode():
            _hwmon_paths[name] = path
            return path
    return None

def _kraken_path(filename: str) -> str | None:
    """Get path to Kraken hwmon file. Returns None if device unavailable."""
    base = _hwmon("kraken2023elite")
    if not base:
        return None
    return f"{base}/{filename}"

def motherboard_channels() -> list[dict]:
    """Report actual PWM/RPM nodes of the headers the app may set; labels follow the fork's Z790 SIV map."""
    channels = []
    for name, labels in ITE_HEADERS.items():
        base = _hwmon(name) if name not in NO_FIXED_SPEED else None
        if not base:
            continue
        for n, label in enumerate(labels, 1):
            pwm = _read(f"{base}/pwm{n}")
            if not pwm:
                continue
            rpm = _read(f"{base}/fan{n}_input")
            mode = _read(f"{base}/pwm{n}_enable")
            channels.append({"key": f"{name}:{n}", "name": name, "number": n,
                             "label": label, "rpm": int(rpm) if rpm else None,
                             "pwm": int(pwm), "mode": int(mode) if mode else None})
    return channels

def motherboard_set(key: str, percent: int | None) -> bool:
    """Set an ITE channel manually, or restore its temperature-controlled mode."""
    name, sep, index = key.partition(":")
    if name not in ITE_HEADERS or not sep or not index.isdecimal():
        return False
    n = int(index)
    base = _hwmon(name)
    if not base or n < 1 or n > len(ITE_HEADERS[name]) or not _read(f"{base}/pwm{n}"):
        _unknown(key)  # a header the app holds whose chip is gone (N2)
        return False
    enable = f"{base}/pwm{n}_enable"
    if percent is None:
        _write_hwmon(enable, b"2")  # it87: 2 = automatic temperature curve
        return _confirmed_back(key, enable, (b"2",))
    if name in NO_FIXED_SPEED:
        log.warning("Board header %s: its chip has no safe way into a fixed speed; left on the BIOS curve", key)
        return False
    percent = max(floor(key), min(100, int(percent)))
    if not _hold(key):
        return False
    pwm = round(percent * PWM_MAX / 100)
    # it87 takes no speed while a header is on the BIOS curve (EBUSY), so here the mode must go
    # first, and it goes through full speed (0) on its way (N3, F32): from there the it8689 starts
    # manual mode at full speed. No full speed, no takeover: a stage that is refused leaves the
    # header where it was. Through the root helper (the files are root's) the stage is the
    # helper's (mb_hwmon_set.sh), which refuses manual mode if it fails and lifts a duty below the
    # limit before it returns. If the speed fails, the header goes back to the BIOS curve at once;
    # if that fails too, it stays held with its state not known (_lost), and the fail-safe and the
    # hand-back go on trying it.
    try:
        _write(enable, b"0")
    except PermissionError:
        pass  # root's file: the helper stages it
    except Exception:
        log.warning("Board header %s: full speed, the safe way into a fixed speed, was refused; not taken", key)
        _lost(key, enable, (b"2",))
        return False
    if _write_hwmon(enable, b"1"):
        if _write_hwmon(f"{base}/pwm{n}", str(pwm).encode()):
            _note(key, percent)
            return True
        log.warning("Board header %s: its speed was refused; back to the BIOS curve", key)
        _write_hwmon(enable, b"2")
    _lost(key, enable, (b"2",))
    return False

PWM_ENABLE_AUTO = b"0"
PWM_ENABLE_MANUAL = b"1"
PWM_MAX = 255

# ---------- The lowest speed the app asks for, per fan, in percent ----------
# One table for the sliders (fans_tab), the presets, the start-up apply and every writer in this
# file: a lower request is raised to it. The root helpers hold the same numbers and refuse
# anything lower, whoever calls them: kraken_hwmon_set.sh (pump), gpu_fan_set.sh (card),
# mb_hwmon_set.sh (board headers). tests/test_safety.py checks that the two agree.
FLOOR_PUMP, FLOOR_GPU, FLOOR_CPU_HEADER, FLOOR_HEADER = 20, 30, 70, 30


def floor(key: str) -> int:
    """Lower limit for "pump", "gpu", "fan" (the radiator fan: none) or a board header "<chip>:<n>".

    A board header that carries the processor fan or a pump gets the higher limit."""
    if key in ("pump", "gpu", "fan"):
        return {"pump": FLOOR_PUMP, "gpu": FLOOR_GPU, "fan": 0}[key]
    name, _, index = key.partition(":")
    labels = ITE_HEADERS.get(name, ())
    label = labels[int(index) - 1] if index.isdecimal() and 0 < int(index) <= len(labels) else ""
    return FLOOR_CPU_HEADER if label == "CPU_FAN" or "PUMP" in label else FLOOR_HEADER

# ---------- The temperature fail-safe: its numbers, in one place ----------
# While the app holds a fan below full speed, fans_tab checks every 2 s the temperatures that fan
# is there for: the processor's whenever anything is held, the coolant's for the pump and the
# radiator fan, the card's for the card's fan. One of them at or above its limit, or without a
# reading, for FAILSAFE_CHECKS checks in a row sends every held fan to full speed.
# Proposed in the safety round of 2026-12-23 and settled at these numbers.
FAILSAFE_C = {"cpu": 90, "liquid": 50, "gpu": 85}  # degrees Celsius
FAILSAFE_CHECKS = 5  # in a row, so 10 s: a short peak under load is not a fault


def failsafe_cause(low: set, temps: dict):
    """Why the fail-safe must act: (sensor, "hot" or "unread"), or None.

    low: the held fans that run below full speed. temps: Celsius by "cpu", "liquid", "gpu"; a
    sensor that is missing, None or not above 0 has no reading."""
    watched = (["cpu"] if low else []) + (["liquid"] if low & {"pump", "fan"} else []) + (["gpu"] if "gpu" in low else [])
    for sensor in watched:
        value = temps.get(sensor)
        if value is None or value <= 0:
            return sensor, "unread"
        if value >= FAILSAFE_C[sensor]:
            return sensor, "hot"
    return None


# ---------- The fans the app holds at a fixed speed ----------
# A fan is held from the moment the app first writes to it until it is handed back:
# {key: percent or None}, keys "pump", "fan" (the radiator fan), "gpu", or a board header
# "<chip>:<n>". The percent is the speed of the last write that went through. None says the app
# does not know the fan's speed: a write to it was refused or failed half-way, or an earlier
# process left it held (left_behind). An unknown speed counts as below full speed: the fail-safe
# in fans_tab watches such a fan and goes on trying until it is at full speed or handed back.
# The same list is kept in a file in the runtime folder (beside the instance lock), so that a
# process that ended without handing back leaves word of what it held: for the hand-back the
# service runs after the app has ended (handback.py), and for the next start. A fan whose hold
# cannot be put in that file is not taken (_hold).
HELD_FILE = Path(os.environ.get("XDG_RUNTIME_DIR") or Path.home() / ".local/state/hardware-hub") / "hardware-hub.held"
_held = {}
_held_lock = Lock()  # the device worker sets fans, the Qt thread reads the list, the exit hands back
# The fans an ended process left held (left_behind) for as long as they are not handed back. While
# there is one, no fan is taken: a hand-back that failed at the start is not forgotten, and no new
# fixed speed is set until it has gone through (the Fans page's fail-safe goes on trying it).
_left = set()
# The fans with a write still under way, and how many (_write_under_way): a root helper the app has
# stopped waiting for still runs, as root, and its write may land at any time. Such a fan is not let
# go on what its chip says until that write has ended, and the hand-back keeps it on the list (N1).
_writing = {}
# What the app cannot be sure about any more, for the rest of this process. Unknown never counts as
# nothing (F12): the list an earlier process left that cannot be read (UNREADABLE: which fans it
# named is not known). While there is something here no fan is taken (_hold), and the hand-back counts
# it as not given back. A new process starts without it; an unreadable list stays on file as it is,
# so the next process finds it again, until the computer is restarted or the file is removed.
_unresolved = set()
UNREADABLE = "the fans of an unreadable list of held fans"
HANDBACK_WAIT_S = 10  # how long a fan write or the hand-back waits for another pump call to end before it goes ahead
HELPER_S = 10  # how long a root helper is waited for: once it runs as root the app cannot stop it
FAN_BACK_S = HANDBACK_WAIT_S + 2 * HELPER_S + 5  # how long one fan's hand-back is waited for (the cooler's: two helper calls)
READ_S = 5  # how long a fan's mode is waited for when the hand-back reads it back from its chip


def _bounded(func, seconds):
    """func() on a thread of its own, waited for `seconds` at most: what it returns or raises, or
    TimeoutError if it has not ended by then. It is then left to end by itself, on a daemon thread
    the process does not wait for at its exit either. For calls nothing can stop once they hang: a
    root helper (subprocess.run cannot kill it and then waits for it without limit, F34) or
    a call into a driver."""
    done = Future()

    def run():
        try:
            done.set_result(func())
        except BaseException as e:
            done.set_exception(e)

    worker = Thread(target=run, name=f"bounded {getattr(func, '__name__', 'call')}", daemon=True)
    worker.start()
    worker.join(seconds)
    if worker.is_alive():
        raise TimeoutError(f"has not ended after {seconds:g} s; left to end by itself")
    return done.result()


def _root(*command, fan=None):
    """A root helper through pkexec: its CompletedProcess, or TimeoutError after HELPER_S (and a
    little): one that hangs is left running and counts as failed. For as long as the helper itself
    runs, `fan` (the fan it writes, if any) counts as one with a write under way (_write_under_way),
    also after the app has stopped waiting for it: that write may still land (N1). So a fan whose
    helper is left running is not settled for the rest of this process (_unsettled): the app cannot
    follow that helper once it has ended itself, and so it sets no fixed speed until it starts again."""
    def call():
        with _write_under_way(fan):
            return subprocess.run(["pkexec", *command], capture_output=True, text=True, timeout=HELPER_S)
    try:
        return _bounded(call, HELPER_S + 1)
    except TimeoutError:
        if fan is not None:
            _unsettled(fan, "its root helper has not ended and may still write")
        raise


def _unsettled(what, why):
    """`what` (a fan, or a sentence) is not settled until Hardware Hub starts again (_unresolved, N1)."""
    log.critical("%s: %s. No fan is set to a fixed speed until Hardware Hub starts again. Check pump/fan RPM and "
                 "temperatures.", what, why)
    with _held_lock:
        _unresolved.add(what)


@contextmanager
def _write_under_way(fan):
    """Count a write to `fan` while it is under way (None: no fan to count)."""
    if fan is None:
        yield
        return
    counts = _writing  # the same list at the end, whatever is put in its place meanwhile (tests do)
    with _held_lock:
        counts[fan] = counts.get(fan, 0) + 1
    try:
        yield
    finally:
        with _held_lock:
            counts[fan] -= 1
            if not counts[fan]:
                del counts[fan]


def _under_way(key) -> bool:
    """Is a write to this fan still under way (a root helper that has not ended)?"""
    with _held_lock:
        return key in _writing


def _is_fan(key) -> bool:
    name, _, index = str(key).partition(":")
    return key in ("pump", "fan", "gpu") or (
        name in ITE_HEADERS and index.isdecimal() and 0 < int(index) <= len(ITE_HEADERS[name]))


def _save_held() -> bool:
    """The file follows the list: replaced in one step, removed when nothing is held. True once it does.
    Never over an unreadable list (UNREADABLE): that stays on file as it is (F12)."""
    if UNREADABLE in _unresolved:
        return False
    try:
        if not _held:
            HELD_FILE.unlink(missing_ok=True)
            return True
        HELD_FILE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fresh = HELD_FILE.with_name(HELD_FILE.name + ".new")
        fresh.write_text(json.dumps({
            "boot": _read("/proc/sys/kernel/random/boot_id").decode(),
            # whole numbers only, an unknown speed as 0: the reader needs the names, and the build
            # before this one reads the speeds with int()
            "fans": {key: percent or 0 for key, percent in _held.items()}}))
        os.replace(fresh, HELD_FILE)
        return True
    except OSError as e:
        log.warning("Cannot note the held fans in %s: %s", HELD_FILE, e)
        return False


def _hold(key: str) -> bool:
    """Before the first write to a fan: it goes on the list, its speed not known yet, so that a
    process that dies half-way has left word of it. A fan already held keeps the speed last noted
    until _note() or _lost() says how the new write went.

    False, and the fan is not taken: while fans an ended process left held are not handed back
    yet (_left), while something is not settled (_unresolved), or when the list cannot be written
    (a hold that is not on record could not be handed back after a crash)."""
    with _held_lock:
        if _left:
            log.warning("Not setting %s: the fans an earlier Hardware Hub process left held are not handed back yet "
                        "(%s)", key, ", ".join(sorted(_left)))
            return False
        if _unresolved:
            log.warning("Not setting %s: not settled until Hardware Hub starts again: %s", key,
                        ", ".join(sorted(_unresolved)))
            return False
        if key in _held:
            return True
        _held[key] = None
        if _save_held():
            return True
        del _held[key]
        log.warning("Not setting %s: its hold cannot be recorded", key)
        return False


def _note(key: str, percent):
    """A write to a fan went through: this is its speed now. None: its speed is not known.

    A fan the hand-back took off the list while that write was under way (one still running as
    the app quit) is on it again: the app has set it, so it is the app's to give back, and the
    file says so for the service's hand-back and the next start (N1)."""
    with _held_lock:
        if _held.get(key, ...) != percent:
            _held[key] = percent
            _save_held()


def _lost(key: str, enable: str, free: tuple):
    """A write to a board header did not go through. A header whose mode now reads one of `free` is on
    its own control: the app has not got it, and it leaves the list. For a board header that is 2 (the
    BIOS curve; it87 also shows a fixed 255 as 0, so 0 proves nothing there). Any other the app may have
    at a speed it does not know, and so has one whose root helper has not ended: its write may still
    land (N1). The cooler is never let go on a reading (_kraken_set, F35)."""
    if _read(enable) in free and not _under_way(key):
        _release(key)
    else:
        _note(key, None)


def _confirmed_back(key: str, enable: str, free: tuple) -> bool:
    """A hand-back was written: the fan leaves the list once its chip says it is on its own
    control (its mode reads one of `free`), whatever the write itself said. If the chip does not
    say so, a fan the app holds stays on it with its state not known (N3); and so does one with a
    write still under way, held or not: that write may still land (N1). True if back."""
    if _under_way(key):
        _note(key, None)
        return False
    if _read(enable) in free:
        _release(key)
        return True
    _unknown(key)
    return False


def _release(*keys):
    with _held_lock:
        _left.difference_update(keys)
        if any(key in _held for key in keys):
            for key in keys:
                _held.pop(key, None)
            _save_held()


def _unknown(*keys):
    """A write could not reach these fans at all (the chip is not there, nor the card's driver):
    one the app holds is from now on held with its state not known, so the fail-safe goes on
    trying it whatever the temperatures, and the cooling alert stands (N2). One the app
    does not hold stays off the list."""
    with _held_lock:
        known = [key for key in keys if _held.get(key) is not None]
        for key in known:
            _held[key] = None
        if known:
            _save_held()


def held() -> dict:
    """{fan: percent} of what the app holds now; None for a fan whose speed it does not know."""
    with _held_lock:
        return dict(_held)


def unresolved() -> set:
    """What this process cannot settle any more (_unresolved); empty as a rule."""
    with _held_lock:
        return set(_unresolved)


def left_behind() -> bool:
    """Take up the list a process that ended without handing back left in the file. True if it left one.

    Only to hand those fans back (hand_back): by the service once the app has ended, and at the
    next start before anything else. A list from before the machine was last started is void
    (nothing is held after a restart). A list that cannot be read, or that says what this module
    does not know, counts as held, never as nothing (F12): which fans it named is not known, so it
    is kept on file as it is, no fan is taken, and the hand-back counts it as not given back."""
    try:
        left = json.loads(HELD_FILE.read_text())
    except FileNotFoundError:
        return False
    except (OSError, ValueError, RecursionError) as e:
        return _unreadable(e)
    boot = _read("/proc/sys/kernel/random/boot_id").decode()
    if not boot or not isinstance(left, dict) or not isinstance(left.get("boot"), str):
        return _unreadable("its boot or this machine's cannot be read")
    if left["boot"] != boot:
        log.warning("The list of held fans in %s is from before this machine was started: not used", HELD_FILE)
        HELD_FILE.unlink(missing_ok=True)
        return False
    fans = left.get("fans")
    if not isinstance(fans, dict) or not all(_is_fan(key) and type(percent) is int and 0 <= percent <= 100
                                             for key, percent in fans.items()):
        return _unreadable("it names fans or speeds this version does not know")
    if not fans:
        HELD_FILE.unlink(missing_ok=True)
        return False
    with _held_lock:
        _held.update(dict.fromkeys(fans))  # what the dead process noted is no proof of what they do now
        _left.update(fans)
    log.warning("An earlier Hardware Hub process ended holding these fans: %s", ", ".join(sorted(fans)))
    return True


def _unreadable(why) -> bool:
    """left_behind for a list it cannot use: held, which fans not known (F12). True."""
    log.critical("The list of held fans in %s cannot be read (%s): which fans an earlier Hardware Hub process held is "
                 "not known. It is kept, and no fan is set to a fixed speed while it is there. Check pump/fan RPM and "
                 "temperatures, then restart the computer or remove the file.", HELD_FILE, why)
    with _held_lock:
        _unresolved.add(UNREADABLE)
    return True


def hand_back() -> list:
    """Give every fan the app holds back; returns those still held afterwards (their keys, sorted):
    the fans that could not be given back.

    The pump and the radiator fan go to the driver's full speed, each on its own (_kraken_back), the
    board headers to the BIOS curve, the card to its own control. Where the ordinary way leaves a
    fan held, the release-only helper is asked; it gives back only what it reaches. A fan that
    cannot be given back stays on the list (and in the file), so the next try knows of it.

    Bounded, each fan on its own (N1, F34): one fan's hand-back runs on a thread of its own and is
    waited for FAN_BACK_S at most, so one that hangs (a root helper the app cannot stop, a driver
    call) does not keep the next, not even the other channel of the cooler; it stays on the list
    with its state not known. The card goes last, as in release_fans.sh: if its driver hangs, the
    cooler and the board headers are back already, and the NVIDIA library is started only then
    (_nvml). The cooler's write waits for another pump call (a display or lighting call that
    hangs) HANDBACK_WAIT_S at most (cooling_io). A fan with a write still under way stays on the
    list whatever its chip says, for that write may land after this hand-back (N1).
    """
    now = held()
    gives = [(key, partial(_kraken_back, key)) for key in ("pump", "fan") if key in now]
    gives += [(key, partial(motherboard_set, key, None)) for key in sorted(now) if ":" in key]
    if "gpu" in now:
        gives.append(("gpu", gpu_set_auto))
    for key, give in gives:
        try:
            _bounded(give, FAN_BACK_S)
        except Exception as e:  # one fan that cannot be reached must not keep the others
            log.warning("Hand-back of %s: %s", key, e)
            _unknown(key)
            if isinstance(e, TimeoutError):  # left running: it may still write to that fan (N1)
                _unsettled(key, "its hand-back has not ended")
    if held():  # the ordinary way was refused: the release-only helper (F25)
        release_everything()
    with _held_lock:
        still = list(_writing)
    for key in still:
        _note(key, None)
    # what is still held is what could not be given back, by its name; and what is not settled is not either
    return sorted(set(held()) | unresolved())


RELEASE_HELPER = "release_fans.sh"


def _released(key, named) -> bool:
    """Is this cooler channel or board header back on its own control by this run of the release-only
    helper: the helper names its mode file as written (`named`, its output: F35), and its chip says
    so now, the cooler in mode 0 (the driver's full speed), a board header on the BIOS curve (2)?
    False if the chip is not there, if finding it and reading it do not end within READ_S (N1: both
    are driver calls), or if a write to the fan is still under way."""
    def look():
        if key in ("pump", "fan"):
            enable = _kraken_path("pwm1_enable" if key == "pump" else "pwm2_enable")
        else:
            name, _, n = key.partition(":")
            base = _hwmon(name) if name in ITE_HEADERS else None
            enable = base and f"{base}/pwm{n}_enable"
        return bool(enable) and enable in named and not _under_way(key) and \
            _read(enable) == (b"0" if key in ("pump", "fan") else b"2")
    try:
        return _bounded(look, READ_S)
    except TimeoutError as e:
        log.warning("Reading back %s: %s", key, e)
        return False


def release_everything() -> bool:
    """The way back left when the ordinary one is refused (F25): the release-only root helper.

    It takes no argument and can only release: the pump and the radiator fan to the driver's full
    speed, the board headers to the BIOS curve, the card to its own control. Its polkit action is
    granted to the user in any session, so it goes through where the fixed-speed helpers are
    refused (another user in front, a logout). Not installed (as on machines set up before it),
    pkexec cannot run it: False, the list stands.

    It skips a part the machine does not have and still ends well (X1, F30), so its
    exit code says nothing about a fan whose chip is gone. A fan counts as given back only on the
    helper's own word for it in this run (F35): a cooler channel or board header whose mode file it
    names as written, and whose chip says it is on its own control afterwards (_released); the card
    if it names the card. A fan it skipped, or one it names nothing for, stays on the list with its
    state not known, so the fail-safe goes on trying it, the window's cooling alert stands, and the
    next hand-back knows of it. True once the app holds nothing any more."""
    try:
        result = _root(f"{HELPERS}/{RELEASE_HELPER}")
    except Exception as e:
        log.warning("Release-only helper: %s", e)
        if isinstance(e, TimeoutError):  # left running as root: it may still write to any fan (N1)
            _unsettled("the release-only helper", "it has not ended and may still write")
        return False
    if result.returncode not in (0, 1):  # 0: all it found released, 1: one of its writes failed; else it did not run
        log.warning("Release-only helper refused or not there (exit %d): %s", result.returncode, result.stderr[:200])
        return False
    named = (result.stdout or "").split()
    keys = held()

    def reached(key):
        if key == "gpu":
            return "card" in named and not _under_way(key)
        return _released(key, named)
    gone = [key for key in keys if reached(key)]
    kept = sorted(set(keys) - set(gone))
    _release(*gone)
    for key in kept:
        _note(key, None)
    log.warning("Handed back through the release-only helper (exit %d): %s%s", result.returncode,
                ", ".join(sorted(gone)) or "none",
                f"; not reached, kept with their state not known: {', '.join(kept)}" if kept else "")
    return not kept


def _read(path):
    try:
        with open(path, "rb") as f:
            return f.read().strip()
    except Exception as e:
        log.debug("read %s: %s", path, e)
        return b""


def _write(path, data: bytes):
    """Write to sysfs. Returns True on success, raises on failure (PermissionError among them), so
    that _write_hwmon can go through the root helper. A refused direct write is what a machine set
    up as intended does (the fan files are root's): debug, not a warning. The helper's own failure
    is the warning (_write_pkexec), and the caller says what the whole write came to (N8)."""
    try:
        with open(path, "wb") as f:
            f.write(data)
        return True
    except PermissionError:
        log.debug("write %s: the file is root's; through the helper", path)
        raise
    except Exception as e:
        log.warning("write %s: %s", path, e)
        raise


def _write_pkexec(path, data: bytes, *more):
    """Fallback only through root-owned, chip-checking polkit helpers (never tee). `more`: further
    arguments for the helper (the pump's manual mode takes its duty along, kraken_hwmon_set.sh).
    The fan the node belongs to counts as one with a write under way while the helper runs (N1)."""
    try:
        number = os.path.basename(path)[3:].split("_")[0]  # pwm<N> or pwm<N>_enable
        kraken_dir = _hwmon("kraken2023elite")
        chip = next((name for name in ITE_HEADERS if (base := _hwmon(name)) and path.startswith(base + "/")), None)
        if kraken_dir and path.startswith(kraken_dir + "/"):
            helper, fan = "kraken_hwmon_set.sh", {"1": "pump", "2": "fan"}.get(number)
        elif chip:
            helper, fan = "mb_hwmon_set.sh", f"{chip}:{number}"
        else:
            log.warning("Refusing unrecognized hwmon write to %s", path)
            return False
        result = _root(f"{HELPERS}/{helper}", path, data.decode().strip(), *more, fan=fan)
        if result.returncode == 2 and more:
            # A helper installed before it took these (exit 2: arguments it does not know): the same
            # write as it was asked for then. One that takes them refuses that form (N3), so this
            # opens nothing. ponytail: drop once every install has the helpers of 2026-12-24.
            result = _root(f"{HELPERS}/{helper}", path, data.decode().strip(), fan=fan)
        if result.returncode == 0:
            return True
        log.warning("pkexec write to %s failed: %s", path, result.stderr[:200])
        return False
    except Exception as e:
        log.warning("pkexec write %s: %s", path, e)
        return False

def _write_hwmon(path: str, data: bytes, *more) -> bool:
    """Try direct hwmon permission first, then the same validated polkit path. True only if written.
    `more` goes to the helper only (_write_pkexec)."""
    try:
        return _write(path, data)
    except PermissionError:
        return _write_pkexec(path, data, *more)
    except Exception:
        return False  # _write has said why


@pump_snapshot(False)
def kraken_available() -> bool:
    """Check if Kraken hwmon device (0x300C) is available. Never raises on missing device."""
    try:
        return _hwmon("kraken2023elite") is not None
    except Exception:
        return False


@pump_snapshot({})
def kraken_status() -> dict:
    """Get Kraken status. Returns empty dict if device unavailable, never raises."""
    try:
        base = _hwmon("kraken2023elite")
        if not base:
            return {}
        temp_raw = _read(f"{base}/temp1_input")
        pump_rpm = _read(f"{base}/fan1_input")
        fan_rpm = _read(f"{base}/fan2_input")
        pump_pwm = _read(f"{base}/pwm1")
        fan_pwm = _read(f"{base}/pwm2")
        pump_en = _read(f"{base}/pwm1_enable")
        fan_en = _read(f"{base}/pwm2_enable")
        return {
            "coolant_temp_c": int(temp_raw) / 1000.0 if temp_raw else 0.0,
            "pump_rpm": int(pump_rpm) if pump_rpm else 0,
            "fan_rpm": int(fan_rpm) if fan_rpm else 0,
            "pump_pwm": int(pump_pwm) if pump_pwm else 0,
            "fan_pwm": int(fan_pwm) if fan_pwm else 0,
            "pump_enable": int(pump_en) if pump_en else 0,
            "fan_enable": int(fan_en) if fan_en else 0,
        }
    except Exception as e:
        log.debug("kraken_status: %s", e)
        return {}


def _kraken_set(key: str, node: str, percent: int) -> bool:
    """One channel of the cooler to a fixed speed. True only if both writes went through; the list
    of held fans then says the speed, and says "not known" if they did not.

    The speed goes first, then the mode. The driver (nzxt-kraken3) keeps a speed written while the
    channel is not in mode 1 and starts mode 1 with it; mode 1 written first would start with the
    speed it was given last, which may be lower, and stay there if the second write fails. A
    refused speed leaves the channel as it was; a refused mode after it leaves the channel in the
    mode it had (and in mode 1 the new speed already applies)."""
    enable = _kraken_path(f"{node}_enable")
    if not enable:
        _unknown(key)  # the cooler is not there (N2)
        return False
    if not _hold(key):
        return False
    duty = round(percent / 100.0 * PWM_MAX)
    # The root helper takes mode 1 only with its duty in the same call (N3, F32).
    if _write_hwmon(_kraken_path(node), f"{duty}\n".encode()):
        if _write_hwmon(enable, PWM_ENABLE_MANUAL, str(duty)):
            _note(key, percent)
            return True
    # Not got. What the driver says proves nothing here: after the cooler reconnects on USB it says 0
    # (full speed) without having set it, and the pump runs on at the speed it had (F35). Held,
    # its state not known, until a write of the app's own gives it back.
    _note(key, None)
    return False


@cooling_io
def kraken_set_pump(percent: int) -> bool:
    return _kraken_set("pump", "pwm1", max(floor("pump"), min(100, int(percent))))


@cooling_io
def kraken_set_fan(percent: int) -> bool:
    return _kraken_set("fan", "pwm2", max(0, min(100, int(percent))))


@cooling_io
def kraken_set_auto(force=False):
    """Give the pump and the radiator fan back, after an Apply changed them or on explicit Auto.

    Back is the driver's mode 0, for both: it sets full speed and stops managing the channel. Never
    mode 1: that would leave the app's own fixed speed standing after it has gone. Never 2, the
    driver's curve: it is all zeros until something fills it, without the full speed at 59 C that
    the other two modes keep. The root helper refuses 2 for both, and this direct path does what
    the helper does. Without `force` nothing is written unless the app holds one of the two.
    """
    if not (force or held().keys() & {"pump", "fan"}):
        return True
    ok = _kraken_back("pump")
    return _kraken_back("fan") and ok


@cooling_io
def _kraken_back(key) -> bool:
    """One channel of the cooler ("pump" or "fan") back to the driver's mode 0, on its own: the hand-back
    gives each its own time, so one that hangs does not keep the other (N1). True once the driver says so."""
    enable = _kraken_path("pwm1_enable" if key == "pump" else "pwm2_enable")
    if not enable:
        _unknown(key)  # the cooler is not there (N2)
        return False
    if not _write_hwmon(enable, PWM_ENABLE_AUTO):  # only a write that went through counts (F35)
        _unknown(key)
        return False
    return _confirmed_back(key, enable, (PWM_ENABLE_AUTO,))  # back once the driver says so (N3)


# ---------- CPU temp (coretemp) ----------
def _read_cpu_temp() -> float:
    try:
        hwmon = _hwmon("coretemp")
        raw = _read(f"{hwmon}/temp1_input") if hwmon else b""
        return int(raw) / 1000.0 if raw else 0.0
    except Exception:
        return 0.0


def cpu_temp() -> float:
    """Public CPU temp for the LCD renderers."""
    return _read_cpu_temp()


# ---------- CPU load (/proc/stat) ----------
_prev_stat = None  # (idle, total) snapshot for cpu_load delta


def cpu_load() -> float:
    """CPU utilization % since last call (first call since import ~0)."""
    global _prev_stat
    try:
        with open("/proc/stat") as f:
            parts = f.readline().split()
        vals = [int(x) for x in parts[1:]]
        idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
        total = sum(vals)
        prev, _prev_stat = _prev_stat, (idle, total)
        if not prev:
            return 0.0
        d_idle = idle - prev[0]
        d_total = total - prev[1]
        if d_total <= 0:
            return 0.0
        return max(0.0, min(100.0, 100.0 * (1 - d_idle / d_total)))
    except Exception:
        return 0.0


# ---------- GPU via nvidia-ml-py (pynvml) ----------
# The NVIDIA library is started at the first call that needs the card, not when this module is
# imported, and that start is bounded (NVML_S): the hand-back after a crash (handback.py) gives the
# cooler and the board headers back before it, and a driver that hangs cannot keep them (F34).
try:
    import pynvml
except ImportError as e:
    pynvml = None
    log.warning("NVML not installed: %s", e)
_nvml_ok = None  # not started yet; then True or False
_nvml_lock = Lock()
NVML_S = 10  # how long the NVIDIA library's start is waited for

# The card's readings never keep the window waiting (F34). A call into the NVIDIA driver can hang,
# and the window's thread (Python's main thread) runs the temperature fail-safe. Once the window is
# built (main() calls card_readings_off_window()), a reading asked for on that thread comes from the
# card's own reader thread: the last value it returned, if that is at most CARD_FRESH_S old, else
# "no reading" (0), which the fail-safe counts as an unread temperature. Each ask wakes the reader
# for a fresh value. Every other thread, and every caller before that (the hand-back, the window's
# build), reads the card itself as before.
CARD_FRESH_S = 5
_card_off_window = False
_card_values = {}  # reading -> (what it returned, time.monotonic() then)
_card_asked = set()
_card_lock = Lock()
_card_wake = Event()
_card_reader = None


def card_readings_off_window():
    """From now on the window's thread never waits on the card's driver for a reading (main())."""
    global _card_off_window
    _card_off_window = True


def _card_reading(none):
    """A card reading, off the window's thread once the window runs; `none` is its \"no reading\"."""
    def decorate(read):
        @wraps(read)
        def reading():
            global _card_reader
            if not _card_off_window or current_thread() is not main_thread():
                return read()
            with _card_lock:
                _card_asked.add(read)
                value, at = _card_values.get(read, (none, None))
                if _card_reader is None:
                    _card_reader = Thread(target=_read_card, name="card", daemon=True)
                    _card_reader.start()
            _card_wake.set()
            return value if at is not None and time.monotonic() - at <= CARD_FRESH_S else none
        return reading
    return decorate


def _read_card():
    """The card's reader thread: each reading the window asked for since its last round, one by one.
    If the driver hangs, it hangs here, and the window's readings age into \"no reading\"."""
    while True:
        _card_wake.wait()
        _card_wake.clear()
        with _card_lock:
            asked = list(_card_asked)
            _card_asked.clear()
        for read in asked:
            value = read()
            with _card_lock:
                _card_values[read] = (value, time.monotonic())


def _nvml() -> bool:
    """Is the card's library there and started? Started at the first ask, once."""
    global _nvml_ok
    with _nvml_lock:
        if _nvml_ok is None:
            try:
                _bounded(pynvml.nvmlInit, NVML_S)
                _nvml_ok = True
            except Exception as e:
                log.warning("NVML init failed: %s", e)
                _nvml_ok = False
        return _nvml_ok


def gpu_available() -> bool:
    return _nvml()


@_card_reading("NVIDIA GPU")
def gpu_name() -> str:
    if not _nvml():
        return "NVIDIA GPU (NVML unavailable)"
    try:
        handle = pynvml.nvmlDeviceGetHandleByIndex(0)
        name = pynvml.nvmlDeviceGetName(handle)
        return name.decode() if isinstance(name, bytes) else name
    except Exception:
        return "NVIDIA GPU"


@_card_reading(0)
def gpu_fan_percent() -> int:
    """GPU fan speed as percentage (0-100). NVML only provides %, not RPM."""
    if not _nvml():
        return 0
    try:
        handle = pynvml.nvmlDeviceGetHandleByIndex(0)
        return int(pynvml.nvmlDeviceGetFanSpeed(handle))
    except Exception:
        return 0


@_card_reading(0.0)
def gpu_temp() -> float:
    if not _nvml():
        return 0.0
    try:
        handle = pynvml.nvmlDeviceGetHandleByIndex(0)
        return float(pynvml.nvmlDeviceGetTemperature(handle, pynvml.NVML_TEMPERATURE_GPU))
    except Exception:
        return 0.0


@_card_reading(0.0)
def gpu_load() -> float:
    """GPU utilization % via NVML (for infographic quadruple)."""
    if not _nvml():
        return 0.0
    try:
        handle = pynvml.nvmlDeviceGetHandleByIndex(0)
        return float(pynvml.nvmlDeviceGetUtilizationRates(handle).gpu)
    except Exception:
        return 0.0


@_card_reading(0.0)
def gpu_mem_percent() -> float:
    """Read live GPU framebuffer usage, not GPU utilization."""
    if not _nvml():
        return 0.0
    try:
        info = pynvml.nvmlDeviceGetMemoryInfo(pynvml.nvmlDeviceGetHandleByIndex(0))
        return 100.0 * info.used / info.total if info.total else 0.0
    except Exception:
        return 0.0


def sys_ram_percent() -> float:
    """Linux available memory includes reclaimable cache; never count it as used."""
    try:
        with open("/proc/meminfo") as source:
            fields = dict((parts[0].rstrip(":"), int(parts[1]))
                          for line in source if (parts := line.split()) and len(parts) >= 2)
        total = fields["MemTotal"]
        return 100.0 * (total - fields["MemAvailable"]) / total if total else 0.0
    except (OSError, ValueError, KeyError):
        return 0.0


@_card_reading("")
def gpu_driver_version() -> str:
    """Get driver version from NVML system call."""
    if not _nvml():
        return ""
    try:
        ver = pynvml.nvmlSystemGetDriverVersion()
        return ver.decode() if isinstance(ver, bytes) else ver
    except Exception:
        return ""


def gpu_set_fan(percent: int):
    """Set GPU fan via NVML (needs root). Uses pkexec helper as fallback."""
    if not _nvml():
        _unknown("gpu")  # the card's driver is not there (N2)
        return False
    percent = max(floor("gpu"), min(100, int(percent)))
    if not _hold("gpu"):
        return False
    try:
        handle = pynvml.nvmlDeviceGetHandleByIndex(0)
        pynvml.nvmlDeviceSetFanSpeed_v2(handle, 0, percent)
        ok = True
    except Exception as e:
        if "Permission" in str(e) or "NoPermission" in str(e):
            log.info("GPU fan write requires privilege, using pkexec helper")
            ok = _gpu_fan_set_pkexec(percent)
        else:
            log.warning("GPU fan set failed: %s", e)
            ok = False
    _note("gpu", percent if ok else None)  # the speed once it is set; not known if it was refused
    return ok


def gpu_set_auto():
    """Give the card's fan back to the card's own control. While a write to it is still under way
    the card stays on the list, its state not known: that write may land after this one (N1)."""
    if not _nvml():
        _unknown("gpu")  # the card's driver is not there (N2)
        return False
    try:
        handle = pynvml.nvmlDeviceGetHandleByIndex(0)
        pynvml.nvmlDeviceSetDefaultFanSpeed_v2(handle, 0)  # fan index 0 required
        ok = True
    except Exception as e:
        if "Permission" in str(e) or "NoPermission" in str(e):
            ok = _gpu_fan_set_pkexec("auto")
        else:
            log.warning("GPU fan auto failed: %s", e)
            ok = False
    if ok and _under_way("gpu"):
        _note("gpu", None)
    elif ok:
        _release("gpu")
    return ok


def _gpu_fan_set_pkexec(arg):
    """Invoke pkexec to run the GPU fan helper with root."""
    script = os.path.join(HELPERS, "gpu_fan_set.sh")
    if not os.path.exists(script):
        log.error("GPU fan helper not found: %s", script)
        return False
    try:
        return _root(script, str(arg), fan="gpu").returncode == 0
    except Exception as e:
        log.warning("pkexec GPU fan helper: %s", e)
        return False


def system_status() -> dict:
    """One-shot snapshot for the header."""
    cpu = _read_cpu_temp()
    gpu_t = gpu_temp()
    gpu_f = gpu_fan_percent()
    kraken = kraken_status() if kraken_available() else None
    return {
        "cpu_temp_c": cpu,
        "gpu_temp_c": gpu_t,
        "gpu_fan_pct": gpu_f,
        "kraken": kraken,
        "gpu_name": gpu_name(),
        "gpu_driver": gpu_driver_version(),
        "nvidia_version": gpu_driver_version(),
    }
